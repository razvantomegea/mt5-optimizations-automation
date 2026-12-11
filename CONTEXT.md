# EA Optimization Glossary

Canonical vocabulary for the MT5 batch-optimization + step-usage analysis domain. Glossary only — no implementation details.

## Language

**Chart Timeframe**:
The MT5 period an optimization job runs on; folder name under `SetFiles/<Strategy>/` (e.g. M5, M15, H1).
_Avoid_: higher timeframe, period alone when chart vs trend TF matters

**Higher Timeframe**:
The trend period baked into a **Base set** variant name (`TrendM15`, `TrendH4`, …) via the resolved `CLASSIC_TREND_TIMEFRAME` enum, which may differ from the **Chart Timeframe**.
_Avoid_: chart timeframe; `HTF*` / `TrendCurrent` naming (retired Multi/SwingHA convention)

**M5 Chart Support**:
**Chart Timeframe** `M5` is first-class for Classic (same coverage as M15/H1/H4).
_Avoid_: allowlisted-only like D1/W1; treating M5 as Higher Timeframe-only

**M5 Base-set Matrix**:
Canonical **Base set** for **Chart Timeframe** M5: Classic = `Trend` (permutates `CLASSIC_TREND_TIMEFRAME` from M5→D1; M4 dropped — never on passed/favorite/robust).
_Avoid_: a separate file per Higher Timeframe value; assuming the M5 grid is an exact M15 copy without checking the enum's M5→D1 range; restoring M4 without evidence

**M5 Default Selection**:
**Chart Timeframe** M5 is pre-selected with M15/H1/H4 in dashboard defaults and CLI `--timeframes` default (not opt-in like D1/W1). Allowlist/default order: `M5, M15, H1, H4` (+ `D1, W1` allow-only).
_Avoid_: allowed-only M5; dropping H4 from defaults to make room; appending M5 after H4 in defaults

**M5 Grid Provenance**:
New M5 **Base sets** clone the matching M15 sibling grids; only **Higher Timeframe** enum fields and comments change (`TrendM5`→5, `TrendM15`→15). Brand-new variant files clone the nearest sibling then set the enum.
_Avoid_: inventing new Y/N grids for v1; stub/empty M5 folders

**M5 Higher-Timeframe Labels**:
Detail UI derives **Higher Timeframe** from report stem: `TrendM5`→`M5`, `TrendM15`→`M15` (plus H1/H4/D1 mappings). Longer suffixes win over shorter (`TrendM15` before `TrendM5`).
_Avoid_: blank Higher Timeframe for new M5 variants; labeling `TrendM5` as M15

**M5 Delivery Scope**:
Ship **M5 Chart Support** end-to-end for optimize → favorite → portfolio: SetFiles matrix, dashboard/CLI defaults + allowlist, Higher Timeframe labels, docs/validation copy. Favorite/portfolio paths treat timeframe as opaque identity — no separate M5 branches. Out: Market bake, EA strategy rewrites. Tests that pin TF lists/labels may be updated. Shared default date range stays unchanged (~12y) for M5. Canonical committed grids: `EAs/SetFiles/**` only (package `SetFiles/` stays local/gitignored).
_Avoid_: Market Favorite Product work; inventing portfolio TF filters; EA OnInit changes for PERIOD_M5; shipping without test updates for new label/suffix contracts; M5-only shorter default fromDate; committing package-local SetFiles duplicates

## Terms

### Survivor

A parameter set that passed full validation and was kept in the final top-K ranking (`keep=true` in `best_survivors.csv`). Produced by the existing optimize/validate path with a **No-Skip Winning Set**. A later **Robustness Check** step may update **Robustness Check Status** on a subset of Survivors without changing how Survivors were first created.
_Avoid_: requiring robustness check inside the main validate path

### Calmar Validation Gate

Hard real-ticks return/risk gate: **Calmar ≥ 1.0** on the validation equity series. Replaces CAGR as the return gate; CAGR is not a pass/fail criterion.
_Avoid_: CAGR gate; dual CAGR+Calmar return gates; treating Calmar as log-only

### Max Holding Period Gate

Hard real-ticks structural gate: longest FIFO lot holding period (calendar days from deal open → close; open lots use last deal timestamp) must be **≤ 365** by default (`--max-holding-days`). Reject token `holding_too_long` — **not** Soft Pass. Skip this gate only when no holds are measurable (`max_holding_days` is `None`).
_Avoid_: soft-passing `holding_too_long`; confusing with `max_stagnation_days` (equity-high stagnation); requiring MQL5 sidecar position IDs for the first cut

### Soft Pass

A validated row that failed **only** the return-quality reject (`low_calmar`): not a **Survivor**, amber “low return” in the dashboard, **not** included in parameter-stats aggregation. Orphan historical `low_cagr` (Calmar missing) remains Soft Pass. Live CLI = `--min-validation-calmar` (default 1). One-shot `low_cagr` migrator was run and deleted on purpose — do not restore.
_Avoid_: treating Soft Pass as Passed/Survivor; soft-passing Sharpe/DD/risk-scaling/`holding_too_long` fails; leaving `low_cagr` as the live producer token; resurrecting the deleted migrator

### Robustness Check Optimization

A separate, complete optimization run on Every tick based on real ticks that freezes a **Survivor**'s winning parameters and permutates only `SKIP_TRADE_DAY` and `SKIP_MONTH` (60 **Skip Combinations**). Invoked by its own CLI/workflow step **after** `Best/` Survivors already exist. Stress-only — does not choose live skip values. Not Monte Carlo.
_Avoid_: Monte Carlo; baking skip into the winning set; folding this into `mt5_batch_optimize` validate-before-keep
_Wire/UI name_: the Start payload flag is `robustnessCheck` (`true` = run the check, default `true` when omitted); the command, worker activity code and CLI use `robustness_check`; the UI says "Robustness check". It replaced the earlier `skip_robustness` / `skipRobustness` naming by a hard cutover (same polarity); calendar-skip terms (**Skip Combination**, `SKIP_*` inputs) were not renamed.

### Skip Combination

One discrete pair from the skip grids `SKIP_TRADE_DAY=0||1||1||5||Y` (days 1–5) × `SKIP_MONTH=0||1||1||12||Y` (months 1–12): 5 × 12 = 60. Baseline no-skip values (`0`) are not part of the 60.

### Robustness Check Baseline DD

The Survivor's `realticks_equity_dd_pct` from the real-ticks validation backtest (model 4 at that Survivor's **scaled RISK**). Reference DD for the **Robustness Check Gate**.
_Avoid_: `ohlc_equity_dd_pct`; optimization-pass Equity DD %; the global validation ceiling (`target × 1.12`, e.g. 16.8 for target 15) unless coincidentally equal; unscaled RISK DD when scaling was applied

### Robustness Check DD Margin

Fixed **+1.0 percentage point** allowance on top of **Robustness Check Baseline DD** (absolute equity-DD points, not relative %). Example: baseline 11.4% → allowed ceiling 12.4%.
_Avoid_: 1% relative (×1.01); applying the margin only to some combinations

### Robustness Check Gate

Final filter in a **separate** script/step: every **Skip Combination**'s maximum equity drawdown must be ≤ **Robustness Check Baseline DD** + **Robustness Check DD Margin**. Result is recorded as **Robustness Check Status** (pass vs `robustness_failed`). Main optimize/validate unchanged; only the selected top-N Survivors are stressed.
_Avoid_: soft-only with no CSV/dashboard update; average DD; best-of-60 DD; inlining into validate-before-keep; backfill

### Robustness Check Candidate Pool

Two ways to enter skip stress:

1. **Auto after validate:** per job, after Survivors exist, automatically stress the top `min(5, survivor_count)` by `validation_score` (**no backfill**).
2. **Manual:** any **Robustness Check Pending** Passed row via **Manual Robustness Check Trigger** (incl. ranks beyond the auto top-5 and legacy favorites).
   _Avoid_: backfilling ranks 6+ on auto fail; auto-stressing all survivors without operator intent for the rest

### Robustness Check Keep Limit

How many Survivors per job are selected for the **auto** post-validate stress: **5** (or `min(5, survivor_count)`). Rank key = existing **`validation_score`**. Does not block manual stress of other pending rows.
_Avoid_: a second “return/risk” formula; treating keep-limit as “only 5 rows may ever be stressed”

### Robustness Check Status

Outcome recorded on a stressed Survivor in CSV and the optimizations dashboard:

- **Pass:** keep `passed=true`; set `robustness_check_pass=true` (new field/column).
- **Fail:** set `passed=false`, `reject_reason` includes `robustness_failed`; clear `keep` and remove from `best_survivors.csv`; clean up matching `Best/sets` + reports as implemented.
- **Not run** (Survivors ranked below the top-5 stress set): leave as today — still Passed/`keep`, no robustness fields (or explicit `not_run` if stored).
  _Avoid_: staying on Passed after robustness fail; deleting untested ranks beyond the auto top-5; requiring robustness before first Survivor creation

### Robustness Check Run Context

**Robustness Check Optimization** uses the same **scaled RISK** and the same `--from-date` / `--to-date` window as that Survivor’s real-ticks validation backtest. Tester: `Optimization=1` (complete), `Model=4` (Every tick based on real ticks), `ForwardMode=0` (full period, no forward split).
_Avoid_: unscaled/baseline RISK; a different date window; OHLC model; genetic optimization for skip stress; forward mode on the skip run

### Robustness Check Favorite Sync

If a result is already favorited and later gets **Robustness Check Status** fail, automatically unfavorite it (DB + Favorites file move/cleanup) and rebuild that company's favorites portfolio when that path applies. Favoriting before robustness has run remains allowed. New favorites require a broker **Company** on the tester report; portfolio snapshots are per company (`company:<slug>`), not a single merged `all-favorites` row.
_Avoid_: leaving orphan favorites on `robustness_failed` rows; requiring `robustness_check_pass=true` before any favorite (rejected alternative)

### Robustness Check Pending

A Passed result (including current favorites) that has **not** been skip-stressed yet. Dashboard shows this as a distinct pending/yellow row background (no separate warning badge). Remains favorite-eligible. Ranks beyond the auto top-5 and legacy rows start here until a stress run completes.
_Avoid_: treating pending as failed; hiding pending from Passed

### Manual Robustness Check Trigger

Dashboard control labeled **Robustness check** on **Robustness Check Pending** Passed rows (yellow row background). Same interaction family as Favorite (enqueue worker → one **Robustness Check Optimization**). After a pass, the same control shows a disabled **Robust** label (no separate badge). After fail, hide it — no re-run control ever.
_Avoid_: a separate “No robustness check” warning badge; "Re-run" label or control; clickable Robustness check after `robustness_check_pass` or `robustness_failed`; requiring only a batch CLI with no per-row action

### No-Skip Winning Set

A **Survivor**'s winning `.set` always keeps `SKIP_TRADE_DAY=0` and `SKIP_MONTH=0` through main optimize/validate and after skip stress. Calendar skips exist only inside the stress grid.
_Avoid_: writing the lowest-DD skip pair into Best/Favorites; enabling SKIP\_\* as `Y` on committed base sets for the main opt path

### Base set

A `.set` file under your `MT5_SET_DIR` (or `--validate-set-dir`) defines the optimization **grid**. Each optimizable line has the form `VALUE||START||STEP||STOP||ENABLED`.

Nested layout example:

```
SetFiles/
  Classic/M5/Trend.set
  Classic/M15/Trend.set
  Classic/H1/Trend.set
  Classic/H4/Trend.set
  Classic/D1/Trend.set
  Classic/W1/Trend.set
```

### Permutated parameter

A base-set input whose line ends in `Y` (optimization enabled). Only these are permutated during optimization and are the subject of the step-usage report. Lines ending in `N` are fixed and ignored.

### Step

One discrete value in a permutated parameter's grid: `START, START+STEP, …, STOP`. Example: `LOOKBACK=20||20||20||100||Y` has steps `{20, 40, 60, 80, 100}`.

### Winning set

The `.set` file written for a Survivor (in `Best/sets/`) containing the single chosen value per parameter (no `||` grid fields). Source of the value a Survivor actually used for each Permutated parameter.

### Step usage

For a given Permutated parameter, the count of Survivors whose chosen value equals each Step (exact match — Survivor values are always grid values). Least-used Steps are candidates for removal to shrink the grid (less overfitting, faster optimization).

### Survivor matrix

A table with one row per Survivor and one column per Permutated parameter; each cell holds the value that Survivor chose. Carries identifying columns (base set, profile, symbol, timeframe, pass id) plus validation metrics.

### Value-frequency summary

Per Permutated parameter, the count (and distinct-symbol count and percentage) of Survivors that chose each Step, including zero-count Steps, ordered least-used first.

## Relationships

- Main optimize/validate produces **Survivors** with **No-Skip Winning Sets**; SKIP\_\* stay fixed at 0 / not permutated on that path.
- A **Robustness Check Optimization** is a separate CLI/final step on existing **Survivors** (winning params frozen; only skip params permutated).
- Per job, **auto** skip stress runs after that job’s validate on the top `min(5, survivor_count)` by `validation_score` (**no backfill**); **Manual Robustness Check Trigger** covers any remaining **Robustness Check Pending** row.
- A **Robustness Check Optimization** uses that Survivor's **Robustness Check Run Context** and enumerates 60 **Skip Combinations**.
- A **Robustness Check Gate** requires each combination's equity DD ≤ **Robustness Check Baseline DD** + **Robustness Check DD Margin** (+1.0 pp); outcome is **Robustness Check Status** (F1 fail / P1 pass / U1 not-run for ranks 6–15).
- **Robustness Check Pending** rows (yellow) are Passed without stress; **Manual Robustness Check Trigger** can stress one row via dashboard→worker.
- **Robustness Check Favorite Sync** auto-unfavorites on robustness fail; pre-robustness favorites are allowed.
- A **Base set** lives under one strategy folder and one **Chart Timeframe** folder.
- A **Base set** variant encodes a **Higher Timeframe** via the resolved `CLASSIC_TREND_TIMEFRAME` enum (`TrendM15`, `TrendH4`, …), not via separate `HTF*`/`TrendCurrent` files.
- **M5 Chart Support** applies to Classic — D1/W1 stay allowlisted opt-in **Chart Timeframes**, not defaults.
- **M5 Base-set Matrix** defines the Higher Timeframe range permutated by Classic's M5 `Trend` base set.
- **M5 Default Selection** puts M5 in the same default job matrix as M15/H1/H4.
- **M5 Grid Provenance** means M5 grids start as copies of M15 grids with TF enums adjusted.
- **M5 Higher-Timeframe Labels** keep detail-page Higher Timeframe display in sync with new stem suffixes.
- **M5 Delivery Scope** covers optimize → favorite → portfolio via existing opaque timeframe identity once M5 jobs can run; tests for TF contracts may change; date default stays shared with other TFs; grids commit only under `EAs/SetFiles/`; docs/validation copy update in same change.

## Example dialogue

> **Dev:** "Is M5 like D1/W1 — opt-in only?"
> **Domain expert:** "No. **M5 Chart Support** is first-class for Classic and in **M5 Default Selection** with M15/H1/H4. D1/W1 stay allowlisted opt-in."
>
> **Dev:** "Do favorites or portfolio need an M5 code path?"
> **Domain expert:** "No. Under **M5 Delivery Scope**, timeframe is opaque identity. Once M5 Survivors exist, favorite + portfolio already work."
>
> **Dev:** "Where do we commit the new grids?"
> **Domain expert:** "`EAs/SetFiles/` only, per **M5 Base-set Matrix** and **M5 Grid Provenance**. Package SetFiles stay local."
>
> **Dev:** "Is robustness check part of normal validate?"
> **Domain expert:** "No. Main opt/validate still builds **Survivors** with **No-Skip Winning Sets**. **Robustness Check Optimization** is a final step: auto top-5 after each job, plus **Manual Robustness Check Trigger** for **Robustness Check Pending** (yellow) rows."
>
> **Dev:** "Can I favorite before stress?"
> **Domain expert:** "Yes. Pending stays favorite-eligible. If stress later fails, **Robustness Check Favorite Sync** unfavorites. Pass sets `robustness_check_pass`; fail sets `passed=false` / `validation_pass=false`, records `robustness_failed`, and does not retain Passed status."
>
> **Dev:** "When is the Robustness check button visible?"
> **Domain expert:** "Actionable **Robustness check** only on Passed rows that never ran robustness (**Robustness Check Pending**, yellow row). After pass, disabled **Robust** label; after fail, hide — no re-run."

## Flagged ambiguities

- M5 means **Chart Timeframe** M5 (job period). Same-Chart-Timeframe Classic Higher Timeframe label is `TrendM5`; a longer Higher Timeframe than the chart uses `TrendM15` / `TrendH1` / `TrendH4` / `TrendD1`.
- Docs in same change: root README + package README + validation string + constants comment (not code-only).
- Grill closed 2026-08-02: shared understanding complete; ready for implementation plan / execute on request.
- "Monte Carlo" in the request meant **Robustness Check Optimization** / **Robustness Check Gate** — not a stochastic simulation.
- Baseline equity DD = **Robustness Check Baseline DD** (`realticks_equity_dd_pct`) — resolved.
- Margin = **Robustness Check DD Margin** (+1.0 pp absolute) — resolved.
- Winning `.set` = **No-Skip Winning Set** (`SKIP_*=0`); skip run is stress-only; main path does not permute SKIP — resolved.
- Candidate selection = top `min(5, N)` Survivors by `validation_score` per job; **no backfill** — resolved (supersedes earlier backfill-C).
- **Robustness Check Run Context** = scaled RISK + same from/to dates + real ticks — resolved.
- Invoke = separate CLI/final step; status written to CSV + optimizations dashboard — resolved.
- On fail: `passed=false` + `robustness_failed`, clear keep / `best_survivors` + Best artifact cleanup (F1); on pass: `robustness_check_pass=true` (P1); untested ranks beyond the auto top-5 unchanged (U1) — resolved.
- Skip opt tester = complete + real ticks + no forward (Optimization=1, Model=4, ForwardMode=0) — resolved.
- Favorites on fail = auto-unfavorite + portfolio rebuild (**Robustness Check Favorite Sync**, option A) — resolved.
- Untested / legacy Passed = **Robustness Check Pending** (yellow); favorite-eligible; per-row **Manual Robustness Check Trigger** — resolved.
- Invoke = **both**: auto top-5 after **each job’s** validate (option C+A chain) **and** manual button — resolved.
- Re-run = never; actionable **Robustness check** only while Passed + robustness not run; after pass show disabled **Robust**; after fail hide — resolved.
- Code note: validation today has no coded OHLC↔realticks 1% slack; +1.0 pp is skip-gate only.
- Grill closed 2026-08-05: Robustness Check shared understanding complete; ready for implementation plan / execute on request.
- **Calmar Validation Gate** grill closed 2026-08-12: shared understanding complete; ready for implementation plan / execute on request.
  - Gate = Calmar ≥ 1 (replaces CAGR); score still multiplies Calmar; CAGR logged only.
  - Reject/Soft Pass live token = `low_calmar`; soft-pass also accepts orphan `low_cagr` when Calmar missing.
  - CLI = `--min-validation-calmar` default 1; remove `--min-validation-cagr`.
  - Migration one-shot: DB + explicit CSV paths; re-gate Passed-only; compound → rewrite token only; tests+docs in same change. **Executed and script deleted on purpose (2026-08-12)** — do not restore `mt5_calmar_migrate.py`.
