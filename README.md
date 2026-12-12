# PositionRelay portfolio optimizer

Python tooling for MetaTrader 5 batch forward optimization, pass validation, and portfolio merging, plus the Docker image that runs it. [PositionRelay](https://positionrelay.com) Ultimate subscribers control it from `/dashboard/optimizations`.
This README is an index. Subscriber instructions live only in the web app: `/dashboard/setup` → **MT5 Optimizations** and the `/docs/optimizations` guide. Do not duplicate them here.

## Read by role

| I am…                                         | Read                                                                                                                           |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Maintainer (image, release, update, rollback) | [release.md](../../docs/optimizations/release.md)                                                                              |
| Operator (native Windows or container CLI)    | [operator-cli.md](../../docs/optimizations/operator-cli.md)                                                                    |
| Choosing where to run it                      | [environments.md](../../docs/optimizations/environments.md)                                                                    |
| Changing engine code                          | [engine-pipeline.md](../../docs/optimizations/engine-pipeline.md), then [CONTEXT.md](CONTEXT.md)                               |
| Agent                                         | [engine-pipeline.md](../../docs/optimizations/engine-pipeline.md) module map and invariants, [CONTEXT.md](CONTEXT.md) glossary |

## Layout

- `mt5_*.py`, `validate_portfolio_metrics.py`: shipped engine modules (names are part of the CLI and `docker exec` contract).
- `tests/`: pytest suite and helpers (excluded from the image).
- `docker/`: Dockerfile, entrypoint, image checks. `mql5/`: helper MQL5 sources shipped in the image.

## Quick commands

Run unit tests (from this folder, or `python -m pytest -q packages/position-relay-portfolio-optimizer` from the repo root):

```powershell
python -m pytest -q
```

Build the image and recreate the local container: [release.md#build-and-test-locally](../../docs/optimizations/release.md#build-and-test-locally). Recreate with the published image: `pnpm optimizer:recreate`; with local changes: `pnpm optimizer:recreate:local`.

## Not supported

- Apple Silicon hosts (x86 emulation is not performant). Use a remote x86 Windows or Linux machine.
- MQL5 Cloud agents (cost money; not a supported performance path). The engine always runs with `UseCloud=0`.

## Further reading

- [CONTEXT.md](CONTEXT.md) — domain glossary (survivor, permutated parameter, step usage, etc.)
- [ADR 0015](../../docs/adr/0015-optimizer-public-image-private-source.md) — public image, private source
- [Spike findings](../../docs/architecture/hosted-optimizer-sandbox-spike.md) — Wine/MT5 container measurements
- [Optimizer docs](../../docs/optimizations/CONTEXT.md) — product glossary and the docs listed above
