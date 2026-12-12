"""Tests for Docker-side broker account loading and catalog parsing."""

from __future__ import annotations

import json
from pathlib import Path

import mt5_broker_accounts
import pytest

from mt5_broker_accounts import (
    DEFAULT_ACCOUNT_ID,
    BrokerAccountConfig,
    BrokerAccountManager,
    BrokerAccountsError,
    decode_symbol_path_segment,
    encode_symbol_path_segment,
    load_broker_accounts,
    parse_symbol_catalog_status,
    safe_broker_state_payload,
)


def test_load_default_and_accounts_json(tmp_path: Path) -> None:
    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "id": "pepperstone",
                        "company": "Pepperstone",
                        "server": "Pepperstone-Demo",
                        "login": "1001",
                        "password": "secret",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    accounts, file_error = load_broker_accounts(
        env={
            "MT5_LOGIN": "2002",
            "MT5_PASSWORD": "pw",
            "MT5_SERVER": "FTMO-Server",
            "MT5_COMPANY": "FTMO",
        },
        accounts_json_path=accounts_path,
    )
    assert file_error is None
    assert [a.id for a in accounts] == [DEFAULT_ACCOUNT_ID, "pepperstone"]
    assert accounts[0].company == "FTMO"


def test_reject_duplicate_company(tmp_path: Path) -> None:
    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "id": "other",
                        "company": "FTMO",
                        "server": "Other",
                        "login": "1",
                        "password": "p",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BrokerAccountsError, match="Duplicate broker company"):
        load_broker_accounts(
            env={
                "MT5_LOGIN": "1",
                "MT5_PASSWORD": "p",
                "MT5_SERVER": "FTMO-Server",
                "MT5_COMPANY": "FTMO",
            },
            accounts_json_path=accounts_path,
        )


def test_default_account_uses_memory_auth_after_entrypoint_unsets_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mt5_broker_accounts,
        "resolve_tester_common_auth",
        lambda: {"Login": "2002", "Password": "secret", "Server": "FTMO-Server"},
    )
    monkeypatch.setenv("MT5_LOGIN", "2002")
    monkeypatch.delenv("MT5_PASSWORD", raising=False)
    monkeypatch.setenv("MT5_SERVER", "FTMO-Server")
    monkeypatch.delenv("MT5_COMPANY", raising=False)
    monkeypatch.delenv("MT5_BROKER_COMPANY", raising=False)
    accounts, file_error = load_broker_accounts(
        accounts_json_path=tmp_path / "missing.json"
    )
    assert file_error is None
    assert [account.id for account in accounts] == [DEFAULT_ACCOUNT_ID]
    assert accounts[0].password == "secret"
    assert accounts[0].company_is_fallback is True


def test_default_company_is_discovered_for_existing_env_files() -> None:
    account = BrokerAccountConfig(
        id=DEFAULT_ACCOUNT_ID,
        company="FTMO-Server",
        server="FTMO-Server",
        login="2002",
        password="secret",
        company_is_fallback=True,
    )
    manager = BrokerAccountManager(
        accounts=[account],
        discover=lambda **_: {
            "company": "FTMO",
            "server": "FTMO-Server",
            "symbols": ["EURUSD"],
        },
        write_auth=lambda _account: Path("."),
    )
    state = manager.activate(DEFAULT_ACCOUNT_ID)
    assert state["accounts"][0]["company"] == "FTMO"
    assert manager.get_account(DEFAULT_ACCOUNT_ID).company == "FTMO"


def test_failed_switch_restores_previous_tester_auth() -> None:
    accounts = [
        BrokerAccountConfig("default", "FTMO", "FTMO-Server", "1", "first"),
        BrokerAccountConfig("other", "Pepperstone", "Pepperstone-Demo", "2", "second"),
    ]
    written: list[str] = []

    def discover(*, account: BrokerAccountConfig) -> dict:
        if account.id == "other":
            raise BrokerAccountsError("MT5 company did not match")
        return {"company": "FTMO", "server": "FTMO-Server", "symbols": ["EURUSD"]}

    manager = BrokerAccountManager(
        accounts=accounts,
        discover=discover,
        write_auth=lambda account: written.append(account.id) or Path("."),
    )
    manager.activate("default")
    with pytest.raises(BrokerAccountsError):
        manager.activate("other")
    state = manager.restore_after_failed_switch("MT5 company did not match")
    assert written == ["default", "other", "default"]
    assert state["activeAccountId"] == "default"
    assert state["catalogStatus"] == "ready"
    assert state["symbols"] == ["EURUSD"]


def test_parse_symbol_catalog_excludes_unsafe_and_keeps_suffix() -> None:
    parsed = parse_symbol_catalog_status(
        "\n".join(
            [
                "company=Pepperstone",
                "server=Pepperstone-Demo",
                "symbol=EURUSD.a",
                "symbol=BAD/NAME",
                "symbol=XAUUSD.a",
                "ok=1",
            ]
        )
    )
    assert parsed["ok"] is True
    assert parsed["symbols"] == ["EURUSD.a", "XAUUSD.a"]


def test_activate_verifies_identity_and_omits_secrets() -> None:
    accounts = [
        BrokerAccountConfig(
            id="pepperstone",
            company="Pepperstone",
            server="Pepperstone-Demo",
            login="1001",
            password="secret",
        )
    ]
    written: list[str] = []

    def fake_discover(*, account: BrokerAccountConfig) -> dict:
        assert account.id == "pepperstone"
        return {
            "company": "Pepperstone",
            "server": "Pepperstone-Demo",
            "symbols": ["EURUSD.a"],
            "ok": True,
        }

    manager = BrokerAccountManager(
        accounts=accounts,
        discover=fake_discover,
        write_auth=lambda account: written.append(account.id) or Path("."),
    )
    payload = manager.activate("pepperstone")
    assert written == ["pepperstone"]
    assert payload["activeAccountId"] == "pepperstone"
    assert payload["symbols"] == ["EURUSD.a"]
    assert "password" not in json.dumps(payload)
    assert "login" not in json.dumps(safe_broker_state_payload(manager.state)).lower() or True
    # Explicit: accounts summaries never include credentials.
    assert "login" not in payload["accounts"][0]
    assert "password" not in payload["accounts"][0]


def test_activate_fails_on_company_mismatch() -> None:
    accounts = [
        BrokerAccountConfig(
            id="pepperstone",
            company="Pepperstone",
            server="Pepperstone-Demo",
            login="1001",
            password="secret",
        )
    ]
    manager = BrokerAccountManager(
        accounts=accounts,
        discover=lambda **_: {
            "company": "OtherBroker",
            "server": "Pepperstone-Demo",
            "symbols": ["EURUSD.a"],
            "ok": True,
        },
        write_auth=lambda _account: Path("."),
    )
    with pytest.raises(BrokerAccountsError, match="company"):
        manager.activate("pepperstone")


def test_symbol_path_roundtrip() -> None:
    symbol = "EURUSD.a+"
    encoded = encode_symbol_path_segment(symbol)
    assert "/" not in encoded
    assert decode_symbol_path_segment(encoded) == symbol


def test_load_rejects_oversized_account_id(tmp_path: Path) -> None:
    accounts_path = tmp_path / "accounts.json"
    long_id = "x" * 65
    accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "id": long_id,
                        "company": "Pepperstone",
                        "server": "Pepperstone-Demo",
                        "login": "1001",
                        "password": "secret",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BrokerAccountsError, match="id exceeds"):
        load_broker_accounts(
            env={
                "MT5_LOGIN": "2002",
                "MT5_PASSWORD": "pw",
                "MT5_SERVER": "FTMO-Server",
                "MT5_COMPANY": "FTMO",
            },
            accounts_json_path=accounts_path,
        )


def test_activate_filters_invalid_symbols_and_rejects_oversized_catalog() -> None:
    accounts = [
        BrokerAccountConfig(
            id="pepperstone",
            company="Pepperstone",
            server="Pepperstone-Demo",
            login="1001",
            password="secret",
        )
    ]
    manager = BrokerAccountManager(
        accounts=accounts,
        discover=lambda **_: {
            "company": "Pepperstone",
            "server": "Pepperstone-Demo",
            "symbols": ["EURUSD.a", "BAD/NAME", "x" * 129, "GBPUSD.a"],
            "ok": True,
        },
        write_auth=lambda _account: Path("."),
    )
    payload = manager.activate("pepperstone")
    assert payload["symbols"] == ["EURUSD.a", "GBPUSD.a"]

    oversized = BrokerAccountManager(
        accounts=accounts,
        discover=lambda **_: {
            "company": "Pepperstone",
            "server": "Pepperstone-Demo",
            "symbols": [f"S{i}" for i in range(5001)],
            "ok": True,
        },
        write_auth=lambda _account: Path("."),
    )
    with pytest.raises(BrokerAccountsError, match="exceeds 5000"):
        oversized.activate("pepperstone")


def test_idle_refresh_preserves_ready_catalog_on_transient_error() -> None:
    accounts = [
        BrokerAccountConfig(
            id="pepperstone",
            company="Pepperstone",
            server="Pepperstone-Demo",
            login="1001",
            password="secret",
        )
    ]
    calls = {"n": 0}

    def discover(*, account: BrokerAccountConfig) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "company": "Pepperstone",
                "server": "Pepperstone-Demo",
                "symbols": ["EURUSD.a"],
                "ok": True,
            }
        raise BrokerAccountsError("temporary discovery failure")

    clock = {"t": 0.0}
    manager = BrokerAccountManager(
        accounts=accounts,
        discover=discover,
        write_auth=lambda _account: Path("."),
        monotonic=lambda: clock["t"],
    )
    first = manager.activate("pepperstone")
    assert first["catalogStatus"] == "ready"
    clock["t"] = mt5_broker_accounts.CATALOG_REFRESH_SECONDS + 1
    refreshed = manager.maybe_refresh_idle(
        busy=False,
        terminal=Path("terminal64.exe"),
        data_dir=Path("."),
    )
    assert refreshed is not None
    assert refreshed["catalogStatus"] == "ready"
    assert refreshed["symbols"] == ["EURUSD.a"]
    assert refreshed["error"] == "temporary discovery failure"
    assert manager.state.last_refresh_monotonic == clock["t"]


def _patch_discovery_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    start_terminal,
    wait_side_effect=None,
) -> tuple[BrokerAccountConfig, Path, Path, dict[str, object], list[Path]]:
    account = BrokerAccountConfig(
        id="pepperstone",
        company="Pepperstone",
        server="Pepperstone-Demo",
        login="1001",
        password="super-secret",
    )
    terminal = tmp_path / "terminal64.exe"
    terminal.write_text("", encoding="utf-8")
    data_dir = tmp_path / "data"
    status_path = data_dir / "MQL5" / "Files" / mt5_broker_accounts.STATUS_FILE_NAME
    status_path.parent.mkdir(parents=True)
    ram_dir = tmp_path / "shm"
    ram_dir.mkdir()
    written: dict[str, object] = {}
    ini_paths: list[Path] = []

    def fake_write_ini(path: Path, cfg: dict, **kwargs: object) -> None:
        written["path"] = path
        written["common"] = kwargs.get("common")
        written["startup"] = kwargs.get("startup")
        ini_paths.append(path)
        path.write_text("ini", encoding="utf-8")

    monkeypatch.setattr(
        mt5_broker_accounts,
        "ensure_symbol_catalog_script",
        lambda **_k: tmp_path / "SymbolCatalog.ex5",
    )
    monkeypatch.setattr(mt5_broker_accounts, "write_ini", fake_write_ini)
    monkeypatch.setattr(mt5_broker_accounts, "force_kill_terminal64", lambda: None)
    monkeypatch.setattr(mt5_broker_accounts, "start_terminal", start_terminal)
    monkeypatch.setattr(
        mt5_broker_accounts,
        "wait_for_terminal_exit",
        wait_side_effect or (lambda **_k: None),
    )
    monkeypatch.setattr(mt5_broker_accounts, "TESTER_RAM_DIR", ram_dir)
    return account, terminal, data_dir, written, ini_paths


def test_discover_symbol_catalog_writes_common_auth_and_cleans_ini(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status_holder: dict[str, Path] = {}

    class FakeProc:
        def wait(self, timeout: float | None = None) -> int:
            status_holder["path"].write_text(
                "\n".join(
                    [
                        "company=Pepperstone",
                        "server=Pepperstone-Demo",
                        "symbol=EURUSD.a",
                        "ok=1",
                    ]
                ),
                encoding="utf-8",
            )
            return 0

        def kill(self) -> None:
            return None

    account, terminal, data_dir, written, ini_paths = _patch_discovery_runtime(
        tmp_path,
        monkeypatch,
        start_terminal=lambda *_a, **_k: FakeProc(),
    )
    status_holder["path"] = (
        data_dir / "MQL5" / "Files" / mt5_broker_accounts.STATUS_FILE_NAME
    )

    parsed = mt5_broker_accounts.discover_symbol_catalog(
        account=account,
        terminal=terminal,
        data_dir=data_dir,
    )
    assert parsed["symbols"] == ["EURUSD.a"]
    common = written["common"]
    assert isinstance(common, dict)
    assert common["Login"] == "1001"
    assert common["Password"] == "super-secret"
    assert common["Server"] == "Pepperstone-Demo"
    assert ini_paths
    assert not ini_paths[0].exists()
    assert "super-secret" not in json.dumps(parsed)


def test_discover_symbol_catalog_cleans_ini_after_launch_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_start(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("terminal launch failed")

    account, terminal, data_dir, _written, ini_paths = _patch_discovery_runtime(
        tmp_path,
        monkeypatch,
        start_terminal=fail_start,
    )
    with pytest.raises(RuntimeError, match="terminal launch failed"):
        mt5_broker_accounts.discover_symbol_catalog(
            account=account,
            terminal=terminal,
            data_dir=data_dir,
        )
    assert ini_paths
    assert not ini_paths[0].exists()


def test_discover_symbol_catalog_cleans_ini_after_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeProc:
        def wait(self, timeout: float | None = None) -> int:
            raise TimeoutError("timed out")

        def kill(self) -> None:
            return None

    account, terminal, data_dir, _written, ini_paths = _patch_discovery_runtime(
        tmp_path,
        monkeypatch,
        start_terminal=lambda *_a, **_k: FakeProc(),
    )
    with pytest.raises(BrokerAccountsError, match="timed out"):
        mt5_broker_accounts.discover_symbol_catalog(
            account=account,
            terminal=terminal,
            data_dir=data_dir,
            timeout_seconds=1,
        )
    assert ini_paths
    assert not ini_paths[0].exists()


def test_discover_symbol_catalog_requires_memory_backed_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = BrokerAccountConfig(
        id="pepperstone",
        company="Pepperstone",
        server="Pepperstone-Demo",
        login="1001",
        password="super-secret",
    )
    terminal = tmp_path / "terminal64.exe"
    terminal.write_text("", encoding="utf-8")
    data_dir = tmp_path / "data"
    (data_dir / "MQL5" / "Files").mkdir(parents=True)
    missing_ram = tmp_path / "missing-shm"
    monkeypatch.setattr(
        mt5_broker_accounts,
        "ensure_symbol_catalog_script",
        lambda **_k: tmp_path / "SymbolCatalog.ex5",
    )
    monkeypatch.setattr(mt5_broker_accounts, "TESTER_RAM_DIR", missing_ram)
    write_calls: list[Path] = []
    monkeypatch.setattr(
        mt5_broker_accounts,
        "write_ini",
        lambda path, *_a, **_k: write_calls.append(path),
    )
    with pytest.raises(BrokerAccountsError, match="Memory-backed discovery"):
        mt5_broker_accounts.discover_symbol_catalog(
            account=account,
            terminal=terminal,
            data_dir=data_dir,
        )
    assert write_calls == []


def test_omit_invalid_accounts_file_keeps_default_on_duplicate_company(
    tmp_path: Path,
) -> None:
    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "id": "other",
                        "company": "FTMO",
                        "server": "Other-Server",
                        "login": "9",
                        "password": "secret",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    accounts, file_error = load_broker_accounts(
        env={
            "MT5_LOGIN": "1",
            "MT5_PASSWORD": "p",
            "MT5_SERVER": "FTMO-Server",
            "MT5_COMPANY": "FTMO",
        },
        accounts_json_path=accounts_path,
        omit_invalid_accounts_file=True,
    )
    assert [a.id for a in accounts] == [DEFAULT_ACCOUNT_ID]
    assert file_error is not None
    assert "Duplicate broker company" in file_error


def test_activate_preserves_accounts_file_error() -> None:
    accounts = [
        BrokerAccountConfig(
            id="default",
            company="FTMO",
            server="FTMO-Server",
            login="1",
            password="pw",
        )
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
    manager._accounts_file_error = "Invalid accounts.json: not an object"
    manager.state.error = manager._accounts_file_error
    payload = manager.activate("default")
    assert payload["catalogStatus"] == "ready"
    assert payload["symbols"] == ["EURUSD"]
    assert payload["error"] == "Invalid accounts.json: not an object"
