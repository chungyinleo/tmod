"""Command-line entrypoint for mod_manager."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from . import __version__
from .models import AppState, default_config_path, load_state
from .tui import launch_tui


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modman",
        description="Simple Linux TUI mod manager using symlinks.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to config JSON (default: {default_config_path()})",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Re-run the folder path setup prompt on startup.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config_path = args.config.expanduser() if args.config else default_config_path()
    try:
        state = load_state(config_path) or AppState()
    except Exception as exc:
        print(f"Failed to load config at {config_path}: {exc}", file=sys.stderr)
        return 1

    launch_tui(state, config_path=config_path, force_setup=args.setup)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
