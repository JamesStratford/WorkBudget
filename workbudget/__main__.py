import sys
from pathlib import Path

# The worker invokes this absolute file with Python isolated mode, even in a checkout.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workbudget.cli import main

if __name__ == "__main__":
    sys.exit(main())
