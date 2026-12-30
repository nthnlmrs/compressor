"""SmartCompress hybrid entry point with lazy PySide6 GUI loading."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if not args or args[0] == "gui":
        smoke_test = "--smoke-test" in args
        try:
            from gui.app import run_gui
        except ImportError as exc:
            print(
                f"Unable to launch Desktop GUI ({exc}). "
                "Install GUI dependencies with:\n"
                "  python -m pip install -r requirements.txt",
                file=sys.stderr,
            )
            return 2
        return run_gui(smoke_test=smoke_test)

    from cli.commands import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
