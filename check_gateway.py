"""Check DNS and HTTPS reachability for the configured model gateway."""

import argparse
import socket
import urllib.error
import urllib.request
from urllib.parse import urlsplit


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?", default="https://api.gapgpt.ir/v1/models")
    args = parser.parse_args()

    parsed = urlsplit(args.url)
    if parsed.scheme != "https" or not parsed.hostname:
        parser.error("provide an HTTPS gateway URL")

    host = parsed.hostname
    port = parsed.port or 443
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        print(f"DNS failed for {host}: {exc}")
        return 1

    print(f"DNS OK: {host} resolves to {addresses[0][4][0]}")
    request = urllib.request.Request(args.url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            print(f"HTTPS OK: HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        print(f"HTTPS reachable: HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"HTTPS failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
