"""Locate the repository root without assuming how deep the package is nested.

Every module that needs `config/`, `docs/` or another repository-level path used to reach for a
fixed ``Path(__file__).parents[N]``. That only holds for a checkout. In the container the source is
copied to ``/app``, so ``/app/app/api/deps.py`` has just three ancestors and the same code either
raises ``IndexError`` at import time — which meant the API could never start — or, one level
further out, silently resolves to ``/`` and reports a confident but wrong path.

Finding the root by searching upwards for a marker directory is stable under both layouts, and it
also survives the source being installed anywhere else (a wheel, a bind mount, a different WORKDIR).
"""

from __future__ import annotations

from pathlib import Path

#: Directories that only exist at the repository root. `config` is copied into the image
#: (`COPY config/ /app/config/`) and `docs` is not, so `config` is the reliable marker at runtime.
_ROOT_MARKERS = ("config", "docs")

#: The package's parent directory (`.../backend/app` -> `.../backend`). Always correct: it is a
#: property of the module's own position, not of how deep the checkout happens to be.
PACKAGE_DIR = Path(__file__).resolve().parent

#: The directory holding `app/` and `alembic.ini`: `/app` in the image, `backend/` in a checkout.
BACKEND_DIR = PACKAGE_DIR.parent


def find_repo_root(start: Path | None = None) -> Path:
    """Walk up from *start* until a directory containing a marker is found.

    Falls back to :data:`BACKEND_DIR` rather than failing: a caller that only needs "some stable
    absolute path" should not crash because the tree is packaged without `config/`. Callers that
    read a file from the result are responsible for reporting a missing file as a configuration
    error, which is a much better message than an IndexError.
    """
    current = (start or PACKAGE_DIR).resolve()
    for candidate in (current, *current.parents):
        if any((candidate / marker).is_dir() for marker in _ROOT_MARKERS):
            return candidate
    return BACKEND_DIR


REPO_ROOT = find_repo_root()
