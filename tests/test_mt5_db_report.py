"""Regression tests for MT5 HTML report metric extraction."""

from __future__ import annotations

from pathlib import Path

from mt5_db_report import TimingsCsvReporter, extract_full_report_metrics


def test_extract_company_when_inputs_row_has_empty_bold(tmp_path: Path) -> None:
    """MT5 Settings: Inputs has empty <b></b>, Company is the next row."""
    report = tmp_path / "report.htm"
    report.write_text(
        """
<html><body><table>
<tr align="right">
  <td nowrap colspan="3">Inputs:</td>
  <td nowrap colspan="10" align="left"><b></b></td>
</tr>
<tr align="right">
  <td nowrap colspan="3" >Company:</td>
  <td nowrap colspan="10" align="left"><b>Pepperstone EU Limited</b></td>
</tr>
<tr align="right">
  <td nowrap colspan="3" >Currency:</td>
  <td nowrap colspan="10" align="left"><b>EUR</b></td>
</tr>
</table></body></html>
""".strip(),
        encoding="utf-8",
    )
    metrics = extract_full_report_metrics(report)["metrics"]
    assert metrics.get("Company") == "Pepperstone EU Limited"
    assert metrics.get("Currency") == "EUR"
    assert metrics.get("Inputs") is None


class _Inner:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def workload_progress(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def job_started(self, **kwargs) -> str:
        return "started"


def _progress_kwargs(phase: str, elapsed_ms: int) -> dict:
    return {
        "job_index": 1,
        "sequence": 1,
        "status": "running",
        "phase": phase,
        "elapsed_ms": elapsed_ms,
        "context_key": None,
    }


def test_timings_csv_writes_header_and_rows_and_forwards(tmp_path: Path) -> None:
    inner = _Inner()
    path = tmp_path / "bench" / "run.csv"
    reporter = TimingsCsvReporter(inner, path)
    first = _progress_kwargs("optimizing", 0)
    second = _progress_kwargs("validating", 1500)

    reporter.workload_progress(**first)
    reporter.workload_progress(**second)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "job_index,phase,status,elapsed_ms,recorded_at_utc"
    assert [line.rsplit(",", 1)[0] for line in lines[1:]] == [
        "1,optimizing,running,0",
        "1,validating,running,1500",
    ]
    assert inner.calls == [first, second]


def test_timings_csv_unwritable_warns_once_and_still_forwards(tmp_path: Path, capsys) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    inner = _Inner()
    reporter = TimingsCsvReporter(inner, blocker / "run.csv")

    reporter.workload_progress(**_progress_kwargs("optimizing", 0))
    reporter.workload_progress(**_progress_kwargs("validating", 10))

    assert capsys.readouterr().err.count("WARNING: timings CSV disabled:") == 1
    assert len(inner.calls) == 2


def test_timings_csv_forwards_other_reporter_calls(tmp_path: Path) -> None:
    reporter = TimingsCsvReporter(_Inner(), tmp_path / "run.csv")
    assert reporter.job_started(job_index=1) == "started"
