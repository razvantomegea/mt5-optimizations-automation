#!/usr/bin/env python3
"""Poll PositionRelay API and run dashboard optimizer commands on this machine."""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from mt5_broker_accounts import (
    DEFAULT_ACCOUNT_ID,
    BrokerAccountManager,
    BrokerAccountsError,
    safe_broker_state_payload,
)
from mt5_heartbeat_core import (
    OptimizeConfig,
    OptimizerHeartbeat,
    RobustnessCheckCommand,
    build_optimize_argv,
    create_optimizer_heartbeat,
)
from mt5_paths import DEFAULT_BEST_DIR, DEFAULT_FAVORITES_DIR, resolve_terminal
from mt5_env import load_repo_env
from mt5_portfolio_favorites import (
    refresh_company_favorites_portfolios,
    refresh_has_skipped,
    refresh_has_unavailable,
    skipped_refresh_error,
    unavailable_refresh_error,
)
from mt5_position_relay_api import PositionRelayOptimizerApi
from mt5_position_relay_auth import assert_optimizer_access
from mt5_sync_favorites import main as sync_favorites_main
from mt5_workspace import PACKAGE_ROOT

HEARTBEAT_MS = 10_000
BATCH_SCRIPT = PACKAGE_ROOT / "mt5_batch_optimize.py"
STOP_SCRIPT = PACKAGE_ROOT / "mt5_stop.py"
CLEAN_SCRIPT = PACKAGE_ROOT / "mt5_clean_cache.py"
FAVORITE_SCRIPT = PACKAGE_ROOT / "mt5_favorite_strategy.py"
SYNC_FAVORITES_SCRIPT = PACKAGE_ROOT / "mt5_sync_favorites.py"


def log(message: str) -> None:
    print(f"[mt5-heartbeat] {time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}Z {message}")


def _sha256_file(path: Path) -> str:
    """Hash the contents used to identify a workload input."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_broker_id(value: str | None) -> str | None:
    """Normalize the broker account ID for workload context."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 64 or any(char.isspace() for char in text):
        return None
    return text


class HeartbeatHost:
    def __init__(
        self,
        heartbeat: OptimizerHeartbeat,
        broker_accounts: BrokerAccountManager | None = None,
    ) -> None:
        self._heartbeat = heartbeat
        # Injected managers are retained as-is; default construction omits a
        # malformed optional accounts file and keeps heartbeats alive.
        self._broker_accounts = broker_accounts or BrokerAccountManager(
            omit_invalid_accounts_file=True,
        )
        self._child_process: subprocess.Popen[str] | None = None
        self.shutting_down = False

    def set_child_process(self, process: subprocess.Popen[str] | None) -> None:
        self._child_process = process
        self._heartbeat.set_child_busy(process is not None)

    def _terminate_optimizer_child(self) -> None:
        """SIGTERM/SIGKILL the batch subprocess owned by this host.

        Does not flip ``child_busy`` — Stop activity / runner ``finally`` own
        busy→idle. Clears ``_child_process`` so a later Stop is a no-op.
        """
        child = self._child_process
        if child is None:
            return
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        self._child_process = None

    def _resolve_expert(self) -> str:
        expert = os.environ.get("MT5_EXPERT", "").strip()
        if not expert:
            raise RuntimeError("MT5_EXPERT is required in .env for dashboard Start/Resume")
        return expert

    def run_optimize(
        self,
        config: OptimizeConfig,
        run_id: str,
        attempt_id: str | None = None,
    ) -> None:
        argv = [
            sys.executable,
            *build_optimize_argv(
                config,
                script_path=str(BATCH_SCRIPT),
                expert=self._resolve_expert(),
            ),
        ]
        # Wine sandbox / portable installs: required so MT5 honors [Tester] ini.
        from mt5_paths import mt5_portable_from_env

        if mt5_portable_from_env():
            argv.append("--portable")

        process = subprocess.Popen(
            argv,
            cwd=str(PACKAGE_ROOT),
            env=self._optimizer_env(run_id, attempt_id),
        )
        self.set_child_process(process)
        return_code = process.wait()
        self.set_child_process(None)
        if return_code != 0:
            raise RuntimeError(f"mt5_batch_optimize.py exited with code {return_code}")

    def run_stop(self) -> None:
        from mt5_tester_runtime import stop_managed_terminal

        # Child owns start_terminal's Popen; stop_managed_terminal here is a
        # no-op for optimize jobs. Terminate the batch first, then mt5_stop
        # force-kills Wine images and wineserver.
        self._terminate_optimizer_child()
        stop_managed_terminal()
        result = subprocess.run(
            [sys.executable, str(STOP_SCRIPT)],
            cwd=str(PACKAGE_ROOT),
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"mt5_stop.py exited with code {result.returncode}")

    def run_clean(self) -> None:
        result = subprocess.run(
            [sys.executable, str(CLEAN_SCRIPT), "--no-stop"],
            cwd=str(PACKAGE_ROOT),
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"mt5_clean_cache.py exited with code {result.returncode}")

    def run_favorite(
        self,
        set_file: str,
        symbol: str,
        unfavorite: bool,
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        favorites_set = DEFAULT_FAVORITES_DIR / "sets" / set_file
        best_set = DEFAULT_BEST_DIR / "sets" / set_file

        if unfavorite:
            if favorites_set.is_file():
                source_set = favorites_set
            elif best_set.is_file():
                self._publish_move_digest(
                    best_set, unfavorite=True, on_workload_context=on_workload_context
                )
                log(f"Already in Best/: {set_file}")
                return
            else:
                # DB already dropped the favorite; local files may have been removed by
                # robustness-check fail cleanup.
                log(f"Already absent for unfavorite: {set_file}")
                return
        elif favorites_set.is_file():
            self._publish_move_digest(
                favorites_set, unfavorite=False, on_workload_context=on_workload_context
            )
            log(f"Already in Favorites/: {set_file}")
            return
        else:
            if not best_set.is_file():
                staging_set = PACKAGE_ROOT / "validate_staging" / set_file
                if staging_set.is_file():
                    best_set.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staging_set, best_set)
                    log(f"Restored from validate_staging/: {set_file}")
            if best_set.is_file():
                source_set = best_set
            else:
                raise RuntimeError(
                    f"Set file not found under {DEFAULT_BEST_DIR / 'sets'}: {set_file}"
                )

        self._publish_move_digest(
            source_set, unfavorite=unfavorite, on_workload_context=on_workload_context
        )

        argv = [
            sys.executable,
            str(FAVORITE_SCRIPT),
            "--set-file",
            str(source_set),
            "--symbol",
            symbol,
            "--best-dir",
            str(DEFAULT_BEST_DIR),
            "--favorites-dir",
            str(DEFAULT_FAVORITES_DIR),
        ]
        if unfavorite:
            argv.append("--unfavorite")

        result = subprocess.run(
            argv,
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.stdout.strip():
            for line in result.stdout.strip().splitlines():
                log(line.strip())
        if result.stderr.strip():
            log(result.stderr.strip())
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(detail or "Favorite script failed")

    def run_robustness_check(
        self,
        command: RobustnessCheckCommand,
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        from mt5_set_files import resolve_mt5_data_dir
        from mt5_robustness_check import (
            DEFAULT_CURRENCY,
            DEFAULT_DEPOSIT,
            DEFAULT_LEVERAGE,
            DEFAULT_ROBUSTNESS_CHECK_TIMEOUT_SEC,
            run_robustness_check_job,
        )

        best_set = DEFAULT_BEST_DIR / "sets" / command.set_file
        fav_set = DEFAULT_FAVORITES_DIR / "sets" / command.set_file
        if best_set.is_file():
            source = best_set
        elif fav_set.is_file():
            source = fav_set
        else:
            raise RuntimeError(f"Set file not found for robustness check: {command.set_file}")

        self._publish_robustness_digest(source, command, on_workload_context)

        from mt5_paths import mt5_portable_from_env

        terminal = resolve_terminal()
        assert terminal is not None
        portable = mt5_portable_from_env()
        data_dir = resolve_mt5_data_dir(
            terminal=terminal,
            portable=portable,
            mt5_data=os.environ.get("MT5_DATA") or None,
        )

        gate = run_robustness_check_job(
            set_file=source,
            symbol=command.symbol,
            timeframe=command.timeframe,
            from_date=command.from_date,
            to_date=command.to_date,
            baseline_dd_pct=command.baseline_dd,
            scaled_risk=command.scaled_risk,
            expert=self._resolve_expert(),
            best_dir=DEFAULT_BEST_DIR,
            favorites_dir=DEFAULT_FAVORITES_DIR,
            work_dir=PACKAGE_ROOT,
            terminal=terminal,
            install_dir=terminal.parent,
            data_dir=data_dir,
            portable=portable,
            result_id=command.result_id,
            unfavorite_on_fail=True,
            deposit=command.deposit or DEFAULT_DEPOSIT,
            currency=command.currency or DEFAULT_CURRENCY,
            leverage=DEFAULT_LEVERAGE,
            timeout_seconds=DEFAULT_ROBUSTNESS_CHECK_TIMEOUT_SEC,
        )
        if gate.incomplete:
            status = "INCOMPLETE"
        elif gate.passed:
            status = "PASS"
        else:
            status = "FAIL"
        log(
            f"Robustness check {status} combos={gate.combo_count} "
            f"max_DD={gate.max_combo_dd_pct} ceiling={gate.ceiling_dd_pct}"
        )
        return gate

    def run_portfolio_build(
        self,
        *,
        company: str | None = None,
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        active_id = self._broker_accounts.state.active_account_id
        if active_id is None:
            raise RuntimeError("Cannot build portfolio without an active broker account")
        active_company = self._broker_accounts.get_account(active_id).company
        if company is not None and company.casefold() != active_company.casefold():
            raise RuntimeError("Portfolio company does not match the active broker account")
        load_repo_env()
        assert_optimizer_access()
        api = PositionRelayOptimizerApi.from_env()
        refresh_kwargs: dict[str, Callable[[str], None]] = {}
        if on_workload_context is not None:
            refresh_kwargs["on_workload_context"] = on_workload_context
        results = refresh_company_favorites_portfolios(
            api,
            company=active_company,
            terminal_company=active_company,
            **refresh_kwargs,
        )
        if not results:
            log("Portfolio cleared (no favorites remain)")
            return
        for result in results:
            company = result.get("company") or result.get("portfolio_id")
            state = result.get("validation_state") or "verified"
            if state == "skipped":
                terminal = result.get("terminal_company") or "another broker"
                reason = result.get("validation_failure_reason") or f"terminal on {terminal}"
                log(f"Portfolio skipped ({company}): {reason}")
                continue
            log(
                f"Portfolio updated ({company}): "
                f"{result['strategy_count']} strategies, "
                f"{result.get('total_trades', 0)} trades, state={state}"
            )
        if refresh_has_unavailable(results):
            raise RuntimeError(unavailable_refresh_error(results))
        if refresh_has_skipped(results):
            raise RuntimeError(skipped_refresh_error(results))

    def run_sync_favorites(self) -> None:
        """Copy dashboard Favorites from Best → Favorites before a manual rebuild."""
        load_repo_env()
        code = sync_favorites_main([])
        if code != 0:
            raise RuntimeError(f"{SYNC_FAVORITES_SCRIPT.name} exited with code {code}")
        log("Favorites sync complete")

    def run_switch_broker(self, account_id: str) -> dict:
        terminal = resolve_terminal()
        data_dir = terminal.parent if terminal.is_file() else terminal
        # Prefer MT5_DATA_DIR when set (Docker portable tree).
        data_dir_env = os.environ.get("MT5_DATA_DIR", "").strip()
        if data_dir_env:
            data_dir = type(terminal)(data_dir_env)
        try:
            state = self._broker_accounts.activate(
                account_id,
                terminal=terminal,
                data_dir=data_dir,
            )
            self._heartbeat.set_broker_state(state)
            log(f"Broker account active: {account_id}")
            return state
        except BrokerAccountsError as error:
            try:
                state = self._broker_accounts.restore_after_failed_switch(str(error))
            except Exception:  # noqa: BLE001
                state = self._broker_accounts.mark_error(
                    "Broker switch failed and previous tester account could not be restored"
                )
            self._heartbeat.set_broker_state(state)
            raise
        except Exception as error:  # noqa: BLE001
            log(f"Broker activation failed ({type(error).__name__}): {error}")
            message = "Broker activation failed; check the Docker worker logs"
            try:
                state = self._broker_accounts.restore_after_failed_switch(message)
            except Exception:  # noqa: BLE001
                state = self._broker_accounts.mark_error(message)
            self._heartbeat.set_broker_state(state)
            raise BrokerAccountsError(message) from None

    def bootstrap_default_account(self) -> None:
        """Recover interrupted commands, then activate optimizer.env default."""
        # Each recovery is independent: an undeployed API op must not brick the worker.
        for label, recover in (
            ("broker switch", self._heartbeat._worker_store.fail_orphaned_broker_switches),  # noqa: SLF001
            ("portfolio", self._heartbeat._worker_store.fail_orphaned_portfolio_commands),  # noqa: SLF001
            ("robustness", self._heartbeat._worker_store.fail_orphaned_robustness_commands),  # noqa: SLF001
        ):
            try:
                failed_count = recover()
                if failed_count:
                    log(f"Failed {failed_count} orphaned processing {label} command(s)")
            except Exception as error:  # noqa: BLE001
                log(f"Orphaned {label} command recovery skipped: {error}")

        if not self._broker_accounts.accounts:
            state = safe_broker_state_payload(self._broker_accounts.state)
            if not state.get("error"):
                self._broker_accounts.mark_error(
                    "No broker accounts configured; set MT5 login credentials in optimizer.env"
                )
                state = safe_broker_state_payload(self._broker_accounts.state)
            self._heartbeat.set_broker_state(state)
            log(f"Default broker activation skipped: {state.get('error')}")
            return

        self._heartbeat.set_command_activity("switching_broker")
        try:
            state = self.run_switch_broker(DEFAULT_ACCOUNT_ID)
            log(
                f"Default broker catalog ready "
                f"({len(state.get('symbols') or [])} symbols)"
            )
        except Exception as error:  # noqa: BLE001
            log(f"Default broker activation failed: {error}")
            state = safe_broker_state_payload(self._broker_accounts.state)
            self._heartbeat.set_broker_state(state)
        finally:
            self._heartbeat.set_command_activity(None)

    def run_cycle(self) -> None:
        try:
            busy = (
                self._child_process is not None
                or self._heartbeat._child_busy  # noqa: SLF001
                or self._heartbeat._portfolio_busy  # noqa: SLF001
            )
            self._heartbeat._switch_busy = True  # noqa: SLF001
            try:
                self._heartbeat.touch_heartbeat()
                terminal = resolve_terminal()
                data_dir_env = os.environ.get("MT5_DATA_DIR", "").strip()
                data_dir = (
                    type(terminal)(data_dir_env)
                    if data_dir_env
                    else (terminal.parent if terminal.is_file() else terminal)
                )
                refreshed = self._broker_accounts.maybe_refresh_idle(
                    busy=busy,
                    terminal=terminal,
                    data_dir=data_dir,
                )
                if refreshed is not None:
                    self._heartbeat.set_broker_state(refreshed)
            finally:
                self._heartbeat._switch_busy = False  # noqa: SLF001
                self._heartbeat.touch_heartbeat()
            self._heartbeat.poll_commands()
        except Exception as error:  # noqa: BLE001
            log(f"Heartbeat error: {error}")

    def shutdown(self) -> None:
        self.shutting_down = True
        self._terminate_optimizer_child()
        self._heartbeat.shutdown()

    def _optimizer_env(self, run_id: str, attempt_id: str | None = None) -> dict[str, str]:
        env = os.environ.copy()
        # Server-authoritative run id. The attempt id is a separate non-secret command UUID.
        env["OPTIMIZATION_RUN_ID"] = run_id
        if attempt_id:
            env["POSITIONRELAY_WORKLOAD_ATTEMPT_ID"] = attempt_id
        else:
            env.pop("POSITIONRELAY_WORKLOAD_ATTEMPT_ID", None)
        broker_id = _safe_broker_id(self._broker_accounts.state.active_account_id)
        if broker_id:
            env["POSITIONRELAY_WORKLOAD_BROKER_ID"] = broker_id
        else:
            env.pop("POSITIONRELAY_WORKLOAD_BROKER_ID", None)
        return env

    @staticmethod
    def _publish_move_digest(
        path: Path,
        *,
        unfavorite: bool,
        on_workload_context: Callable[[str], None] | None,
    ) -> None:
        """Report the timing digest for a favorite file move when available."""
        if on_workload_context is None:
            return
        try:
            from mt5_db_report import canonical_sha256

            digest = canonical_sha256(
                {
                    "setSha256": _sha256_file(path),
                    "direction": "unfavorite" if unfavorite else "favorite",
                }
            )
            on_workload_context(digest)
        except Exception:
            return

    @staticmethod
    def _publish_robustness_digest(
        path: Path,
        command: RobustnessCheckCommand,
        on_workload_context: Callable[[str], None] | None,
    ) -> None:
        """Report the timing digest for a robustness check when available."""
        if on_workload_context is None:
            return
        try:
            from mt5_db_report import canonical_sha256

            digest = canonical_sha256(
                {
                    "setSha256": _sha256_file(path),
                    "symbol": command.symbol,
                    "timeframe": command.timeframe,
                    "fromDate": command.from_date,
                    "toDate": command.to_date,
                }
            )
            on_workload_context(digest)
        except Exception:
            return


def build_host() -> HeartbeatHost:
    api = PositionRelayOptimizerApi.from_env()
    host_holder: dict[str, HeartbeatHost] = {}

    def run_optimize(
        config: OptimizeConfig, run_id: str, attempt_id: str | None = None
    ) -> None:
        host_holder["host"].run_optimize(config, run_id, attempt_id)

    def run_stop() -> None:
        host_holder["host"].run_stop()

    def run_clean() -> None:
        host_holder["host"].run_clean()

    def run_favorite(
        set_file: str,
        symbol: str,
        unfavorite: bool,
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        host_holder["host"].run_favorite(
            set_file, symbol, unfavorite, on_workload_context=on_workload_context
        )

    def run_robustness_check(
        command: RobustnessCheckCommand,
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        host_holder["host"].run_robustness_check(
            command, on_workload_context=on_workload_context
        )

    def run_portfolio_build(
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        host_holder["host"].run_portfolio_build(on_workload_context=on_workload_context)

    def run_company_portfolio_build(
        company: str,
        on_workload_context: Callable[[str], None] | None = None,
    ) -> None:
        host_holder["host"].run_portfolio_build(
            company=company, on_workload_context=on_workload_context
        )

    def run_sync_favorites() -> None:
        host_holder["host"].run_sync_favorites()

    def run_switch_broker(account_id: str) -> dict:
        return host_holder["host"].run_switch_broker(account_id)

    heartbeat = create_optimizer_heartbeat(
        worker_store=api,
        run_optimize=run_optimize,
        run_stop=run_stop,
        run_clean=run_clean,
        run_favorite=run_favorite,
        run_portfolio_build=run_portfolio_build,
        run_company_portfolio_build=run_company_portfolio_build,
        run_sync_favorites=run_sync_favorites,
        run_robustness_check=run_robustness_check,
        run_switch_broker=run_switch_broker,
        log=log,
    )
    host = HeartbeatHost(heartbeat)
    host_holder["host"] = host
    return host


def main() -> int:
    host = build_host()
    host.bootstrap_default_account()

    def handle_sigint(_signum: int, _frame: object) -> None:
        log("Shutting down")
        host.shutdown()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, handle_sigint)

    log("Starting optimizer heartbeat (10s poll)")
    while not host.shutting_down:
        host.run_cycle()
        if host.shutting_down:
            break
        time.sleep(HEARTBEAT_MS / 1000)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
