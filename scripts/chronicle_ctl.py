"""Chronicle's cross-platform installer. Run python -I scripts/chronicle_ctl.py doctor."""

import sys
from pathlib import Path

if __name__ == "__main__":
    # Isolated mode skips the working directory and user site packages.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from chronicle_install.cli import main

    raise SystemExit(main())
