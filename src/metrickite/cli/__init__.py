"""Unified command-line interface package for MetricKite (溯鸢)."""

from __future__ import annotations

from collections.abc import Sequence

from metrickite.cli.commands import dispatch
from metrickite.cli.parser import build_parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the unified `metrickite` CLI."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return dispatch(parser, args)


__all__ = ["main"]
