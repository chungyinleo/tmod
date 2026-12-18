"""Allow running via `python3 -m mod_manager`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
