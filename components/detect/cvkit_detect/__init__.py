import os as _os
import sys as _sys

# GStreamer's official wheels (macOS/Windows bundles) put PyGObject on sys.path from a .pth file, using
# $GST_PYTHONPATH_1_0. When one bundled Python starts another, the child inherits that variable already
# set and the wheel prepends to it, so the single path it appends becomes "a<sep>b" and `import gi` fails.
# Add each part on its own.
for _p in _os.environ.get("GST_PYTHONPATH_1_0", "").split(_os.pathsep):
    if _p and _p not in _sys.path and _os.path.isdir(_p):
        _sys.path.append(_p)
