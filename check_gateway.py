"""Diagnose HTTPS connectivity to the DBA Agent model gateway."""

import argparse
import http.client
import json
import socket
import ssl
import urllib.error
import urllib.request
from time import monotonic
from urllib.parse import urlsplit

from dba_agent.config import Config
from dba_agent.llm import _HTTPSHandler


BASE_URL = "https://api.gapgpt.ir/v1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_direct_tls(host: str, port: int, timeout: int) -> bool:
    started = monotonic()
    print(f"Resolving {host}…", flush=True)
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        print(f"DNS failed after {monotonic() - started:.2f}s: {exc}")
        return False

    addresses = list(dict.fromkeys(addresses))
    print(f"DNS OK in {monotonic() - started:.2f}s: {len(addresses)} address(es)")
    context = ssl.create_default_context()
    reachable = False
    for family, kind, protocol, _, address in addresses:
        ip = address[0]
        started = monotonic()
        phase = "TCP"
        try:
            with socket.socket(family, kind, protocol) as connection:
                connection.settimeout(timeout)
                connection.connect(address)
                print(f"TCP {ip} OK in {monotonic() - started:.2f}s", flush=True)
                phase = "TLS"
                started = monotonic()
                with context.wrap_socket(connection, server_hostname=host) as encrypted:
                    print(f"TLS {ip} OK in {monotonic() - started:.2f}s ({encrypted.version()})", flush=True)
                    reachable = True
        except OSError as exc:
            print(f"{phase} {ip} failed after {monotonic() - started:.2f}s: {exc}", flush=True)
    return reachable


def check_http(url: str, config: Config, timeout: int, chat: bool) -> int:
    headers = {"Accept": "application/json"}
    data = None
    if chat:
        headers["Content-Type"] = "application/json"
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        data = json.dumps({
            "model": config.model,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 64,
        }).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers)
    diagnostics = {"phase": "request_setup"}
    opener = urllib.request.build_opener(_HTTPSHandler(config.timeout, diagnostics), _NoRedirect())
    started = monotonic()
    print(f"Sending {request.get_method()} to {request.host}…", flush=True)
    try:
        with opener.open(request, timeout=timeout) as response:
            print(f"HTTPS reached the endpoint in {monotonic() - started:.2f}s (HTTP {response.status})")
            if chat:
                diagnostics["phase"] = "response_body"
                payload = json.load(response)
    except urllib.error.HTTPError as exc:
        with exc:
            print(f"HTTPS reached the endpoint in {monotonic() - started:.2f}s (HTTP {exc.code})")
            if chat:
                print("Chat request failed.")
        return int(chat)
    except (OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        phase = diagnostics["phase"].replace("_", " ")
        print(f"HTTPS failed during {phase} after {monotonic() - started:.2f}s ({type(reason).__name__})")
        return 1
    except ValueError:
        print("Chat response contained invalid JSON.")
        return 1

    if chat:
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = None
        if not isinstance(content, str) or not content.strip():
            print("Chat response did not contain a message.")
            return 1
        print("Chat completion returned a message.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?", help="full HTTPS URL for an unauthenticated GET")
    parser.add_argument("--api-key", help="API key for --chat (defaults to DBA_AGENT_API_KEY or KILO_API_KEY from the environment/.env)")
    parser.add_argument("--timeout", type=int, help="override the TCP and TLS socket timeout in seconds")
    parser.add_argument("--chat", action="store_true", help="send a small completion to the configured model")
    args = parser.parse_args()
    if args.chat and args.url:
        parser.error("--chat uses the configured gateway and cannot be combined with a URL")
    if args.timeout is not None and args.timeout < 1:
        parser.error("--timeout must be >= 1")

    try:
        config = Config.from_env()
        from dataclasses import replace

        explicit_api_key = args.api_key
        config = replace(config, base_url=BASE_URL, api_key=explicit_api_key or config.api_key)
        target = urlsplit(args.url if args.url is not None else config.base_url)
        port = target.port if target.port is not None else 443
    except ValueError as exc:
        parser.error(str(exc))
    if target.scheme != "https" or not target.hostname or target.username is not None or not port:
        parser.error("provide a valid HTTPS gateway URL without embedded credentials")
    if args.url is None and (target.query or target.fragment):
        parser.error("the configured gateway base URL cannot contain a query or fragment")

    endpoint = "chat/completions" if args.chat else "models"
    url = args.url or f"{config.base_url.rstrip('/')}/{endpoint}"
    timeout = args.timeout or min(config.timeout, config.connect_timeout)
    uses_proxy = bool(urllib.request.getproxies().get("https")) and not urllib.request.proxy_bypass(target.netloc)

    print(f"Gateway {target.hostname}:{port} | {timeout}s setup timeout")
    print("Checking direct DNS, TCP, and TLS")
    tls_ok = check_direct_tls(target.hostname, port, timeout)
    if uses_proxy:
        print("Checking HTTPS through the configured proxy")
    elif not tls_ok:
        print("HTTPS requires a working TLS connection.")
        return 1
    return check_http(url, config, timeout, args.chat)


if __name__ == "__main__":
    raise SystemExit(main())
