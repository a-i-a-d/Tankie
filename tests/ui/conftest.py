"""pytest path setup for the Pi UI tests (issue #197).

The UI package lives at ``raspberry_pi/ui``. Put ``raspberry_pi/`` on
``sys.path`` so ``import ui`` resolves from the repo root, as the brain tests do.
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PI_DIR = _REPO_ROOT / "raspberry_pi"
if str(_PI_DIR) not in sys.path:
    sys.path.insert(0, str(_PI_DIR))
