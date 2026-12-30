"""The cabin1 test kit (test plan, "Test kit").

Importing it puts ``lib/`` on the path and installs the guard that keeps tests
away from the real sbx, the real state folder and the network.
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "lib") not in sys.path:
    sys.path.insert(0, str(REPO / "lib"))

from kit import guard  # noqa: E402  pylint: disable=wrong-import-position

guard.install()
