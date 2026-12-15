"""Cross-platform filesystem path helpers for BREW v2.

All paths are computed relative to the project root using ``pathlib.Path`` so
the application runs identically on Windows 11 and Linux Mint XFCE.
Set the ``BREW_DATA_DIR`` environment variable to redirect data directories
(database, backups, exports) for isolated testing.
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
ENV_DATA_DIR = "BREW_DATA_DIR"


def get_project_root() -> Path:
    """Return the resolved project root directory."""
    return PROJECT_ROOT


def get_data_dir() -> Path:
    """Return the active data directory, creating it if missing."""
    override = os.environ.get(ENV_DATA_DIR, "").strip()
    data_dir = Path(override).expanduser().resolve() if override else (PROJECT_ROOT / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_db_path() -> Path:
    """Return the path to ``data/brew.db``, ensuring its parent directory exists."""
    return get_data_dir() / "brew.db"


def get_backups_dir() -> Path:
    """Return the path to ``data/backups/``, creating it if missing."""
    backups_dir = get_data_dir() / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    return backups_dir


def get_exports_dir() -> Path:
    """Return the path to ``data/exports/``, creating it if missing."""
    exports_dir = get_data_dir() / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    return exports_dir


def get_models_dir() -> Path:
    """Return the path to ``models/``, creating it if missing."""
    override = os.environ.get(ENV_DATA_DIR, "").strip()
    if override:
        models_dir = Path(override).expanduser().resolve() / "models"
    else:
        models_dir = PROJECT_ROOT / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    return models_dir
