"""Tests for HeartbeatHost bootstrap and cycle busy/heartbeat ordering."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mt5_broker_accounts import (
    BrokerAccountConfig,
    BrokerAccountManager,
    BrokerAccountsError,
)
from mt5_heartbeat import HeartbeatHost


def _host(
    *,
    broker_accounts: BrokerAccountManager | None = None,
    worker_store: MagicMock | None = None,
) -> tuple[HeartbeatHost, MagicMock]:
    store = worker_store or MagicMock()
    store.fail_orphaned_broker_switches.return_value = 0
    store.fail_orphaned_portfolio_commands.return_value = 0
    store.fail_orphaned_robustness_commands.return_value = 0
    heartbeat = MagicMock()
    heartbeat._worker_store = store
    heartbeat._child_busy = False
    heartbeat._portfolio_busy = False
    heartbeat._switch_busy = False
    host = HeartbeatHost(heartbeat, broker_accounts=broker_accounts)
    return host, store


def test_bootstrap_recovers_orphaned_commands_before_default_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts = [
        BrokerAccountConfig("default", "FTMO", "FTMO-Server", "1", "pw"),
    ]
    manager = BrokerAccountManager(
        accounts=accounts,
        discover=lambda **_: {
            "company": "FTMO",
            "server": "FTMO-Server",
            "symbols": ["EURUSD"],
        },
        write_auth=lambda _a: Path("."),
    )
    host, store = _host(broker_accounts=manager)
    store.fail_orphaned_broker_switches.return_value = 1
    store.fail_orphaned_portfolio_commands.return_value = 2
    store.fail_orphaned_robustness_commands.return_value = 1
    order: list[str] = []

    def track_fail() -> int:
        order.append("recover_switches")
        return 1

    def track_portfolio() -> int:
        order.append("recover_portfolio")
        return 2

    def track_robustness() -> int:
        order.append("recover_robustness")
        return 1

    def track_switch(account_id: str) -> dict:
        order.append(f"switch:{account_id}")
        return manager.activate(account_id)

    store.fail_orphaned_broker_switches.side_effect = track_fail
    store.fail_orphaned_portfolio_commands.side_effect = track_portfolio
    store.fail_orphaned_robustness_commands.side_effect = track_robustness
    monkeypatch.setattr(host, "run_switch_broker", track_switch)

    host.bootstrap_default_account()
    assert order == [
        "recover_switches",
        "recover_portfolio",
        "recover_robustness",
        "switch:default",
    ]


def test_bootstrap_continues_when_orphan_recovery_fails() -> None:
    manager = BrokerAccountManager(accounts=[])
    host, store = _host(broker_accounts=manager)
    store.fail_orphaned_broker_switches.side_effect = RuntimeError("api down")
    store.fail_orphaned_portfolio_commands.side_effect = RuntimeError("api down")
    store.fail_orphaned_robustness_commands.side_effect = RuntimeError("api down")
    host.bootstrap_default_account()
    host._heartbeat.set_broker_state.assert_called()


def test_bootstrap_publishes_safe_error_without_accounts() -> None:
    manager = BrokerAccountManager(accounts=[])
    host, _store = _host(broker_accounts=manager)
    host.bootstrap_default_account()
    host._heartbeat.set_broker_state.assert_called()
    payload = host._heartbeat.set_broker_state.call_args.args[0]
    assert payload["accounts"] == []
    assert payload["error"]
    assert "login" not in payload
    assert all("password" not in account for account in payload["accounts"])


def test_run_cycle_heartbeats_before_refresh_and_includes_child_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = BrokerAccountManager(accounts=[])
    host, _store = _host(broker_accounts=manager)
    host._heartbeat._child_busy = True
    events: list[str] = []

    def touch() -> None:
        events.append(f"touch:switch={host._heartbeat._switch_busy}")

    def refresh(*, busy: bool, terminal: Path, data_dir: Path) -> None:
        events.append(f"refresh:busy={busy}")
        assert host._heartbeat._switch_busy is True
        return None

    host._heartbeat.touch_heartbeat.side_effect = touch
    monkeypatch.setattr(host._broker_accounts, "maybe_refresh_idle", refresh)
    monkeypatch.setattr(
        "mt5_heartbeat.resolve_terminal",
        lambda: Path("terminal64.exe"),
    )

    host.run_cycle()

    assert events[0].startswith("touch:switch=True")
    assert events[1] == "refresh:busy=True"
    assert events[2].startswith("touch:switch=False")
    host._heartbeat.poll_commands.assert_called_once()
    assert host._heartbeat._switch_busy is False


def test_manager_omits_invalid_accounts_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("MT5_LOGIN", "2002")
    monkeypatch.setenv("MT5_PASSWORD", "pw")
    monkeypatch.setenv("MT5_SERVER", "FTMO-Server")
    monkeypatch.setenv("MT5_COMPANY", "FTMO")
    monkeypatch.setattr(
        "mt5_broker_accounts._broker_dir",
        lambda: tmp_path,
    )
    manager = BrokerAccountManager(omit_invalid_accounts_file=True)
    assert [a.id for a in manager.accounts] == ["default"]
    assert manager.state.catalog_status == "error"
    assert manager.state.error
    assert "password" not in (manager.state.error or "").lower()


def test_bootstrap_keeps_accounts_file_error_after_default_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("MT5_LOGIN", "2002")
    monkeypatch.setenv("MT5_PASSWORD", "pw")
    monkeypatch.setenv("MT5_SERVER", "FTMO-Server")
    monkeypatch.setenv("MT5_COMPANY", "FTMO")
    monkeypatch.setattr("mt5_broker_accounts._broker_dir", lambda: tmp_path)

    manager = BrokerAccountManager(
        omit_invalid_accounts_file=True,
        discover=lambda **_: {
            "company": "FTMO",
            "server": "FTMO-Server",
            "symbols": ["EURUSD"],
        },
        write_auth=lambda _a: Path("."),
    )
    host, _store = _host(broker_accounts=manager)

    # Avoid resolve_terminal() — CI Linux has no MT5 install; Windows hosts may.
    def fake_switch(account_id: str) -> dict:
        state = manager.activate(account_id)
        host._heartbeat.set_broker_state(state)
        return state

    monkeypatch.setattr(host, "run_switch_broker", fake_switch)
    host.bootstrap_default_account()
    payload = host._heartbeat.set_broker_state.call_args.args[0]
    assert payload["catalogStatus"] == "ready"
    assert payload["activeAccountId"] == "default"
    assert payload["symbols"] == ["EURUSD"]
    assert payload["error"]
    assert "Invalid" in payload["error"] or "accounts.json" in payload["error"]


def test_portfolio_build_uses_only_active_broker_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = BrokerAccountManager(
        accounts=[
            BrokerAccountConfig("default", "FTMO", "FTMO-Server", "1", "pw"),
            BrokerAccountConfig("pepperstone", "Pepperstone", "Pepperstone-Server", "2", "pw"),
        ],
        write_auth=lambda _account: Path("."),
    )
    manager.activate("pepperstone", skip_discovery=True)
    host, _store = _host(broker_accounts=manager)
    api = MagicMock()
    refresh = MagicMock(return_value=[])
    monkeypatch.setattr("mt5_heartbeat.load_repo_env", lambda: None)
    monkeypatch.setattr("mt5_heartbeat.assert_optimizer_access", lambda: None)
    monkeypatch.setattr("mt5_heartbeat.PositionRelayOptimizerApi.from_env", lambda: api)
    monkeypatch.setattr("mt5_heartbeat.refresh_company_favorites_portfolios", refresh)

    host.run_portfolio_build()

    refresh.assert_called_once_with(
        api, company="Pepperstone", terminal_company="Pepperstone"
    )

    refresh.return_value = [
        {
            "company": "Pepperstone",
            "validation_state": "skipped",
            "validation_failure_reason": "terminal on FTMO",
        }
    ]
    with pytest.raises(RuntimeError, match="Portfolio skipped: terminal on FTMO"):
        host.run_portfolio_build()


def test_portfolio_build_rejects_missing_or_different_active_broker() -> None:
    manager = BrokerAccountManager(
        accounts=[BrokerAccountConfig("default", "FTMO", "FTMO-Server", "1", "pw")],
        write_auth=lambda _account: Path("."),
    )
    host, _store = _host(broker_accounts=manager)
    with pytest.raises(RuntimeError, match="active broker account"):
        host.run_portfolio_build()

    manager.activate("default", skip_discovery=True)
    with pytest.raises(RuntimeError, match="does not match"):
        host.run_portfolio_build(company="Pepperstone")


def test_run_stop_terminates_optimizer_child_before_mt5_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, _store = _host()
    child = MagicMock()
    child.poll.return_value = None
    child.wait.return_value = 0
    host._child_process = child  # noqa: SLF001
    stop_managed = MagicMock()
    monkeypatch.setattr(
        "mt5_tester_runtime.stop_managed_terminal",
        stop_managed,
    )
    with patch("mt5_heartbeat.subprocess.run", return_value=MagicMock(returncode=0)):
        host.run_stop()
    child.terminate.assert_called_once_with()
    child.wait.assert_called()
    assert host._child_process is None  # noqa: SLF001
    stop_managed.assert_called_once_with()


def test_run_stop_escalates_to_kill_when_child_ignores_terminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, _store = _host()
    child = MagicMock()
    child.poll.return_value = None

    def wait_side_effect(timeout: float | None = None) -> int:
        if timeout == 10:
            raise subprocess.TimeoutExpired(cmd="python", timeout=10)
        return -9

    child.wait.side_effect = wait_side_effect
    host._child_process = child  # noqa: SLF001
    monkeypatch.setattr("mt5_tester_runtime.stop_managed_terminal", MagicMock())
    with patch("mt5_heartbeat.subprocess.run", return_value=MagicMock(returncode=0)):
        host.run_stop()
    child.terminate.assert_called_once_with()
    child.kill.assert_called_once_with()
    assert host._child_process is None  # noqa: SLF001
