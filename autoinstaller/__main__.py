"""Entrypoint for `python3 -m autoinstaller`."""

import sys
from autoinstaller.cli import main

if __name__ == "__main__":
    sys.exit(main())
