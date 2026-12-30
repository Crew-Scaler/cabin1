"""Loaded by every Python process that a test starts with this PYTHONPATH."""

import os
import sys
from pathlib import Path

if os.environ.get("CABIN1_TEST_STATE"):
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    try:
        from kit import hooks

        hooks.install()
    # Fail closed on anything, SystemExit included: nothing is swallowed.
    # pylint: disable-next=broad-exception-caught
    except BaseException:
        # Without the hooks cabin1 would use the real state folder: end here.
        import traceback

        traceback.print_exc()
        os._exit(97)
