"""Command-line entrypoint for mod_manager."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__
from .models import default_config_dir
from .tui import launch_tui


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modman",
        description="Simple Linux TUI mod manager using symlinks.",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help=f"Directory storing config.json (default: {default_config_dir()})",
    )
    parser.add_argument(
        "--game",
        type=str,
        default=None,
        help="Managed game name to open on startup (defaults to last used game).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Use a standalone single-file game config JSON (disables multi-game switching).",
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

    standalone = args.config.expanduser() if args.config else None
    config_dir = args.config_dir.expanduser() if args.config_dir else None

    launch_tui(
        config_dir=config_dir,
        standalone_config_path=standalone,
        initial_game=args.game,
        force_setup=args.setup,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
