#!/usr/bin/env python3
"""Read-only compatibility check for the Media API used by the worker."""

import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def probe(base: str, path: str, method: str) -> tuple[int, str]:
    request = Request(base.rstrip("/") + path, method=method)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, response.headers.get("Allow", "")
    except HTTPError as error:
        return error.code, error.headers.get("Allow", "")


def live_compatible(base: str, check=probe) -> bool:
    """Probe route/method matches without credentials or side effects."""
    base = base.rstrip("/")
    code, allow = check(base, "/v1/media/jobs", "OPTIONS")
    if code != 405 or "POST" not in {method.strip().upper() for method in allow.split(",")}:
        return False
    # Authenticated handlers must reject these unauthenticated probes with 401.
    # A missing route instead returns 404/405, and no state can be changed.
    checks = (
        ("/v1/media/jobs/dz07-contract-probe", "GET"),
        ("/v1/media/jobs/dz07-contract-probe", "DELETE"),
        ("/v1/media/jobs/dz07-contract-probe/segments/0", "GET"),
        ("/v1/media/jobs/idempotency/dz07-contract-probe", "DELETE"),
    )
    for path, method in checks:
        code, _ = check(base, path, method)
        if code != 401:
            return False
    return True


def main() -> int:
    base = sys.argv[1].rstrip("/")
    if not live_compatible(base):
        raise SystemExit("Existing Media API is incompatible with the Minutes worker")
    print("Existing Media API routes are compatible (verified with unauthenticated, side-effect-free probes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
