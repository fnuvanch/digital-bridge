"""``python -m mock_servicenow --port 8410``: serve the demo mock on localhost."""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping

import uvicorn

from mock_servicenow.seed import DEMO_INCIDENTS
from mock_servicenow.server import create_app


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="mock_servicenow", description="Mock ServiceNow Table API")
    parser.add_argument("--port", type=int, default=8410)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)

    username, password = env.get("MOCK_SNOW_USERNAME"), env.get("MOCK_SNOW_PASSWORD")
    missing = [n for n, v in (("MOCK_SNOW_USERNAME", username), ("MOCK_SNOW_PASSWORD", password)) if not v]
    if missing:
        print(f"mock_servicenow: missing required environment variable(s): {', '.join(missing)}", file=sys.stderr)
        raise SystemExit(2)

    uvicorn.run(create_app(username, password, seed=DEMO_INCIDENTS), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
