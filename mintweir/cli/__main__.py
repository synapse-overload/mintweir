"""Lets the packaged command run this as ``python -m mintweir.cli``."""

import sys

from mintweir.cli import main

if __name__ == "__main__":
    sys.exit(main())
