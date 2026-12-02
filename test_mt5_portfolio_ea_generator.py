from pathlib import Path
from dataclasses import replace
from datetime import date

import pytest

from mt5_portfolio_ea_generator import canonical_ea_revision, generate_portfolio_ea
from mt5_portfolio_manifest import ManifestStrategy, PortfolioManifest


def _manifest(count: int) -> PortfolioManifest:
    strategies = tuple(
        ManifestStrategy(
            result_id=f"result-{index}",
            symbol="EURUSD",
            timeframe="M15",
            profile="Classic",
            pass_id=94051,
            set_file="EURUSD_M15_Classic_pass94051.set",
            report_stem="EURUSD_M15_Classic_pass94051",
            magic=4_991_701_300 + index,
            risk_pct=10.6,
            parameters={},
        )
        for index in range(count)
    )
    return PortfolioManifest(
        version=1,
        portfolio_id="favorites:ftmo",
        company="FTMO",
        server="FTMO-Server",
        from_date="2026.09.15",
        to_date="2026.09.16",
        deposit=100000,
        currency="USD",
        leverage="1:33",
        tester_model=4,
        strategies=strategies,
    )


def _sets_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "EAs" / "Favorites" / "sets"


def test_generated_ea_keeps_same_symbol_instances_separate() -> None:
    source = generate_portfolio_ea(_manifest(64), sets_dir=_sets_dir())
    assert "const int PORTFOLIO_STRATEGY_COUNT = 64;" in source
    assert "case 63:" in source
    assert "EXPERT_MAGIC = 4991701363;" in source
    assert (
        "ArrayResize(gPortfolioContexts[index].longGroups, ArraySize(longGroups));"
        in source
    )
    assert (
        "if(ArraySize(longGroups) > 0) "
        "ArrayCopy(gPortfolioContexts[index].longGroups, longGroups);"
        in source
    )
    assert (
        "ArrayResize(longGroups, ArraySize(gPortfolioContexts[index].longGroups));"
        in source
    )
    assert (
        "if(ArraySize(gPortfolioContexts[index].longGroups) > 0) "
        "ArrayCopy(longGroups, gPortfolioContexts[index].longGroups);"
        in source
    )
    assert "void OnTick() { RunPortfolioStrategies(); }" in source
    assert "gPortfolioMissedBars = true;" in source
    assert "EventSetTimer" not in source


def test_canonical_ea_revision_matches_checked_in_identity() -> None:
    import json

    identity = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "lib"
            / "optimizations"
            / "canonical-ea-revision.json"
        ).read_text(encoding="utf-8")
    )
    assert canonical_ea_revision() == identity["revision"]
    assert len(identity["revision"]) == 64


def test_generated_ea_rejects_unrecognised_set_parameter(tmp_path: Path) -> None:
    (tmp_path / "EURUSD_M15_Classic_pass94051.set").write_text("FAKE_INPUT=1\n")
    with pytest.raises(ValueError, match="unknown inputs"):
        generate_portfolio_ea(_manifest(1), sets_dir=tmp_path)


def test_generated_ea_counts_trades_from_history_at_export() -> None:
    source = generate_portfolio_ea(_manifest(2), sets_dir=_sets_dir())
    assert "void RecountPortfolioTradesFromHistory()" in source
    assert "RecountPortfolioTradesFromHistory();" in source
    assert "HistorySelect(0, TimeCurrent())" in source
    assert "DEAL_ENTRY_IN" in source
    assert "DEAL_POSITION_ID" in source
    assert "gPortfolioTradeCounts[matched]++;" in source
    assert "gPortfolioTradeCounts[i]++;" not in source
    assert (
        "if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;" in source
    )
    assert "CapturePortfolioEquity();" in source


def test_generated_ea_gates_disjoint_source_windows() -> None:
    base = _manifest(2)
    manifest = replace(
        base,
        from_date="2026.09.14",
        to_date="2026.09.18",
        strategies=(
            replace(base.strategies[0], source_from_date="2026.09.14", source_to_date="2026.09.16"),
            replace(base.strategies[1], source_from_date="2026.09.16", source_to_date="2026.09.18"),
        ),
    )
    source = generate_portfolio_ea(manifest, sets_dir=_sets_dir())
    assert 'gPortfolioStartTimes[index] = StringToTime("2026.09.14 00:00:00");' in source
    assert 'gPortfolioEndTimes[index] = StringToTime("2026.09.18 00:00:00");' in source
    assert "if(TimeCurrent() < gPortfolioStartTimes[i] || gPortfolioFinished[i]) continue;" in source
    assert "if(TimeCurrent() >= gPortfolioEndTimes[i])" in source
    assert "if(bar == 0 || bar == gPortfolioContexts[i].lastBarTime) continue;" in source
    assert "CloseAllEATrades();" in source


def test_sample_cutoff_none_matches_verified_source() -> None:
    """Non-sample generation must stay byte-identical when sample_cutoff is omitted."""
    manifest = _manifest(2)
    sets = _sets_dir()
    assert generate_portfolio_ea(manifest, sets_dir=sets) == generate_portfolio_ea(
        manifest, sets_dir=sets, sample_cutoff=None
    )


def test_sample_ea_is_tester_only_with_cutoff_and_suffix() -> None:
    base = _manifest(2)
    manifest = replace(
        base,
        from_date="2026.09.14",
        to_date="2026.09.18",
        strategies=(
            replace(
                base.strategies[0],
                source_from_date="2026.09.14",
                source_to_date="2026.09.16",
            ),
            replace(
                base.strategies[1],
                source_from_date="2026.09.16",
                source_to_date="2026.09.18",
            ),
        ),
    )
    source = generate_portfolio_ea(
        manifest,
        sets_dir=_sets_dir(),
        sample_cutoff=date(2026, 10, 22),
        sample_server_utc_offset_minutes=120,
    )
    assert 'input string SYMBOL_SUFFIX = "";' in source
    assert (
        "const datetime SAMPLE_CUTOFF = D'2026.10.23 02:00:00';"
        in source
    )
    assert "Strategy Tester only" in source
    assert (
        'Print("ERROR: This EA is a PositionRelay Backtest Sample and only runs in Strategy Tester.");'
        in source
    )
    assert (
        'Print("ERROR: Backtest Sample cutoff reached; trading is disabled.");'
        in source
    )
    assert "double OnTester()" not in source
    assert 'gStrategySymbol = "EURUSD" + SYMBOL_SUFFIX;' in source
    # Early window stays at its own end; to_date window extends to cutoff.
    assert 'gPortfolioEndTimes[index] = StringToTime("2026.09.16 00:00:00");' in source
    assert 'gPortfolioEndTimes[index] = StringToTime("2026.10.23 02:00:00");' in source
    assert "END_YEAR = 2026;" in source


def test_sample_requires_operator_broker_utc_offset() -> None:
    with pytest.raises(ValueError, match="broker UTC offset"):
        generate_portfolio_ea(
            _manifest(1),
            sets_dir=_sets_dir(),
            sample_cutoff=date(2026, 10, 22),
        )


def test_missing_ea_source_raises_clear_error(monkeypatch) -> None:
    import mt5_portfolio_ea_generator as gen

    monkeypatch.setattr(gen, "PACKAGE_ROOT", Path("Z:/nonexistent/a/b"))
    monkeypatch.setenv("EAS_SRC", "Z:/nonexistent/eas")
    monkeypatch.setenv("PORTFOLIO_EA", "YourExpert")
    with pytest.raises(FileNotFoundError, match=r"YourExpert\.mq5 source"):
        gen.canonical_ea_revision()


def test_generated_ea_isolates_htf_rsi_state_and_defaults_legacy_sets() -> None:
    source = generate_portfolio_ea(_manifest(2), sets_dir=_sets_dir())
    assert "int htfRsiHandle;" in source
    assert "bool useHtfRsi;" in source
    assert "double htfRsi[];" in source
    assert "gPortfolioContexts[index].htfRsiHandle = htfRsiHandle;" in source
    assert "htfRsiHandle = gPortfolioContexts[index].htfRsiHandle;" in source
    assert "gPortfolioContexts[index].useHtfRsi = useHtfRsi;" in source
    assert "useHtfRsi = gPortfolioContexts[index].useHtfRsi;" in source
    assert (
        "ArrayResize(gPortfolioContexts[index].htfRsi, ArraySize(htfRsi));"
        in source
    )
    assert (
        "if(ArraySize(htfRsi) > 0) "
        "ArrayCopy(gPortfolioContexts[index].htfRsi, htfRsi);"
        in source
    )
    assert (
        "ArrayResize(htfRsi, ArraySize(gPortfolioContexts[index].htfRsi));"
        in source
    )
    assert (
        "if(ArraySize(gPortfolioContexts[index].htfRsi) > 0) "
        "ArrayCopy(htfRsi, gPortfolioContexts[index].htfRsi);"
        in source
    )
    assert "ArraySetAsSeries(htfRsi, true);" in source
    assert "ArrayResize(htfRsi, 0);" in source
    assert "htfRsiHandle = INVALID_HANDLE;" in source
    assert "useHtfRsi = false;" in source
    assert "CopyBuffer(htfRsiHandle, 0, SHIFT, 1, htfRsi) >= 1" in source
    assert "BarsCalculated(htfRsiHandle)" not in source
    assert "HTF_RSI_TIMEFRAME = PERIOD_CURRENT;" in source
    assert "HTF_RSI_LONG_MIN = 20;" in source
    assert "HTF_RSI_LONG_MAX = 80;" in source
    assert "HTF_RSI_SHORT_MIN = 20;" in source
    assert "HTF_RSI_SHORT_MAX = 80;" in source


def test_generated_ea_emits_explicit_htf_rsi_set_values(tmp_path: Path) -> None:
    raw = (_sets_dir() / "EURUSD_M15_Classic_pass94051.set").read_bytes()
    legacy_text = raw.decode(
        "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    )
    (tmp_path / "EURUSD_M15_Classic_pass94051.set").write_text(
        legacy_text
        + "\nHTF_RSI_TIMEFRAME=16388||15||1||49153||N"
        + "\nHTF_RSI_LONG_MIN=30||20||10||70||N"
        + "\nHTF_RSI_LONG_MAX=60||30||10||80||N"
        + "\nHTF_RSI_SHORT_MIN=40||20||10||70||N"
        + "\nHTF_RSI_SHORT_MAX=70||30||10||80||N\n",
        encoding="utf-8",
    )
    source = generate_portfolio_ea(_manifest(1), sets_dir=tmp_path)
    assert "HTF_RSI_TIMEFRAME = (ENUM_TIMEFRAMES)16388;" in source
    assert "HTF_RSI_LONG_MIN = 30;" in source
    assert "HTF_RSI_LONG_MAX = 60;" in source
    assert "HTF_RSI_SHORT_MIN = 40;" in source
    assert "HTF_RSI_SHORT_MAX = 70;" in source


def test_missing_ea_name_raises_clear_error(monkeypatch) -> None:
    import mt5_portfolio_ea_generator as gen

    monkeypatch.delenv("PORTFOLIO_EA", raising=False)
    monkeypatch.delenv("MT5_EXPERT", raising=False)
    with pytest.raises(FileNotFoundError, match="set PORTFOLIO_EA"):
        gen.canonical_ea_revision()
