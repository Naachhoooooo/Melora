"""Desktop binary entrypoint for PyInstaller packaging of Melora Node."""

from __future__ import annotations

import sys


def main() -> None:
    # If CLI subcommands/flags are explicitly passed, delegate to Typer CLI;
    # otherwise launch the Tkinter desktop app directly.
    if len(sys.argv) > 1:
        from melora_node.cli import app

        app()
    else:
        from melora_node.gui.app import launch_gui

        launch_gui(watch_mode=False)


if __name__ == "__main__":
    main()
