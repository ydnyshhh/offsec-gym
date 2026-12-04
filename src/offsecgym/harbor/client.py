"""Standard-library CLI copied into the Harbor agent container."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

URL = "http://controller:8080"


def call(operation: str, payload: dict | None = None) -> dict:
    request = Request(
        URL + "/" + operation,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    # Trial-local RPC must never be sent through an agent's proxy configuration.
    with build_opener(ProxyHandler({})).open(request, timeout=240) as response:
        return json.load(response)


def main() -> None:
    parser = argparse.ArgumentParser(description="Use the audited OffSecGym gateway")
    parser.add_argument("operation", choices=("context", "action", "finding"))
    parser.add_argument("--json", help="JSON argument object, or @path/to/file.json")
    args = parser.parse_args()
    try:
        payload = None
        if args.operation != "context":
            if args.json is None:
                parser.error("action and finding require --json")
            value = Path(args.json[1:]).read_text() if args.json.startswith("@") else args.json
            payload = json.loads(value)
        print(json.dumps(call(args.operation, payload), indent=2))
    except (HTTPError, OSError, ValueError) as error:
        message = error.read().decode() if isinstance(error, HTTPError) else str(error)
        print(message, file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
