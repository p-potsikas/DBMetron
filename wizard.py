"""Entry point for the dependency-free installation wizard."""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installer.server import main

    main()
