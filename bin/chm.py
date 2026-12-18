"""Context Health Monitor for Claude Code — entry point.

Invoked as: <python3> -I -S <this file> <command> ...
(-I/-S: isolated mode and no site import, for fast and environment-independent startup.)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from chm.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
