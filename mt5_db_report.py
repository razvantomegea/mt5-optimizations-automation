"""Push MT5 optimization progress and results via PositionRelay API."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sys
import uuid
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from mt5_equity_metrics import attach_equity_to_deal_events, parse_deal_events
from mt5_opt_report import parse_optional_int, read_report_text, worksheet_rows
from mt5_portfolio_merge import (
    resolve_deal_equity_series,
    resolve_initial_deposit,
)
from mt5_position_relay_api import PositionRelayOptimizerApi, resolve_optimization_run_id
from mt5_stable_result_id import stable_result_id


def _json_default(value: Any) -> Any:
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value)!r} is not JSON serializable")


def _stringify_params(params: dict[str, Any] | None) -> dict[str, str] | None:
    if not params:
        return None
    return {str(key): str(val) for key, val in params.items()}


def extract_full_report_metrics(report_path: Path) -> dict[str, Any]:
    """Parse every labelled stat from an MT5 backtest report (HTML or XML)."""
    if report_path.suffix.lower() == ".xml":
        title, headers, records = worksheet_rows(report_path)
        return {
            "format": "xml",
            "title": title,
            "headers": headers,
            "records": records[:1] if records else [],
        }

    text = read_report_text(report_path)
    metrics: dict[str, str] = {}
    # Do not cross </tr>: an empty Inputs <b></b> would otherwise steal the
    # next row's value (Company) and drop the Company key entirely.
    for match in re.finditer(
        r">([^<:]+):</td>\s*<td[^>]*>(?:(?!</tr>).)*?<b>([^<]+)</b>",
        text,
        re.S | re.I,
    ):
        label = re.sub(r"\s+", " ", match.group(1)).strip()
        metrics[label] = match.group(2).replace("\xa0", " ").strip()
    return {"format": "html", "metrics": metrics}


def extract_equity_curve(report_path: Path) -> list[dict[str, Any]]:
    if report_path.suffix.lower() == ".xml":
        return []

    initial_deposit = resolve_initial_deposit(report_path, {}, context=str(report_path))
    events = parse_deal_events(report_path, initial_deposit=initial_deposit)
    if events:
        equity_series = resolve_deal_equity_series(
            report_path,
            initial_deposit=initial_deposit,
        )
        events_with_equity = attach_equity_to_deal_events(events, equity_series)
        return [
            {
                "time": event.time.isoformat(),
                "balance": event.balance_after,
                **({"equity": equity} if equity is not None else {}),
            }
            for event, equity in events_with_equity
        ]

    from mt5_equity_metrics import parse_balance_rows

    times, balances = parse_balance_rows(report_path)
    return [
        {"time": ts.isoformat(), "balance": balance}
        for ts, balance in zip(times, balances, strict=False)
    ]


WORKLOAD_TIMING_REVISION = "workload-v1"
WORKLOAD_ATTEMPT_ENV = "POSITIONRELAY_WORKLOAD_ATTEMPT_ID"
WORKLOAD_BROKER_ENV = "POSITIONRELAY_WORKLOAD_BROKER_ID"
_WORKLOAD_MAX_ELAPSED_MS = 365 * 24 * 60 * 60 * 1000
_MANIFEST_CHUNK = 100
_MANIFEST_JOB_CAP = 1_000_000

Clock = Callable[[], float]


def canonical_sha256(value: Any) -> str:
    """SHA256 of canonical JSON. Callers must pass only non-secret fields."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def workload_context_key(fields: dict[str, Any]) -> str:
    """Hash canonical workload inputs into a key for timing samples."""
    return canonical_sha256({"revision": WORKLOAD_TIMING_REVISION, **fields})


def sha256_file(path: Path) -> str | None:
    """Hash file contents in chunks and return no digest if reading fails."""
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def workload_attempt_id_from_env() -> str | None:
    """Read the workload attempt ID supplied by the worker."""
    raw = os.environ.get(WORKLOAD_ATTEMPT_ENV, "").strip()
    if not raw:
        return None
    try:
        uuid.UUID(raw)
    except ValueError:
        return None
    return raw


def workload_job_descriptor(
    *,
    index: int,
    symbol: str,
    timeframe: str,
    param_file: str,
    context_key: str | None,
) -> dict[str, Any] | None:
    """Safe manifest row. None means this batch cannot publish a complete list."""
    if not isinstance(index, int) or index < 1 or index > _MANIFEST_JOB_CAP:
        return None
    safe_symbol = symbol.strip()
    safe_timeframe = timeframe.strip()
    safe_param = Path(param_file).name.strip()
    if (
        not safe_symbol
        or len(safe_symbol) > 128
        or not safe_timeframe
        or len(safe_timeframe) > 32
        or not safe_param
        or len(safe_param) > 256
    ):
        return None
    if context_key is not None and not re.fullmatch(r"[0-9a-f]{64}", context_key):
        context_key = None
    return {
        "index": index,
        "symbol": safe_symbol,
        "timeframe": safe_timeframe,
        "paramFile": safe_param,
        "contextKey": context_key,
    }


def build_job_workload_context(
    *,
    broker_id: str | None,
    symbol: str,
    timeframe: str,
    set_sha256: str | None,
    expert: str,
    from_date: str,
    to_date: str,
    model: str,
    optimization: str,
    currency: str,
    deposit: str,
    drawdown_target: str,
    auto_validation: bool,
    robustness_check: bool,
    delay_seconds: float,
) -> str | None:
    """Null when any actual comparison input is missing. Never hashes secrets."""
    if (
        not broker_id
        or not broker_id.strip()
        or not set_sha256
        or not re.fullmatch(r"[0-9a-f]{64}", set_sha256)
        or not expert.strip()
        or not symbol.strip()
        or not timeframe.strip()
    ):
        return None
    return workload_context_key(
        {
            "kind": "job",
            "brokerId": broker_id.strip(),
            "symbol": symbol.strip(),
            "timeframe": timeframe.strip(),
            "setSha256": set_sha256,
            "expert": expert.strip(),
            "fromDate": from_date,
            "toDate": to_date,
            "model": str(model),
            "optimization": str(optimization),
            "currency": str(currency),
            "deposit": str(deposit),
            "drawdownTarget": str(drawdown_target),
            "autoValidation": bool(auto_validation),
            "robustnessCheck": bool(robustness_check),
            "delaySeconds": float(delay_seconds),
        }
    )


class JobWorkloadSpan:
    """One batch job envelope. Telemetry failures stay inside the span."""

    def __init__(
        self,
        reporter: Any,
        *,
        job_index: int,
        context_key: str | None,
        clock: Clock,
    ) -> None:
        self._reporter = reporter
        self._job_index = job_index
        self._context_key = context_key
        self._clock = clock
        self._started = clock()
        self._sequence = 0
        self._phase: str | None = None
        self._status = "failed"
        self._closed = False

    def begin(self) -> None:
        """Emit the initial running event for this job."""
        self._emit("running")

    def phase(self, phase: str) -> None:
        """Emit a running event when the job phase changes."""
        if self._closed:
            return
        self._phase = phase
        self._emit("running")

    def finish(self, status: str) -> None:
        """Record and emit the job's terminal status."""
        if self._closed:
            return
        self._status = status

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._emit(self._status)

    def _emit(self, status: str) -> None:
        """Send sequenced job progress with elapsed time and context."""
        self._sequence += 1
        elapsed_ms = int((self._clock() - self._started) * 1000)
        if elapsed_ms < 0:
            elapsed_ms = 0
        elif elapsed_ms > _WORKLOAD_MAX_ELAPSED_MS:
            elapsed_ms = _WORKLOAD_MAX_ELAPSED_MS
        report = getattr(self._reporter, "workload_progress", None)
        if not callable(report):
            return
        try:
            report(
                job_index=self._job_index,
                sequence=self._sequence,
                status=status,
                phase=self._phase,
                elapsed_ms=elapsed_ms,
                context_key=self._context_key,
            )
        except Exception as exc:  # noqa: BLE001 — telemetry must not change the job
            print(f"  WARNING: workload progress failed: {exc}", file=sys.stderr)


class NoopReporter:
    """Null object: every reporter call is a silent no-op."""

    def __getattr__(self, _name: str) -> Any:
        return lambda *args, **kwargs: None


class TimingsCsvReporter:
    """Appends each job phase change to a local CSV, then forwards to the wrapped reporter."""

    _HEADER = ("job_index", "phase", "status", "elapsed_ms", "recorded_at_utc")

    def __init__(self, inner: Any, path: Path) -> None:
        self._inner = inner
        self._path = path
        self._disabled = False

    def workload_progress(
        self,
        *,
        job_index: int,
        sequence: int,
        status: str,
        phase: str | None,
        elapsed_ms: int,
        context_key: str | None,
    ) -> None:
        try:
            if not self._disabled:
                self._append(
                    (
                        job_index,
                        phase or "",
                        status,
                        elapsed_ms,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    )
                )
        except OSError as exc:
            self._disabled = True
            print(f"WARNING: timings CSV disabled: {exc}", file=sys.stderr)
        finally:
            self._forward(
                job_index=job_index,
                sequence=sequence,
                status=status,
                phase=phase,
                elapsed_ms=elapsed_ms,
                context_key=context_key,
            )

    def _forward(self, **kwargs: Any) -> None:
        report = getattr(self._inner, "workload_progress", None)
        if callable(report):
            report(**kwargs)

    def _append(self, row: tuple[Any, ...]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not self._path.exists() or self._path.stat().st_size == 0
        with self._path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            if new_file:
                writer.writerow(self._HEADER)
            writer.writerow(row)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class OptimizationApiReporter:
    """Writes run progress and per-candidate results through PositionRelay API."""

    def __init__(self, *, run_id: str, api: PositionRelayOptimizerApi) -> None:
        self.run_id = run_id
        self._api = api
        self._job_index = 0
        self._report_stem = ""
        self._attempt_id = workload_attempt_id_from_env()
        self._manifest_sequence = 0
        self._manifest_chunks: list[dict[str, Any]] = []
        self._failed_chunk_offsets: set[int] = set()

    def _safe(self, event_type: str, payload: dict[str, Any]) -> None:
        try:
            self._api.post_run_event(self.run_id, event_type, payload)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001 - reporting must not crash run
            print(f"  WARNING: API {event_type} failed: {exc}", file=sys.stderr)

    def close(self) -> None:
        return None

    def run_started(
        self,
        *,
        total_jobs: int,
        from_date: str,
        to_date: str,
        symbols: list[str],
        timeframes: list[str],
        resume: bool,
    ) -> None:
        self._safe(
            "run_started",
            {
                "totalJobs": total_jobs,
                "fromDate": from_date,
                "toDate": to_date,
                "symbols": symbols,
                "timeframes": timeframes,
                "resume": resume,
            },
        )

    def job_started(
        self,
        *,
        job_index: int,
        total_jobs: int,
        symbol: str,
        timeframe: str,
        param_file: str,
        report_stem: str,
        phase: str = "optimizing",
    ) -> None:
        self._job_index = job_index
        self._report_stem = report_stem
        self._safe(
            "job_started",
            {
                "jobIndex": job_index,
                "totalJobs": total_jobs,
                "symbol": symbol,
                "timeframe": timeframe,
                "paramFile": param_file,
                "reportStem": report_stem,
                "phase": phase,
            },
        )

    def job_completed(
        self,
        *,
        job_index: int,
        total_jobs: int,
        symbol: str,
        timeframe: str,
        param_file: str,
        report_stem: str,
        status: str,
        error: str = "",
    ) -> None:
        self._job_index = job_index
        self._report_stem = report_stem
        self._safe(
            "job_completed",
            {
                "jobIndex": job_index,
                "totalJobs": total_jobs,
                "symbol": symbol,
                "timeframe": timeframe,
                "paramFile": param_file,
                "reportStem": report_stem,
                "status": status,
                "error": error,
            },
        )

    def validation_result(
        self,
        *,
        row: dict[str, Any],
        parameters: dict[str, Any] | None,
        real_report_path: Path | None,
    ) -> None:
        passed = bool(row.get("validation_pass"))
        reject_reason = str(row.get("reject_reason", "") or "")
        report_metrics: dict[str, Any] | None = None
        equity_curve: list[dict[str, Any]] | None = None
        should_persist_detail = (
            passed or reject_reason
        ) and real_report_path is not None and real_report_path.is_file()
        if should_persist_detail:
            try:
                report_metrics = extract_full_report_metrics(real_report_path)
                equity_curve = extract_equity_curve(real_report_path)
            except Exception as exc:
                print(f"  WARNING: report parse failed: {exc}", file=sys.stderr)

        self._safe(
            "validation_result",
            {
                "jobIndex": self._job_index,
                "reportStem": self._report_stem,
                "row": row,
                "parameters": _stringify_params(parameters),
                "reportMetrics": report_metrics,
                "equityCurve": equity_curve,
            },
        )

    def apply_robustness_check(self, *, row: dict[str, Any], gate: Any) -> None:
        """Patch dashboard result after Robustness Check (not validation_result upsert)."""
        pass_id = parse_optional_int(row.get("pass_id"))
        if pass_id is None:
            print(
                f"  WARNING: apply_robustness_check skipped: invalid pass_id={row.get('pass_id')!r}",
                file=sys.stderr,
            )
            return
        result_id = stable_result_id(
            run_id=self.run_id,
            job_index=self._job_index,
            pass_id=pass_id,
        )
        try:
            self._api.apply_robustness_check(
                result_id=result_id,
                passed=bool(gate.passed),
                reject_reason=gate.reject_reason or None,
                max_combo_dd_pct=gate.max_combo_dd_pct,
                combo_count=int(gate.combo_count),
                baseline_dd_pct=float(gate.baseline_dd_pct),
                ceiling_dd_pct=float(gate.ceiling_dd_pct),
            )
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"  WARNING: API apply_robustness_check failed: {exc}", file=sys.stderr)

    def run_completed(self, *, status: str = "completed", error: str = "") -> None:
        self._safe(
            "run_completed",
            {"status": status, "error": error},
        )

    def run_failed(self, error: str) -> None:
        self._safe("run_failed", {"error": error})

    def publish_workload_manifest(self, jobs: list[dict[str, Any]]) -> None:
        """Chunk the actual job list. A failed chunk is remembered for one later retry."""
        if not self._attempt_id:
            return
        total = len(jobs)
        if total > _MANIFEST_JOB_CAP:
            print(
                "  WARNING: workload manifest skipped; batch exceeds reporting capacity",
                file=sys.stderr,
            )
            return
        self._manifest_chunks = []
        self._failed_chunk_offsets = set()
        offsets = range(0, total, _MANIFEST_CHUNK) if total else range(1)
        for offset in offsets:
            chunk = jobs[offset : offset + _MANIFEST_CHUNK] if total else []
            self._manifest_sequence += 1
            payload = {
                "attemptId": self._attempt_id,
                "totalJobs": total,
                "offset": offset if total else 0,
                "sequence": self._manifest_sequence,
                "jobs": chunk,
            }
            self._manifest_chunks.append(payload)
            if not self._post_manifest(payload):
                self._failed_chunk_offsets.add(payload["offset"])
            if total == 0:
                break

    def workload_progress(
        self,
        *,
        job_index: int,
        sequence: int,
        status: str,
        phase: str | None,
        elapsed_ms: int,
        context_key: str | None,
    ) -> None:
        """Post job progress and recover from a missing manifest when possible."""
        if not self._attempt_id:
            return
        payload = {
            "attemptId": self._attempt_id,
            "index": job_index,
            "sequence": sequence,
            "status": status,
            "phase": phase,
            "elapsedMs": elapsed_ms,
            "contextKey": context_key,
        }
        try:
            retried: set[int] = set()
            self._retry_failed_chunks(retried)
            result = self._post_workload("workload_progress", payload)
            if result == "missing_manifest":
                self._resend_manifest_chunks(retried)
                self._post_workload("workload_progress", payload)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"  WARNING: API workload_progress failed: {exc}", file=sys.stderr)

    def _retry_failed_chunks(self, retried: set[int]) -> None:
        """Retry failed manifest offsets once per progress event."""
        for payload in self._manifest_chunks:
            offset = int(payload["offset"])
            if offset not in self._failed_chunk_offsets or offset in retried:
                continue
            retried.add(offset)
            if self._post_manifest(payload):
                self._failed_chunk_offsets.discard(offset)

    def _resend_manifest_chunks(self, retried: set[int]) -> None:
        """One extra send per chunk that was not already retried for this progress event."""
        for payload in self._manifest_chunks:
            offset = int(payload["offset"])
            if offset in retried:
                continue
            retried.add(offset)
            if self._post_manifest(payload):
                self._failed_chunk_offsets.discard(offset)
            else:
                self._failed_chunk_offsets.add(offset)

    def _post_manifest(self, payload: dict[str, Any]) -> bool:
        """Return whether the server accepted this manifest chunk."""
        return self._post_workload("workload_manifest", payload) == "ok"

    def _post_workload(self, event_type: str, payload: dict[str, Any]) -> str:
        """Classify workload post outcomes for the manifest recovery logic."""
        try:
            self._api.post_run_event(self.run_id, event_type, payload)
            return "ok"
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            if "Workload manifest missing" in text or (
                "HTTP 409" in text and "manifest" in text.lower()
            ):
                return "missing_manifest"
            print(f"  WARNING: API {event_type} failed: {exc}", file=sys.stderr)
            return "failed"


def create_reporter() -> OptimizationApiReporter | NoopReporter:
    run_id = resolve_optimization_run_id()
    user_id = os.environ.get("POSITIONRELAY_USER_ID", "").strip()
    if not run_id or not user_id:
        return NoopReporter()

    try:
        api = PositionRelayOptimizerApi.from_env()
        api.mark_worker_running(run_id)
        return OptimizationApiReporter(run_id=run_id, api=api)
    except SystemExit:
        return NoopReporter()
    except Exception as exc:  # noqa: BLE001
        print(f"  WARNING: optimizer API reporter disabled: {exc}", file=sys.stderr)
        return NoopReporter()
