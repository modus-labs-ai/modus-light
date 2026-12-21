"""Module runner for `python -m modus_os`."""

from modus_light.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["serve"]))
