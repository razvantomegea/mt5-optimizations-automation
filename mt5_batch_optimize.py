#!/usr/bin/env python3
r"""
Batch-run MetaTrader 5 forward optimizations and validate top passes per job.

Pipeline (default)
- Generates one MT5 tester .ini per optimization job.
- Each set file runs `DEFAULT_RUNS_PER_SET_FILE` times (default 2); every run has its own report and validation pass.
- Launches terminal64.exe, waits for optimization to finish.
- After each fresh job: select top passes from the forward report, run OHLC + real-ticks
  backtests, keep survivors in reports/Best/ (repo-relative by default).

Modes
- Default: optimize + validate per job
- --no-validate: optimization only
- --validate-only: re-validate existing reports/ without optimizing

Important MT5 details
- [Tester] ExpertParameters must point to a .set file in MQL5\Profiles\Tester.
- Report paths are relative to the MT5 data directory.
- MT5 silently truncates long Report= values (~181 chars); keep paths short.
- ShutdownTerminal=1 lets MT5 close when a job finishes.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, asdict, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

if sys.version_info < (3, 10):
    raise RuntimeError("Python 3.10 or higher is required")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mt5_env import load_repo_env

load_repo_env()

from mt5_ea_inputs import RISK_INPUT_NAME
from mt5_paths import DEFAULT_BEST_DIR, default_terminal_arg, resolve_set_dir
from mt5_report_completeness import (
    back_xml_path,
    base_report_path,
    delete_incomplete_forward_reports,
    incomplete_forward_reports,
)
from mt5_survivor_rank import (
    is_validation_pass as _is_validation_pass,
    row_is_survivor as _row_is_survivor,
    validation_rank_key as _validation_rank_key,
)
from mt5_tester_runtime import (
    MT5_REPORT_PATH_MAX_LEN,
    REPORT_SUFFIXES,
    build_tester_report_target,
    clear_report_artifacts,
    cleanup_tester_ini,
    ensure_terminal_available,
    force_kill_terminal64,
    format_set_param_value,
    mt5_tester_memory_mb,
    prepare_tester_ini,
    resolve_report_path,
    resolve_tester_common_auth,
    start_terminal,
    wait_for_terminal_exit,
)
from mt5_tick_prefetch import ensure_ticks
from mt5_opt_report import (
    ColumnMapping,
    ColumnOverrides,
    DEFAULT_MIN_BACK_RESULT,
    DEFAULT_MIN_FORWARD_RESULT,
    DEFAULT_MIN_SHARPE,
    ForwardReportInfo,
    SelectionStats,
    SelectionThresholds,
    merge_forward_reports,
    print_selection_stats,
    print_metric_distribution,
    resolve_back_and_forward_paths,
    resolve_backtest_dates,
    forward_selection_rank_key,
    select_forward_candidates,
    to_float,
    to_int,
    read_report_text,
    worksheet_rows,
)
from mt5_opt_report import extract_symbol_timeframe as extract_symbol_timeframe_from_title
from mt5_equity_metrics import (
    EquityQualityMetrics,
    extract_equity_quality,
    extract_margin_level_pct,
    validation_score as compute_validation_score,
)
from mt5_deal_equity_sidecar import (
    clear_common_deal_equity_export,
    copy_deal_equity_sidecar_beside_report,
    copy_deal_equity_sidecar_between_reports,
    resolve_common_deal_equity_export,
)
from mt5_set_files import (
    choose_base_set,
    discover_chart_tfs,
    discover_set_files,
    discover_strategies,
    filter_paths_by_strategies,
    flatten_set_tester_name,
    parse_set_file,
    resolve_mt5_data_dir,
    sanitize,
    set_path_relative_to_dir,
)

try:
    from mt5_db_report import (
        JobWorkloadSpan,
        NoopReporter,
        TimingsCsvReporter,
        build_job_workload_context,
        create_reporter,
        sha256_file,
        workload_job_descriptor,
    )
except ImportError:  # pragma: no cover - reporting is optional

    class NoopReporter:
        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    class JobWorkloadSpan:  # type: ignore[no-redef]
        """Provide a no-op workload span when reporting is unavailable."""
        def __init__(self, *_args, **_kwargs):
            """Accept the same constructor arguments as the reporting span."""
            return None

        def begin(self) -> None:
            """Accept a start event without sending telemetry."""
            return None

        def phase(self, _phase: str) -> None:
            """Accept a phase update without sending telemetry."""
            return None

        def finish(self, _status: str) -> None:
            """Accept a terminal status without sending telemetry."""
            return None

        def close(self) -> None:
            """Accept span cleanup without sending telemetry."""
            return None

    def create_reporter():
        return NoopReporter()

    def build_job_workload_context(**_kwargs):
        """Return no context when the reporting module is unavailable."""
        return None

    def sha256_file(_path):
        """Return no file digest when the reporting module is unavailable."""
        return None

    def workload_job_descriptor(**_kwargs):
        """Return no descriptor when the reporting module is unavailable."""
        return None

    def TimingsCsvReporter(inner, _path):
        """Ignore --timings-csv when the reporting module is unavailable."""
        return inner

VALID_PERIODS = {
    "M1", "M2", "M3", "M4", "M5", "M6", "M10", "M12", "M15", "M20", "M30",
    "H1", "H2", "H3", "H4", "H6", "H8", "H12", "D1", "W1", "MN1",
}

def sets_for_chart_tf(chart_tf: str, available_names: list[str]) -> list[str]:
    tf = chart_tf.upper()

    def matches(name: str) -> bool:
        upper = name.upper()
        return (
            f"_{tf}_" in upper
            or upper.startswith(f"{tf}_")
            or upper.endswith(f"_{tf}.SET")
        )

    return sorted(name for name in available_names if matches(name))


def default_param_file_paths(set_dir: Path) -> list[str]:
    return [str(path) for path in sorted(discover_set_files(set_dir).values())]

DEFAULT_MIN_VALIDATION_CALMAR = 1.0
DEFAULT_MAX_HOLDING_DAYS = 180
DEFAULT_TARGET_EQUITY_DD = 15.0
# Reject ceiling = target × 1.12 (float; keep 12% slack for small targets e.g. 4 → 4.48).
DEFAULT_MAX_EQUITY_DD = round(DEFAULT_TARGET_EQUITY_DD * 1.12, 4)
DEFAULT_MIN_SCALED_RISK = 0.1
DEFAULT_OPTIMIZATION_MODE = "2"
DEFAULT_OPTIMIZATION_MODEL = "1"
COMPLETE_OPTIMIZATION_MODE = "1"
COMPLETE_OPTIMIZATION_MODEL = "4"
DEFAULT_RISK_ROUND_DECIMALS = 1
DEFAULT_BACKTEST_TIMEOUT_SEC = 1800
DEFAULT_VALIDATE_TOP_N_PER_SYMBOL = 25
DEFAULT_RUNS_PER_SET_FILE = 1


@dataclass
class Job:
    index: int
    symbol: str
    timeframe: str
    param_file: str
    report_stem: str
    ini_path: str
    report_path: str
    status: str = "pending"
    exit_code: int | None = None
    duration_sec: float | None = None
    error: str = ""


@dataclass
class Candidate:
    source_xml: str
    title: str
    symbol: str
    timeframe: str
    profile: str
    row_index: int
    pass_id: int
    forward_result: float | None
    back_result: float | None
    custom: float
    sharpe: float
    recovery: float
    equity_dd_pct: float
    trades: int
    params: dict[str, Any]
    from_date: str
    to_date: str
    forward_data_found: bool = False


@dataclass
class RiskScalingConfig:
    enabled: bool = True
    target_equity_dd_pct: float = DEFAULT_TARGET_EQUITY_DD
    max_scaled_equity_dd_pct: float = DEFAULT_MAX_EQUITY_DD
    min_scaled_risk: float = DEFAULT_MIN_SCALED_RISK
    risk_round_decimals: int = DEFAULT_RISK_ROUND_DECIMALS


@dataclass
class RiskScalingResult:
    passed: bool
    reject_reason: str = ""
    baseline_risk: float | None = None
    baseline_equity_dd_pct: float | None = None
    scaled_risk: float | None = None
    baseline_ohlc_report: Path | None = None
    error: str = ""


@dataclass
class ValidationThresholds:
    min_sharpe: float = DEFAULT_MIN_SHARPE
    min_calmar: float = DEFAULT_MIN_VALIDATION_CALMAR
    max_equity_dd: float = DEFAULT_MAX_EQUITY_DD
    max_holding_days: float = DEFAULT_MAX_HOLDING_DAYS


@dataclass
class ValidateJobConfig:
    terminal: Path
    install_dir: Path
    data_dir: Path
    work_dir: Path
    expert: str
    set_dir: Path
    set_index: dict[str, Path]
    xml_path: Path
    best_dir: Path
    top_n: int
    deposit: str
    currency: str
    leverage: str
    login: str
    portable: bool
    backtest_timeout_seconds: float
    reset_best_dir: bool
    append_summary: bool
    selection_thresholds: SelectionThresholds
    validation_thresholds: ValidationThresholds
    column_overrides: ColumnOverrides
    fallback_from_date: str
    fallback_to_date: str
    fallback_symbol: str
    fallback_timeframe: str
    verbose: bool
    allow_zero_metrics: bool
    risk_scaling: RiskScalingConfig
    db_reporter: Any = field(default_factory=NoopReporter)


def ensure_exists(path: Path, label: str) -> None:
    if not path.exists():
        raise FileNotFoundError(f"{label} not found: {path}")


def format_seconds(seconds: float | None) -> str:
    if seconds is None:
        return "--"
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def render_progress(done: int, total: int, width: int = 28) -> str:
    if total <= 0:
        return "[" + ("-" * width) + "]"
    ratio = done / total
    filled = min(width, int(round(ratio * width)))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


def param_files_for_timeframe(timeframe: str, available_names: list[str]) -> list[str]:
    return sets_for_chart_tf(timeframe, available_names)


def build_jobs(
    symbols: Iterable[str],
    timeframes: Iterable[str],
    param_files_by_timeframe: dict[str, list[str]],
    config_dir: Path,
    reports_dir: Path,
    *,
    runs_per_set_file: int = DEFAULT_RUNS_PER_SET_FILE,
) -> list[Job]:
    if runs_per_set_file < 1:
        raise ValueError(f"runs_per_set_file must be >= 1, got {runs_per_set_file}")
    jobs: list[Job] = []
    idx = 1
    for symbol, tf in itertools.product(symbols, timeframes):
        tf_key = tf.upper()
        for param_file in param_files_by_timeframe[tf_key]:
            for _run in range(runs_per_set_file):
                stem = sanitize(f"{idx:03d}_{symbol}_{tf}_{Path(param_file).stem}")
                ini_path = config_dir / f"{stem}.ini"
                report_path = reports_dir / stem
                jobs.append(Job(
                    index=idx,
                    symbol=symbol,
                    timeframe=tf,
                    param_file=Path(param_file).name,
                    report_stem=stem,
                    ini_path=str(ini_path),
                    report_path=str(report_path),
                ))
                idx += 1
    return jobs


def infer_profile_name(path: Path, title: str) -> str:
    name = path.stem.lower() + " " + title.lower()
    if "classic" in name:
        return "Classic"
    return "Unknown"


def stage_param_files(
    items: Iterable[str],
    *,
    set_dir: Path,
    tester_profiles_dir: Path,
) -> tuple[list[str], dict[str, Path]]:
    """Copy repo .set files to MT5 Tester using flat names; return names + index."""
    set_index = discover_set_files(set_dir)
    set_dir_resolved = set_dir.expanduser().resolve()
    flat_names: list[str] = []
    for item in items:
        raw = Path(item).expanduser()
        if raw.exists():
            resolved = raw.resolve()
            rel = set_path_relative_to_dir(raw, set_dir)
            flat_name = flatten_set_tester_name(rel)
            if resolved.is_relative_to(set_dir_resolved):
                src = set_dir_resolved / rel
            else:
                src = resolved
        else:
            flat_name = raw.name
            if flat_name not in set_index:
                nested = set_dir / raw
                if nested.exists():
                    rel = set_path_relative_to_dir(nested, set_dir)
                    flat_name = flatten_set_tester_name(rel)
                    src = nested
                else:
                    raise FileNotFoundError(
                        f"Parameter file not found: {item}. "
                        f"Expected under {set_dir} or as flat tester name."
                    )
            else:
                src = set_index[flat_name]
        dst = tester_profiles_dir / flat_name
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
        set_index[flat_name] = src
        flat_names.append(flat_name)
    return flat_names, set_index


def apply_candidate_params(set_values: dict[str, str], params: dict[str, Any]) -> None:
    for key, value in params.items():
        if value is None:
            continue
        set_values[key] = format_set_param_value(value)


def set_input_value(set_values: dict[str, str], key: str, value: Any) -> None:
    set_values[key] = format_set_param_value(value)


def compute_scaled_risk(
    *,
    baseline_risk: float,
    baseline_dd_pct: float,
    target_dd_pct: float,
    risk_round_decimals: int,
) -> float | None:
    if baseline_dd_pct <= 0:
        return None
    return round(baseline_risk * (target_dd_pct / baseline_dd_pct), risk_round_decimals)


def finalize_scaled_risk(
    scaled_risk: float | None,
    *,
    min_scaled_risk: float,
) -> float | None:
    """Clamp scaled RISK to the technical floor; never reject for being below 1.

    RISK == 0 disables risk-based lot sizing in the EA, so values that round to
    0 (or otherwise fall below the floor) are raised to ``min_scaled_risk``.
    Returns None only when ``scaled_risk`` is missing or non-positive before
    clamping cannot produce a usable value.
    """
    if scaled_risk is None or scaled_risk < 0:
        return None
    if scaled_risk < min_scaled_risk:
        return min_scaled_risk
    return scaled_risk


def equity_dd_within_ceiling(actual_dd_pct: float, max_dd_pct: float) -> bool:
    return actual_dd_pct <= max_dd_pct


def write_set_file(path: Path, values: dict[str, Any]) -> None:
    lines = [f"{k}={format_set_param_value(v)}" for k, v in values.items()]
    content = "\r\n".join(lines) + "\r\n"
    path.write_bytes(b"\xff\xfe" + content.encode("utf-16-le"))


def optimization_xml_paths(xml_dir: Path) -> list[Path]:
    """One back .xml per optimization stem (skip duplicate .forward.xml entries)."""
    stems: set[str] = set()
    for xml_path in xml_dir.glob("*.xml"):
        if xml_path.name.endswith(".forward.xml"):
            stems.add(xml_path.name[: -len(".forward.xml")])
        else:
            stems.add(xml_path.stem)
    chosen: list[Path] = []
    for stem in sorted(stems):
        back_xml = xml_dir / f"{stem}.xml"
        if back_xml.is_file():
            chosen.append(back_xml)
            continue
        forward_xml = xml_dir / f"{stem}.forward.xml"
        if forward_xml.is_file():
            chosen.append(forward_xml)
    return chosen


def parse_report_stem_symbol_tf(stem: str) -> tuple[str, str] | None:
    """Parse symbol and timeframe from report stem NNN_SYMBOL_TF_..."""
    parts = stem.split("_", 3)
    if len(parts) < 3:
        return None
    return parts[1].upper(), parts[2].upper()


def filter_optimization_xml_paths(
    xml_paths: list[Path],
    *,
    symbols: Iterable[str],
    timeframes: Iterable[str],
) -> list[Path]:
    symbol_set = {s.upper() for s in symbols}
    tf_set = {t.upper() for t in timeframes}
    filtered: list[Path] = []
    for path in xml_paths:
        parsed = parse_report_stem_symbol_tf(path.stem)
        if parsed is None:
            continue
        sym, tf = parsed
        if sym in symbol_set and tf in tf_set:
            filtered.append(path)
    return filtered


def _log_forward_info(info: ForwardReportInfo, *, verbose: bool) -> None:
    print(
        f"  Forward data: file={info.forward_file_status} | "
        f"back_rows={info.back_rows} | forward_rows={info.forward_rows} | "
        f"forward_joined={info.forward_joined} | "
        f"candidates_with_forward={info.candidates_with_forward}"
    )
    if not info.candidates_with_forward and info.forward_file_status == "missing":
        print(
            "  WARNING: no forward metrics found. Manual selection rejects all rows "
            "without forward Sharpe/Recovery/Result. Ensure forward optimization "
            "completed and stem.forward.xml exists."
        )


def optimization_reports_complete(
    report_xml: Path,
    report_forward_xml: Path,
    *,
    forward_mode: str,
) -> bool:
    """True when resume can safely skip re-optimization for this job."""
    if not report_xml.is_file():
        return False
    if forward_mode == "0":
        return True
    if report_forward_xml.is_file():
        return True
    return False


def candidates_from_xml(
    xml_path: Path,
    *,
    selection_thresholds: SelectionThresholds,
    column_overrides: ColumnOverrides,
    fallback_from_date: str = "",
    fallback_to_date: str = "",
    fallback_symbol: str = "",
    fallback_timeframe: str = "",
    verbose: bool = False,
) -> tuple[list[Candidate], SelectionStats, ForwardReportInfo, ColumnMapping]:
    back_path, forward_path = resolve_back_and_forward_paths(xml_path)
    parsed_rows, fwd_info, mapping, title, headers = merge_forward_reports(
        back_path, forward_path, column_overrides
    )
    _log_forward_info(fwd_info, verbose=verbose)

    if verbose:
        print(f"  Column mapping: {mapping.as_display_dict()}")
        print(f"  Report title: {title}")
        print(f"  Worksheets: 1+ | headers ({len(headers)}): {headers[:12]}...")
        if parsed_rows:
            for i, row in enumerate(parsed_rows[:3], start=1):
                print(
                    f"  Raw row {i}: pass={row.pass_id} custom={row.custom:.4f} "
                    f"back={row.back_result} forward={row.forward_result} "
                    f"back_sharpe={row.sharpe:.4f} back_recovery={row.recovery:.4f} "
                    f"fwd_sharpe={row.forward_sharpe} fwd_recovery={row.forward_recovery}"
                )
        print_metric_distribution(parsed_rows, label="pre-filter")

    accepted, selection_stats = select_forward_candidates(
        parsed_rows,
        selection_thresholds,
    )
    print_selection_stats(selection_stats, selection_thresholds)
    if verbose and accepted:
        print_metric_distribution(accepted, label="post-filter")

    symbol, timeframe = extract_symbol_timeframe_from_title(title)
    if symbol == "UNKNOWN" and fallback_symbol:
        symbol = fallback_symbol
    if timeframe == "UNKNOWN" and fallback_timeframe:
        timeframe = fallback_timeframe
    profile = infer_profile_name(back_path, title)
    from_date, to_date = resolve_backtest_dates(
        title,
        fallback_from=fallback_from_date,
        fallback_to=fallback_to_date,
    )

    result: list[Candidate] = []
    for idx, row in enumerate(accepted, start=1):
        result.append(Candidate(
            source_xml=str(back_path),
            title=title,
            symbol=symbol,
            timeframe=timeframe,
            profile=profile,
            row_index=idx,
            pass_id=row.pass_id,
            forward_result=row.forward_result,
            back_result=row.back_result,
            custom=row.custom,
            sharpe=row.sharpe,
            recovery=row.recovery,
            equity_dd_pct=row.equity_dd_pct,
            trades=row.trades,
            params=row.params,
            from_date=from_date,
            to_date=to_date,
            forward_data_found=row.forward_result is not None,
        ))
    return result, selection_stats, fwd_info, mapping


def collect_candidates_from_paths(
    xml_paths: list[Path],
    *,
    selection_thresholds: SelectionThresholds,
    column_overrides: ColumnOverrides,
    fallback_from_date: str = "",
    fallback_to_date: str = "",
    fallback_symbol: str = "",
    fallback_timeframe: str = "",
    verbose: bool = False,
) -> list[Candidate]:
    all_candidates: list[Candidate] = []
    for xml_path in xml_paths:
        cands, _stats, _info, _mapping = candidates_from_xml(
            xml_path,
            selection_thresholds=selection_thresholds,
            column_overrides=column_overrides,
            fallback_from_date=fallback_from_date,
            fallback_to_date=fallback_to_date,
            fallback_symbol=fallback_symbol,
            fallback_timeframe=fallback_timeframe,
            verbose=verbose,
        )
        all_candidates.extend(cands)
    return all_candidates


def collect_candidates(xml_dir: Path, **kwargs: Any) -> list[Candidate]:
    return collect_candidates_from_paths(optimization_xml_paths(xml_dir), **kwargs)


def top_per_symbol(cands: list[Candidate], top_n: int) -> list[Candidate]:
    grouped: dict[str, list[Candidate]] = defaultdict(list)
    for c in cands:
        grouped[c.symbol].append(c)
    chosen: list[Candidate] = []
    for items in grouped.values():
        items.sort(
            key=lambda cand: forward_selection_rank_key(
                cand.custom, cand.forward_result, cand.pass_id
            )
        )
        chosen.extend(items[:top_n])
    return chosen


# Model=4 often cancels the preliminary tick download when the broker socket
# drops mid-sync; a short retry usually recovers without operator intervention.
_BACKTEST_TICK_DOWNLOAD_EXTRA_ATTEMPTS = 2
_BACKTEST_TICK_DOWNLOAD_RETRY_PAUSE_SEC = 2.0
_TESTER_LOG_TAIL_BYTES = 256_000
_TICK_DOWNLOAD_CANCEL_MARKERS = (
    "history ticks canceled",
    "no history data",
)
_TESTER_LOG_TIME_RE = re.compile(r"\t(\d{2}):(\d{2}):(\d{2})\.(\d{3})\t")
_EMPTY_STUB_HINT_PORT = (
    "Usually localhost:3000 is occupied (often `pnpm dev` / Next.js) so MT5 "
    "local tester agents fail with 'tester agent authorization error' — stop "
    "that process, or run python mt5_stop.py, and retry."
)
_EMPTY_STUB_HINT_TICK_DOWNLOAD = (
    "MT5 cancelled the history-ticks download (Tester log: "
    "'history ticks canceled' / 'no history data'), usually because the broker "
    "connection dropped mid-sync — rescan access servers (prefer a low-ping "
    "server), check VPN/network, then retry."
)


def tester_log_path_for_day(data_dir: Path, day: date | None = None) -> Path:
    """Path to ``<data_dir>/Tester/logs/YYYYMMDD.log`` for ``day`` (local today)."""
    log_day = day if day is not None else date.today()
    return data_dir / "Tester" / "logs" / f"{log_day.strftime('%Y%m%d')}.log"


def read_utf16le_log_tail(path: Path, *, max_bytes: int = _TESTER_LOG_TAIL_BYTES) -> str:
    """Read the trailing bytes of an MT5 UTF-16LE log without loading the whole file."""
    if not path.is_file():
        return ""
    size = path.stat().st_size
    if size <= 0:
        return ""
    read_size = min(size, max(0, max_bytes))
    if read_size % 2:
        read_size -= 1
    if read_size <= 0:
        return ""
    with path.open("rb") as handle:
        if size > read_size:
            start = size - read_size
            # Keep UTF-16LE code-unit alignment relative to file start (BOM at 0).
            if start % 2:
                start += 1
                read_size = size - start
            if read_size <= 0:
                return ""
            handle.seek(start)
            raw = handle.read(read_size)
            text = raw.decode("utf-16-le", errors="replace")
            # Drop the first partial line from a mid-file seek.
            nl = text.find("\n")
            if nl != -1:
                text = text[nl + 1 :]
        else:
            raw = handle.read(read_size)
            if raw.startswith(b"\xff\xfe"):
                text = raw[2:].decode("utf-16-le", errors="replace")
            elif raw.startswith(b"\xfe\xff"):
                text = raw[2:].decode("utf-16-be", errors="replace")
            else:
                text = raw.decode("utf-16-le", errors="replace")
    return text.replace("\x00", "")


def _tester_log_line_epoch(line: str, log_day: date) -> float | None:
    match = _TESTER_LOG_TIME_RE.search(line)
    if not match:
        return None
    hour, minute, second, millis = (int(part) for part in match.groups())
    try:
        return datetime(
            log_day.year,
            log_day.month,
            log_day.day,
            hour,
            minute,
            second,
            millis * 1000,
        ).timestamp()
    except ValueError:
        return None


def log_shows_tick_download_cancel(
    data_dir: Path,
    *,
    started_at: float,
    max_bytes: int = _TESTER_LOG_TAIL_BYTES,
    log_path: Path | None = None,
) -> bool:
    """True if Tester log after ``started_at`` shows a cancelled tick download.

    Looks for MT5 markers ``history ticks canceled`` / ``no history data``.
    ``log_path`` overrides the default day file (tests).
    """
    path = log_path if log_path is not None else tester_log_path_for_day(data_dir)
    if not path.is_file():
        return False
    stem = path.stem
    try:
        log_day = date(int(stem[0:4]), int(stem[4:6]), int(stem[6:8]))
    except (TypeError, ValueError):
        log_day = datetime.fromtimestamp(started_at).date()
    # Small FS/clock skew so we do not miss the first post-start lines.
    cutoff = started_at - 2.0
    for line in read_utf16le_log_tail(path, max_bytes=max_bytes).splitlines():
        folded = line.casefold()
        if not any(marker in folded for marker in _TICK_DOWNLOAD_CANCEL_MARKERS):
            continue
        line_epoch = _tester_log_line_epoch(line, log_day)
        if line_epoch is None or line_epoch >= cutoff:
            return True
    return False


def empty_stub_report_message(
    *,
    report_path: Path,
    deposit: float | None,
    bars: float | None,
    trades: float | None,
    expected: float,
    tick_download_cancelled: bool = False,
) -> str:
    """Human-readable empty-stub error; cause-specific hint when known."""
    base = (
        f"Empty MT5 backtest stub report (deposit={deposit}, bars={bars}, "
        f"trades={trades}; expected deposit≈{expected}): {report_path}"
    )
    hint = (
        _EMPTY_STUB_HINT_TICK_DOWNLOAD
        if tick_download_cancelled
        else _EMPTY_STUB_HINT_PORT
    )
    return f"{base}. {hint}"


def resolve_tester_login(explicit: str | None = None) -> str:
    """Account for ``[Tester] Login=``.

    Explicit ``--login`` / caller value wins (including empty, which omits the
    key). When ``explicit`` is ``None``, use ``MT5_LOGIN`` so Docker heartbeat
    runs inherit the broker account without passing ``--login``.
    """
    if explicit is not None:
        return str(explicit).strip()
    return os.environ.get("MT5_LOGIN", "").strip()


def run_single_backtest(
    *,
    terminal: Path,
    install_dir: Path,
    data_dir: Path,
    work_dir: Path,
    expert: str,
    set_file_name: str,
    symbol: str,
    timeframe: str,
    from_date: str,
    to_date: str,
    model: int,
    deposit: str,
    currency: str,
    leverage: str,
    portable: bool,
    timeout_seconds: float,
    login: str | None = None,
    execution_mode: int = -1,
    max_tester_memory_mb: int | None = None,
    extra_tick_symbols: list[str] | None = None,
) -> Path:
    if model == 4:
        ensure_ticks(
            terminal=terminal,
            install_dir=install_dir,
            data_dir=data_dir,
            portable=portable,
            symbols=[symbol, *(extra_tick_symbols or [])],
            from_date=from_date,
            to_date=to_date,
        )
    reports_dir = work_dir / "reports"
    configs_dir = work_dir / "configs"
    reports_dir.mkdir(parents=True, exist_ok=True)
    configs_dir.mkdir(parents=True, exist_ok=True)
    # Avoid duplicating symbol_tf already present in set stem — long Report=
    # paths are silently truncated by MT5 (5-digit pass ids were failing).
    stem = sanitize(f"{Path(set_file_name).stem}_m{model}")
    report_base, report_rel = build_tester_report_target(
        data_dir=data_dir,
        work_dir=work_dir,
        stem=stem,
        prefer_short_path=True,
    )
    staging_mirror = reports_dir / stem
    ini_path = configs_dir / f"{stem}.ini"
    cfg = {
        "Expert": expert,
        "ExpertParameters": set_file_name,
        "Symbol": symbol,
        "Period": timeframe,
        "Login": resolve_tester_login(login),
        "Model": str(model),
        "ExecutionMode": str(execution_mode),
        "Optimization": "0",
        "FromDate": from_date,
        "ToDate": to_date,
        "ForwardMode": "0",
        "Report": report_rel,
        "ReplaceReport": "1",
        "ShutdownTerminal": "1",
        "Deposit": deposit,
        "Currency": currency,
        "Leverage": leverage,
        "UseLocal": "1",
        "UseRemote": "0",
        "UseCloud": "0",
        "Visual": "0",
    }
    attempts = 1 + _BACKTEST_TICK_DOWNLOAD_EXTRA_ATTEMPTS
    last_stub_error: RuntimeError | None = None
    for attempt in range(attempts):
        # Drop stale artifacts so we never read a previous run's 0% DD report.
        clear_report_artifacts(report_base)
        # Also clear the staging mirror path if short-path redirected away from it.
        if staging_mirror.resolve() != report_base.resolve():
            clear_report_artifacts(staging_mirror)
        started_at = time.time()
        # Optimization=0 keeps the HTML Calmar/deals report; window is maximized.
        launch_ini_path = ini_path
        try:
            launch_ini_path = prepare_tester_ini(
                ini_path, cfg, common=resolve_tester_common_auth()
            )
            cmd = [str(terminal)]
            if portable:
                cmd.append("/portable")
            cmd.append(f"/config:{launch_ini_path}")
            proc = start_terminal(cmd, cwd=install_dir)
            timed_out = False
            memory_exceeded = False
            monitor_error: RuntimeError | None = None
            try:
                if max_tester_memory_mb is None:
                    proc.wait(timeout=timeout_seconds)
                else:
                    deadline = time.monotonic() + timeout_seconds
                    while True:
                        try:
                            proc.wait(
                                timeout=min(2.0, max(0.01, deadline - time.monotonic()))
                            )
                            break
                        except subprocess.TimeoutExpired:
                            try:
                                if mt5_tester_memory_mb() > max_tester_memory_mb:
                                    memory_exceeded = True
                                    break
                            except RuntimeError as error:
                                monitor_error = error
                                break
                            if time.monotonic() >= deadline:
                                raise
            except subprocess.TimeoutExpired:
                timed_out = True
            if timed_out or memory_exceeded or monitor_error is not None:
                proc.kill()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
                force_kill_terminal64()
            # ShutdownTerminal=1 should exit; if our managed UI hangs, force-kill that leftover.
            wait_for_terminal_exit(force_kill=True)
        finally:
            cleanup_tester_ini(ini_path, launch_ini_path)
        if monitor_error is not None:
            raise monitor_error
        if memory_exceeded:
            raise RuntimeError(
                f"MT5 portfolio tester exceeded {max_tester_memory_mb} MB memory budget"
            )
        if timed_out:
            raise RuntimeError(
                f"MT5 backtest timed out after {timeout_seconds:.0f}s: "
                f"{symbol} {timeframe} model={model}"
            )
        try:
            report_path = resolve_report_path(report_base)
        except FileNotFoundError:
            # Optimization jobs already accept nonzero exit when a report exists
            # (done_with_nonzero_exit). Match that for validation backtests.
            if proc.returncode != 0:
                raise RuntimeError(
                    f"MT5 backtest exited with code {proc.returncode}: "
                    f"{symbol} {timeframe} model={model}"
                ) from None
            raise
        try:
            # Allow small FS timestamp skew on Windows.
            if report_path.stat().st_mtime + 2.0 < started_at:
                raise RuntimeError(
                    f"Stale backtest report not replaced by MT5: {report_path}"
                )
        except OSError as exc:
            raise RuntimeError(f"Could not stat backtest report: {report_path}") from exc
        # Copy short-path report beside the staging work dir for operator inspection.
        if report_path.resolve() != (reports_dir / (stem + report_path.suffix)).resolve():
            try:
                dest = reports_dir / report_path.name
                shutil.copy2(report_path, dest)
            except OSError:
                pass
        try:
            assert_backtest_report_usable(report_path, expected_deposit=deposit)
            return report_path
        except RuntimeError as exc:
            message = str(exc)
            if "Empty MT5 backtest stub report" not in message:
                raise
            tick_cancelled = log_shows_tick_download_cancel(
                data_dir, started_at=started_at
            )
            if not tick_cancelled:
                raise
            # Keep the parsed deposit/bars/trades prefix; swap the cause hint.
            prefix = message.split(". Usually localhost:", 1)[0]
            last_stub_error = RuntimeError(
                f"{prefix}. {_EMPTY_STUB_HINT_TICK_DOWNLOAD}"
            )
            if attempt + 1 < attempts:
                print(
                    f"    tick download cancelled (attempt {attempt + 1}/{attempts}); "
                    f"retrying in {_BACKTEST_TICK_DOWNLOAD_RETRY_PAUSE_SEC:.0f}s"
                )
                time.sleep(_BACKTEST_TICK_DOWNLOAD_RETRY_PAUSE_SEC)
                continue
            raise last_stub_error from None
    if last_stub_error is not None:
        raise last_stub_error
    raise RuntimeError(
        f"MT5 backtest failed without a report: {symbol} {timeframe} model={model}"
    )


def extract_backtest_stat(report_path: Path, label: str) -> float:
    if report_path.suffix.lower() == ".xml":
        _title, _headers, records = worksheet_rows(report_path)
        for rec in records:
            for key, val in rec.items():
                if isinstance(key, str) and label.casefold() in key.casefold():
                    parsed = to_float(val)
                    if parsed is not None:
                        return parsed
    text = read_report_text(report_path)
    # Match label case-insensitively; MT5 uses "Total Trades" / "Total trades".
    m = re.search(
        re.escape(label) + r":.*?<b>([-\d.\s,]+)",
        text,
        re.S | re.I,
    )
    if m:
        raw = m.group(1).replace(" ", "").replace(",", "")
        return float(raw)
    raise ValueError(f"Could not extract {label} from {report_path}")


def assert_backtest_report_usable(report_path: Path, *, expected_deposit: str) -> None:
    """Reject empty stub reports (Bars=0 / deposit=0) from hung or ignored tester runs."""
    text = read_report_text(report_path)
    deposit = None
    bars = None
    trades = None
    for label, dest in (
        ("Initial deposit", "deposit"),
        ("Bars", "bars"),
        ("Total Trades", "trades"),
    ):
        m = re.search(
            re.escape(label) + r":</td>\s*<td[^>]*>\s*(?:<b>)?([^<]+)",
            text,
            re.S | re.I,
        )
        if not m:
            continue
        raw = m.group(1).replace("\xa0", " ").replace(" ", "").replace(",", "")
        # Strip trailing artifacts like "100000.00"
        num = re.match(r"[-\d.]+", raw)
        if not num:
            continue
        value = to_float(num.group(0))
        if dest == "deposit":
            deposit = value
        elif dest == "bars":
            bars = value
        else:
            trades = value

    expected = to_float(str(expected_deposit).replace(",", ""), 0.0) or 0.0
    stub = (
        (deposit is not None and deposit <= 0)
        or (bars is not None and bars <= 0)
        or (trades is not None and trades <= 0 and (deposit is None or deposit <= 0))
    )
    if stub or (
        deposit is not None and expected > 0 and abs(deposit - expected) > 0.5
    ):
        raise RuntimeError(
            empty_stub_report_message(
                report_path=report_path,
                deposit=deposit,
                bars=bars,
                trades=trades,
                expected=expected,
                tick_download_cancelled=False,
            )
        )


def parse_equity_drawdown_relative_pct(raw: Any) -> float | None:
    """Extract equity DD % from MT5 cells / ``<b>`` payloads.

    Handles percent-first (``12.34% (1 234.56)``) and money-first
    (``1 234.56 (12.34%)``). Plain numeric cells (optimization XML) parse as-is.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).replace("\xa0", " ").strip()
    # Prefer an explicit percent token so money amounts are never treated as %.
    pct = re.search(r"(\d+(?:[.,]\d+)?)\s*%", text)
    if pct:
        return float(pct.group(1).replace(",", "."))
    # Plain number (e.g. optimization worksheet "Equity DD %").
    cleaned = text.replace(" ", "").replace(",", "")
    return to_float(cleaned)


def extract_backtest_equity_dd_pct(report_path: Path) -> float:
    """Read Equity Drawdown Relative % from an MT5 backtest report.

    Uses the value cell immediately after the Relative label so a same-row
    Balance Drawdown Relative of 0.00% cannot be picked up by a loose search.
    """
    if report_path.suffix.lower() == ".xml":
        _title, _headers, records = worksheet_rows(report_path)
        for rec in records:
            for key, val in rec.items():
                if isinstance(key, str) and "Equity Drawdown Relative" in key:
                    parsed = parse_equity_drawdown_relative_pct(val)
                    if parsed is not None:
                        return parsed
                if isinstance(key, str) and key.strip() in {
                    "Equity DD %",
                    "Equity DD%",
                }:
                    parsed = parse_equity_drawdown_relative_pct(val)
                    if parsed is not None:
                        return parsed
    text = read_report_text(report_path)
    # Tight: label closes its <td>, then the next <td> holds the value.
    patterns = (
        r">Equity Drawdown Relative:</td>\s*<td[^>]*>\s*<b>([^<]+)</b>",
        r">Equity Drawdown Relative:</td>\s*<td[^>]*>\s*([^<]+)</td>",
        r"Equity Drawdown Relative:</td>\s*<td[^>]*>\s*<b>([^<]+)</b>",
    )
    for pattern in patterns:
        m = re.search(pattern, text, re.S | re.I)
        if not m:
            continue
        parsed = parse_equity_drawdown_relative_pct(m.group(1))
        if parsed is not None:
            return parsed
    raise ValueError(f"Could not extract Equity Drawdown Relative from {report_path}")


def _extract_backtest_trades(report_path: Path) -> int | None:
    try:
        return int(extract_backtest_stat(report_path, "Total Trades"))
    except (TypeError, ValueError):
        return None


def resolve_validation_risk(
    *,
    set_values: dict[str, str],
    generated_set: Path,
    tester_profiles_dir: Path,
    backtest_kwargs: dict[str, Any],
    risk_scaling: RiskScalingConfig,
    verbose: bool,
) -> RiskScalingResult:
    """OHLC at baseline RISK → set RISK once toward target DD → no scaled OHLC gate.

    Real-ticks validation (caller) is the only DD pass/fail after this step.
    ``verbose`` is accepted for API compatibility; probe lines always print.
    """
    del verbose  # Always log; heartbeat/dashboard never pass --verbose.
    baseline_risk = to_float(set_values.get(RISK_INPUT_NAME), 1.0) or 1.0
    target_dd = risk_scaling.target_equity_dd_pct
    ceiling_dd = risk_scaling.max_scaled_equity_dd_pct

    try:
        baseline_report = run_single_backtest(**backtest_kwargs, model=1)
        baseline_dd = extract_backtest_equity_dd_pct(baseline_report)
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        print(f"    risk measure failed: {exc}")
        return RiskScalingResult(
            passed=False,
            reject_reason="risk_scaling_probe_failed",
            baseline_risk=baseline_risk,
            error=str(exc),
        )

    print(
        f"    risk measure: {RISK_INPUT_NAME}={baseline_risk} "
        f"equity_DD={baseline_dd:.4f}% "
        f"(target {target_dd}%, ceiling {ceiling_dd}%) "
        f"report={baseline_report.name}"
    )

    if baseline_dd <= 0:
        trades = _extract_backtest_trades(baseline_report)
        if trades == 0:
            print(
                f"    reject_reason=risk_scaling_probe_failed | "
                f"OHLC backtest has 0 trades (DD {baseline_dd:.4f}%); "
                f"report={baseline_report}"
            )
            return RiskScalingResult(
                passed=False,
                reject_reason="risk_scaling_probe_failed",
                baseline_risk=baseline_risk,
                baseline_equity_dd_pct=baseline_dd,
                baseline_ohlc_report=baseline_report,
                error="OHLC backtest produced 0 trades",
            )
        print(
            f"    reject_reason=risk_scaling_zero_dd | "
            f"baseline DD {baseline_dd:.4f}% <= 0 "
            f"(trades={trades if trades is not None else 'n/a'}); "
            f"report={baseline_report}"
        )
        return RiskScalingResult(
            passed=False,
            reject_reason="risk_scaling_zero_dd",
            baseline_risk=baseline_risk,
            baseline_equity_dd_pct=baseline_dd,
            baseline_ohlc_report=baseline_report,
        )

    computed_risk = compute_scaled_risk(
        baseline_risk=baseline_risk,
        baseline_dd_pct=baseline_dd,
        target_dd_pct=target_dd,
        risk_round_decimals=risk_scaling.risk_round_decimals,
    )
    scaled_risk = finalize_scaled_risk(
        computed_risk,
        min_scaled_risk=risk_scaling.min_scaled_risk,
    )
    if scaled_risk is None:
        print(
            f"    reject_reason=risk_scaling_zero_dd | "
            f"could not compute scaled {RISK_INPUT_NAME}"
        )
        return RiskScalingResult(
            passed=False,
            reject_reason="risk_scaling_zero_dd",
            baseline_risk=baseline_risk,
            baseline_equity_dd_pct=baseline_dd,
            baseline_ohlc_report=baseline_report,
        )

    if scaled_risk > baseline_risk:
        direction = "up"
    elif scaled_risk < baseline_risk:
        direction = "down"
    else:
        direction = "unchanged"
    print(
        f"    risk scale {direction}: {RISK_INPUT_NAME}={baseline_risk} → {scaled_risk} "
        f"(× {target_dd}/{baseline_dd:.4f})"
    )
    if (
        computed_risk is not None
        and computed_risk < risk_scaling.min_scaled_risk
    ):
        print(
            f"    clamp: scaled RISK {computed_risk} < "
            f"{risk_scaling.min_scaled_risk}; using {scaled_risk}"
        )

    set_input_value(set_values, RISK_INPUT_NAME, scaled_risk)
    write_set_file(generated_set, set_values)
    shutil.copy2(generated_set, tester_profiles_dir / generated_set.name)

    return RiskScalingResult(
        passed=True,
        baseline_risk=baseline_risk,
        baseline_equity_dd_pct=baseline_dd,
        scaled_risk=scaled_risk,
        baseline_ohlc_report=baseline_report,
    )


def extract_validation_metrics(
    real_report: Path,
    *,
    allow_zero_metrics: bool = False,
) -> tuple[float | None, float | None, EquityQualityMetrics | None, float | None]:
    try:
        recovery = extract_backtest_stat(real_report, "Recovery Factor")
        sharpe = extract_backtest_stat(real_report, "Sharpe Ratio")
        equity = extract_equity_quality(real_report)
        if recovery is None or sharpe is None:
            raise ValueError("missing metrics")
        score = compute_validation_score(recovery, sharpe, equity)
        return recovery, sharpe, equity, score
    except ValueError:
        if allow_zero_metrics:
            equity = EquityQualityMetrics(
                lr_correlation=0.0,
                lr_std_error=0.0,
                cagr_pct=0.0,
                calmar=0.0,
                k_ratio_proxy=0.0,
                ulcer_index=0.0,
                max_stagnation_days=0,
                time_under_water_pct=0.0,
                initial_balance=0.0,
                final_balance=0.0,
                test_years=0.0,
                max_holding_days=None,
            )
            return 0.0, 0.0, equity, 0.0
        return None, None, None, None


def _format_optional_float(value: Any) -> Any:
    if value is None:
        return ""
    return value


def candidate_summary_row(
    cand: Candidate,
    *,
    keep: bool = False,
    dd_pass: bool = False,
    validation_pass: bool = False,
    set_file: str = "",
    ohlc_dd: Any = "",
    real_dd: Any = "",
    validation_recovery: Any = "",
    validation_sharpe: Any = "",
    validation_score: Any = "",
    validation_lr_correlation: Any = "",
    validation_cagr_pct: Any = "",
    validation_calmar: Any = "",
    validation_k_ratio_proxy: Any = "",
    validation_max_stagnation_days: Any = "",
    validation_max_holding_days: Any = "",
    validation_ulcer_index: Any = "",
    validation_time_under_water_pct: Any = "",
    margin_level_pct: Any = "",
    baseline_risk: Any = "",
    baseline_equity_dd_pct: Any = "",
    scaled_risk: Any = "",
    scaled_ohlc_equity_dd_pct: Any = "",
    risk_scaling_pass: bool = False,
    deposit: Any = "",
    currency: Any = "",
    reject_reason: str = "",
    error: str = "",
) -> dict[str, Any]:
    return {
        "symbol": cand.symbol,
        "timeframe": cand.timeframe,
        "profile": cand.profile,
        "pass_id": cand.pass_id,
        "custom": cand.custom,
        "optimization_back_result": _format_optional_float(cand.back_result),
        "optimization_forward_result": _format_optional_float(cand.forward_result),
        "forward_data_found": cand.forward_data_found,
        "sharpe": cand.sharpe,
        "recovery": cand.recovery,
        "optimization_equity_dd_pct": cand.equity_dd_pct,
        "ohlc_equity_dd_pct": ohlc_dd,
        "realticks_equity_dd_pct": real_dd,
        "dd_pass": dd_pass,
        "validation_pass": validation_pass,
        "validation_recovery": validation_recovery,
        "validation_sharpe": validation_sharpe,
        "validation_score": validation_score,
        "validation_lr_correlation": validation_lr_correlation,
        "validation_cagr_pct": validation_cagr_pct,
        "validation_calmar": validation_calmar,
        "validation_k_ratio_proxy": validation_k_ratio_proxy,
        "validation_max_stagnation_days": validation_max_stagnation_days,
        "validation_max_holding_days": validation_max_holding_days,
        "validation_ulcer_index": validation_ulcer_index,
        "validation_time_under_water_pct": validation_time_under_water_pct,
        "margin_level_pct": margin_level_pct,
        "baseline_risk": baseline_risk,
        "baseline_equity_dd_pct": baseline_equity_dd_pct,
        "scaled_risk": scaled_risk,
        "scaled_ohlc_equity_dd_pct": scaled_ohlc_equity_dd_pct,
        "risk_scaling_pass": risk_scaling_pass,
        "deposit": deposit,
        "currency": currency,
        "reject_reason": reject_reason,
        "keep": keep,
        "set_file": set_file,
        "source_xml": cand.source_xml,
        "error": error,
    }


def write_summary_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    fieldnames: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key not in seen:
                fieldnames.append(key)
                seen.add(key)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _apply_top_k_ranking(rows: list[dict[str, Any]], top_n: int) -> None:
    survivors = [r for r in rows if _is_validation_pass(r)]
    survivors.sort(key=_validation_rank_key, reverse=True)
    keep_ids = {id(r) for r in survivors[:top_n]}
    for row in rows:
        row["keep"] = id(row) in keep_ids


def _prepare_best_dir(best_dir: Path, *, reset: bool) -> None:
    if reset and best_dir.exists():
        shutil.rmtree(best_dir)
    best_dir.mkdir(parents=True, exist_ok=True)
    (best_dir / "sets").mkdir(exist_ok=True)
    (best_dir / "reports").mkdir(exist_ok=True)


def _write_survivors_csv(best_dir: Path, summary_rows: list[dict[str, Any]]) -> None:
    survivors = [r for r in summary_rows if _row_is_survivor(r)]
    survivors_csv = best_dir / "best_survivors.csv"
    if not summary_rows:
        return
    fieldnames: list[str] = []
    seen: set[str] = set()
    for row in summary_rows:
        for key in row:
            if key not in seen:
                fieldnames.append(key)
                seen.add(key)
    with survivors_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(survivors)
    if not survivors:
        print(f"  No survivors passed validation. Wrote header-only {survivors_csv}")


def _validation_passes(
    *,
    risk_scaling_pass: bool,
    ohlc_dd_pass: bool,
    real_ticks_dd_pass: bool,
    val_sharpe: float | None,
    val_equity: EquityQualityMetrics | None,
    thresholds: ValidationThresholds,
) -> bool:
    if not risk_scaling_pass or not real_ticks_dd_pass:
        return False
    if not ohlc_dd_pass:
        return False
    if val_sharpe is None or val_equity is None:
        return False
    if val_sharpe < thresholds.min_sharpe:
        return False
    if val_equity.calmar < thresholds.min_calmar:
        return False
    if _holding_period_reject_reason(val_equity, thresholds):
        return False
    return True


def _holding_period_reject_reason(
    val_equity: EquityQualityMetrics | None,
    thresholds: ValidationThresholds,
) -> str:
    if (
        val_equity is not None
        and val_equity.max_holding_days is not None
        and val_equity.max_holding_days > thresholds.max_holding_days
    ):
        return "holding_too_long"
    return ""


def validate_job(cfg: ValidateJobConfig) -> list[dict[str, Any]]:
    """Select top passes from one optimization XML, run backtests, append survivors to Best/."""
    staging_dir = cfg.work_dir / "validate_staging"
    if cfg.reset_best_dir:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    _prepare_best_dir(cfg.best_dir, reset=cfg.reset_best_dir)

    ensure_terminal_available()

    tester_profiles_dir = cfg.data_dir / "MQL5" / "Profiles" / "Tester"
    tester_profiles_dir.mkdir(parents=True, exist_ok=True)

    try:
        cands, selection_stats, fwd_info, _mapping = candidates_from_xml(
            cfg.xml_path,
            selection_thresholds=cfg.selection_thresholds,
            column_overrides=cfg.column_overrides,
            fallback_from_date=cfg.fallback_from_date,
            fallback_to_date=cfg.fallback_to_date,
            fallback_symbol=cfg.fallback_symbol,
            fallback_timeframe=cfg.fallback_timeframe,
            verbose=cfg.verbose,
        )
    except ValueError as exc:
        print(f"ERROR: {cfg.xml_path.name}: {exc}", file=sys.stderr)
        return []

    if (
        fwd_info.forward_file_status == "missing"
        and not fwd_info.has_inline_forward_columns
    ):
        raise FileNotFoundError(
            f"Forward report missing for {cfg.xml_path.name}: expected "
            f"{cfg.xml_path.stem}.forward.xml. Skipping validation; re-run "
            "optimization (partial back reports are deleted automatically before re-opt)."
        )

    if not cands:
        print(f"No qualifying candidates for {cfg.xml_path.name}")
        print_selection_stats(selection_stats, cfg.selection_thresholds)
        return []

    selected = top_per_symbol(cands, cfg.top_n)
    print(
        f"Validating {cfg.xml_path.name}: {len(cands)} candidates, "
        f"{len(selected)} selected for backtests"
    )
    if cfg.verbose:
        print(
            f"  Forward selection: Custom/Result>={cfg.selection_thresholds.min_back_custom}, "
            f"Sharpe>={cfg.selection_thresholds.min_sharpe}, "
            f"forward Result>={cfg.selection_thresholds.min_forward_result}; "
            f"rank by Custom + forward Result"
        )
        vt = cfg.validation_thresholds
        print(
            f"  Validation gates: sharpe>={vt.min_sharpe} "
            f"calmar>={vt.min_calmar} "
            f"max_holding_days<={vt.max_holding_days} "
            f"equity_dd<={vt.max_equity_dd}% "
            f"(real ticks at scaled RISK)"
        )
        if cfg.risk_scaling.enabled:
            print(
                f"  Risk scaling: one OHLC measure at baseline RISK → "
                f"linear scale toward {cfg.risk_scaling.target_equity_dd_pct}% "
                f"(clamp RISK to ≥ {cfg.risk_scaling.min_scaled_risk}); "
                f"one real-ticks backtest; reject if real ticks DD > "
                f"{cfg.risk_scaling.max_scaled_equity_dd_pct}%"
            )
        else:
            print("  Risk scaling: disabled")

    summary_csv = cfg.best_dir / "best_summary.csv"
    summary_rows: list[dict[str, Any]] = []
    if cfg.append_summary and summary_csv.exists():
        with summary_csv.open(newline="", encoding="utf-8") as f:
            summary_rows = list(csv.DictReader(f))

    new_rows: list[dict[str, Any]] = []
    pending_copies: list[tuple[dict[str, Any], str, Path, Path, Path, Candidate]] = []
    batch_start = time.time()
    total = len(selected)
    for idx, cand in enumerate(selected, start=1):
        elapsed = time.time() - batch_start
        avg = elapsed / (idx - 1) if idx > 1 else None
        eta = avg * (total - idx + 1) if avg is not None else None
        fwd_display = (
            f"{cand.forward_result:.4f}"
            if cand.forward_result is not None
            else "n/a"
        )
        print(
            f"  [{idx}/{total}] {cand.symbol} {cand.timeframe} pass={cand.pass_id} "
            f"custom={cand.custom:.4f} forward={fwd_display} ETA={format_seconds(eta)}"
        )

        base_set = choose_base_set(report_stem=Path(cand.source_xml).stem, set_index=cfg.set_index)
        set_values = parse_set_file(base_set)
        apply_candidate_params(set_values, cand.params)

        cand_stem = sanitize(f"{cand.symbol}_{cand.timeframe}_{cand.profile}_pass{cand.pass_id}")
        generated_set = staging_dir / f"{cand_stem}.set"
        write_set_file(generated_set, set_values)
        shutil.copy2(generated_set, tester_profiles_dir / generated_set.name)

        backtest_kwargs = {
            "terminal": cfg.terminal,
            "install_dir": cfg.install_dir,
            "data_dir": cfg.data_dir,
            "work_dir": staging_dir / cand_stem,
            "expert": cfg.expert,
            "set_file_name": generated_set.name,
            "symbol": cand.symbol,
            "timeframe": cand.timeframe,
            "from_date": cand.from_date,
            "to_date": cand.to_date,
            "deposit": cfg.deposit,
            "currency": cfg.currency,
            "leverage": cfg.leverage,
            "login": cfg.login,
            "portable": cfg.portable,
            "timeout_seconds": cfg.backtest_timeout_seconds,
        }

        try:
            baseline_risk = to_float(set_values.get(RISK_INPUT_NAME), 1.0) or 1.0
            scaled_risk_value: float | None = baseline_risk
            baseline_equity_dd: float | None = None
            scaled_ohlc_equity_dd: float | None = None
            risk_scaling_pass = True

            if cfg.risk_scaling.enabled:
                scaling = resolve_validation_risk(
                    set_values=set_values,
                    generated_set=generated_set,
                    tester_profiles_dir=tester_profiles_dir,
                    backtest_kwargs=backtest_kwargs,
                    risk_scaling=cfg.risk_scaling,
                    verbose=cfg.verbose,
                )
                baseline_risk = scaling.baseline_risk or baseline_risk
                baseline_equity_dd = scaling.baseline_equity_dd_pct
                scaled_risk_value = (
                    scaling.scaled_risk if scaling.scaled_risk is not None else baseline_risk
                )
                risk_scaling_pass = scaling.passed

                if not scaling.passed:
                    detail = f"    reject_reason={scaling.reject_reason}"
                    if scaling.error:
                        detail += f" | error={scaling.error}"
                    print(detail)
                    row = candidate_summary_row(
                        cand,
                        set_file=str(generated_set),
                        baseline_risk=_format_optional_float(baseline_risk),
                        baseline_equity_dd_pct=_format_optional_float(baseline_equity_dd),
                        scaled_risk=_format_optional_float(scaled_risk_value),
                        scaled_ohlc_equity_dd_pct="",
                        risk_scaling_pass=False,
                        deposit=cfg.deposit,
                        currency=cfg.currency,
                        reject_reason=scaling.reject_reason,
                        error=scaling.error,
                    )
                    summary_rows.append(row)
                    cfg.db_reporter.validation_result(
                        row=row, parameters=cand.params, real_report_path=None
                    )
                    write_summary_csv(summary_csv, summary_rows + new_rows)
                    continue

                ohlc_report = scaling.baseline_ohlc_report
                ohlc_dd = scaling.baseline_equity_dd_pct
                if ohlc_report is None or ohlc_dd is None:
                    raise RuntimeError("risk scaling passed without baseline OHLC report")
                # Informational only — OHLC DD is the scale input, not a gate.
                scaled_ohlc_equity_dd = None
            else:
                ohlc_report = run_single_backtest(**backtest_kwargs, model=1)
                ohlc_dd = extract_backtest_equity_dd_pct(ohlc_report)
                baseline_equity_dd = ohlc_dd
                scaled_ohlc_equity_dd = ohlc_dd

            clear_common_deal_equity_export()
            real_report = run_single_backtest(**backtest_kwargs, model=4)
            common_export = resolve_common_deal_equity_export()
            copy_deal_equity_sidecar_beside_report(
                real_report,
                source=common_export,
            )
        except (RuntimeError, FileNotFoundError, ValueError) as exc:
            print(f"    FAILED: {exc}", file=sys.stderr)
            if cfg.verbose:
                print(f"    reject_reason=backtest_error: {exc}")
            row = candidate_summary_row(
                cand,
                set_file=str(generated_set),
                deposit=cfg.deposit,
                currency=cfg.currency,
                reject_reason="backtest_error",
                error=str(exc),
            )
            summary_rows.append(row)
            cfg.db_reporter.validation_result(
                row=row, parameters=cand.params, real_report_path=None
            )
            write_summary_csv(summary_csv, summary_rows + new_rows)
            continue

        real_dd = extract_backtest_equity_dd_pct(real_report)
        margin_level = extract_margin_level_pct(real_report)
        max_equity_dd = cfg.validation_thresholds.max_equity_dd
        real_ticks_dd_pass = equity_dd_within_ceiling(real_dd, max_equity_dd)
        if cfg.risk_scaling.enabled:
            # Baseline OHLC DD is the scale input only; gate on real ticks.
            ohlc_dd_pass = True
            dd_pass = real_ticks_dd_pass
        else:
            ohlc_dd_pass = ohlc_dd is not None and equity_dd_within_ceiling(
                ohlc_dd, max_equity_dd
            )
            dd_pass = ohlc_dd_pass and real_ticks_dd_pass
        val_recovery, val_sharpe, val_equity, val_score = extract_validation_metrics(
            real_report,
            allow_zero_metrics=cfg.allow_zero_metrics,
        )

        reject_reasons: list[str] = []
        if not real_ticks_dd_pass:
            reject_reasons.append("high_equity_dd")
            print(
                f"    reject_reason=high_equity_dd | real-ticks equity DD "
                f"{real_dd:.4f}% > {max_equity_dd}%"
            )
        elif not ohlc_dd_pass:
            reject_reasons.append("dd_fail")
            print(
                f"    reject_reason=dd_fail | OHLC DD "
                f"{ohlc_dd:.4f}% > {max_equity_dd}%"
            )
        else:
            print(
                f"    real-ticks DD={real_dd:.4f}% <= ceiling {max_equity_dd}%"
            )
        if val_sharpe is None or val_equity is None:
            reject_reasons.append("missing_validation_metrics")
            if cfg.verbose:
                print(f"    missing Sharpe/equity metrics for pass={cand.pass_id}")
        if val_sharpe is not None and val_sharpe < cfg.validation_thresholds.min_sharpe:
            reject_reasons.append("low_validation_sharpe")
            if cfg.verbose:
                print(
                    f"    dropping pass={cand.pass_id}: validation sharpe "
                    f"{val_sharpe:.4f} < {cfg.validation_thresholds.min_sharpe}"
                )
        if val_equity is not None and val_equity.calmar < cfg.validation_thresholds.min_calmar:
            reject_reasons.append("low_calmar")
            if cfg.verbose:
                print(
                    f"    dropping pass={cand.pass_id}: Calmar "
                    f"{val_equity.calmar:.2f} < "
                    f"{cfg.validation_thresholds.min_calmar}"
                )
        holding_reject_reason = _holding_period_reject_reason(
            val_equity,
            cfg.validation_thresholds,
        )
        if holding_reject_reason:
            reject_reasons.append(holding_reject_reason)
            if cfg.verbose:
                print(
                    f"    dropping pass={cand.pass_id}: max holding "
                    f"{val_equity.max_holding_days:.1f}d > "
                    f"{cfg.validation_thresholds.max_holding_days}"
                )

        validation_pass = _validation_passes(
            risk_scaling_pass=risk_scaling_pass if cfg.risk_scaling.enabled else True,
            ohlc_dd_pass=ohlc_dd_pass,
            real_ticks_dd_pass=real_ticks_dd_pass,
            val_sharpe=val_sharpe,
            val_equity=val_equity,
            thresholds=cfg.validation_thresholds,
        )

        row = candidate_summary_row(
            cand,
            dd_pass=dd_pass,
            validation_pass=validation_pass,
            set_file=str(generated_set),
            ohlc_dd=ohlc_dd,
            real_dd=real_dd,
            baseline_risk=_format_optional_float(baseline_risk),
            baseline_equity_dd_pct=_format_optional_float(baseline_equity_dd),
            scaled_risk=_format_optional_float(scaled_risk_value),
            scaled_ohlc_equity_dd_pct=_format_optional_float(scaled_ohlc_equity_dd),
            risk_scaling_pass=risk_scaling_pass,
            deposit=cfg.deposit,
            currency=cfg.currency,
            margin_level_pct=_format_optional_float(margin_level),
            validation_recovery=_format_optional_float(val_recovery),
            validation_sharpe=_format_optional_float(val_sharpe),
            validation_score=_format_optional_float(val_score),
            validation_lr_correlation=_format_optional_float(
                val_equity.lr_correlation if val_equity else None
            ),
            validation_cagr_pct=_format_optional_float(
                val_equity.cagr_pct if val_equity else None
            ),
            validation_calmar=_format_optional_float(
                val_equity.calmar if val_equity else None
            ),
            validation_k_ratio_proxy=_format_optional_float(
                val_equity.k_ratio_proxy if val_equity else None
            ),
            validation_max_stagnation_days=(
                val_equity.max_stagnation_days if val_equity else ""
            ),
            validation_max_holding_days=_format_optional_float(
                val_equity.max_holding_days if val_equity else None
            ),
            validation_ulcer_index=_format_optional_float(
                val_equity.ulcer_index if val_equity else None
            ),
            validation_time_under_water_pct=_format_optional_float(
                val_equity.time_under_water_pct if val_equity else None
            ),
            reject_reason=",".join(reject_reasons),
        )
        new_rows.append(row)
        pending_copies.append((row, cand_stem, generated_set, ohlc_report, real_report, cand))
        print(
            f"    baseline_RISK={baseline_risk} | scaled_RISK={scaled_risk_value} | "
            f"OHLC DD={ohlc_dd:.4f}% | RealTicks DD={real_dd:.4f}% | "
            f"margin={margin_level if margin_level is not None else 'n/a'}% | "
            f"risk_scaling_pass={risk_scaling_pass} | dd_pass={dd_pass} | "
            f"validation_pass={validation_pass} | "
            f"validation_score={val_score if val_score is not None else 'n/a'}"
            + (
                (
                    f" | LR={val_equity.lr_correlation:.2f} CAGR={val_equity.cagr_pct:.2f}% "
                    f"Calmar={val_equity.calmar:.2f} "
                    f"stagnation={val_equity.max_stagnation_days}d "
                    f"max_hold="
                    + (
                        f"{val_equity.max_holding_days:.1f}d"
                        if val_equity.max_holding_days is not None
                        else "n/a"
                    )
                )
                if val_equity is not None
                else ""
            )
        )

    _apply_top_k_ranking(new_rows, cfg.top_n)
    for row, cand_stem, generated_set, ohlc_report, real_report, cand in pending_copies:
        cfg.db_reporter.validation_result(
            row=row, parameters=cand.params, real_report_path=real_report
        )
        if row.get("keep"):
            set_file = str(cfg.best_dir / "sets" / f"{cand_stem}.set")
            row["set_file"] = set_file
            shutil.copy2(generated_set, set_file)
            target_report_dir = cfg.best_dir / "reports" / cand.symbol
            target_report_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ohlc_report, target_report_dir / f"{cand_stem}_ohlc{ohlc_report.suffix}")
            dest_realticks = target_report_dir / f"{cand_stem}_realticks{real_report.suffix}"
            shutil.copy2(real_report, dest_realticks)
            copy_deal_equity_sidecar_between_reports(
                source_report=real_report,
                dest_report=dest_realticks,
            )
            shutil.copy2(Path(cand.source_xml), target_report_dir / Path(cand.source_xml).name)
            _, fwd_path = resolve_back_and_forward_paths(Path(cand.source_xml))
            if fwd_path and fwd_path.is_file():
                shutil.copy2(fwd_path, target_report_dir / fwd_path.name)

    kept = sum(1 for r in new_rows if r.get("keep"))
    if new_rows:
        print(
            f"  Final ranking: {kept}/{len(new_rows)} kept "
            f"(top {cfg.top_n} by validation score; "
            f"risk scaling + sharpe/Calmar/DD gates required)"
        )
    elif cfg.verbose:
        print(f"  Forward info: {fwd_info.forward_file_status} joined={fwd_info.forward_joined}")

    summary_rows.extend(new_rows)
    write_summary_csv(summary_csv, summary_rows)
    _write_survivors_csv(cfg.best_dir, summary_rows)
    return new_rows


def resolve_optimization_xml(report_path: str) -> Path:
    """Return back optimization .xml (forward metrics merged at parse time)."""
    plain_xml = Path(report_path + ".xml")
    if plain_xml.is_file():
        return plain_xml
    forward_xml = Path(report_path + ".forward.xml")
    if forward_xml.is_file():
        return forward_xml
    raise FileNotFoundError(
        f"No optimization XML found for {report_path} (tried .xml and .forward.xml)"
    )


def _selection_thresholds_from_args(args: argparse.Namespace) -> SelectionThresholds:
    min_sharpe = float(args.min_sharpe)
    return SelectionThresholds(
        min_back_custom=float(args.min_back_result),
        min_forward_result=float(args.min_forward_result),
        min_sharpe=min_sharpe,
    )


def _validation_thresholds_from_args(args: argparse.Namespace) -> ValidationThresholds:
    return ValidationThresholds(
        min_sharpe=float(args.min_sharpe),
        min_calmar=float(args.min_validation_calmar),
        max_equity_dd=float(args.max_equity_dd),
        max_holding_days=_require_positive(
            "--max-holding-days",
            float(args.max_holding_days),
        ),
    )


def _require_positive(name: str, value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and > 0, got {value}")
    return value


def _risk_scaling_config_from_args(args: argparse.Namespace) -> RiskScalingConfig:
    target_equity_dd = _require_positive(
        "--target-equity-dd",
        float(args.target_equity_dd),
    )
    max_equity_dd = _require_positive(
        "--max-equity-dd",
        float(args.max_equity_dd),
    )
    min_scaled_risk = _require_positive(
        "--min-scaled-risk",
        float(args.min_scaled_risk),
    )
    return RiskScalingConfig(
        enabled=not args.no_risk_scaling,
        target_equity_dd_pct=target_equity_dd,
        max_scaled_equity_dd_pct=max_equity_dd,
        min_scaled_risk=min_scaled_risk,
        risk_round_decimals=DEFAULT_RISK_ROUND_DECIMALS,
    )


def _column_overrides_from_args(args: argparse.Namespace) -> ColumnOverrides:
    return ColumnOverrides(
        pass_col=args.col_pass or None,
        custom=args.col_custom or None,
        result=args.col_result or None,
        back_result=args.col_back_result or None,
        forward_result=args.col_forward_result or None,
        sharpe=args.col_sharpe or None,
        recovery=args.col_recovery or None,
        equity_dd=args.col_dd or None,
        trades=args.col_trades or None,
        profit=args.col_profit or None,
    )


def _validate_job_config_from_args(
    args: argparse.Namespace,
    *,
    terminal: Path,
    install_dir: Path,
    data_dir: Path,
    work_dir: Path,
    set_dir: Path,
    set_index: dict[str, Path],
    xml_path: Path,
    best_dir: Path,
    reset_best_dir: bool,
    append_summary: bool,
    fallback_symbol: str = "",
    fallback_timeframe: str = "",
    db_reporter: Any = None,
) -> ValidateJobConfig:
    return ValidateJobConfig(
        terminal=terminal,
        install_dir=install_dir,
        data_dir=data_dir,
        work_dir=work_dir,
        expert=args.expert,
        set_dir=set_dir,
        set_index=set_index,
        xml_path=xml_path,
        best_dir=best_dir,
        top_n=args.validate_top_n_per_symbol,
        deposit=args.deposit,
        currency=args.currency,
        leverage=args.leverage,
        login=args.login,
        portable=args.portable,
        backtest_timeout_seconds=args.backtest_timeout_seconds,
        reset_best_dir=reset_best_dir,
        append_summary=append_summary,
        selection_thresholds=_selection_thresholds_from_args(args),
        validation_thresholds=_validation_thresholds_from_args(args),
        column_overrides=_column_overrides_from_args(args),
        fallback_from_date=args.from_date or "",
        fallback_to_date=args.to_date or "",
        fallback_symbol=fallback_symbol,
        fallback_timeframe=fallback_timeframe,
        verbose=args.verbose,
        allow_zero_metrics=args.allow_zero_metrics,
        risk_scaling=_risk_scaling_config_from_args(args),
        db_reporter=db_reporter if db_reporter is not None else NoopReporter(),
    )


def run_validate_only(args: argparse.Namespace) -> int:
    terminal = Path(args.terminal).expanduser().resolve()
    ensure_exists(terminal, "MT5 terminal")
    install_dir = terminal.parent
    data_dir = resolve_mt5_data_dir(
        terminal=terminal,
        portable=args.portable,
        mt5_data=args.mt5_data or None,
    )
    work_dir = Path(args.work_dir).expanduser().resolve()
    reports_dir = (work_dir / args.reports_dir).resolve()
    if not reports_dir.is_dir():
        raise FileNotFoundError(f"Reports directory not found: {reports_dir}")

    set_dir = (
        Path(args.validate_set_dir).expanduser().resolve()
        if args.validate_set_dir.strip()
        else resolve_set_dir(required=True)
    )
    if not set_dir.is_dir():
        raise FileNotFoundError(f"Set directory not found: {set_dir}")

    set_index = discover_set_files(set_dir)
    if not set_index:
        raise FileNotFoundError(f"No .set files found under {set_dir}")

    best_dir = (
        Path(args.best_dir).expanduser().resolve()
        if args.best_dir
        else DEFAULT_BEST_DIR
    )

    all_xml_paths = optimization_xml_paths(reports_dir)
    if not all_xml_paths:
        raise ValueError(f"No optimization XML reports found in {reports_dir}")

    xml_paths = filter_optimization_xml_paths(
        all_xml_paths,
        symbols=args.symbols,
        timeframes=args.timeframes,
    )
    if not xml_paths:
        raise ValueError(
            f"No optimization XML reports matched --symbols {args.symbols} "
            f"and --timeframes {args.timeframes} in {reports_dir} "
            f"({len(all_xml_paths)} total report(s))"
        )

    if len(xml_paths) < len(all_xml_paths):
        print(
            f"Validate-only: {len(xml_paths)}/{len(all_xml_paths)} report(s) "
            f"for symbols={args.symbols} timeframes={args.timeframes} in {reports_dir}"
        )
    else:
        print(f"Validate-only: {len(xml_paths)} report(s) in {reports_dir}")
    best_dir_initialized = (best_dir / "best_summary.csv").is_file()
    total_survivors = 0
    timings_reporter = (
        TimingsCsvReporter(NoopReporter(), Path(args.timings_csv)) if args.timings_csv else None
    )

    for job_index, xml_path in enumerate(xml_paths, start=1):
        report_path = base_report_path(xml_path)
        if incomplete_forward_reports(report_path, forward_mode=args.forward_mode):
            print(
                f"Skipping validation for {xml_path.name}: missing .forward.xml "
                "(re-run optimization first)"
            )
            continue
        span = (
            JobWorkloadSpan(
                timings_reporter, job_index=job_index, context_key=None, clock=time.monotonic
            )
            if timings_reporter is not None
            else None
        )
        if span is not None:
            span.begin()
            span.phase("validating")
        try:
            validate_xml = back_xml_path(xml_path)
            rows = validate_job(_validate_job_config_from_args(
                args,
                terminal=terminal,
                install_dir=install_dir,
                data_dir=data_dir,
                work_dir=work_dir,
                set_dir=set_dir,
                set_index=set_index,
                xml_path=validate_xml,
                best_dir=best_dir,
                reset_best_dir=not best_dir_initialized,
                append_summary=best_dir_initialized,
            ))
            if span is not None:
                span.finish("succeeded")
        except FileNotFoundError as exc:
            print(f"Skipping validation for {xml_path.name}: {exc}")
            continue
        finally:
            if span is not None:
                span.close()
        survivors = sum(1 for r in rows if r.get("keep"))
        total_survivors += survivors
        print(f"Validated {validate_xml.stem}: selected={len(rows)} survivors={survivors}")
        best_dir_initialized = True

    print(f"Finished validate-only. Total survivors={total_survivors} Best folder: {best_dir}")
    return 0


def add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--terminal",
        default=default_terminal_arg(),
        help="Full path to terminal64.exe (or set MT5_TERMINAL)",
    )
    p.add_argument(
        "--expert",
        default=os.environ.get("MT5_EXPERT", "").strip(),
        help=r"EA filename inside MQL5\Experts (e.g. MyEA.ex5). Or set MT5_EXPERT.",
    )
    p.add_argument("--deposit", default="100000")
    p.add_argument("--currency", default="USD")
    p.add_argument("--leverage", default="1:33")
    p.add_argument("--portable", action="store_true")
    p.add_argument(
        "--mt5-data",
        default="",
        help="MT5 data directory (auto-detected when omitted)",
    )
    p.add_argument("--reports-dir", default="reports")
    p.add_argument("--work-dir", default=".", help="Folder for generated files/logs")
    p.add_argument("--best-dir", default="", help=f"Defaults to {DEFAULT_BEST_DIR}")
    p.add_argument(
        "--validate-set-dir",
        default="",
        help="Directory of MT5 .set parameter grids (or set MT5_SET_DIR)",
    )
    p.add_argument(
        "--validate-top-n-per-symbol",
        type=int,
        default=DEFAULT_VALIDATE_TOP_N_PER_SYMBOL,
        help=(
            "Top optimization passes per symbol to backtest, and max survivors "
            f"kept after validation ranking (default: {DEFAULT_VALIDATE_TOP_N_PER_SYMBOL})"
        ),
    )
    p.add_argument(
        "--backtest-timeout-seconds",
        type=float,
        default=DEFAULT_BACKTEST_TIMEOUT_SEC,
        help="Max seconds per validation backtest (default: 1800)",
    )
    p.add_argument(
        "--min-sharpe",
        default=str(DEFAULT_MIN_SHARPE),
        help=f"Min Sharpe (>=) for back, forward, and real-ticks validation (default: {DEFAULT_MIN_SHARPE})",
    )
    p.add_argument(
        "--min-forward-result",
        default=str(DEFAULT_MIN_FORWARD_RESULT),
        help="Min forward Custom/Result (>=; default: 3)",
    )
    p.add_argument(
        "--min-back-result",
        default=str(DEFAULT_MIN_BACK_RESULT),
        help="Min optimization Custom/Result (>=; default: 6)",
    )
    p.add_argument(
        "--min-validation-calmar",
        default=str(DEFAULT_MIN_VALIDATION_CALMAR),
        help="Min Calmar on real ticks (default: 1)",
    )
    p.add_argument(
        "--max-holding-days",
        type=float,
        default=DEFAULT_MAX_HOLDING_DAYS,
        help=(
            "Max FIFO trade holding period in calendar days on real ticks "
            f"(default: {DEFAULT_MAX_HOLDING_DAYS})"
        ),
    )
    p.add_argument(
        "--max-equity-dd",
        type=float,
        default=DEFAULT_MAX_EQUITY_DD,
        help=(
            "Max equity DD %% on real ticks after RISK scaling "
            f"(default: {DEFAULT_MAX_EQUITY_DD}; dashboard uses target × 1.12)"
        ),
    )
    p.add_argument(
        "--no-risk-scaling",
        action="store_true",
        help="Disable post-validation RISK scaling to target equity DD",
    )
    p.add_argument(
        "--target-equity-dd",
        type=float,
        default=DEFAULT_TARGET_EQUITY_DD,
        help="Linear RISK scaling target equity DD %% (default: 15; scaled_RISK = RISK * target / baseline_DD)",
    )
    p.add_argument(
        "--min-scaled-risk",
        type=float,
        default=DEFAULT_MIN_SCALED_RISK,
        help=(
            "Clamp scaled RISK to this floor when linear scaling yields a lower "
            f"value (default: {DEFAULT_MIN_SCALED_RISK}; does not reject)"
        ),
    )
    p.add_argument("--col-pass", default="", help="Override Pass column name")
    p.add_argument("--col-custom", default="", help="Override Custom column name")
    p.add_argument("--col-result", default="", help="Override Result column name")
    p.add_argument("--col-back-result", default="", help="Override Back Result column name")
    p.add_argument("--col-forward-result", default="", help="Override Forward Result column name")
    p.add_argument("--col-sharpe", default="", help="Override Sharpe column name")
    p.add_argument("--col-recovery", default="", help="Override Recovery column name")
    p.add_argument("--col-dd", default="", help="Override Equity DD column name")
    p.add_argument("--col-trades", default="", help="Override Trades column name")
    p.add_argument("--col-profit", default="", help="Override Profit column name")
    p.add_argument("--verbose", action="store_true", help="Print mapping, samples, filter stats")
    p.add_argument(
        "--allow-zero-metrics",
        action="store_true",
        help="Treat missing validation metrics as 0 instead of empty",
    )


def _apply_derived_args(args: argparse.Namespace) -> None:
    if getattr(args, "complete_opt", False):
        args.optimization = COMPLETE_OPTIMIZATION_MODE
        args.model = COMPLETE_OPTIMIZATION_MODEL


def main() -> int:
    load_repo_env()
    p = argparse.ArgumentParser(description="Batch-run MT5 optimizations with per-job validation")
    add_common_args(p)

    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--validate-only",
        action="store_true",
        help="Skip optimization; validate reports in reports/ (honors --symbols and --timeframes)",
    )
    mode.add_argument(
        "--no-validate",
        action="store_true",
        help="Run optimizations only, without per-job validation",
    )
    p.add_argument(
        "--no-robustness-check",
        action="store_true",
        help="After validate, skip auto top-5 Robustness Check stress",
    )

    default_symbols = [
        "EURUSD", "GBPUSD", "USDCAD", "AUDUSD", "NZDUSD", "USDJPY", "USDCHF",
        "EURGBP", "EURCAD", "EURAUD", "EURNZD", "EURJPY", "EURCHF",
        "GBPCAD", "GBPAUD", "GBPNZD", "GBPJPY", "GBPCHF",
        "AUDCAD", "NZDCAD", "CADJPY", "CADCHF",
        "AUDNZD", "AUDJPY", "AUDCHF", "NZDJPY", "NZDCHF", "CHFJPY",
        "BTCUSD", "XAUUSD", "XAGUSD", "US500", "US500.cash", "SP500",
    ]
    default_timeframes = ["M5", "M15", "H1", "H4"]
    p.add_argument("--symbols", nargs="+", default=default_symbols)
    p.add_argument("--timeframes", nargs="+", default=default_timeframes)
    p.add_argument("--param-files", nargs="+", default=None)
    p.add_argument(
        "--timings-csv",
        default="",
        help="Append per-job phase timings (job_index,phase,status,elapsed_ms,recorded_at_utc) to this CSV",
    )
    p.add_argument(
        "--strategies",
        nargs="+",
        default=None,
        help="Restrict to strategy folder names under --validate-set-dir (default: all discovered)",
    )
    p.add_argument("--from-date", help="YYYY.MM.DD (required unless --validate-only)")
    p.add_argument("--to-date", help="YYYY.MM.DD (required unless --validate-only)")
    p.add_argument("--optimization", default=DEFAULT_OPTIMIZATION_MODE, choices=["0", "1", "2", "3"])
    p.add_argument("--criterion", default="6")
    p.add_argument("--model", default=DEFAULT_OPTIMIZATION_MODEL, choices=["0", "1", "2", "3", "4"])
    p.add_argument(
        "--complete-opt",
        action="store_true",
        help="Use complete optimization on every tick real ticks (Optimization=1, Model=4)",
    )
    p.add_argument("--execution-mode", default="-1")
    p.add_argument("--forward-mode", default="2", choices=["0", "1", "2", "3", "4"])
    p.add_argument("--forward-date", default="")
    p.add_argument("--use-local", default="1", choices=["0", "1"])
    p.add_argument("--use-remote", default="0", choices=["0", "1"])
    p.add_argument("--replace-report", default="1", choices=["0", "1"])
    p.add_argument("--shutdown-terminal", default="1", choices=["0", "1"])
    p.add_argument("--visual", default="0", choices=["0", "1"])
    p.add_argument(
        "--login",
        default=resolve_tester_login(),
        help="MT5 account for [Tester] Login= (default: MT5_LOGIN). Empty omits the key.",
    )
    p.add_argument("--port", default="")
    p.add_argument("--config-dir", default="generated_configs")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--delay-seconds", type=float, default=2.0)
    p.add_argument("--timeout-minutes", type=float, default=0.0)
    args = p.parse_args()
    _apply_derived_args(args)

    if not args.expert.strip():
        raise ValueError("--expert or MT5_EXPERT is required")

    if args.validate_only:
        return run_validate_only(args)

    if not args.from_date or not args.to_date:
        raise ValueError("--from-date and --to-date are required unless --validate-only")
    if args.forward_mode == "4" and not args.forward_date.strip():
        raise ValueError("--forward-date is required when --forward-mode=4")

    auto_validate = not args.no_validate
    terminal = Path(args.terminal).expanduser().resolve()
    ensure_exists(terminal, "MT5 terminal")

    work_dir = Path(args.work_dir).expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    config_dir = work_dir / args.config_dir
    reports_dir = work_dir / args.reports_dir
    config_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    install_dir = terminal.parent
    data_dir = resolve_mt5_data_dir(
        terminal=terminal,
        portable=args.portable,
        mt5_data=args.mt5_data or None,
    )
    tester_profiles_dir = data_dir / "MQL5" / "Profiles" / "Tester"
    tester_profiles_dir.mkdir(parents=True, exist_ok=True)

    set_dir = (
        Path(args.validate_set_dir).expanduser().resolve()
        if args.validate_set_dir.strip()
        else resolve_set_dir(required=True)
    )
    if auto_validate and not set_dir.is_dir():
        raise FileNotFoundError(f"Set directory not found: {set_dir}")

    if not args.param_files:
        args.param_files = default_param_file_paths(set_dir)
    if not args.param_files:
        raise FileNotFoundError(f"No .set files found under {set_dir}")

    if args.strategies:
        allowed = {s.strip() for s in args.strategies}
        known = set(discover_strategies(set_dir))
        unknown = allowed - known
        if unknown:
            raise ValueError(
                f"Unknown strategies: {sorted(unknown)}. "
                f"Discovered under {set_dir}: {sorted(known)}"
            )

    best_dir = (
        Path(args.best_dir).expanduser().resolve()
        if args.best_dir
        else DEFAULT_BEST_DIR
    )

    normalized_param_files, set_index = stage_param_files(
        filter_paths_by_strategies(args.param_files, args.strategies, set_dir=set_dir)
        if args.strategies
        else args.param_files,
        set_dir=set_dir,
        tester_profiles_dir=tester_profiles_dir,
    )
    if not set_index:
        set_index = discover_set_files(set_dir)

    chart_tfs = discover_chart_tfs(set_dir)
    for tf in args.timeframes:
        tf_key = tf.upper()
        if tf_key not in VALID_PERIODS:
            raise ValueError(f"Unsupported timeframe: {tf}. Allowed: {sorted(VALID_PERIODS)}")
        if chart_tfs and tf_key not in chart_tfs:
            raise ValueError(
            f"No .set files for chart timeframe {tf_key}. "
                f"Available under {set_dir}: {sorted(chart_tfs)}"
            )

    param_files_by_timeframe = {
        tf.upper(): param_files_for_timeframe(tf, normalized_param_files)
        for tf in args.timeframes
    }
    missing_tf_sets = [
        tf for tf, files in param_files_by_timeframe.items() if not files
    ]
    if missing_tf_sets:
        raise ValueError(
            f"No staged set files for timeframe(s) {missing_tf_sets}. "
            f"Check --param-files against --timeframes "
            f"(nested layout uses <Strategy>_<TF>_*.set flat names)."
        )
    jobs = build_jobs(
        args.symbols,
        args.timeframes,
        param_files_by_timeframe,
        config_dir,
        reports_dir,
        runs_per_set_file=DEFAULT_RUNS_PER_SET_FILE,
    )
    if not jobs:
        raise ValueError(
            "No optimization jobs generated. Check --symbols, --timeframes, and --param-files."
        )
    if DEFAULT_RUNS_PER_SET_FILE > 1:
        print(
            f"Scheduled {len(jobs)} jobs "
            f"({DEFAULT_RUNS_PER_SET_FILE} runs per set file; each validated independently)"
        )
    run_log_path = work_dir / "mt5_batch_runs.csv"

    if not run_log_path.exists():
        with run_log_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(asdict(jobs[0]).keys()))
            writer.writeheader()

    batch_started = time.time()
    completed_count = 0
    # Prior validation output means append/keep Best; do not wipe on first post-resume validate.
    best_dir_initialized = (best_dir / "best_summary.csv").is_file()

    db_reporter = create_reporter()
    if args.timings_csv:
        db_reporter = TimingsCsvReporter(db_reporter, Path(args.timings_csv))
    db_reporter.run_started(
        total_jobs=len(jobs),
        from_date=args.from_date,
        to_date=args.to_date,
        symbols=list(args.symbols),
        timeframes=[tf.upper() for tf in args.timeframes],
        resume=bool(args.resume),
    )
    workload_context_by_index = _publish_batch_workload(
        db_reporter,
        jobs=jobs,
        set_index=set_index,
        args=args,
        auto_validate=auto_validate,
    )

    try:
        exit_code = _run_batch_jobs(
            args=args,
            jobs=jobs,
            terminal=terminal,
            install_dir=install_dir,
            data_dir=data_dir,
            work_dir=work_dir,
            set_dir=set_dir,
            set_index=set_index,
            best_dir=best_dir,
            auto_validate=auto_validate,
            run_log_path=run_log_path,
            batch_started=batch_started,
            best_dir_initialized=best_dir_initialized,
            db_reporter=db_reporter,
            workload_context_by_index=workload_context_by_index,
        )
    except Exception as exc:
        db_reporter.run_failed(str(exc))
        raise
    else:
        db_reporter.run_completed(status="completed" if exit_code == 0 else "failed")
    finally:
        db_reporter.close()

    return exit_code


def _publish_batch_workload(
    db_reporter: Any,
    *,
    jobs: list[Job],
    set_index: dict[str, Path],
    args: argparse.Namespace,
    auto_validate: bool,
) -> dict[int, str | None]:
    """Publish the actual job list. Reporting failure leaves the batch unchanged."""
    broker_id = os.environ.get("POSITIONRELAY_WORKLOAD_BROKER_ID", "").strip() or None
    contexts: dict[int, str | None] = {}
    descriptors: list[dict[str, Any]] = []
    try:
        for job in jobs:
            set_path = set_index.get(job.param_file)
            set_sha = sha256_file(set_path) if set_path is not None else None
            context_key = build_job_workload_context(
                broker_id=broker_id,
                symbol=job.symbol,
                timeframe=job.timeframe,
                set_sha256=set_sha,
                expert=str(args.expert),
                from_date=str(args.from_date),
                to_date=str(args.to_date),
                model=str(args.model),
                optimization=str(args.optimization),
                currency=str(args.currency),
                deposit=str(args.deposit),
                drawdown_target=str(args.target_equity_dd),
                auto_validation=auto_validate,
                robustness_check=not bool(getattr(args, "no_robustness_check", False)),
                delay_seconds=float(args.delay_seconds),
            )
            contexts[job.index] = context_key
            descriptor = workload_job_descriptor(
                index=job.index,
                symbol=job.symbol,
                timeframe=job.timeframe,
                param_file=job.param_file,
                context_key=context_key,
            )
            if descriptor is None:
                print(
                    "  WARNING: workload manifest skipped; a job descriptor is not reportable",
                    file=sys.stderr,
                )
                return contexts
            descriptors.append(descriptor)
        publish = getattr(db_reporter, "publish_workload_manifest", None)
        if callable(publish):
            publish(descriptors)
    except Exception as exc:  # noqa: BLE001 — manifest failure must not abort MT5
        print(f"  WARNING: workload manifest failed: {exc}", file=sys.stderr)
    return contexts


def _run_batch_jobs(
    *,
    args: argparse.Namespace,
    jobs: list[Job],
    terminal: Path,
    install_dir: Path,
    data_dir: Path,
    work_dir: Path,
    set_dir: Path,
    set_index: dict[str, Path],
    best_dir: Path,
    auto_validate: bool,
    run_log_path: Path,
    batch_started: float,
    best_dir_initialized: bool,
    db_reporter: Any | None,
    workload_context_by_index: dict[int, str | None] | None = None,
) -> int:
    completed_count = 0
    stress_failures = 0
    batch_failures = 0
    best_initialized = best_dir_initialized

    for job in jobs:
        span = JobWorkloadSpan(
            db_reporter,
            job_index=job.index,
            context_key=(workload_context_by_index or {}).get(job.index),
            clock=time.monotonic,
        )
        workload_status = "failed"
        robustness_infrastructure_failure = False
        try:
            span.begin()
            report_xml = Path(job.report_path + ".xml")
            report_htm = Path(job.report_path + ".htm")
            report_forward_xml = Path(job.report_path + ".forward.xml")
            report_forward_htm = Path(job.report_path + ".forward.htm")
            if args.resume and optimization_reports_complete(
                report_xml,
                report_forward_xml,
                forward_mode=args.forward_mode,
            ):
                job.status = "skipped_existing"
                completed_count += 1
                elapsed_batch = time.time() - batch_started
                avg_job_sec = elapsed_batch / completed_count if completed_count else None
                remaining_jobs = len(jobs) - completed_count
                eta_sec = (avg_job_sec * remaining_jobs) if avg_job_sec is not None else None
                pct = (completed_count / len(jobs)) * 100 if jobs else 0.0
                progress = render_progress(completed_count, len(jobs))
                with run_log_path.open("a", newline="", encoding="utf-8") as f:
                    csv.DictWriter(f, fieldnames=list(asdict(job).keys())).writerow(asdict(job))
                print(f"[{job.index}/{len(jobs)}] skip {job.symbol} {job.timeframe} {job.param_file} (existing report)")
                print(f"    {progress} {pct:5.1f}% | completed {completed_count}/{len(jobs)} | avg/job {format_seconds(avg_job_sec)} | ETA {format_seconds(eta_sec)}")
                db_reporter.job_completed(
                    job_index=job.index,
                    total_jobs=len(jobs),
                    symbol=job.symbol,
                    timeframe=job.timeframe,
                    param_file=job.param_file,
                    report_stem=job.report_stem,
                    status=job.status,
                )
                workload_status = "skipped"
                span.finish("skipped")
                continue

            deleted_partial = delete_incomplete_forward_reports(
                job.report_path,
                forward_mode=args.forward_mode,
            )
            if deleted_partial:
                names = ", ".join(p.name for p in deleted_partial)
                print(
                    f"[{job.index}/{len(jobs)}] deleted incomplete report(s) "
                    f"(missing .forward.xml): {names}"
                )
            if incomplete_forward_reports(job.report_path, forward_mode=args.forward_mode):
                job.status = "incomplete_forward"
                job.error = (
                    "Incomplete forward report remains after cleanup; "
                    "close locked files and re-run"
                )
                batch_failures += 1
                with run_log_path.open("a", newline="", encoding="utf-8") as f:
                    csv.DictWriter(f, fieldnames=list(asdict(job).keys())).writerow(asdict(job))
                completed_count += 1
                print(f"[{job.index}/{len(jobs)}] {job.status}: {job.error}")
                db_reporter.job_completed(
                    job_index=job.index,
                    total_jobs=len(jobs),
                    symbol=job.symbol,
                    timeframe=job.timeframe,
                    param_file=job.param_file,
                    report_stem=job.report_stem,
                    status=job.status,
                    error=job.error or "",
                )
                span.phase("waiting")
                time.sleep(args.delay_seconds)
                span.finish("failed")
                continue

            ini_cfg = {
                "Expert": args.expert,
                "ExpertParameters": job.param_file,
                "Symbol": job.symbol,
                "Period": job.timeframe,
                "Login": resolve_tester_login(args.login),
                "Model": args.model,
                "ExecutionMode": args.execution_mode,
                "Optimization": args.optimization,
                "OptimizationCriterion": args.criterion,
                "FromDate": args.from_date,
                "ToDate": args.to_date,
                "ForwardMode": args.forward_mode,
                "ForwardDate": args.forward_date,
                "Report": os.path.relpath(job.report_path, data_dir).replace("/", "\\"),
                "ReplaceReport": args.replace_report,
                "ShutdownTerminal": args.shutdown_terminal,
                "Deposit": args.deposit,
                "Currency": args.currency,
                "Leverage": args.leverage,
                "UseLocal": args.use_local,
                "UseRemote": args.use_remote,
                "UseCloud": "0",
                "Visual": args.visual,
                "Port": args.port,
            }
            ini_path = Path(job.ini_path)
            elapsed_batch = time.time() - batch_started
            avg_job_sec = (elapsed_batch / completed_count) if completed_count else None
            remaining_jobs = len(jobs) - completed_count
            eta_sec = (avg_job_sec * remaining_jobs) if avg_job_sec is not None else None
            pct = (completed_count / len(jobs)) * 100 if jobs else 0.0
            progress = render_progress(completed_count, len(jobs))
            print(f"[{job.index}/{len(jobs)}] start {job.symbol} {job.timeframe} {job.param_file}")
            print(f"    {progress} {pct:5.1f}% | completed {completed_count}/{len(jobs)} | avg/job {format_seconds(avg_job_sec)} | ETA {format_seconds(eta_sec)}")
            db_reporter.job_started(
                job_index=job.index,
                total_jobs=len(jobs),
                symbol=job.symbol,
                timeframe=job.timeframe,
                param_file=job.param_file,
                report_stem=job.report_stem,
            )
            span.phase("optimizing")
            if str(args.model) == "4":
                ensure_ticks(
                    terminal=terminal,
                    install_dir=install_dir,
                    data_dir=data_dir,
                    portable=bool(args.portable),
                    symbols=[job.symbol],
                    from_date=args.from_date,
                    to_date=args.to_date,
                )
            ensure_terminal_available()
            started = time.time()
            launch_ini_path = ini_path
            try:
                launch_ini_path = prepare_tester_ini(
                    ini_path, ini_cfg, common=resolve_tester_common_auth()
                )
                cmd = [str(terminal)]
                if args.portable:
                    cmd.append("/portable")
                cmd.append(f"/config:{launch_ini_path}")
                proc = start_terminal(cmd, cwd=install_dir)
                timeout = None if args.timeout_minutes <= 0 else args.timeout_minutes * 60.0
                proc.wait(timeout=timeout)
                job.exit_code = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
                force_kill_terminal64()
                job.exit_code = -9
                job.status = "timeout"
                job.error = f"Timed out after {args.timeout_minutes} minutes"
            finally:
                job.duration_sec = round(time.time() - started, 2)
                # ShutdownTerminal=1 exits terminal64 but often leaves metatester64
                # holding localhost:3000–3015; reap so the next job / pnpm can bind.
                try:
                    wait_for_terminal_exit(force_kill=True)
                finally:
                    cleanup_tester_ini(ini_path, launch_ini_path)

            if job.status != "timeout":
                report_exists = any(
                    p.exists()
                    for p in [report_xml, report_htm, report_forward_xml, report_forward_htm]
                )
                if incomplete_forward_reports(
                    job.report_path,
                    forward_mode=args.forward_mode,
                ):
                    job.status = "incomplete_forward"
                    job.error = (
                        "Back report present but .forward.xml missing; skipping validation"
                    )
                    batch_failures += 1
                elif proc.returncode == 0 and report_exists:
                    job.status = "done"
                elif report_exists:
                    job.status = "done_with_nonzero_exit"
                    job.error = f"MT5 exit code {proc.returncode}"
                else:
                    job.status = "failed"
                    job.error = f"No report generated; MT5 exit code {proc.returncode}"

            with run_log_path.open("a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=list(asdict(job).keys())).writerow(asdict(job))

            completed_count += 1
            elapsed_batch = time.time() - batch_started
            avg_job_sec = elapsed_batch / completed_count if completed_count else None
            remaining_jobs = len(jobs) - completed_count
            eta_sec = (avg_job_sec * remaining_jobs) if avg_job_sec is not None else None
            pct = (completed_count / len(jobs)) * 100 if jobs else 0.0
            progress = render_progress(completed_count, len(jobs))
            print(f"[{job.index}/{len(jobs)}] {job.status} in {job.duration_sec:.2f}s")
            print(f"    {progress} {pct:5.1f}% | completed {completed_count}/{len(jobs)} | avg/job {format_seconds(avg_job_sec)} | remaining {remaining_jobs} | ETA {format_seconds(eta_sec)}")
            db_reporter.job_completed(
                job_index=job.index,
                total_jobs=len(jobs),
                symbol=job.symbol,
                timeframe=job.timeframe,
                param_file=job.param_file,
                report_stem=job.report_stem,
                status=job.status,
                error=job.error or "",
            )

            if auto_validate and job.status in ("done", "done_with_nonzero_exit"):
                span.phase("validating")
                try:
                    opt_xml = resolve_optimization_xml(job.report_path)
                except FileNotFoundError as exc:
                    print(f"ERROR: {exc}", file=sys.stderr)
                    span.finish("failed")
                    return 1
                try:
                    rows = validate_job(_validate_job_config_from_args(
                        args,
                        terminal=terminal,
                        install_dir=install_dir,
                        data_dir=data_dir,
                        work_dir=work_dir,
                        set_dir=set_dir,
                        set_index=set_index,
                        xml_path=opt_xml,
                        best_dir=best_dir,
                        reset_best_dir=not best_initialized,
                        append_summary=best_initialized,
                        fallback_symbol=job.symbol,
                        fallback_timeframe=job.timeframe,
                        db_reporter=db_reporter,
                    ))
                except FileNotFoundError as exc:
                    print(f"  Skipping validation: {exc}")
                    batch_failures += 1
                    span.phase("waiting")
                    time.sleep(args.delay_seconds)
                    span.finish("failed")
                    continue
                except Exception as exc:
                    print(f"ERROR: validation failed for {job.report_stem}: {exc}", file=sys.stderr)
                    span.finish("failed")
                    return 1
                survivors = sum(1 for r in rows if r.get("keep"))
                print(f"Validated {job.report_stem}: selected={len(rows)} survivors={survivors}")
                best_initialized = True
                if survivors > 0 and not getattr(args, "no_robustness_check", False):
                    try:
                        span.phase("robustness_check")
                        from mt5_robustness_check import stress_auto_top_survivors

                        timeout = (
                            0.0
                            if args.timeout_minutes <= 0
                            else args.timeout_minutes * 60.0
                        )
                        stress_results = stress_auto_top_survivors(
                            rows=rows,
                            from_date=args.from_date,
                            to_date=args.to_date,
                            expert=args.expert,
                            best_dir=best_dir,
                            work_dir=work_dir,
                            terminal=terminal,
                            install_dir=install_dir,
                            data_dir=data_dir,
                            deposit=args.deposit,
                            currency=args.currency,
                            leverage=args.leverage,
                            portable=args.portable,
                            timeout_seconds=timeout,
                            db_reporter=db_reporter,
                        )
                        stress_failures += sum(1 for gate in stress_results if not gate.passed)
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"ERROR: robustness check failed for {job.report_stem}: {exc}",
                            file=sys.stderr,
                        )
                        # Survivors already validated — continue batch, fail at end.
                        robustness_infrastructure_failure = True
                        stress_failures += 1

            if job.status in ("failed", "timeout", "incomplete_forward") or robustness_infrastructure_failure:
                workload_status = "failed"
            else:
                workload_status = "succeeded"
            span.phase("waiting")
            time.sleep(args.delay_seconds)
            span.finish(workload_status)
        except Exception:
            span.finish("failed")
            raise
        finally:
            span.close()

    total_elapsed = time.time() - batch_started
    print(f"Finished {len(jobs)} jobs in {format_seconds(total_elapsed)}. Log: {run_log_path}")
    if stress_failures or batch_failures:
        if batch_failures:
            print(
                f"ERROR: batch recorded {batch_failures} incomplete/skipped validation failure(s)",
                file=sys.stderr,
            )
        if stress_failures:
            print(
                f"ERROR: robustness check failed for {stress_failures} survivor(s)/job(s)",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
