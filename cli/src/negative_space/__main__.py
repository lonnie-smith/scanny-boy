"""Module entry point, also used as PyInstaller's analysis script.

`python -m negative_space` and the packaged `NegativeSpaceCLI.app` executable both
run this file, so the packaged program starts through exactly the same code
path as a development run.
"""

from __future__ import annotations

import sys

from negative_space.cli import main

if __name__ == "__main__":
    sys.exit(main())
