"""Lets the packaged command run this as ``python -m mintweir.cli``."""

import sys

from . import main

if __name__ == "__main__":
    sys.exit(main())
