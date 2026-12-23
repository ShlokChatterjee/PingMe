"""Entry point of the packaged app (PyInstaller).

Double-clicking PingMe.exe opens the window (`app`); with arguments it is the same
CLI as `python -m pingme` (start at login runs `PingMe.exe app --hidden`).
"""

import os
import sys


def _give_windowed_app_streams() -> None:
    # A windowed build has no console, so sys.stdout and sys.stderr are None and any
    # print (argparse help, an error message) would crash. Send them nowhere instead.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115


if __name__ == "__main__":
    _give_windowed_app_streams()
    from pingme.cli import main

    sys.exit(main(sys.argv[1:] or ["app"]))
