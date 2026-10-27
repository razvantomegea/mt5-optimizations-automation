"""Tests for tick prefetch before Model=4 runs (no live MT5 required)."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mt5_tester_runtime import write_ini
from mt5_tick_prefetch import (
    PrefetchStatus,
    SymbolPrefetchResult,
    ensure_ticks,
    normalize_symbols,
    parse_prefetch_status,
    read_prefetch_status,
    reset_tick_prefetch_cache,
    tick_prefetch_enabled,
)


@pytest.fixture(autouse=True)
def _clear_prefetch_cache() -> None:
    reset_tick_prefetch_cache()
    yield
    reset_tick_prefetch_cache()


def test_write_ini_tester_only_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "tester.ini"
    write_ini(
        path,
        {
            "Expert": "TrendReversal.ex5",
            "Symbol": "EURUSD",
            "Period": "M15",
            "Model": "1",
            "Optimization": "2",
            "FromDate": "2014.01.01",
            "ToDate": "2026.01.01",
            "Report": "reports\\job",
            "ReplaceReport": "1",
            "ShutdownTerminal": "1",
            "Deposit": "10000",
            "Currency": "USD",
            "Leverage": "100",
            "UseLocal": "1",
            "UseRemote": "0",
            "UseCloud": "0",
            "Visual": "0",
        },
    )
    text = path.read_text(encoding="utf-8")
    assert text.startswith("[Tester]\n")
    assert "[StartUp]" not in text
    assert "Expert=TrendReversal.ex5" in text
    assert "ShutdownTerminal=1" in text


def test_write_ini_startup_only(tmp_path: Path) -> None:
    path = tmp_path / "prefetch.ini"
    write_ini(
        path,
        {},
        startup={
            "Script": "TickPrefetch",
            "ScriptParameters": "tick_prefetch.set",
            "Symbol": "EURUSD",
            "Period": "H1",
            "ShutdownTerminal": "1",
        },
    )
    text = path.read_text(encoding="utf-8")
    assert "[Tester]" not in text
    assert text.startswith("[StartUp]\n")
    assert "Script=TickPrefetch" in text
    assert "ScriptParameters=tick_prefetch.set" in text


def test_write_ini_tester_and_startup(tmp_path: Path) -> None:
    path = tmp_path / "both.ini"
    write_ini(
        path,
        {"Expert": "X.ex5", "Symbol": "EURUSD"},
        startup={"Script": "TickPrefetch", "Symbol": "EURUSD"},
    )
    text = path.read_text(encoding="utf-8")
    assert "[Tester]" in text
    assert "[StartUp]" in text
    assert text.index("[Tester]") < text.index("[StartUp]")


def test_parse_prefetch_status_ok() -> None:
    status = parse_prefetch_status(
        "\n".join(
            [
                "# tick_prefetch status",
                "from=2014.01.01",
                "to=2026.01.01",
                "symbol=EURUSD ok=1 ticks=12345 first=2014.01.02 00:00:00",
                "symbol=GBPUSD ok=1 ticks=999 first=2014.01.02 00:00:01",
                "ok=1",
                "symbols_ok=2",
                "symbols_total=2",
            ]
        )
    )
    assert status.ok is True
    assert status.from_date == "2014.01.01"
    assert len(status.symbols) == 2
    assert status.symbols[0] == SymbolPrefetchResult(
        symbol="EURUSD", ok=True, ticks=12345, first="2014.01.02 00:00:00"
    )


def test_parse_prefetch_status_partial() -> None:
    status = parse_prefetch_status(
        "\n".join(
            [
                "from=2014.01.01",
                "to=2026.01.01",
                "symbol=EURUSD ok=1 ticks=10 first=",
                "symbol=GBPUSD ok=0 ticks=0 first=",
                "ok=0",
                "symbols_ok=1",
                "symbols_total=2",
            ]
        )
    )
    assert status.ok is False
    assert status.symbols[0].ok is True
    assert status.symbols[1].ok is False


def test_parse_prefetch_status_bad_inputs() -> None:
    status = parse_prefetch_status("ok=0\nerror=bad_inputs\n")
    assert status.ok is False
    assert status.error == "bad_inputs"
    assert status.symbols == []


def test_parse_prefetch_status_empty() -> None:
    status = parse_prefetch_status("# only comment\n")
    assert status.ok is False
    assert status.error == "empty_status"


def test_read_prefetch_status_missing(tmp_path: Path) -> None:
    status = read_prefetch_status(tmp_path / "missing.txt", started_at=time.time())
    assert status.ok is False
    assert status.error == "missing_status"


def test_read_prefetch_status_stale(tmp_path: Path) -> None:
    path = tmp_path / "status.txt"
    path.write_text("ok=1\nsymbol=EURUSD ok=1 ticks=1 first=\n", encoding="utf-8")
    old = time.time() - 60
    import os

    os.utime(path, (old, old))
    status = read_prefetch_status(path, started_at=time.time())
    assert status.ok is False
    assert status.error == "stale_status"


def test_normalize_symbols_dedupes_and_strips() -> None:
    assert normalize_symbols([" EURUSD ", "GBPUSD", "EURUSD", "", "  "]) == [
        "EURUSD",
        "GBPUSD",
    ]


def test_tick_prefetch_env_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MT5_TICK_PREFETCH", "0")
    assert tick_prefetch_enabled() is False
    assert (
        ensure_ticks(
            terminal=Path("C:/t/terminal64.exe"),
            install_dir=Path("C:/t"),
            data_dir=Path("C:/d"),
            portable=False,
            symbols=["EURUSD"],
            from_date="2014.01.01",
            to_date="2026.01.01",
        )
        is True
    )


def test_ensure_ticks_dedupes_second_call(tmp_path: Path) -> None:
    status = PrefetchStatus(
        ok=True,
        symbols=[SymbolPrefetchResult(symbol="EURUSD", ok=True, ticks=5, first="")],
    )
    with patch("mt5_tick_prefetch._launch_prefetch", return_value=status) as launch:
        first = ensure_ticks(
            terminal=tmp_path / "terminal64.exe",
            install_dir=tmp_path,
            data_dir=tmp_path / "data",
            portable=False,
            symbols=["EURUSD"],
            from_date="2014.01.01",
            to_date="2026.01.01",
        )
        second = ensure_ticks(
            terminal=tmp_path / "terminal64.exe",
            install_dir=tmp_path,
            data_dir=tmp_path / "data",
            portable=False,
            symbols=["EURUSD"],
            from_date="2014.01.01",
            to_date="2026.01.01",
        )
    assert first is True
    assert second is True
    assert launch.call_count == 1


def test_ensure_ticks_warns_on_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status = PrefetchStatus(ok=False, error="timeout", symbols=[])
    with patch("mt5_tick_prefetch._launch_prefetch", return_value=status):
        ok = ensure_ticks(
            terminal=tmp_path / "terminal64.exe",
            install_dir=tmp_path,
            data_dir=tmp_path / "data",
            portable=False,
            symbols=["EURUSD"],
            from_date="2014.01.01",
            to_date="2026.01.01",
        )
    assert ok is False
    captured = capsys.readouterr().out
    assert "tick prefetch warning" in captured
    assert "timeout" in captured


def test_ensure_ticks_exception_warns_and_continues(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch(
        "mt5_tick_prefetch._launch_prefetch",
        side_effect=RuntimeError("MetaEditor missing"),
    ):
        ok = ensure_ticks(
            terminal=tmp_path / "terminal64.exe",
            install_dir=tmp_path,
            data_dir=tmp_path / "data",
            portable=False,
            symbols=["EURUSD"],
            from_date="2014.01.01",
            to_date="2026.01.01",
        )
    assert ok is False
    assert "tick prefetch failed (continuing)" in capsys.readouterr().out


def test_run_single_backtest_prefeches_only_model_4(tmp_path: Path) -> None:
    from mt5_batch_optimize import run_single_backtest

    report = tmp_path / "reports" / "x_m1.htm"
    report.parent.mkdir(parents=True)
    report.write_text("<html></html>", encoding="utf-8")

    common = dict(
        terminal=tmp_path / "terminal64.exe",
        install_dir=tmp_path,
        data_dir=tmp_path / "data",
        work_dir=tmp_path,
        expert="X.ex5",
        set_file_name="x.set",
        symbol="EURUSD",
        timeframe="M15",
        from_date="2014.01.01",
        to_date="2026.01.01",
        deposit="10000",
        currency="USD",
        leverage="100",
        portable=False,
        timeout_seconds=30.0,
    )

    with (
        patch("mt5_batch_optimize.ensure_ticks") as prefetch,
        patch("mt5_batch_optimize.start_terminal") as start,
        patch("mt5_batch_optimize.resolve_report_path", return_value=report),
        patch("mt5_batch_optimize.assert_backtest_report_usable"),
        patch("mt5_batch_optimize.wait_for_terminal_exit"),
        patch("mt5_batch_optimize.clear_report_artifacts"),
        patch("mt5_batch_optimize.build_tester_report_target") as build_target,
    ):
        build_target.return_value = (tmp_path / "reports" / "x_m1", "reports\\x_m1")
        proc = MagicMock()
        proc.wait.return_value = 0
        proc.returncode = 0
        start.return_value = proc

        run_single_backtest(**common, model=1)
        assert prefetch.call_count == 0

        run_single_backtest(
            **common,
            model=4,
            extra_tick_symbols=["GBPUSD", "EURUSD"],
        )
        assert prefetch.call_count == 1
        kwargs = prefetch.call_args.kwargs
        assert kwargs["symbols"] == ["EURUSD", "GBPUSD", "EURUSD"]
        assert kwargs["from_date"] == "2014.01.01"
