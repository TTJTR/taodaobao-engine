"""Read-only demo preflight. No credentials, model calls, or business writes."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

PROFILES = {
    "browse": ("service", "database"),
    "ai": ("service", "database", "ai"),
    "feishu": ("service", "database", "ai", "feishu"),
    "html": ("service", "database", "ai", "interactive_html"),
}


def assess(payload: object, profile: str) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("Health response must contain a data object")
    data = payload["data"]
    checks = []
    for capability in PROFILES[profile]:
        actual = data.get(capability, "unknown")
        # configured is a configuration signal, not proof of provider connectivity.
        available = actual in {"ok", "configured"} if isinstance(actual, str) else False
        checks.append({"capability": capability, "reported": actual, "available": available})
    return {
        "profile": profile,
        "verdict": "preflight_ready" if all(c["available"] for c in checks) else "blocked",
        "checks": checks,
        "limitations": [
            "Health flags do not prove model, OAuth or HTML generation succeeds.",
            "Worker liveness, login and business scenarios require separate smoke tests.",
            "This check does not call paid providers or modify business data.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--profile", choices=PROFILES, default="browse")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    url = urlsplit(args.base_url)
    if (
        url.scheme not in {"http", "https"} or not url.hostname
        or url.username or url.password or url.query or url.fragment
        or url.path not in {"", "/"}
    ):
        parser.error("Use an HTTP(S) origin without credentials, path, query or fragment")
    endpoint = args.base_url.rstrip("/") + "/api/v1/health"
    try:
        with urlopen(endpoint, timeout=10) as response:
            raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("Health response is too large")
        report = assess(json.loads(raw), args.profile)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        # Do not include raw server bodies, URLs from errors, or secrets in reports.
        report = {
            "profile": args.profile, "verdict": "unreachable_or_invalid",
            "error": "Health endpoint could not be read as a valid health report",
        }
    report["checked_at"] = datetime.now(UTC).isoformat()
    report["check_kind"] = "read_only_configuration_preflight"
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    return 0 if report["verdict"] == "preflight_ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
