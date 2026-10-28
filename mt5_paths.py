"""Resolve MT5 .set file directories, terminal path, and repo-relative artifact paths."""

from __future__ import annotations

import os
from pathlib import Path

from mt5_workspace import PACKAGE_ROOT

DEFAULT_BEST_DIR = PACKAGE_ROOT / "reports" / "Best"
DEFAULT_FAVORITES_DIR = PACKAGE_ROOT / "reports" / "Favorites"
DEFAULT_OPTIMIZER_ROOT = (
    Path(r"C:\PositionRelay\optimizer")
    if os.name == "nt"
    else Path.home() / "PositionRelay" / "optimizer"
)
# packages/position-relay-portfolio-optimizer → ../../EAs/SetFiles
EAS_SET_FILES_DIR = PACKAGE_ROOT.parent.parent / "EAs" / "SetFiles"

# Prefer env / first existing install; FTMO listed first for PositionRelay operators.
# Linux Wine sandbox (docker/) uses the portable install under /opt/mt5.
_TERMINAL_CANDIDATES = (
    Path(r"C:\Program Files\MetaTrader FTMO\terminal64.exe"),
    Path(r"C:\Program Files\MetaTrader 5\terminal64.exe"),
    Path("/opt/mt5/terminal64.exe"),
)


def mt5_portable_from_env() -> bool:
    """True when ``MT5_PORTABLE`` is set to a truthy value (Wine sandbox / portable)."""
    return os.environ.get("MT5_PORTABLE", "").strip().lower() in {"1", "true", "yes"}


def _dir_has_set_files(path: Path) -> bool:
    if not path.is_dir():
        return False
    return next(path.rglob("*.set"), None) is not None


def _host_set_files_dir() -> Path:
    root = os.environ.get("POSITIONRELAY_OPTIMIZER_DIR", "").strip()
    return (Path(root).expanduser() if root else DEFAULT_OPTIMIZER_ROOT) / "SetFiles"


def resolve_set_dir(*, required: bool = False) -> Path | None:
    """Return the MT5 optimization .set directory.

    Priority: ``MT5_SET_DIR`` env → optimizer host ``SetFiles/`` (if populated)
    → ``../../EAs/SetFiles`` for monorepo operators. The package-local copy is
    no longer used. Pass ``--validate-set-dir`` for a custom path.
    """
    env = os.environ.get("MT5_SET_DIR", "").strip()
    if env:
        path = Path(env).expanduser().resolve()
        if required and not path.is_dir():
            raise FileNotFoundError(f"MT5 set directory not found: {path}")
        return path

    host_set_files_dir = _host_set_files_dir()
    if _dir_has_set_files(host_set_files_dir):
        return host_set_files_dir.resolve()

    if _dir_has_set_files(EAS_SET_FILES_DIR):
        return EAS_SET_FILES_DIR.resolve()

    if required:
        raise FileNotFoundError(
            "MT5 set directory is required. Pass --validate-set-dir or set MT5_SET_DIR "
            "(or run pnpm setfiles:sync from the repo root)."
        )
    return None


def resolve_terminal(
    *,
    explicit: str | Path | None = None,
    required: bool = True,
) -> Path | None:
    """Resolve ``terminal64.exe``.

    Priority: ``explicit`` → ``MT5_TERMINAL`` env → first existing well-known path.
    """
    candidates: list[Path] = []
    if explicit is not None and str(explicit).strip():
        candidates.append(Path(str(explicit).strip()).expanduser())
    env = os.environ.get("MT5_TERMINAL", "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    candidates.extend(_TERMINAL_CANDIDATES)

    seen: set[Path] = set()
    for raw in candidates:
        path = raw.resolve()
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            return path

    if required:
        hint = env or str(_TERMINAL_CANDIDATES[0])
        raise FileNotFoundError(
            f"MT5 terminal not found (tried env/explicit/defaults). "
            f"Set MT5_TERMINAL or pass --terminal. Last hint: {hint}"
        )
    return None


def default_terminal_arg() -> str:
    """Argparse default string: env, existing install, or FTMO path hint."""
    found = resolve_terminal(required=False)
    if found is not None:
        return str(found)
    env = os.environ.get("MT5_TERMINAL", "").strip()
    if env:
        return env
    return str(_TERMINAL_CANDIDATES[0])
