"""OpenAI-compatible chat adapter, external prompts, JSON parsing and per-attempt logs."""
from __future__ import annotations

import json
import hashlib
import http.client
import math
from copy import deepcopy
from concurrent.futures import Future
from contextvars import copy_context
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread, local
from time import monotonic
from typing import Any, Callable

from .cancellation import ModelAborted, check_model_cancellation, model_cancellation
from .config import Config
from .session import now
from .trace import STAGE_FOLDERS, SessionTrace, TraceCall, TraceRedactor


class LLMError(RuntimeError):
    pass


class NetworkError(LLMError):
    pass


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def estimated_tokens(value: str) -> int:
    """Tokenizer-independent approximation, not a billing count."""
    return math.ceil(len(value.encode("utf-8")) / 4)


def parse_json(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise LLMError("model response content must be text")
    value = text.strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*|\s*```$", "", value, flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise LLMError(f"model did not return valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("model response must be one JSON object")
    return parsed


def append_jsonl(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(value, ensure_ascii=False, default=str) + "\n")


class _AbortableConnection:
    def getresponse(self):
        # urllib transfers ownership of this socket to the response body.
        model_cancellation.get().watch_socket(self.sock)
        return super().getresponse()


class _HTTPConnection(_AbortableConnection, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_AbortableConnection, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_HTTPConnection, request)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_HTTPSConnection, request, context=self._context)


class LLMClient:
    """`transport` injection allows fully offline tests without monkeypatching HTTP."""

    def __init__(self, config: Config, transport: Callable[[str, str, dict[str, Any], int], str] | None = None):
        self.config = config
        self.transport = transport or self._http
        self.log_path = config.output_dir / "llm-calls.jsonl"
        self.cache: dict[str, tuple[dict[str, Any], str]] = {}
        self.records: list[dict[str, Any]] = []
        self.totals: dict[str, int] = {}
        self.session_totals: dict[str, dict[str, int]] = {}
        self._provider = local()
        self._accounting_lock = Lock()

    def trace(self, session_id: str, *secrets: str) -> SessionTrace:
        return SessionTrace(self.config.output_dir, session_id, TraceRedactor(self.config.api_key, *secrets))

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(self.config.api_key, "[REDACTED]") if self.config.api_key else value
        if isinstance(value, dict):
            return {self.redact(k): self.redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact(v) for v in value]
        return value

    def _http(self, url: str, api_key: str, body: dict[str, Any], timeout: int) -> str:
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        # Kilo permits anonymous requests to eligible free models. Other
        # providers may also support unauthenticated local/public endpoints.
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST",
        )
        opener = (urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler()).open
                  if model_cancellation.get() is not None else urllib.request.urlopen)
        try:
            with opener(req, timeout=timeout) as response:
                self._provider.status = getattr(response, "status", None)
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise LLMError("provider response must be an object")
            self._provider.usage = payload.get("usage") or {}
            return payload["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            self._provider.status = exc.code
            raise NetworkError(self.redact(f"model call failed: {exc}")) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise NetworkError(self.redact(f"model call failed: {exc}")) from None
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise LLMError(self.redact(f"invalid provider response: {exc}")) from None

    def _request(self, url: str, body: dict[str, Any]) -> str:
        args = (url, self.config.api_key, body, self.config.timeout)
        cancellation = model_cancellation.get()
        if cancellation is None:
            return self.transport(*args)

        # DNS and injected synchronous transports can block before a socket
        # is available. Only the workflow thread can consume their result.
        future = Future()

        def send() -> None:
            self._provider.usage, self._provider.status = {}, None
            response = error = None
            try:
                cancellation.check()
                response = self.transport(*args)
            except BaseException as exc:
                error = exc
            future.set_result((response, error, self._provider.usage, self._provider.status))

        Thread(target=copy_context().run, args=(send,), daemon=True).start()
        while True:
            cancellation.check()
            try:
                response, error, self._provider.usage, self._provider.status = future.result(timeout=0.05)
            except TimeoutError:
                continue
            cancellation.check()
            if error is not None:
                raise error
            return response

    def ask(self, stage: str, prompt: str, payload: dict[str, Any], *,
            session_id: str | None = None, validator: Callable | None = None,
            cache_context: dict[str, Any] | None = None, trace_call: TraceCall | None = None,
            validation_name: str | None = None, bypass_cache: bool = False) -> dict[str, Any]:
        if trace_call is None and session_id is not None:
            trace_call = TraceCall(self.trace(session_id), STAGE_FOLDERS.get(stage, "other"))
        redact_log = trace_call.trace.redact if trace_call else TraceRedactor(self.config.api_key)
        prompt_path = self.config.prompt_dir / f"{prompt}.txt"
        trace_input = {"session_id": session_id, "stage": stage, "prompt_filename": prompt_path.name,
                       "user_payload": payload, "model": self.config.model,
                       "generation_parameters": {"temperature": 0}, "timeout_seconds": self.config.timeout}
        if trace_call:
            trace_input.update(trace_call.context)
        prompt_started, prompt_clock = now(), monotonic()
        try:
            instructions = prompt_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            if trace_call:
                trace_call.path, sequence = trace_call.trace.allocate(trace_call.folder, "call_")
                trace_call.write("input.json", {**trace_input, "call_sequence": sequence, "timestamp": prompt_started,
                                 "system_prompt": None, "request_body": None, "cache_status": "not_checked"})
                trace_call.write("output.json", {"status": "prompt_error", "error": str(exc)})
                trace_call.write("metadata.json", {"stage": stage, "session_id": session_id, "call_sequence": sequence,
                                 "started_at": prompt_started, "completed_at": now(),
                                 "duration_seconds": monotonic() - prompt_clock, "status": "prompt_error",
                                 "validation": {"status": "not_run"}})
            raise
        body = {
            "model": self.config.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": compact_json(payload)},
            ],
        }
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        fingerprint = hashlib.sha256(compact_json({"url": url, "body": body, "stage": stage,
            "prompt": prompt, "context": cache_context,
            "auth": hashlib.sha256(self.config.api_key.encode()).hexdigest()}).encode()).hexdigest()
        last_error = ""
        validation_error = None
        previous_call = None
        for attempt in range(1, self.config.llm_attempts + 1):
            started_at, started = now(), monotonic()
            sent_body = compact_json(body)
            raw: str | None = None
            original_raw: str | None = None
            parsed = None
            error: str | None = None
            error_kind = None
            phase = "provider"
            status = "in_progress"
            retrying = False
            cache_entry = self.cache.get(fingerprint) if self.config.cache_enabled and not bypass_cache else None
            cached = cache_entry is not None
            cache_status = "hit" if cached else "miss" if self.config.cache_enabled else "disabled"
            self._provider.usage, self._provider.status = {}, None
            check = validation_name or (getattr(validator, "__name__", type(validator).__name__) if validator else None)
            validation = {"check": check, "status": "not_run" if validator else "not_configured"}
            if trace_call:
                trace_call.path, sequence = trace_call.trace.allocate(trace_call.folder, "call_")
                trace_metadata = {**trace_call.context, "session_id": session_id, "stage": stage,
                    "call_sequence": sequence, "started_at": started_at, "prompt_filename": prompt_path.name,
                    "prompt_sha256": hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
                    "cache": {"status": cache_status, "input_hash": fingerprint},
                    "retry": {"attempt": attempt, "max_attempts": self.config.llm_attempts, "previous_call": previous_call}}
                trace_call.write("input.json", {**trace_input, "call_sequence": sequence,
                    "timestamp": started_at, "system_prompt": instructions, "request_body": body,
                    "cache_status": cache_status, "provider_request": not cached})
                trace_call.write("metadata.json", {**trace_metadata, "status": status, "validation": validation})
            try:
                check_model_cancellation()
                if cache_entry is not None:
                    cached_value, original_raw = cache_entry
                    raw = compact_json(cached_value)
                else:
                    response = self._request(url, body)
                    check_model_cancellation()
                    if isinstance(response, dict):
                        self._provider.usage = response.get("usage") or {}
                        raw = response["choices"][0]["message"]["content"]
                    else:
                        raw = response
                    original_raw = raw
                phase = "parsing"
                return_value = parse_json(raw)
                if trace_call:
                    parsed = deepcopy(return_value)
                phase = "validation"
                error_kind = "validation"
                if validator:
                    validation["status"] = "running"
                    validator(return_value)
                    validation["status"] = "passed"
                check_model_cancellation()
                if self.config.cache_enabled:
                    self.cache[fingerprint] = (deepcopy(return_value), original_raw)
                status = "success"
                return return_value
            except (LLMError, ValueError, TypeError, KeyError, IndexError, TimeoutError, OSError) as exc:
                error_kind = "network" if isinstance(exc, (NetworkError, TimeoutError, OSError)) else error_kind or "invalid_json"
                error = last_error = self.redact(str(exc))
                status = f"{error_kind}_error" if phase != "provider" or error_kind == "network" else "provider_error"
                retrying = attempt < self.config.llm_attempts
                if validation["status"] == "running":
                    validation.update(status="failed", error=error)
                if error_kind == "validation":
                    validation_error = exc
                self.cache.pop(fingerprint, None)
                # Only JSON/validation repair needs corrective context. Network retries reuse the exact body.
                if error_kind != "network":
                    body["messages"] = body["messages"][:2] + [{"role": "user", "content":
                        "Correct the previous response. Return valid JSON satisfying the schema. Error: " + error}]
            except (ModelAborted, KeyboardInterrupt) as exc:
                error = self.redact(str(exc)) or "Model work stopped."
                error_kind = status = "interrupted"
                if validation["status"] == "running":
                    validation["status"] = "interrupted"
                raise
            except BaseException as exc:
                error = self.redact(str(exc))
                status = "interrupted" if not isinstance(exc, Exception) else "unexpected_error"
                if validation["status"] == "running":
                    validation.update(status="failed", error=error)
                raise
            finally:
                usage = self._provider.usage if isinstance(self._provider.usage, dict) else {}
                input_count = usage.get("prompt_tokens", usage.get("input_tokens"))
                output_count = usage.get("completion_tokens", usage.get("output_tokens"))
                input_reported = type(input_count) is int and input_count >= 0
                output_reported = type(output_count) is int and output_count >= 0
                reported = input_reported and output_reported
                accounting = {"calls": 1, "cache_hits": int(cached),
                    "input_tokens": 0 if cached else input_count if input_reported else estimated_tokens(sent_body),
                    "output_tokens": 0 if cached else output_count if output_reported else
                        estimated_tokens(raw if isinstance(raw, str) else str(raw) if raw is not None else ""),
                    "estimated_calls": int(not reported and not cached)}
                accounting["total_tokens"] = accounting["input_tokens"] + accounting["output_tokens"]
                if trace_call:
                    trace_call.write("output.json", {
                        "status": status, "raw_content": original_raw, "parsed_response": parsed,
                        "provider_usage": usage, "http_status": self._provider.status, "accounting": accounting,
                        "error": error, "parsing_error": error if phase == "parsing" else None,
                        "validation_error": validation.get("error"),
                    })
                    trace_metadata["retry"]["will_retry"] = retrying
                    trace_call.write("metadata.json", {**trace_metadata, "completed_at": now(),
                                     "duration_seconds": monotonic() - started, "status": status,
                                     "validation": validation})
                    previous_call = trace_call.path
                record = redact_log({
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "stage": stage,
                    "prompt": prompt,
                    "attempt": attempt,
                    "model": self.config.model,
                    "input": payload,
                    "output": raw,
                    "error": error,
                    "error_kind": error_kind if error else None,
                    "session_id": session_id,
                    "usage": usage,
                    "accounting": accounting,
                    "usage_source": "cache" if cached else "provider" if reported else "estimated" if not input_reported and not output_reported else "mixed",
                    "input_hash": fingerprint,
                })
                with self._accounting_lock:
                    for totals in (self.totals, self.session_totals.setdefault(session_id or "unassigned", {})):
                        for key, count in accounting.items():
                            totals[key] = totals.get(key, 0) + count
                    self.records.append(record)
                    append_jsonl(self.log_path, record)
                    second = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                    append_jsonl(self.config.output_dir / "token-usage-per-second.jsonl", {
                        "timestamp": second, "session_id": session_id,
                        **accounting,
                    })
        if validation_error is not None:
            raise type(validation_error)(self.redact(str(validation_error))) from None
        raise LLMError(f"{stage} failed after {self.config.llm_attempts} attempt(s): {last_error}")
