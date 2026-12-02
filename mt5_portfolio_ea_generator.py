"""Generate one tester EA from the canonical portfolio EA source and a manifest.

The generated file is a build artifact. It switches all strategy-local globals
between instances before invoking the unchanged bar pipeline of the source EA.
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from mt5_portfolio_manifest import PortfolioManifest
from mt5_workspace import PACKAGE_ROOT


def _ea_name() -> str:
    """Stem of the portfolio EA: ``PORTFOLIO_EA``, else the ``MT5_EXPERT`` stem."""
    raw = (os.environ.get("PORTFOLIO_EA") or os.environ.get("MT5_EXPERT") or "").strip()
    name = Path(raw).stem if raw else ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        raise FileNotFoundError(
            "Portfolio building needs the EA source: set PORTFOLIO_EA (or "
            "MT5_EXPERT) to the expert name, e.g. <YourExpert>."
        )
    return name


def _ea_source() -> Path:
    """``<name>.mq5`` in the first EA root that has it (``include/`` sits beside it).

    Portfolio builds need the EA *source* (a compiled .ex5 cannot be inlined).
    The public subscriber image deliberately omits EA sources, so only a host
    that mounts them (``EAS_SRC``, e.g. ``/opt/eas``) or runs from the monorepo
    can build portfolios.
    """
    name = _ea_name()
    candidates = [
        Path(os.environ["EAS_SRC"]) if os.environ.get("EAS_SRC") else None,
        PACKAGE_ROOT.parent.parent / "EAs",
        Path("/opt/eas"),
    ]
    for candidate in candidates:
        if candidate is not None and (candidate / f"{name}.mq5").is_file():
            return candidate / f"{name}.mq5"
    raise FileNotFoundError(
        f"Portfolio building needs the {name}.mq5 source, which is not "
        "available here. Mount it at /opt/eas (set EAS_SRC) or run from the "
        "monorepo. Compiled .ex5 files cannot be used to build portfolios."
    )


def _local_include(name: str) -> Path | None:
    path = _ea_source().parent / "include" / f"{name}.mqh"
    return path if path.is_file() else None

_INPUT_RE = re.compile(
    r"^input\s+(int|double|bool|ENUM_TIMEFRAMES|ENUM_DAY_OF_WEEK)\s+"
    r"([A-Z][A-Z_0-9]*)\s*=\s*([^;]+);$",
    re.MULTILINE,
)
_INCLUDE_RE = re.compile(r"^#include <(\w+)\.mqh>$", re.MULTILINE)

# All mutable globals in the canonical EA except CTrade, which is rebound by
# magic on each context switch. A missing entry here is a portfolio isolation bug.
_SCALARS = {
    "int": [
        "gGroupIdCounter", "rsiHandle", "htfRsiHandle", "maHandle", "adxHandle",
        "atrHandle", "currentDigits",
    ],
    "double": [
        "currentHigh", "currentLow", "currentClose", "currentOpen",
        "minVolume", "maxVolume", "volumeStep", "point", "cachedMinTP",
        "lastLongSignalTp", "lastShortSignalTp", "gPeakEquity", "gPeakBalance",
    ],
    "datetime": ["lastBarTime", "lastLongSignalBar", "lastShortSignalBar"],
    "bool": ["useTimeframe", "useHtfRsi", "gTradingHalted"],
    "ISwing": ["swing"],
    "ENUM_TIMEFRAMES": ["TIMEFRAME"],
}
_ARRAYS = {
    "TradeGroup": ["longGroups", "shortGroups"],
    "double": ["rsi", "htfRsi", "ma", "adx", "plus_di", "minus_di", "atr"],
}
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9._#-]{1,64}$")
_TIMEFRAMES = {"M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1"}


def canonical_ea_revision() -> str:
    """Stable hash of the portfolio EA source plus its inlined local includes.

    Combined portfolio builds and verified summaries include this revision so a
    behavior change such as MAX_GROUP_POSITIONS cannot keep an older verified
    snapshot displayable.
    """
    source = _ea_source().read_text(encoding="utf-8-sig")
    digest = hashlib.sha256()
    digest.update(source.encode("utf-8"))
    for name in _INCLUDE_RE.findall(source):
        include = _local_include(name)
        if include is not None:
            digest.update(include.read_text(encoding="utf-8-sig").encode("utf-8"))
    return digest.hexdigest()


def _read_canonical_ea() -> str:
    source = _ea_source().read_text(encoding="utf-8-sig")

    def inline_include(match: re.Match[str]) -> str:
        include = _local_include(match.group(1))
        return match.group(0) if include is None else include.read_text(encoding="utf-8-sig")

    source = _INCLUDE_RE.sub(inline_include, source)
    source = re.sub(r'^input group .*$', '', source, flags=re.MULTILINE)
    source = _INPUT_RE.sub(lambda m: f"{m.group(1)} {m.group(2)} = {m.group(3)};", source)
    # Portfolio magic values are unique 64-bit numbers, beyond MQL5 int range.
    source = source.replace("int EXPERT_MAGIC =", "long EXPERT_MAGIC =", 1)
    for event in ("OnInit", "OnDeinit", "OnTick", "OnTester", "OnTradeTransaction"):
        source = re.sub(rf"\b{event}\s*\(", f"Strategy{event}(", source)
    source = re.sub(r"\b_Symbol\b", "gStrategySymbol", source)
    source = re.sub(r"\bPeriod\(\)", "(int)gStrategyPeriod", source)
    source = source.replace(
        "#include <Trade/Trade.mqh>",
        "#include <Trade/Trade.mqh>\nstring gStrategySymbol;\nENUM_TIMEFRAMES gStrategyPeriod;",
        1,
    )
    return source


def _input_definitions(source: str) -> dict[str, tuple[str, str]]:
    result = {name: (kind, default.strip()) for kind, name, default in _INPUT_RE.findall(
        _ea_source().read_text(encoding="utf-8-sig")
    )}
    if not result or "EXPERT_MAGIC" not in result:
        raise ValueError(f"Inputs of {_ea_source().name} could not be parsed")
    return result


def _mql_literal(kind: str, value: str) -> str:
    clean = value.split("||", 1)[0].strip()
    if kind == "bool":
        if clean.lower() not in {"true", "false"}:
            raise ValueError(f"Invalid bool input {value!r}")
        return clean.lower()
    if kind == "double":
        number = float(clean)
        if not (-1e100 < number < 1e100):
            raise ValueError(f"Invalid double input {value!r}")
        return repr(number)
    if kind in {"int", "ENUM_TIMEFRAMES", "ENUM_DAY_OF_WEEK"}:
        if re.fullmatch(r"-?\d+", clean):
            number = int(clean)
            return f"({kind}){number}" if kind.startswith("ENUM_") else str(number)
        if kind == "ENUM_TIMEFRAMES" and re.fullmatch(r"PERIOD_[A-Z0-9]+", clean):
            return clean
        if kind == "ENUM_DAY_OF_WEEK" and clean in {
            "SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"
        }:
            return clean
    raise ValueError(f"Invalid {kind} input {value!r}")


def _read_set_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    raw = path.read_bytes()
    text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith((";", "#")):
            continue
        name, value = line.split("=", 1)
        values[name.strip()] = value.strip()
    return values


def generate_portfolio_ea(
    manifest: PortfolioManifest,
    *,
    sets_dir: Path,
    export_file: str = "portfolio_combined_equity.json",
    sample_cutoff: date | None = None,
    sample_server_utc_offset_minutes: int | None = None,
) -> str:
    """Return compilable MQL5 source with no fixed strategy count.

    When ``sample_cutoff`` is set, emit a client Backtest Sample: Strategy Tester
    only, ``SYMBOL_SUFFIX`` input, no trades at/after the day after the cutoff,
    strategies that ended at the portfolio ``to_date`` extend to that boundary,
    and no ``OnTester`` equity export.
    """
    if not manifest.strategies:
        raise ValueError("Portfolio must contain at least one strategy")
    if manifest.tester_model != 4:
        raise ValueError("Portfolio requires real-tick tester model 4")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.json", export_file):
        raise ValueError("Portfolio equity export filename is invalid")
    sample_boundary: datetime | None = None
    if sample_cutoff is not None:
        if (
            sample_server_utc_offset_minutes is None
            or not -720 <= sample_server_utc_offset_minutes <= 840
        ):
            raise ValueError("Backtest Sample requires a broker UTC offset in minutes")
        sample_boundary = datetime.combine(
            sample_cutoff + timedelta(days=1), datetime.min.time()
        ) + timedelta(minutes=sample_server_utc_offset_minutes)
    source = _read_canonical_ea()
    inputs = _input_definitions(source)
    config_lines = ["void ApplyPortfolioConfig(const int index)", "  {", "   switch(index)", "     {"]
    for index, strategy in enumerate(manifest.strategies):
        if not _SYMBOL_RE.fullmatch(strategy.symbol):
            raise ValueError(f"Invalid symbol {strategy.symbol!r}")
        if strategy.timeframe not in _TIMEFRAMES:
            raise ValueError(f"Unsupported timeframe {strategy.timeframe!r}")
        start = strategy.source_from_date or manifest.from_date
        end = strategy.source_to_date or manifest.to_date
        try:
            start_date = datetime.strptime(start, "%Y.%m.%d")
            end_date = datetime.strptime(end, "%Y.%m.%d")
        except ValueError as exc:
            raise ValueError(f"Invalid source window for {strategy.result_id}") from exc
        if not (manifest.from_date <= start < end <= manifest.to_date):
            raise ValueError(f"Source window is outside portfolio span for {strategy.result_id}")
        extends_to_cutoff = False
        if sample_boundary is not None:
            if end == manifest.to_date:
                end_date = sample_boundary
                extends_to_cutoff = True
            elif end_date > sample_boundary:
                end_date = sample_boundary
        set_path = sets_dir / strategy.set_file
        values = _read_set_values(set_path)
        unknown = set(values) - set(inputs)
        if unknown:
            raise ValueError(f"{set_path.name}: unknown inputs {sorted(unknown)}")
        config_lines += [f"      case {index}:", "        {"]
        for name, (kind, default) in inputs.items():
            raw = values.get(name, default)
            if name == "EXPERT_MAGIC":
                raw = str(strategy.magic)
            if (
                extends_to_cutoff
                and sample_boundary is not None
                and name == "END_YEAR"
            ):
                raw = str(max(int(float(raw)), sample_boundary.year))
            config_lines.append(f"         {name} = {_mql_literal(kind, raw)};")
        if sample_cutoff is not None:
            symbol_assign = (
                f'         gStrategySymbol = "{strategy.symbol}" + SYMBOL_SUFFIX;'
            )
        else:
            symbol_assign = f'         gStrategySymbol = "{strategy.symbol}";'
        config_lines += [
            symbol_assign,
            f"         gStrategyPeriod = PERIOD_{strategy.timeframe};",
            f'         gPortfolioStartTimes[index] = StringToTime("{start_date:%Y.%m.%d} 00:00:00");',
            f'         gPortfolioEndTimes[index] = StringToTime("{end_date:%Y.%m.%d %H:%M:%S}");',
            "         TIMEFRAME = gStrategyPeriod;",
            "         break;",
            "        }",
        ]
    config_lines += ["     }", "  }"]

    input_fields = [("long" if name == "EXPERT_MAGIC" else kind, name) for name, (kind, _) in inputs.items()]
    fields = input_fields + [(kind, name) for kind, names in _SCALARS.items() for name in names]
    struct_lines = ["struct PortfolioStrategyContext", "  {", "   string strategySymbol;", "   ENUM_TIMEFRAMES strategyPeriod;"]
    struct_lines += [f"   {kind} {name};" for kind, name in fields]
    struct_lines += [f"   {kind} {name}[];" for kind, names in _ARRAYS.items() for name in names]
    struct_lines += ["  };", "PortfolioStrategyContext gPortfolioContexts[];"]

    save_lines = ["void SavePortfolioContext(const int index)", "  {",
                  "   gPortfolioContexts[index].strategySymbol = gStrategySymbol;",
                  "   gPortfolioContexts[index].strategyPeriod = gStrategyPeriod;"]
    load_lines = ["void LoadPortfolioContext(const int index)", "  {",
                  "   gStrategySymbol = gPortfolioContexts[index].strategySymbol;",
                  "   gStrategyPeriod = gPortfolioContexts[index].strategyPeriod;"]
    for _, name in fields:
        save_lines.append(f"   gPortfolioContexts[index].{name} = {name};")
        load_lines.append(f"   {name} = gPortfolioContexts[index].{name};")
    for names in _ARRAYS.values():
        for name in names:
            save_lines.append(
                f"   ArrayResize(gPortfolioContexts[index].{name}, ArraySize({name}));"
            )
            save_lines.append(
                f"   if(ArraySize({name}) > 0) "
                f"ArrayCopy(gPortfolioContexts[index].{name}, {name});"
            )
            load_lines.append(
                f"   ArrayResize({name}, ArraySize(gPortfolioContexts[index].{name}));"
            )
            load_lines.append(
                f"   if(ArraySize(gPortfolioContexts[index].{name}) > 0) "
                f"ArrayCopy({name}, gPortfolioContexts[index].{name});"
            )
    save_lines.append("  }")
    load_lines += [
        "   ArraySetAsSeries(rsi, true); ArraySetAsSeries(htfRsi, true);",
        "   ArraySetAsSeries(ma, true); ArraySetAsSeries(adx, true);",
        "   ArraySetAsSeries(plus_di, true); ArraySetAsSeries(minus_di, true);",
        "   ArraySetAsSeries(atr, true);",
        "   trade.SetExpertMagicNumber((ulong)EXPERT_MAGIC);", "  }",
    ]

    equity_driver = [
        "struct PortfolioEquityPoint { datetime time; double balance; double equity; };",
        "struct PortfolioEquityDay",
        "  {",
        "   int day;",
        "   PortfolioEquityPoint first; PortfolioEquityPoint last;",
        "   PortfolioEquityPoint minEquity; PortfolioEquityPoint maxEquity;",
        "   PortfolioEquityPoint minBalance; PortfolioEquityPoint maxBalance;",
        "  };",
        "PortfolioEquityDay gPortfolioDays[];",
        "int gPortfolioTradeCounts[];",
        "datetime gPortfolioStartTimes[];",
        "datetime gPortfolioEndTimes[];",
        "bool gPortfolioStarted[];",
        "bool gPortfolioFinished[];",
        "bool gPortfolioMissedBars = false;",
        "bool gPortfolioWindowCloseFailed = false;",
        "bool PortfolioHasOwnedPositions()",
        "  {",
        "   for(int p = PositionsTotal()-1; p >= 0; p--)",
        "     {",
        "      ulong ticket = PositionGetTicket(p);",
        "      if(ticket == 0 || !PositionSelectByTicket(ticket)) continue;",
        "      if(PositionGetString(POSITION_SYMBOL) == gStrategySymbol &&",
        "         (ulong)PositionGetInteger(POSITION_MAGIC) == (ulong)EXPERT_MAGIC) return true;",
        "     }",
        "   return false;",
        "  }",
        "void CapturePortfolioEquity()",
        "  {",
        "   PortfolioEquityPoint p;",
        "   p.time = TimeCurrent();",
        "   p.balance = AccountInfoDouble(ACCOUNT_BALANCE);",
        "   p.equity = AccountInfoDouble(ACCOUNT_EQUITY);",
        "   int day = (int)((long)p.time / 86400);",
        "   int count = ArraySize(gPortfolioDays);",
        "   if(count == 0 || gPortfolioDays[count-1].day != day)",
        "     {",
        "      ArrayResize(gPortfolioDays, count+1);",
        "      gPortfolioDays[count].day = day;",
        "      gPortfolioDays[count].first = p; gPortfolioDays[count].last = p;",
        "      gPortfolioDays[count].minEquity = p; gPortfolioDays[count].maxEquity = p;",
        "      gPortfolioDays[count].minBalance = p; gPortfolioDays[count].maxBalance = p;",
        "      return;",
        "     }",
        "   gPortfolioDays[count-1].last = p;",
        "   if(p.equity < gPortfolioDays[count-1].minEquity.equity) gPortfolioDays[count-1].minEquity = p;",
        "   if(p.equity > gPortfolioDays[count-1].maxEquity.equity) gPortfolioDays[count-1].maxEquity = p;",
        "   if(p.balance < gPortfolioDays[count-1].minBalance.balance) gPortfolioDays[count-1].minBalance = p;",
        "   if(p.balance > gPortfolioDays[count-1].maxBalance.balance) gPortfolioDays[count-1].maxBalance = p;",
        "  }",
        "void RecountPortfolioTradesFromHistory()",
        "  {",
        "   // Rebuild counts from the full deal history so MT5 end-of-test closes",
        "   // (which never reach OnTradeTransaction) are attributed correctly.",
        "   for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++) gPortfolioTradeCounts[i] = 0;",
        "   if(!HistorySelect(0, TimeCurrent())) return;",
        "   ulong positionIds[];",
        "   long entryMagics[];",
        "   int mapSize = 0;",
        "   int total = HistoryDealsTotal();",
        "   for(int d = 0; d < total; d++)",
        "     {",
        "      ulong ticket = HistoryDealGetTicket(d);",
        "      if(ticket == 0) continue;",
        "      long entry = HistoryDealGetInteger(ticket, DEAL_ENTRY);",
        "      if(entry != DEAL_ENTRY_IN) continue;",
        "      ulong positionId = (ulong)HistoryDealGetInteger(ticket, DEAL_POSITION_ID);",
        "      long magic = HistoryDealGetInteger(ticket, DEAL_MAGIC);",
        "      ArrayResize(positionIds, mapSize + 1);",
        "      ArrayResize(entryMagics, mapSize + 1);",
        "      positionIds[mapSize] = positionId;",
        "      entryMagics[mapSize] = magic;",
        "      mapSize++;",
        "     }",
        "   for(int d = 0; d < total; d++)",
        "     {",
        "      ulong ticket = HistoryDealGetTicket(d);",
        "      if(ticket == 0) continue;",
        "      long entry = HistoryDealGetInteger(ticket, DEAL_ENTRY);",
        "      if(entry != DEAL_ENTRY_OUT && entry != DEAL_ENTRY_INOUT) continue;",
        "      long magic = HistoryDealGetInteger(ticket, DEAL_MAGIC);",
        "      int matched = -1;",
        "      for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++)",
        "         if(gPortfolioContexts[i].EXPERT_MAGIC == magic) { matched = i; break; }",
        "      if(matched < 0)",
        "        {",
        "         ulong positionId = (ulong)HistoryDealGetInteger(ticket, DEAL_POSITION_ID);",
        "         for(int m = 0; m < mapSize; m++)",
        "           {",
        "            if(positionIds[m] != positionId) continue;",
        "            for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++)",
        "               if(gPortfolioContexts[i].EXPERT_MAGIC == entryMagics[m])",
        "                 { matched = i; break; }",
        "            break;",
        "           }",
        "        }",
        "      if(matched >= 0) gPortfolioTradeCounts[matched]++;",
        "     }",
        "  }",
        "bool ExportPortfolioEquity()",
        "  {",
        "   RecountPortfolioTradesFromHistory();",
        f'   int file = FileOpen("{export_file}", FILE_WRITE|FILE_TXT|FILE_COMMON|FILE_ANSI);',
        "   if(file == INVALID_HANDLE) return false;",
        '   FileWriteString(file, "{\\\"source\\\":\\\"mt5_combined_tester\\\",\\\"equity_curve\\\":[");',
        "   bool first = true;",
        "   for(int d = 0; d < ArraySize(gPortfolioDays); d++)",
        "     {",
        "      PortfolioEquityPoint points[6];",
        "      points[0] = gPortfolioDays[d].first; points[1] = gPortfolioDays[d].minEquity;",
        "      points[2] = gPortfolioDays[d].maxEquity; points[3] = gPortfolioDays[d].minBalance;",
        "      points[4] = gPortfolioDays[d].maxBalance; points[5] = gPortfolioDays[d].last;",
        "      for(int i = 0; i < 6; i++)",
        "         for(int j = i+1; j < 6; j++)",
        "            if(points[j].time < points[i].time)",
        "              { PortfolioEquityPoint tmp = points[i]; points[i] = points[j]; points[j] = tmp; }",
        "      for(int i = 0; i < 6; i++)",
        "        {",
        "         if(i > 0 && points[i].time == points[i-1].time &&",
        "            points[i].balance == points[i-1].balance && points[i].equity == points[i-1].equity) continue;",
        '         if(!first) FileWriteString(file, ",");',
        "         first = false;",
        '         string stamp = TimeToString(points[i].time, TIME_DATE|TIME_SECONDS);',
        '         FileWriteString(file, StringFormat("{\\\"time\\\":\\\"%s\\\",\\\"balance\\\":%.8f,\\\"equity\\\":%.8f}",',
        "                                        stamp, points[i].balance, points[i].equity));",
        "        }",
        "     }",
        '   FileWriteString(file, StringFormat("],\\\"initial_deposit\\\":%.8f,\\\"final_balance\\\":%.8f,\\\"final_equity\\\":%.8f,",',
        "                                  TesterStatistics(STAT_INITIAL_DEPOSIT),",
        "                                  AccountInfoDouble(ACCOUNT_BALANCE), AccountInfoDouble(ACCOUNT_EQUITY)));",
        '   FileWriteString(file, "\\\"strategy_trade_counts\\\":[");',
        "   for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++)",
        '     { if(i > 0) FileWriteString(file, ","); FileWriteString(file, IntegerToString(gPortfolioTradeCounts[i])); }',
        '   FileWriteString(file, gPortfolioMissedBars ? "],\\\"missed_bars\\\":true," : "],\\\"missed_bars\\\":false,");',
        '   FileWriteString(file, gPortfolioWindowCloseFailed ? "\\\"window_close_failed\\\":true," : "\\\"window_close_failed\\\":false,");',
        '   FileWriteString(file, StringFormat("\\\"net_profit\\\":%.8f,\\\"trades\\\":%.0f,\\\"balance_dd_pct\\\":%.8f,\\\"equity_dd_pct\\\":%.8f}",',
        "                                  TesterStatistics(STAT_PROFIT), TesterStatistics(STAT_TRADES),",
        "                                  TesterStatistics(STAT_BALANCE_DDREL_PERCENT),",
        "                                  TesterStatistics(STAT_EQUITY_DDREL_PERCENT)));",
        "   FileClose(file);",
        "   return true;",
        "  }",
    ]

    if sample_boundary is not None:
        on_init_gate = [
            "int OnInit()",
            "  {",
            "   if(!MQLInfoInteger(MQL_TESTER))",
            "     {",
            '      Print("ERROR: This EA is a PositionRelay Backtest Sample and only runs in Strategy Tester.");',
            "      return INIT_FAILED;",
            "     }",
            "   if(TimeCurrent() >= SAMPLE_CUTOFF)",
            "     {",
            '      Print("ERROR: Backtest Sample cutoff reached; trading is disabled.");',
            "      return INIT_FAILED;",
            "     }",
        ]
        on_tester_lines: list[str] = []
        sample_preamble = [
            '#property description "Strategy Tester only — PositionRelay Backtest Sample"',
            'input string SYMBOL_SUFFIX = "";',
            f"const datetime SAMPLE_CUTOFF = D'{sample_boundary:%Y.%m.%d %H:%M:%S}';",
        ]
    else:
        on_init_gate = [
            "int OnInit()",
            "  {",
            "   if(!MQLInfoInteger(MQL_TESTER)) return INIT_FAILED;",
        ]
        on_tester_lines = [
            "double OnTester() { CapturePortfolioEquity(); return ExportPortfolioEquity() ? 1.0 : 0.0; }",
        ]
        sample_preamble = []

    driver = [
        *sample_preamble,
        f"const int PORTFOLIO_STRATEGY_COUNT = {len(manifest.strategies)};",
        *struct_lines, *config_lines, *save_lines, *load_lines, *equity_driver,
        *on_init_gate,
        "   ArrayResize(gPortfolioContexts, PORTFOLIO_STRATEGY_COUNT);",
        "   ArrayResize(gPortfolioTradeCounts, PORTFOLIO_STRATEGY_COUNT);",
        "   ArrayResize(gPortfolioStartTimes, PORTFOLIO_STRATEGY_COUNT);",
        "   ArrayResize(gPortfolioEndTimes, PORTFOLIO_STRATEGY_COUNT);",
        "   ArrayResize(gPortfolioStarted, PORTFOLIO_STRATEGY_COUNT);",
        "   ArrayResize(gPortfolioFinished, PORTFOLIO_STRATEGY_COUNT);",
        "   for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++)",
        "     {",
        "      ArrayResize(longGroups, 0); ArrayResize(shortGroups, 0);",
        "      ArrayResize(rsi, 0); ArrayResize(htfRsi, 0); ArrayResize(ma, 0);",
        "      ArrayResize(adx, 0); ArrayResize(plus_di, 0);",
        "      ArrayResize(minus_di, 0); ArrayResize(atr, 0);",
        "      rsiHandle = INVALID_HANDLE; htfRsiHandle = INVALID_HANDLE;",
        "      maHandle = INVALID_HANDLE; adxHandle = INVALID_HANDLE;",
        "      atrHandle = INVALID_HANDLE;",
        "      gGroupIdCounter = 0; lastBarTime = 0;",
        "      lastLongSignalBar = 0; lastShortSignalBar = 0;",
        "      lastLongSignalTp = 0; lastShortSignalTp = 0;",
        "      swing.calculatedAt = 0; cachedMinTP = 0;",
        "      useTimeframe = false; useHtfRsi = false;",
        "      ApplyPortfolioConfig(i);",
        *(
            [
                "      if(!SymbolSelect(gStrategySymbol, true))",
                "        {",
                '         Print("ERROR: SymbolSelect failed for ", gStrategySymbol);',
                "         return INIT_FAILED;",
                "        }",
            ]
            if sample_cutoff is not None
            else ["      if(!SymbolSelect(gStrategySymbol, true)) return INIT_FAILED;"]
        ),
        "      if(StrategyOnInit() != INIT_SUCCEEDED) return INIT_FAILED;",
        "      SavePortfolioContext(i);",
        "     }",
        "   return INIT_SUCCEEDED;",
        "  }",
        "void RunPortfolioStrategies()",
        "  {",
        "   CapturePortfolioEquity();",
        "   for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++)",
        "     {",
        "      if(TimeCurrent() < gPortfolioStartTimes[i] || gPortfolioFinished[i]) continue;",
        "      if(TimeCurrent() < gPortfolioEndTimes[i] &&",
        "         (gPortfolioContexts[i].MAX_DRAWDOWN == 0 || gPortfolioContexts[i].MAX_DRAWDOWN == 100))",
        "        {",
        "         datetime bar = iTime(gPortfolioContexts[i].strategySymbol,",
        "                              gPortfolioContexts[i].TIMEFRAME, 0);",
        "         if(bar == 0 || bar == gPortfolioContexts[i].lastBarTime) continue;",
        "        }",
        "      LoadPortfolioContext(i);",
        "      if(TimeCurrent() >= gPortfolioEndTimes[i])",
        "        {",
        "         CloseAllEATrades();",
        "         if(PortfolioHasOwnedPositions()) gPortfolioWindowCloseFailed = true;",
        "         else gPortfolioFinished[i] = true;",
        "         SavePortfolioContext(i);",
        "         continue;",
        "        }",
        "      if(!gPortfolioStarted[i])",
        "        {",
        "         gPeakEquity = AccountInfoDouble(ACCOUNT_EQUITY);",
        "         gPeakBalance = AccountInfoDouble(ACCOUNT_BALANCE);",
        "         gPortfolioStarted[i] = true;",
        "        }",
        "      if(lastBarTime != 0)",
        "        {",
        "         // Exact-match miss means the prior bar vanished from history.",
        "         // priorShift > 1 is expected for non-chart symbols under a single",
        "         // chart OnTick driver and is not treated as a fatal gap.",
        "         int priorShift = iBarShift(gStrategySymbol, TIMEFRAME, lastBarTime, true);",
        "         if(priorShift < 0) gPortfolioMissedBars = true;",
        "        }",
        "      StrategyOnTick();",
        "      SavePortfolioContext(i);",
        "     }",
        "   CapturePortfolioEquity();",
        "  }",
        "void OnTick() { RunPortfolioStrategies(); }",
        "void OnTradeTransaction(const MqlTradeTransaction &trans,",
        "                        const MqlTradeRequest &request,",
        "                        const MqlTradeResult &result)",
        "  {",
        "   // Trade counts are rebuilt from HistorySelect in ExportPortfolioEquity",
        "   // so MT5 end-of-test closes are included. Keep equity capture only.",
        "   if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;",
        "   CapturePortfolioEquity();",
        "  }",
        "void OnDeinit(const int reason)",
        "  {",
        "   for(int i = 0; i < PORTFOLIO_STRATEGY_COUNT; i++)",
        "     {",
        "      LoadPortfolioContext(i);",
        "      StrategyOnDeinit(reason);",
        "     }",
        "  }",
        *on_tester_lines,
    ]
    return source + "\n\n// Generated portfolio context and tester driver.\n" + "\n".join(driver) + "\n"
