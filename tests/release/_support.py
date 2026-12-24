"""Test support: expose repository scripts to unittest imports.

unittest discovery inserts this directory on sys.path, so every test module
starts with `import _support` before importing the scripts under review.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_SCRIPTS = REPO_ROOT / "scripts" / "release"
REPO_SCRIPTS = REPO_ROOT / "scripts"

for _path in (str(RELEASE_SCRIPTS), str(REPO_SCRIPTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
