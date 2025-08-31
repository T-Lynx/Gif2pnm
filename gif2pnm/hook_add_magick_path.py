# gif2pnm/hook_add_magick_path.py
# Purpose: Make a bundled portable ImageMagick visible at runtime for PyInstaller builds.

import os
import sys
from pathlib import Path

def _candidate_roots():
    # When frozen by PyInstaller
    if getattr(sys, "frozen", False):
        # onefile extraction dir
        meipass = Path(getattr(sys, "_MEIPASS", "")) if getattr(sys, "_MEIPASS", None) else None
        if meipass:
            yield meipass
        # onedir dist folder (exe directory)
        yield Path(sys.executable).resolve().parent
    # Running from source / dev
    yield Path(__file__).resolve().parent

def _prepend_env_path(path: Path):
    if path and path.exists():
        os.environ["PATH"] = str(path) + os.pathsep + os.environ.get("PATH", "")

# Resolve vendor/imagemagick inside likely roots and export envs
for root in _candidate_roots():
    vendor = (root / "vendor" / "imagemagick")
    if vendor.exists():
        _prepend_env_path(vendor)

        # Common portable IM envs (set only if not already set)
        os.environ.setdefault("MAGICK_CONFIGURE_PATH", str(vendor))
        modules = vendor / "modules" / "coders"
        if modules.exists():
            os.environ.setdefault("MAGICK_CODER_MODULE_PATH", str(modules))
        os.environ.setdefault("MAGICK_HOME", str(vendor))
        break
