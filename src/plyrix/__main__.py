"""Lets the watcher start `python -m plyrix drain` with the same interpreter it runs under."""

from plyrix.cli import app

if __name__ == "__main__":
    app(prog_name="plyrix")
