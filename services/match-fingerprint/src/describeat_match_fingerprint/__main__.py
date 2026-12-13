"""Run the fingerprinter with ``python -m describeat_match_fingerprint``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
