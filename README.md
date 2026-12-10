# PositionRelay portfolio optimizer

Python tooling for MetaTrader 5 batch forward optimization, pass validation, and portfolio merging, plus the Docker image that runs it. [PositionRelay](https://positionrelay.com) Ultimate subscribers control it from `/dashboard/optimizations`.

This README is the **maintainer guide**: how the image is built, published, updated, rolled back and tested. Subscriber instructions live only in the web app: `/dashboard/setup` → **MT5 Optimizations** and the `/docs/optimizations` guide. Do not duplicate them here.

## Docker mental model

- **Image:** a read-only snapshot of the software: Wine, Xvfb, a portable MT5 install and the Python scripts in this folder. CI builds it from this folder and publishes it as `ghcr.io/razvantomegea/position-relay-portfolio-optimizer`. `:latest` moves with every publish; `:v1.2.126`-style tags never change.
- **Container:** one running copy of an image, named `positionrelay-optimizer`. Its environment variables and mounts are fixed when it is created with `docker run`. `docker restart` keeps the same image and the same variables. Using a new image or an edited env file means `docker rm -f` and `docker run` again.
- **Mount:** a folder made visible inside the container. A **bind mount** maps a host folder, for example `C:\PositionRelay\optimizer\Experts` to `/data/Experts`. A **named volume** (`positionrelay-mt5` at `/data`) is storage that Docker manages; it holds the MT5 install, tick history and tester cache, and survives `docker rm`.
- **Env file:** `--env-file optimizer.env` copies the variables into the container when it is created. Editing the file later changes nothing until the container is recreated.
- **Runtime flags (setup panel + `pnpm optimizer:recreate`):** `--hostname positionrelay-optimizer` keeps a stable machine identity across recreate; `--shm-size=2g` raises Docker’s default 64 MB `/dev/shm` so Wine/Xvfb and the RAM-backed tester auth inis have headroom (a tmpfs ceiling, not pre-allocated RAM). The entrypoint warns (and still starts) if `/dev/shm` is below 512 MB. Do **not** publish tester ports (`-p 3000-3015`); local agents stay on loopback inside the container.

### Optional operator-only flags

Not in the subscriber snippet. Add them yourself when needed:

- `--mac-address 02:42:ac:11:00:02` — only if a broker or tool is proven to key off the NIC. Market EAs remain unsupported (Wine prefix is not on the volume).
- `--cpuset-cpus=…` — pin the optimizer away from a live MT5 terminal on the same Linux host, or run them on separate machines. Pick cores that match the host; there is no universal list.

Deleting a container never deletes the image, the named volume or the host folder.

## Host folder layout

The setup panel and `scripts/setfiles-sync.mjs` use the same root: `C:\PositionRelay\optimizer` on Windows and `$HOME/PositionRelay/optimizer` elsewhere (override for scripts with `POSITIONRELAY_OPTIMIZER_DIR`).

| Host path              | Container path   | Mode       | Contents                                                                                                                                                                                                                                                                                                                                                 |
| ---------------------- | ---------------- | ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `optimizer.env`        | (`--env-file`)   | read once  | Subscriber variables; template [`optimizer.env.example`](optimizer.env.example)                                                                                                                                                                                                                                                                          |
| `operator.env`         | (`--env-file`)   | read once  | Operator-only variables; template [`operator.env.example`](operator.env.example)                                                                                                                                                                                                                                                                         |
| `Experts\`             | `/data/Experts`  | read-only  | Compiled `.ex5`; copied into `MQL5/Experts` on every start                                                                                                                                                                                                                                                                                               |
| `SetFiles\`            | `/data/SetFiles` | read-only  | Grids at `SetFiles\Classic\<timeframe>\<grid>.set`                                                                                                                                                                                                                                                                                                       |
| `Broker\servers.dat`   | `/data/Broker`   | read-only  | Broker server list from a working MT5 terminal; copied into the MT5 `config` folder on start                                                                                                                                                                                                                                                             |
| `Broker\accounts.json` | `/data/Broker`   | read-only  | Optional extra broker accounts (one per company); copy the shape from [`accounts.json.example`](accounts.json.example). `company` must be the full MT5 account company string (not a brand nickname). Restart the container after editing this file. `optimizer.env` remains account id `default` after every restart. Credentials never leave the host. |
| `PortfolioSource\`     | `/opt/eas`       | read-only  | Operator EA `.mq5` + `include/*.mqh` for portfolio builds / compile-at-boot                                                                                                                                                                                                                                                                              |
| `reports\`             | `/data/reports`  | read/write | Optimization reports, `Best/` and `Favorites/`                                                                                                                                                                                                                                                                                                           |
| (named volume)         | `/data`          | read/write | `positionrelay-mt5`: MT5 program, tick history, tester cache                                                                                                                                                                                                                                                                                             |

From the monorepo root, `pnpm optimizer:prepare` stages that host folder for operators: copies this package's `optimizer.env` and `operator.env`, runs `pnpm setfiles:sync`, copies the EA source into `PortfolioSource\`, ensures `Experts\<EA>.ex5` (reuses a current MT5 Experts binary or compiles with MetaEditor), and copies `Broker\servers.dat` from the local MT5 data folder when the host copy is missing. EA stem comes from `MT5_EXPERT` / `PORTFOLIO_EA` (default `TrendReversal`). `pnpm setfiles:sync` alone still syncs only grids and keeps custom host files; `pnpm setfiles:sync:check` reports differences without writing. Repo grids are never baked into the image. `pnpm optimizer:recreate` removes and re-runs `positionrelay-optimizer` from the official GHCR image with that host folder (setup-panel mounts; mounts `PortfolioSource` → `/opt/eas` only when that directory exists). For unpublished worker fixes, `pnpm optimizer:recreate:local` overlays monorepo package `*.py` onto `/opt/optimizer/` for local Docker testing — then switch back with `pnpm optimizer:recreate`. Neither command pulls a new image.

## Release and publish flow

1. **Pull request into `main`:** the `verify` job in [`release.yml`](../../.github/workflows/release.yml) runs the Node checks, `pnpm test:setfiles-sync`, this package's `pytest`, and `bash -n` on the Docker scripts. The PR must bump the app version (`pnpm version:bump`); the version gate fails otherwise.
2. **Merge:** `verify` runs again, then `release` tags `vX.Y.Z` from `package.json` and creates the GitHub release.
3. **`publish-optimizer`** runs after `release`, and only when this folder or `.dockerignore` changed in the push. It builds the amd64 image with `--build-arg OPTIMIZER_IMAGE_VERSION=X.Y.Z`, checks that the version label and `OPTIMIZER_IMAGE_VERSION` match the release, runs [`docker/check-image.sh`](docker/check-image.sh), and pushes `:latest` and `:vX.Y.Z`. The check fails the build on any `.git`, env file, grid, test or local artifact; any `.mq5`/`.mqh`/`.ex5`/`.set` outside MetaQuotes' stock `/opt/mt5/MQL5` tree other than `TickPrefetch.mq5` and `SymbolCatalog.mq5` (both required under `/opt/optimizer/mql5/`); and any repo EA name (the stems of `EAs/**/*.mq5` and `*.mqh`, plus `PRIVATE_EA_NAMES`) in image labels, ENV, file paths, or file contents under `/opt`. Run it locally with `bash packages/position-relay-portfolio-optimizer/docker/check-image.sh <image>` from the monorepo root. The build context is a whitelist (root `.dockerignore`): only this package, minus tests, docs, grids and MQL sources, ever reaches Docker.
4. A commit message containing `[skip release]` skips both `release` and `publish-optimizer`.

The job uses `GITHUB_TOKEN` with `packages: write`. After the **first** push to a new package name, open GitHub → Packages → `position-relay-portfolio-optimizer` → **Package settings**: set visibility to **Public** (CI never changes it) and, if a later push is rejected, grant this repository Actions write access. Confirm with a logged-out `docker pull ghcr.io/razvantomegea/position-relay-portfolio-optimizer:latest`.

Before the first public rollout, complete the [real broker acceptance run](../../docs/architecture/hosted-optimizer-sandbox-spike.md) from dashboard Start through optimize, validate, Stop and Clean. CI cannot prove Wine tester behavior against a broker under load; the spike records this run as outstanding. Keep the package private until that result is checked.

If `publish-optimizer` fails, a later push that does not touch this folder will **not** retry it. Re-run the failed job from the Actions tab; it rebuilds the same commit.

## Updating a running optimizer

Wait for any active batch to finish, then:

```powershell
docker pull ghcr.io/razvantomegea/position-relay-portfolio-optimizer:latest
docker rm -f positionrelay-optimizer
# then the same docker run command as before (from the setup panel)
```

The MT5 install, tick history and tester cache stay on the `positionrelay-mt5` volume, and reports stay in the host folder. When the image ships a newer MT5, the start log prints a `NOTE`; recreate once with `-e MT5_REFRESH_PROGRAM=1` to refresh the MT5 program files (ticks, tester cache, config, logs, `MQL5`, profiles and `Files` are kept), then drop the flag.

Check what a container runs: `docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' positionrelay-optimizer`. The first log line after start also prints `Starting optimizer heartbeat (image X.Y.Z)`.

## Rolling back

Recreate the container from a fixed tag instead of `:latest`:

```powershell
docker rm -f positionrelay-optimizer
# same docker run command, with the last image replaced by:
#   ghcr.io/razvantomegea/position-relay-portfolio-optimizer:v1.2.125
```

Available tags are listed on the GitHub Packages page. Do not roll back to the pre-rename `positionrelay-mt5-optimizer` image: it predates `docker/check-image.sh` and fails it. To roll forward again, run the start command with `:latest`.

## Build and test locally

From the monorepo root, `pnpm optimizer:local:dev` starts the local Next.js API on port 4000, waits for it to listen, then recreates the local optimizer container. It defaults to `/mnt/c/Users/razva/PositionRelay/optimizer` in WSL (or `C:\Users\razva\PositionRelay\optimizer` on Windows); set `POSITIONRELAY_OPTIMIZER_DIR` to override the host folder. The API remains running until Ctrl+C; the optimizer container stays running after the command exits.

```powershell
cd packages/position-relay-portfolio-optimizer
python -m pip install -r requirements-dev.txt
python -m pytest -q
cd ../..
docker build --platform linux/amd64 -f packages/position-relay-portfolio-optimizer/docker/Dockerfile `
  --build-arg OPTIMIZER_IMAGE_VERSION=local -t position-relay-portfolio-optimizer:local .
```

Check the image contents the same way CI does:

```powershell
docker run --rm --entrypoint sh position-relay-portfolio-optimizer:local -ec '
  test -z "$(find /opt/optimizer \( -name .git -o -name ".env*" -o -name "*.env" -o -name "*.ex5" -o -name "test_*.py" \) -print -quit)"
  test -z "$(find /opt/optimizer/SetFiles -type f -print -quit)"
  echo clean'
```

To run the local image against your host folder, stop your normal container first (`docker stop positionrelay-optimizer`): two workers with the same User ID would both poll for dashboard commands. Use the setup panel's `docker run` command with a different `--name` and `position-relay-portfolio-optimizer:local` as the image, then `docker start positionrelay-optimizer` when you are done.

## Env files

| File            | Who        | Template                                         | How it is loaded                                                          |
| --------------- | ---------- | ------------------------------------------------ | ------------------------------------------------------------------------- |
| `optimizer.env` | Subscriber | [`optimizer.env.example`](optimizer.env.example) | `docker run --env-file`; native runs: copy to `.env` in this folder       |
| `operator.env`  | You only   | [`operator.env.example`](operator.env.example)   | Docker: a second `--env-file`; native runs: `operator.env` in this folder |

Native scripts load `.env.local`, then `.env`, then `operator.env` from this folder; a variable already set in the process environment wins. All `*.env` files are gitignored and excluded from the image. Never put `BACKTEST_SAMPLE_SIGNING_SECRET` in a subscriber file or a subscriber-facing doc.

At first boot, the broker login file is created in the container's memory-backed `/dev/shm` and removed after the attempt. The entrypoint also removes any `login.ini` left in the persistent volume by an older image. Keep `MT5_LOGIN`, `MT5_PASSWORD`, and `MT5_SERVER` in `optimizer.env` for as long as you run Strategy Tester jobs: Wine/portable MT5 rejects `[Tester] Login=` alone with “tester not started because the account is not specified”. The entrypoint copies those three values into `/dev/shm/mt5_common_auth.ini`, then unsets `MT5_PASSWORD` from the worker process. Each Wine optimize/validate run keeps its full `[Common]` + `[Tester]` launch ini in `/dev/shm` until MT5 exits; the persisted job ini omits `Password=` from the start. Native Windows runs still scrub `Password=` from the job ini after the tester exits.

### Parameter grid layout

Dashboard runs use the `Classic` strategy, so grids must be at `SetFiles/Classic/<timeframe>/<grid>.set` (for example `SetFiles/Classic/M15/MyGrid.set`). Loose `.set` files directly in `SetFiles/` are discovered as `Default` and a dashboard batch fails with `Unknown strategies`.

### Portfolio building

`mt5_portfolio_favorites.py` inlines the portfolio EA source (`PORTFOLIO_EA`, default the `MT5_EXPERT` stem) and its local `include/*.mqh` files. Verified metrics need that source to hash to `lib/optimizations/canonical-ea-revision.json`, so portfolio building supports only the canonical EA and requires its source (a compiled `.ex5` is not enough). The public image does not ship it. Operators place the supported `<EA>.mq5` and `include/*.mqh` in a host `PortfolioSource` folder, then add a read-only source mount immediately before the image name in the dashboard's Docker start command:

```powershell
-v C:\PositionRelay\optimizer\PortfolioSource:/opt/eas:ro `
```

On Linux or Intel macOS, use `-v "$HOME/PositionRelay/optimizer/PortfolioSource:/opt/eas:ro" \` instead. Recreate the container so the mount takes effect. Without the source, the portfolio command fails with an explicit "source not available" error. Subscribers running their own `.ex5` can optimize, validate, and favorite, but not build portfolios.

Combined-portfolio certification reads the EA's `FILE_COMMON` equity JSON via `mt5_common_files_dir()`. On native Windows that is `%APPDATA%\MetaQuotes\Terminal\Common\Files`. In the Docker image the entrypoint sets `APPDATA` to `$WINEPREFIX/drive_c/users/root/AppData/Roaming` (and the Python helper falls back the same way) so a successful tester run is not mis-reported as a missing export.

### Container CLI helpers

| Workflow        | Command                                                                  |
| --------------- | ------------------------------------------------------------------------ |
| Sync favorites  | `docker exec positionrelay-optimizer python3 mt5_sync_favorites.py`      |
| Build portfolio | `docker exec positionrelay-optimizer python3 mt5_portfolio_favorites.py` |
| Stop MT5 stack  | `docker exec positionrelay-optimizer python3 mt5_stop.py`                |
| Clean cache     | `docker exec positionrelay-optimizer python3 mt5_clean_cache.py`         |

## What is included (package)

| Script                            | Purpose                                                                                               |
| --------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `mt5_heartbeat.py`                | Poll PositionRelay API; run dashboard Start/Stop/Clean/Resume                                         |
| `start_mt5_heartbeat.bat`         | Launch `mt5_heartbeat.py` from this folder (visible console) — operator / native Windows              |
| `install_heartbeat_startup.bat`   | Install Windows Startup shortcut for the heartbeat worker — operator                                  |
| `uninstall_heartbeat_startup.bat` | Remove the Windows Startup heartbeat shortcut — operator                                              |
| `mt5_stop.py`                     | Stop `terminal64.exe`, leftover `metatester64.exe` agents, batch Python, and free localhost:3000–3015 |
| `mt5_clean_cache.py`              | Clear MT5 tester cache and local batch artifacts                                                      |
| `mt5_sync_favorites.py`           | Copy dashboard favorites from `Best/` to `Favorites/`                                                 |
| `mt5_batch_optimize.py`           | Batch forward optimization + per-job validation                                                       |
| `mt5_opt_report.py`               | Optimization XML parsing and candidate filters                                                        |
| `mt5_equity_metrics.py`           | Equity-curve metrics from backtest HTML                                                               |
| `mt5_db_report.py`                | Push run status and validation rows to Postgres                                                       |
| `mt5_portfolio_favorites.py`      | Merge dashboard favorites into per-company portfolio snapshots                                        |
| `mt5_portfolio_merge.py`          | Trade-by-trade portfolio merge helpers                                                                |
| `mt5_favorite_strategy.py`        | Copy a survivor's `.set` + reports from `Best/` to `Favorites/`                                       |
| `mt5_robustness_check.py`         | Robustness Check stress: skip-day×skip-month combos on real ticks                                     |
| `mt5_tester_runtime.py`           | Shared tester ini / report-path / terminal helpers                                                    |
| `mt5_ea_inputs.py`                | Env-overridable EA input names and skip grids                                                         |
| `mt5_step_usage.py`               | Excel workbook: which grid steps survivors used                                                       |
| `mt5_set_files.py`                | Generic `.set` discovery (nested or flat layouts)                                                     |
| `docker/`                         | Wine + Xvfb + MT5 image build (Dockerfile, entrypoint)                                                |

## What is **not** included in the image

- **`.set` parameter grids** — mount your own under `/data/SetFiles`.
- MQ5 Expert Advisors — mount compiled `.ex5` under `/data/Experts` and select one with `MT5_EXPERT` (e.g. `<YourExpert>.ex5`). Operators can instead mount sources at `/opt/eas`; every top-level `*.mq5` there (with `include/*.mqh`) compiles at boot.
- Subscriber heartbeat access to optimization data is handled by the PositionRelay API. Operator-only reporting commands may use Postgres when explicitly configured.

## Operator / monorepo (native Windows)

For engineers working in this monorepo package folder (not the subscriber path).

### Requirements

- Windows with **MetaTrader 5** (`terminal64.exe`)
- Python **3.10+** — `pip install -r requirements.txt` (`defusedxml` for report XML parsing). To run package tests, install `requirements-dev.txt` instead.
- Compiled EA (`.ex5`) in your MT5 `MQL5\Experts` folder
- Active Ultimate `POSITIONRELAY_USER_ID` (or `POSITIONRELAY_SKIP_ACCESS_CHECK=1` for local API mocks)

### Setup

1. Open a terminal in this package folder.
2. `pip install -r requirements.txt`
3. Copy [`optimizer.env.example`](optimizer.env.example) to `optimizer.env` and [`operator.env.example`](operator.env.example) to `operator.env` in this package folder (both required). Set `POSITIONRELAY_USER_ID` + `MT5_EXPERT` in `optimizer.env`. For native Python scripts in this folder, also copy `optimizer.env` to `.env` (see [Env files](#env-files)).
4. From the monorepo root, run `pnpm optimizer:prepare` to stage `C:\PositionRelay\optimizer` (copies those env files, plus SetFiles, PortfolioSource, Experts `.ex5`, Broker). Or run `pnpm setfiles:sync` alone for grids, and set `MT5_SET_DIR` for a custom grid folder (see layouts below).
5. Install your EA in MetaTrader 5 (`File → Open Data Folder → MQL5\Experts`) when running natively outside Docker.
6. Run `python mt5_heartbeat.py` so the dashboard controls this machine.

Scripts load `.env.local`, `.env` and `operator.env` from this folder (see [Env files](#env-files)).

### Operator commands

From **this folder**, run Python directly:

| Workflow                         | Command                                                                                                                          |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| Dashboard worker                 | `python mt5_heartbeat.py`                                                                                                        |
| Dashboard worker (bat)           | `.\start_mt5_heartbeat.bat`                                                                                                      |
| Install heartbeat on startup     | `.\install_heartbeat_startup.bat`                                                                                                |
| Uninstall heartbeat startup      | `.\uninstall_heartbeat_startup.bat`                                                                                              |
| Full batch optimize + validate   | `python mt5_batch_optimize.py --expert <YourExpert>.ex5 --from-date 2014.07.02 --to-date 2026.07.02`                             |
| Batch optimize only              | add `--no-validate` to the optimize command                                                                                      |
| Re-validate `reports/`           | `python mt5_batch_optimize.py --validate-only`                                                                                   |
| Stop MT5 + tester agents + batch | `python mt5_stop.py`                                                                                                             |
| Clean cache + artifacts          | `python mt5_clean_cache.py` (local only; dashboard **Clean** also clears optimization DB rows for your user and keeps favorites) |
| Preview clean                    | `python mt5_clean_cache.py --dry-run`                                                                                            |
| Cache only                       | `python mt5_clean_cache.py --cache-only`                                                                                         |
| Artifacts only                   | `python mt5_clean_cache.py --artifacts-only`                                                                                     |
| Sync favorites                   | `python mt5_sync_favorites.py`                                                                                                   |
| Build portfolio                  | `python mt5_portfolio_favorites.py`                                                                                              |
| Step-usage report                | `python mt5_step_usage.py`                                                                                                       |
| Robustness check (one Survivor)  | `python mt5_robustness_check.py --set-file … --symbol … --timeframe … --from-date … --to-date … --baseline-dd … --expert …`      |
| Unit tests                       | `python -m pytest -q`                                                                                                            |

Scripts detect the optimizer host `SetFiles/` folder first (`C:\PositionRelay\optimizer\SetFiles` on Windows, `$HOME/PositionRelay/optimizer/SetFiles` elsewhere), then the monorepo `EAs/SetFiles` source. Override with `MT5_SET_DIR` or `--validate-set-dir` for another folder. The old package-local `SetFiles/` copy is no longer used. `pnpm setfiles:sync` keeps custom host grids and backs up changed files under `.setfiles-sync-backups/` next to the mounted folder.

### Nested (strategy + chart timeframe)

```
SetFiles/
  Classic/
    M5/
      Trend.set
    M15/
      Trend.set
    H1/
      Trend.set
    H4/
      Trend.set
    D1/
      Trend.set
    W1/
      Trend.set
```

Staged for MT5 as flat names like `Classic_M15_Trend.set`. Chart TFs beyond the CLI default (M5/M15/H1/H4) are valid when matching folders exist under `Classic` (e.g. `D1`/`W1`, allowlisted but not pre-selected).

### Flat

```
SetFiles/
  EURUSD_M15_grid.set
  GBPUSD_H1_grid.set
```

Restrict runs with `--strategies Classic` (nested) or `--strategies Default` (flat).

## Environment variables

| Variable                                    | File            | Required    | Description                                                                                                                  |
| ------------------------------------------- | --------------- | ----------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `POSITIONRELAY_USER_ID`                     | `optimizer.env` | Yes         | PositionRelay User ID (Ultimate plan)                                                                                        |
| `MT5_EXPERT`                                | `optimizer.env` | Yes\*\*     | Compiled EA in `MQL5\Experts` (e.g. `MyEA.ex5`)                                                                              |
| `MT5_LOGIN` / `MT5_PASSWORD` / `MT5_SERVER` | `optimizer.env` | Docker      | Broker account for first-boot login and every Strategy Tester `[Common]` auth inject                                         |
| `MT5_COMPANY`                               | `optimizer.env` | Recommended | Full MT5 account company string (same as report Company; e.g. `FTMO Global Markets Ltd`, not `FTMO`) for the default account |
| `MT5_SET_DIR`                               | `operator.env`  | No\*        | Folder with `.set` grids (default: optimizer host `SetFiles`, then `../../EAs/SetFiles`)                                     |
| `POSITIONRELAY_OPTIMIZER_DIR`               | `operator.env`  | No          | Optimizer host root (default `C:\PositionRelay\optimizer` / `$HOME/PositionRelay/optimizer`)                                 |
| `MT5_TERMINAL`                              | `operator.env`  | No          | Path to `terminal64.exe` (else first existing of FTMO / MetaTrader 5 install)                                                |
| `MT5_RISK_INPUT`                            | `operator.env`  | No          | EA risk input name (default: `RISK`)                                                                                         |
| `MT5_SKIP_DAY_INPUT`                        | `operator.env`  | No          | Skip-day input name (default: `SKIP_TRADE_DAY`)                                                                              |
| `MT5_SKIP_MONTH_INPUT`                      | `operator.env`  | No          | Skip-month input name (default: `SKIP_MONTH`)                                                                                |
| `MT5_SKIP_DAY_GRID`                         | `operator.env`  | No          | Skip-day optimize grid (default: `0\|\|1\|\|1\|\|5\|\|Y`)                                                                    |
| `MT5_SKIP_MONTH_GRID`                       | `operator.env`  | No          | Skip-month optimize grid (default: `0\|\|1\|\|1\|\|12\|\|Y`)                                                                 |
| `POSITIONRELAY_API_BASE_URL`                | `operator.env`  | No          | API host (default: `https://positionrelay.com`, same as MT5 EAs)                                                             |
| `POSITIONRELAY_SKIP_ACCESS_CHECK`           | `operator.env`  | No          | `1` to skip subscription check (local dev only)                                                                              |
| `BACKTEST_SAMPLE_SIGNING_SECRET`            | `operator.env`  | Operator    | 32+ byte secret shared with the server; trusted operator PC only                                                             |
| `BACKTEST_SAMPLE_SERVER_UTC_OFFSET_MINUTES` | `operator.env`  | Operator    | Broker server offset from UTC at the sample cutoff; e.g. `120` for UTC+2                                                     |
| `OPTIMIZER_IMAGE_VERSION`                   | (image)         | —           | Set at build time from the release version; do not override                                                                  |

\*Required when neither the optimizer host folder nor the monorepo source has `.set` files and you do not pass `--validate-set-dir`.

\*\*Or pass `--expert` on every optimization run (not needed for `--validate-only`).

## How the pipeline works

Default mode (**optimize + validate**) runs this sequence for each job (symbol × timeframe × `.set` file):

1. Build one Strategy Tester `.ini` in `generated_configs/`.
2. Copy the `.set` file into `<mt5-data>/MQL5/Profiles/Tester` and launch `terminal64.exe /config:…`.
3. Wait for optimization to finish (`ShutdownTerminal=1` closes MT5).
4. Parse the forward optimization XML report, select top passes, and run OHLC + real-ticks backtests. Tester launches (including `Model=4` and tick prefetch) open the terminal maximized and focused so you can watch progress.
5. Copy surviving parameter sets and reports into `reports/Best/`.

When linked to the PositionRelay dashboard (heartbeat worker running), `mt5_db_report.py` pushes job progress and validation rows through the PositionRelay API.

MT5 ignores `[Tester]` config when another `terminal64.exe` is already running. Local tester agents bind **`127.0.0.1:3000`**, the same default as Next.js (`pnpm dev`). Preflight kills foreign listeners on **:3000** by PID (e.g. Next.js) before launching the tester; if the port is still occupied afterward, the run fails rather than producing empty stub reports / `tester agent authorization error`. `python mt5_stop.py` (and each finished/timeout optimization job) kills leftover `metatester64.exe` agents and frees **3000–3015** of MT5 listeners only — it does not stop a restarted `pnpm dev`. Do not run a second MT5 terminal in parallel.

Set `MT5_DATA_DIR` or pass `--mt5-data` when auto-detection fails (e.g. `%APPDATA%\MetaQuotes\Terminal\<id>`).

## Example runs

All examples assume you are in this folder and `.env` is configured.

### Full batch — optimize + validate (default)

Runs every discovered `.set` × symbol × timeframe, validates top passes after each job:

```powershell
python mt5_batch_optimize.py `
  --from-date 2020.01.01 `
  --to-date 2025.12.31 `
  --terminal "C:\Program Files\MetaTrader FTMO\terminal64.exe"
```

### Optimize only — skip validation

Useful when you want raw optimization reports first and will validate later:

```powershell
python mt5_batch_optimize.py `
  --from-date 2020.01.01 `
  --to-date 2025.12.31 `
  --no-validate
```

### Validate only — re-run gates on existing reports

Re-processes XML already in `reports/` without launching new optimizations. Honors `--symbols` and `--timeframes`:

```powershell
python mt5_batch_optimize.py --validate-only --verbose
```

Single job:

```powershell
python mt5_batch_optimize.py --validate-only `
  --symbols EURUSD --timeframes M15 `
  --param-files ../../EAs/SetFiles/Classic/M15/Trend.set `
  --from-date 2020.01.01 --to-date 2025.12.31 --verbose
```

**No candidates after optimization?** Check forward-selection counts in `--verbose` output (`back_sharpe`, `forward_sharpe`, `forward_result` rejections).

**No survivors after validation?** Check `reject_reason` in `best_summary.csv` for `low_calmar`, `holding_too_long`, `low_validation_sharpe`, `high_equity_dd`, `dd_fail`, `risk_scaling_zero_dd`, or `risk_scaling_probe_failed`. Empty stub reports (`deposit=0`, `bars=0`) usually mean **localhost:3000 was taken** during the run — preflight normally clears foreign listeners (e.g. `pnpm dev`); if something rebinds mid-batch, stop it and retry.

### Resume after interruption

Skip jobs whose optimization reports already exist:

```powershell
python mt5_batch_optimize.py `
  --from-date 2020.01.01 `
  --to-date 2025.12.31 `
  --resume
```

### Narrow the job matrix

```powershell
python mt5_batch_optimize.py `
  --from-date 2020.01.01 `
  --to-date 2025.12.31 `
  --symbols EURUSD GBPUSD `
  --timeframes M15 H1 `
  --strategies Classic
```

### Slow complete optimization (real ticks)

Default is fast genetic on 1-minute OHLC. For complete optimization on every tick:

```powershell
python mt5_batch_optimize.py `
  --from-date 2020.01.01 `
  --to-date 2025.12.31 `
  --complete-opt
```

### Survivor step-usage report

After validation, generate an Excel workbook showing which optimization grid steps the kept survivors used:

```powershell
python mt5_step_usage.py
```

Reads `reports/Best/best_survivors.csv`, compares chosen values to permutated (`Y`) inputs in `SetFiles/**`, writes `reports/step_usage.xlsx`. Domain terms: [CONTEXT.md](CONTEXT.md).

Workbook sheets:

- `Survivors` — one row per kept survivor with validation metrics and one column per permutated input
- `ValueCounts` — global counts per base `.set`, parameter, and grid value (including zero-use values)
- One detail sheet per base `.set` — survivor matrix, value counts, and per-parameter bar charts

```powershell
python mt5_step_usage.py --best-dir "C:\path\to\Best" --out reports/custom_step_usage.xlsx --allow-empty
```

### Per-company favorites portfolio

Build one real-tick MT5 Strategy Tester run **per broker company** with all favorited configurations of the portfolio EA on a shared hedging account. The tester supplies the combined balance, floating equity, drawdowns, profit, and ratios. Source test windows may be disjoint; each configuration runs only within its own window while the account balance carries forward through gaps. A Python deal merge remains available for diagnosis and is not published as verified performance.

```powershell
python mt5_portfolio_favorites.py
```

Requires `POSITIONRELAY_USER_ID`, local real-tick reports and `.set` files, and an available MT5 terminal with matching tester history. With the heartbeat worker running, adding or removing a favorite queues an automatic rebuild for the active broker company only. Add is disabled during an active optimization batch; remove remains available and its file move and rebuild wait until the batch ends. Adjacent favorite changes use one rebuild. The dashboard hides stale metrics and shows a refresh error if the MT5 test fails. Missing reports or a tester memory abort store an `unavailable` snapshot for the active company; other companies' snapshots stay untouched. The standalone command above still prepares every company for manual rebuild or migration from the old merged `all-favorites` snapshot; use `--company NAME` to target one broker. The combined tester has no fixed configuration-count cap, but a run stops if local tester agents exceed 16 GB of working memory by default (`MT5_PORTFOLIO_MEMORY_LIMIT_MB` can raise this on a larger machine); this leaves the portfolio unavailable instead of publishing partial metrics.

On a trusted operator PC, configure both Backtest Sample variables above to compile and attest a Strategy Tester-only `.ex5` after verification. The offset converts end-of-build-date UTC to the broker's simulated tester time. If either variable is absent or sample compilation/upload fails, the verified portfolio remains available without a sample. Never copy the signing secret to subscriber or provider machines.

After a dashboard broker switch, the worker syncs favorite files and refreshes the newly active broker's portfolio automatically. Other brokers' snapshots are left untouched. The switch command reports a refresh failure if required local tester reports or sets are missing. The heartbeat can stay open; a test already in progress still has to finish or be stopped before switching.

### Run unit tests

```powershell
python -m pytest -q
```

## Modes summary

| Mode                          | Command                                                  | Behavior                        |
| ----------------------------- | -------------------------------------------------------- | ------------------------------- |
| Optimize + validate (default) | `python mt5_batch_optimize.py --from-date … --to-date …` | Full pipeline per job           |
| Optimize only                 | add `--no-validate`                                      | Skip validation after each job  |
| Validate only                 | `python mt5_batch_optimize.py --validate-only`           | Re-validate existing `reports/` |

## Default job matrix

- **Symbols:** 28 majors/crosses (EURUSD, GBPUSD, … CHFJPY) — override with `--symbols`
- **Timeframes:** M5, M15, H1, H4 — override with `--timeframes` (e.g. add `D1` `W1`, allowlisted but not default, when Classic SetFiles exist for those chart TFs)
- **Param files:** all `.set` files under `SetFiles/` (auto-discovered). Staged as flat names like `Classic_M15_Trend.set`. Job count = param files × symbols × `DEFAULT_RUNS_PER_SET_FILE` (default **1** per file).
- **Expert:** `MT5_EXPERT` env or `--expert`
- **Forward mode:** `2` (built-in forward split; use `--forward-date` when `--forward-mode=4`)

## Validation logic

Each `.set` file is scheduled **`DEFAULT_RUNS_PER_SET_FILE` times** (default **1**) per symbol/timeframe. Every run gets a unique report stem and is validated independently.

Parses `reports/*.xml` (see [Forward data](#forward-data) below).

| Step                              | Behavior                                                                                                                                                                                                           |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Forward 1/3, Custom max criterion | INI defaults: `ForwardMode=2`, `OptimizationCriterion=6`                                                                                                                                                           |
| Optimization engine               | Fast genetic (`--optimization 2`) on 1-minute OHLC (`--model 1`); use `--complete-opt` for slow complete + real ticks                                                                                              |
| Custom-desc scan                  | Sort by in-sample **Custom/Result** descending; stop when Custom/Result **< 6**                                                                                                                                    |
| Back gates (per row in scan)      | Sharpe **≥ 1.0** (`--min-sharpe`)                                                                                                                                                                                  |
| Forward gates (per row)           | Forward Sharpe **≥ 1.0** (`--min-sharpe`), forward Result **≥ 3** (required)                                                                                                                                       |
| Pick from optimization            | Rank survivors by **Custom + forward Result**; take top `--validate-top-n-per-symbol` (default **25**) per symbol                                                                                                  |
| Risk scaling (OHLC measure)       | One OHLC backtest at baseline RISK → set RISK once: `RISK × target / equity_DD` (scale-up or scale-down, including RISK **&lt; 1**); clamp RISK to **≥ 0.1**. OHLC DD is the scale input only — not a reject gate. |
| Real-ticks backtest (model 4)     | **One** full-period backtest at the scaled RISK                                                                                                                                                                    |
| Real-ticks validation gates       | Sharpe **≥ 1.0**, Calmar **≥ 1.0**, max holding **≤ 365** calendar days (FIFO lot slices; open lots use last deal time), equity DD **≤ target × 1.12** (default target 15 → ceiling **16.8**) on real ticks only   |
| Final ranking among survivors     | Composite `validation_score` on real ticks; keep top `--validate-top-n-per-symbol` (same cap as pick-from-optimization; default **25**)                                                                            |

Recovery, LR Correlation, CAGR, K-Ratio, stagnation, ulcer index, time under water, and margin level are **logged** in `best_summary.csv` but **not** rejection gates. Calmar is both a gate and a factor in `validation_score`. Max holding is a gate only (not in `validation_score`).

Dashboard soft-pass treats return-only rejects as amber “low return”: live token `low_calmar`, plus orphan historical `low_cagr` when Calmar is missing. A one-shot DB/CSV migrator rewrote eligible `low_cagr` rows and was removed on purpose.

### Forward data

Three sources (checked in order):

1. **Inline columns** — `Back Result` and `Forward Result` in the same `.xml`. Sharpe/Recovery on each row are treated as **forward-period** metrics; `Back Result` replaces in-sample `Custom` for forward selection.
2. **Merged files** — `report.xml` (in-sample) + `report.forward.xml` joined on `Pass`.
3. **No forward data** — validation is skipped (batch) / refused; re-run optimization. Partial back reports without `.forward.xml` are deleted before the next opt attempt.

### Optimization report columns

The parser in [`mt5_opt_report.py`](mt5_opt_report.py) maps headers automatically. Standard English MT5 export:

| Metric                            | Typical column                  |
| --------------------------------- | ------------------------------- |
| Pass                              | `Pass`                          |
| Custom (optimization criterion)   | `Custom` or `Result`            |
| Sharpe                            | `Sharpe Ratio`                  |
| Recovery                          | `Recovery Factor`               |
| Equity DD                         | `Equity DD %`                   |
| Trades                            | `Trades`                        |
| Profit                            | `Profit`                        |
| Back / Forward (UI combined view) | `Back Result`, `Forward Result` |

Override any column with `--col-sharpe`, `--col-recovery`, `--col-custom`, etc.

### Validation CSVs

**`best_summary.csv`** — all validated rows (appended across jobs). Key columns: gate metrics `validation_sharpe`, `validation_calmar`, `validation_max_holding_days`, `validation_pass`, and `reject_reason` (`low_calmar`, `holding_too_long`, `low_validation_sharpe`, `high_equity_dd`, `risk_scaling_zero_dd`, `risk_scaling_probe_failed`, `dd_fail`, `missing_validation_metrics`, `backtest_error`). Informational columns include `validation_cagr_pct`, `validation_recovery`, `validation_score`, equity-quality metrics, DD %, and risk-scaling fields.

**`best_survivors.csv`** — subset where `keep=true` (header-only when none pass).

### Robustness Check (calendar-skip stress)

After each job’s validate (unless `--no-robustness-check`, or dashboard Start/Resume with **Run robustness check after validate** unchecked → `robustnessCheck: false`), the top **5** Survivors by `validation_score` are stress-tested automatically when their `.set` declares the configured skip-day/skip-month inputs (defaults `SKIP_TRADE_DAY` / `SKIP_MONTH`; override via `MT5_SKIP_*`):

1. Freeze the winning `.set` (keep `SKIP_*=0` on the Survivor).
2. Run complete optimization (`Optimization=1`, `Model=4`, `ForwardMode=0`) with only the configured skip grids (default 5×12 = 60 combos; count follows `MT5_SKIP_*_GRID`) at the Survivor’s scaled RISK and date window.
3. **Gate:** every combo’s equity DD ≤ `realticks_equity_dd_pct` + **1.0** pp.
4. **Pass:** `robustness_check_pass=true` (Survivor unchanged, still no-skip).  
   **Fail:** `reject_reason=robustness_failed`, `keep=false`, remove Best artifacts; auto-unfavorite if favorited.

Dashboard: Passed/Favorites rows without a robustness check use a yellow row background and a **Robustness check** button (manual, any pending Passed). After a pass the same control shows disabled **Robust**; after fail it hides. Domain terms: [CONTEXT.md](CONTEXT.md).

### Survivor output (`reports/Best/`)

| Path                 | Contents                                            |
| -------------------- | --------------------------------------------------- |
| `sets/`              | Winning `.set` files                                |
| `reports/<symbol>/`  | OHLC + real-ticks reports + source optimization XML |
| `best_summary.csv`   | All validation rows (appended across jobs)          |
| `best_survivors.csv` | Rows where `keep=true`                              |

Override output folder with `--best-dir`.

## PositionRelay dashboard integration

Ultimate subscribers control runs from `/dashboard/optimizations` while the Docker worker (or an operator native heartbeat) polls the API every **10 seconds**.

### Subscribers (Docker)

Subscribers follow the in-app Setup tab (`/dashboard/setup` → **MT5 Optimizations**). Start/Stop/Clean/Resume, favorites moves, and portfolio rebuilds run inside the container. Host `reports/` stays visible after `docker rm`.

### Operators (native Windows heartbeat)

1. Configure `.env` in this folder (`POSITIONRELAY_USER_ID`, `MT5_EXPERT`). Optional, in `operator.env`: `POSITIONRELAY_API_BASE_URL` (defaults to `https://positionrelay.com`).
2. Run `python mt5_heartbeat.py` (or `.\start_mt5_heartbeat.bat`). Optional Startup shortcut: `.\install_heartbeat_startup.bat` / `.\uninstall_heartbeat_startup.bat`.
3. Open `/dashboard/optimizations`, choose date range, symbols, timeframes, mode, currency, balance, and max equity drawdown %, then **Start**. The worker launches `mt5_batch_optimize.py` and syncs via `mt5_db_report.py`.
4. Favorites / portfolio: with the worker running, dashboard favorite actions move files and rebuild company portfolios. CLI-only: `python mt5_sync_favorites.py` then `python mt5_portfolio_favorites.py`.

### CLI-only (no worker)

Operators can run `mt5_batch_optimize.py` directly; results stay under `reports/`. Live dashboard sync still needs `POSITIONRELAY_USER_ID`; remote Start/Stop needs the heartbeat worker (Docker or native).

## Local artifacts (gitignored)

| Path                 | Description                                             |
| -------------------- | ------------------------------------------------------- |
| `generated_configs/` | One `.ini` per optimization job                         |
| `reports/`           | Optimization XML/HTML reports (`NNN_SYMBOL_TF_Profile`) |
| `validate_staging/`  | Temporary validation backtest files                     |
| `mt5_batch_runs.csv` | Per-job status log (used by `--resume`)                 |
| `configs/`           | Skip-robustness tester `.ini` files                     |
| `robustness_check/`  | Skip-robustness working files                           |

Use `--resume` to skip jobs whose reports already exist (**both** `report.xml` and `report.forward.xml` when forward mode is on). Incomplete pairs (back `.xml` without `.forward.xml`) are deleted automatically before re-optimization; validation is skipped until forward data exists. Deleting `mt5_batch_runs.csv` resets resume state.

## Key CLI options

| Option                        | Default                                           | Description                                                                    |
| ----------------------------- | ------------------------------------------------- | ------------------------------------------------------------------------------ |
| `--terminal`                  | `C:\Program Files\MetaTrader FTMO\terminal64.exe` | Path to MT5 terminal                                                           |
| `--mt5-data`                  | auto via `origin.txt`                             | MT5 data directory (or `--portable`)                                           |
| `--work-dir`                  | `.`                                               | Root for generated files and logs                                              |
| `--symbols` / `--timeframes`  | 28 symbols / M5 M15 H1 H4                         | Job matrix; also filters validate-only                                         |
| `--param-files`               | all under `SetFiles/`                             | Optimization parameter files (auto-discovered)                                 |
| `--strategies`                | all discovered                                    | Restrict to `Classic`                                                          |
| `--from-date` / `--to-date`   | required (except validate-only)                   | `YYYY.MM.DD`                                                                   |
| `--optimization`              | `2`                                               | Fast genetic; use `--complete-opt` for complete + real ticks                   |
| `--model`                     | `1`                                               | 1-minute OHLC by default                                                       |
| `--complete-opt`              | off                                               | Shorthand: `--optimization 1` + `--model 4`                                    |
| `--criterion`                 | `6`                                               | Optimization criterion                                                         |
| `--forward-mode`              | `2`                                               | Forward testing mode                                                           |
| `--validate-top-n-per-symbol` | `25`                                              | Top passes per symbol to backtest, and max survivors kept after ranking        |
| `--min-forward-result`        | `3`                                               | Forward Result gate (≥)                                                        |
| `--min-back-result`           | `6`                                               | Optimization Custom/Result gate (≥)                                            |
| `--min-sharpe`                | `1.0`                                             | Sharpe gate (≥) for back, forward, and real-ticks validation                   |
| `--min-validation-calmar`     | `1`                                               | Real-ticks Calmar gate (≥)                                                     |
| `--max-holding-days`          | `365`                                             | Real-ticks max FIFO trade holding period in calendar days (≤)                  |
| `--deposit` / `--currency`    | `100000` / `USD`                                  | Tester account balance and currency (dashboard Start/Resume forwards these)    |
| `--target-equity-dd`          | `15.0`                                            | Linear RISK scaling target equity DD % (dashboard **Max equity drawdown %**)   |
| `--min-scaled-risk`           | `0.1`                                             | Clamp floor for scaled RISK (does not reject; avoids RISK 0)                   |
| `--max-equity-dd`             | `16.8`                                            | Max equity DD % on real ticks after scaling; dashboard derives `target × 1.12` |
| `--no-risk-scaling`           | off                                               | Disable RISK scaling OHLC probe                                                |
| `--verbose`                   | off                                               | Mapping, distributions, rejection diagnostics                                  |
| `--backtest-timeout-seconds`  | `1800`                                            | Per validation backtest timeout                                                |
| `--best-dir`                  | `reports/Best`                                    | Survivor output folder                                                         |
| `--delay-seconds`             | `2`                                               | Pause between jobs                                                             |
| `--timeout-minutes`           | `0` (none)                                        | Per-job optimization timeout                                                   |
| `--resume`                    | off                                               | Skip jobs with existing reports                                                |

Run `python mt5_batch_optimize.py --help` for the full list.

## Further reading

- [CONTEXT.md](CONTEXT.md) — domain glossary (survivor, permutated parameter, step usage, etc.)
- [ADR 0015](../../docs/adr/0015-optimizer-public-image-private-source.md) — public image, private source
- [Spike findings](../../docs/architecture/hosted-optimizer-sandbox-spike.md) — Wine/MT5 container measurements
