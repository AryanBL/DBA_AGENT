"""Atomic, session-scoped artifacts for the existing workflow."""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .session import atomic_write

_LOG = logging.getLogger(__name__)
_REDACTED = "[REDACTED]"
_SECRET_NAME = (r"(?:[\w-]+[_-])?(?:password|passwd|pwd|api[_-]?key|authorization|access[_-]?token"
                r"|refresh[_-]?token|auth[_-]?token|client[_-]?secret|secret[_-]?key|private[_-]?key)")
_SECRET_FIELD = re.compile(_SECRET_NAME, re.I)
_ASSIGNED_SECRET = re.compile(
    rf"(?P<label>\b{_SECRET_NAME}['\"]?\s*=\s*(?:N(?='))?|(?P<json>\"{_SECRET_NAME}\"\s*:\s*)|"
    rf"'(?:{_SECRET_NAME})'\s*:\s*|\b{_SECRET_NAME}\s*:\s*(?=['\"])|"
    r"\b(?:IDENTIFIED\s+BY|PASSWORD)\s+(?=['\"])|\bAuthorization\s*:\s*)"
    r"""(?P<value>"(?:\\.|[^"\\])*"|'(?:''|\\.|[^'\\])*'|(?:Bearer\s+|Basic\s+)?[^\s,;&<>{}\]\['"]+)""",
    re.I,
)
_USERINFO = re.compile(r"(://[^\s/:@]+:)[^\s/@]+(@)")
_AUTH_VALUE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]{8,}=*(?=\s|$|[\"',;}\]])", re.I)
_API_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
_CREDENTIAL_LINE = re.compile(rf"^(\s*{_SECRET_NAME}[ \t]*:[ \t]*)[^\s'\"\[\]{{}}]+[ \t]*$", re.I | re.M)
_PRIVATE_KEY = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?-----END [^-\n]*PRIVATE KEY-----", re.S)
_JSON_STRING = re.compile(r'"(?:\\.|[^"\\])*"')

STAGE_FOLDERS = {
    "intake": "01_intake",
    "interview": "02_interview",
    "dbms_selection": "03_dbms_selection",
    "design": "04_design",
    "revision": "05_revision",
    "sql": "06_sql/generation",
    "sql_repair": "06_sql/repairs",
}


def trace_path(folder: str | None, *parts: str) -> str | None:
    return "/".join((folder, *parts)) if folder is not None else None


class TraceRedactor:
    def __init__(self, *secrets: str):
        configured = (*secrets, *(os.getenv(key, "") for key in
                       ("DBA_AGENT_API_KEY", "KILO_API_KEY", "DBA_AGENT_SQL_PASSWORD")))
        variants = {variant for value in configured if value for variant in (
            value, quote(value, safe=""), value.replace("'", "''"),
            json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value)[1:-1],
        )}
        self.secrets = re.compile("|".join(map(re.escape, sorted(variants, key=len, reverse=True)))) if variants else None

    def __call__(self, value: Any) -> Any:
        if isinstance(value, dict):
            redacted = {}
            for key, item in value.items():
                safe_key = self._text(key) if isinstance(key, str) else key
                if isinstance(key, str) and _SECRET_FIELD.fullmatch(key) and type(item) in (str, int, float):
                    redacted[safe_key] = _REDACTED
                else:
                    redacted[safe_key] = self(item)
            return redacted
        if isinstance(value, (list, tuple)):
            return [self(item) for item in value]
        if isinstance(value, str):
            return self._text(value)
        return value

    def _text(self, value: str, *, nested: bool = True) -> str:
        value = _PRIVATE_KEY.sub(_REDACTED, value)
        value = _USERINFO.sub(r"\g<1>[REDACTED]\2", value)

        def hide_assignment(match: re.Match) -> str:
            secret = match["value"]
            if match["json"] and secret in {"null", "true", "false"}:
                return match[0]
            quote_mark = secret[0] if secret[0] in "'\"" else '"' if match["json"] else ""
            return match["label"] + quote_mark + _REDACTED + quote_mark

        value = _ASSIGNED_SECRET.sub(hide_assignment, value)
        value = _CREDENTIAL_LINE.sub(r"\1[REDACTED]", value)
        value = _AUTH_VALUE.sub(r"\1[REDACTED]", value)
        value = _API_TOKEN.sub(_REDACTED, value)
        if nested:
            # Messages and raw model responses can contain credential labels inside JSON string values.
            value = _JSON_STRING.sub(self._redact_json_string, value)
        return self.secrets.sub(lambda _: _REDACTED, value) if self.secrets else value

    def _redact_json_string(self, match: re.Match) -> str:
        token = match[0]
        try:
            decoded = json.loads(token)
        except ValueError:
            return token
        safe = self._text(decoded, nested=False)
        return token if safe == decoded else json.dumps(safe, ensure_ascii=False)


class SessionTrace:
    def __init__(self, output_dir: Path, session_id: str, redact: TraceRedactor):
        self.session_id = session_id
        self.redact = redact
        self.root = (output_dir / session_id / "trace"
                     if re.fullmatch(r"[A-Za-z0-9_-]+", session_id) else None)
        # The manifest is static so concurrent writers never have to merge an index.
        self.write("manifest.json", {"format_version": 1, "session_id": session_id,
                   "stages": {**STAGE_FOLDERS, "sql": "06_sql", "sql_repair": "06_sql"},
                   "sql_runs": "06_sql/v<design_version>/run_<number>",
                   "references_relative_to": "trace"}, once=True)

    def allocate(self, folder: str | None, prefix: str) -> tuple[str | None, int | None]:
        if self.root is None or folder is None:
            return None, None
        parent = self.root / folder
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            numbers = (path.name.removeprefix(prefix) for path in parent.glob(prefix + "*"))
            number = max((int(value) for value in numbers if value.isascii() and value.isdigit()), default=0) + 1
            while True:
                path = f"{folder}/{prefix}{number:03d}"
                try:
                    (self.root / path).mkdir(mode=0o700)
                    return path, number
                except FileExistsError:
                    number += 1
        except OSError as exc:
            _LOG.warning("Could not allocate a session trace directory (%s)", type(exc).__name__)
            return None, None

    def write(self, path: str | None, value: Any, *, once: bool = False) -> str | None:
        if self.root is None or path is None:
            return None
        destination = self.root / path
        try:
            if once and destination.is_file():
                return path
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            safe = self.redact(value)
            content = safe if isinstance(value, str) else json.dumps(safe, indent=2, ensure_ascii=False) + "\n"
            atomic_write(destination, content)
            return path
        except (OSError, ValueError, TypeError) as exc:
            _LOG.warning("Could not write a session trace artifact (%s)", type(exc).__name__)
            return None

    def sql_snapshots(self, folder: str | None, sources: dict[str, str], *, suffix: str = "",
                      previous: dict[str, str] | None = None,
                      references: dict[str, str | None] | None = None) -> dict[str, str | None]:
        snapshots = {}
        for name, source in sources.items():
            saved = (references or {}).get(name)
            if saved is not None and (previous or {}).get(name) == source:
                snapshots[name] = saved
            else:
                snapshots[name] = self.write(trace_path(folder, f"{name}{suffix}.sql"), source)
        return snapshots


@dataclass
class TraceCall:
    trace: SessionTrace
    folder: str | None
    context: dict[str, Any] = field(default_factory=dict)
    path: str | None = None

    def write(self, filename: str, value: Any) -> str | None:
        return self.trace.write(trace_path(self.path, filename), value)
