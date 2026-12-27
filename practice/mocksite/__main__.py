"""Run the mock site: ``uv run python -m practice.mocksite``."""

from __future__ import annotations

import argparse

import uvicorn

from practice.mocksite.app import create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the MockSports practice site locally.")
    # Loopback only by default: this site is for your own machine.
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
