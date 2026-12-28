"""Standalone entrypoint for the ``metrickite-studio`` Vertical Data Agent service."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from metrickite_studio.app import serve


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metrickite-studio",
        description="Start the MetricKite Studio local Vertical Data Agent web service.",
    )
    parser.add_argument("--model", help="Ossie YAML file or directory.")
    parser.add_argument("--db", help="DuckDB database or local data source.")
    parser.add_argument("--sessions-dir", help="Core session storage directory.")
    parser.add_argument("--port", type=int, default=8765, help="Local port to listen on (default: 8765).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    serve(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
