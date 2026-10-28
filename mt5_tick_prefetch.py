"""Pre-download MT5 tick history before Model=4 (real ticks) tester runs.

Launches terminal64 with the TickPrefetch MQL5 script so the terminal caches
ticks the same way the Symbols dialog "Request" action does. Dedupes per
process on (symbol, from_date, to_date). Failures warn and return False; the
caller continues and relies on the existing tester retry path.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from mt5_tester_runtime import (
    compile_mql5,
    force_kill_terminal64,
    start_terminal,
    wait_for_terminal_exit,
    write_ini,
)
from mt5_workspace import PACKAGE_ROOT

SCRIPT_SOURCE = PACKAGE_ROOT / "mql5" / "TickPrefetch.mq5"
SCRIPT_NAME = "TickPrefetch"
PRESET_NAME = "tick_prefetch.set"
STATUS_FILE_NAME = "tick_prefetch_status.txt"
DEFAULT_TIMEOUT_MIN = 60.0

_fetched: set[tuple[str, str, str]] = set()
_SYMBOL_LINE_RE = re.compile(
    r"^symbol=(?P<symbol>\S+)\s+ok=(?P<ok>[01])\s+ticks=(?P<ticks>-?\d+)\s+first=(?P<first>.*)$"
)


@dataclass(frozen=True)
class SymbolPrefetchResult:
    symbol: str
    ok: bool
    ticks: int = 0
    first: str = ""


@dataclass
class PrefetchStatus:
    ok: bool
    symbols: list[SymbolPrefetchResult] = field(default_factory=list)
    error: str = ""
    from_date: str = ""
    to_date: str = ""


def reset_tick_prefetch_cache() -> None:
    """Clear the per-process dedupe set (tests)."""
    _fetched.clear()


def tick_prefetch_enabled() -> bool:
    raw = os.environ.get("MT5_TICK_PREFETCH", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def prefetch_timeout_seconds() -> float:
    raw = os.environ.get("MT5_TICK_PREFETCH_TIMEOUT_MIN", "").strip()
    try:
        minutes = float(raw) if raw else DEFAULT_TIMEOUT_MIN
    except ValueError:
        minutes = DEFAULT_TIMEOUT_MIN
    return max(60.0, minutes * 60.0)


def normalize_symbols(symbols: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in symbols:
        sym = (raw or "").strip()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        out.append(sym)
    return out


def parse_prefetch_status(text: str) -> PrefetchStatus:
    """Parse the status file written by TickPrefetch.mq5."""
    symbols: list[SymbolPrefetchResult] = []
    overall_ok: bool | None = None
    error = ""
    from_date = ""
    to_date = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("symbol="):
            match = _SYMBOL_LINE_RE.match(line)
            if match:
                symbols.append(
                    SymbolPrefetchResult(
                        symbol=match.group("symbol"),
                        ok=match.group("ok") == "1",
                        ticks=int(match.group("ticks")),
                        first=(match.group("first") or "").strip(),
                    )
                )
            continue
        if line.startswith("from="):
            from_date = line[5:].strip()
            continue
        if line.startswith("to="):
            to_date = line[3:].strip()
            continue
        if line.startswith("error="):
            error = line[6:].strip()
            continue
        if line.startswith("ok="):
            overall_ok = line[3:].strip() == "1"
            continue
    if overall_ok is None:
        overall_ok = bool(symbols) and all(item.ok for item in symbols)
    if not symbols and not overall_ok:
        error = error or "empty_status"
        overall_ok = False
    return PrefetchStatus(
        ok=bool(overall_ok),
        symbols=symbols,
        error=error,
        from_date=from_date,
        to_date=to_date,
    )


def read_prefetch_status(path: Path, *, started_at: float) -> PrefetchStatus:
    if not path.is_file():
        return PrefetchStatus(ok=False, error="missing_status")
    try:
        if path.stat().st_mtime + 2.0 < started_at:
            return PrefetchStatus(ok=False, error="stale_status")
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return PrefetchStatus(ok=False, error=f"status_read_error:{exc}")
    return parse_prefetch_status(text)


def _write_preset(path: Path, *, symbols: list[str], from_date: str, to_date: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        f"Symbols={','.join(symbols)}\n"
        f"FromDate={from_date}\n"
        f"ToDate={to_date}\n"
        f"StatusFile={STATUS_FILE_NAME}\n"
    )
    path.write_text(body, encoding="utf-16")


def _ensure_script_deployed(*, terminal: Path, data_dir: Path) -> Path:
    """Compile TickPrefetch if needed and copy ``.ex5`` into the terminal Scripts folder."""
    scripts_dir = data_dir / "MQL5" / "Scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    dest = scripts_dir / f"{SCRIPT_NAME}.ex5"
    source = SCRIPT_SOURCE
    if not source.is_file():
        raise FileNotFoundError(f"TickPrefetch source missing: {source}")

    build_dir = PACKAGE_ROOT / "mql5"
    compiled = build_dir / f"{SCRIPT_NAME}.ex5"
    editor = terminal.with_name("MetaEditor64.exe")
    need_compile = (
        not compiled.is_file()
        or compiled.stat().st_mtime + 1.0 < source.stat().st_mtime
    )
    if need_compile:
        compiled = compile_mql5(
            source_path=source,
            editor=editor,
            log_path=build_dir / "TickPrefetch_compile.log",
        )
    if not dest.is_file() or dest.stat().st_mtime + 1.0 < compiled.stat().st_mtime:
        shutil.copy2(compiled, dest)
    return dest


def _launch_prefetch(
    *,
    terminal: Path,
    install_dir: Path,
    data_dir: Path,
    portable: bool,
    symbols: list[str],
    from_date: str,
    to_date: str,
    timeout_seconds: float,
) -> PrefetchStatus:
    _ensure_script_deployed(terminal=terminal, data_dir=data_dir)
    presets_dir = data_dir / "MQL5" / "Presets"
    _write_preset(
        presets_dir / PRESET_NAME,
        symbols=symbols,
        from_date=from_date,
        to_date=to_date,
    )
    status_path = data_dir / "MQL5" / "Files" / STATUS_FILE_NAME
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.unlink(missing_ok=True)

    work_dir = PACKAGE_ROOT / "reports" / "TickPrefetch"
    work_dir.mkdir(parents=True, exist_ok=True)
    ini_path = work_dir / "tick_prefetch.ini"
    chart_symbol = symbols[0]
    write_ini(
        ini_path,
        {},
        startup={
            "Script": SCRIPT_NAME,
            "ScriptParameters": PRESET_NAME,
            "Symbol": chart_symbol,
            "Period": "H1",
            "ShutdownTerminal": "1",
        },
    )
    cmd = [str(terminal)]
    if portable:
        cmd.append("/portable")
    cmd.append(f"/config:{ini_path}")

    started_at = time.time()
    print(
        f"    tick prefetch: downloading {', '.join(symbols)} "
        f"{from_date}..{to_date} (timeout {timeout_seconds / 60:.0f}m)"
    )
    proc = start_terminal(cmd, cwd=install_dir)
    timed_out = False
    try:
        proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        force_kill_terminal64()
    finally:
        wait_for_terminal_exit(force_kill=True)

    if timed_out:
        return PrefetchStatus(ok=False, error="timeout", from_date=from_date, to_date=to_date)
    return read_prefetch_status(status_path, started_at=started_at)


def ensure_ticks(
    *,
    terminal: Path,
    install_dir: Path,
    data_dir: Path,
    portable: bool,
    symbols: Iterable[str],
    from_date: str,
    to_date: str,
    timeout_seconds: float | None = None,
) -> bool:
    """Ensure tick history is cached for each symbol in the date window.

    Returns True when every needed symbol is covered (including cache hits and
    opt-out). Returns False on failure after printing a warning — callers should
    continue and let the Model=4 tester retry path handle residual gaps.
    """
    if not tick_prefetch_enabled():
        return True

    unique = normalize_symbols(symbols)
    if not unique:
        return True

    needed = [s for s in unique if (s, from_date, to_date) not in _fetched]
    if not needed:
        return True

    limit = timeout_seconds if timeout_seconds is not None else prefetch_timeout_seconds()
    try:
        status = _launch_prefetch(
            terminal=terminal,
            install_dir=install_dir,
            data_dir=data_dir,
            portable=portable,
            symbols=needed,
            from_date=from_date,
            to_date=to_date,
            timeout_seconds=limit,
        )
    except Exception as exc:  # noqa: BLE001 — warn and continue
        print(f"    tick prefetch failed (continuing): {exc}")
        return False

    ok_symbols = {s.symbol for s in status.symbols if s.ok}
    for sym in needed:
        if sym in ok_symbols:
            _fetched.add((sym, from_date, to_date))
            detail = next(s for s in status.symbols if s.symbol == sym)
            print(
                f"    tick prefetch ok: {sym} ticks={detail.ticks}"
                + (f" first={detail.first}" if detail.first else "")
            )
        else:
            print(f"    tick prefetch incomplete: {sym}")

    if status.ok and ok_symbols.issuperset(needed):
        return True

    reason = status.error or "partial"
    print(
        f"    tick prefetch warning: {reason} "
        f"({len(ok_symbols)}/{len(needed)} symbols); continuing with tester"
    )
    return False
