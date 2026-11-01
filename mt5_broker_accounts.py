"""Docker-side broker account lifecycle for the optimizer worker.

Credentials stay on the host (`optimizer.env` + `Broker/accounts.json`).
This module activates an account, verifies MT5 identity, discovers the
non-custom symbol catalog, and exposes safe metadata for heartbeats.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote, unquote

from mt5_heartbeat_core import TOKEN_PATTERN
from mt5_tester_runtime import (
    DEFAULT_COMMON_AUTH_INI,
    TESTER_RAM_DIR,
    compile_mql5,
    force_kill_terminal64,
    resolve_tester_common_auth,
    start_terminal,
    wait_for_terminal_exit,
    write_ini,
)
from mt5_workspace import PACKAGE_ROOT

DEFAULT_ACCOUNT_ID = "default"
ACCOUNTS_JSON_NAME = "accounts.json"
SCRIPT_SOURCE = PACKAGE_ROOT / "mql5" / "SymbolCatalog.mq5"
SCRIPT_NAME = "SymbolCatalog"
STATUS_FILE_NAME = "symbol_catalog_status.txt"
CATALOG_REFRESH_SECONDS = 15 * 60
MAX_ACCOUNT_ID_LEN = 64
MAX_COMPANY_LEN = 200
MAX_SERVER_LEN = 200
MAX_SYMBOL_LEN = 128
MAX_CATALOG_SYMBOLS = 5000
MAX_ERROR_LEN = 2000
_PATH_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]")
_CONTROL_OR_SEP_RE = re.compile(r"[/\\\x00-\x1f]")


@dataclass(frozen=True)
class BrokerAccountConfig:
    id: str
    company: str
    server: str
    login: str
    password: str
    company_is_fallback: bool = False


@dataclass
class BrokerRuntimeState:
    accounts: list[BrokerAccountConfig] = field(default_factory=list)
    active_account_id: str | None = None
    symbols: list[str] = field(default_factory=list)
    catalog_updated_at: str | None = None
    catalog_status: str = "missing"  # missing | ready | error
    error: str | None = None
    last_refresh_monotonic: float = 0.0


class BrokerAccountsError(Exception):
    """Activation or catalog discovery failed."""


def _bounded_error(message: str) -> str:
    text = message.strip()
    if len(text) <= MAX_ERROR_LEN:
        return text
    return text[:MAX_ERROR_LEN]


def _require_bounded_field(name: str, value: str, max_len: int) -> str:
    text = value.strip()
    if not text:
        raise BrokerAccountsError(f"Broker account {name} is required")
    if len(text) > max_len:
        raise BrokerAccountsError(
            f"Broker account {name} exceeds {max_len} characters"
        )
    return text


def _filter_catalog_symbols(raw_symbols: Any) -> list[str]:
    symbols: list[str] = []
    if not isinstance(raw_symbols, list):
        return symbols
    for item in raw_symbols:
        if not isinstance(item, str):
            continue
        symbol = item.strip()
        if not symbol or len(symbol) > MAX_SYMBOL_LEN:
            continue
        if _CONTROL_OR_SEP_RE.search(symbol):
            continue
        if TOKEN_PATTERN.fullmatch(symbol) is None:
            continue
        symbols.append(symbol)
    return symbols


def _require_discovery_ini_dir() -> Path:
    """Fail closed: credential INIs must stay in the memory-backed tester dir."""
    if not TESTER_RAM_DIR.is_dir():
        raise BrokerAccountsError(
            f"Memory-backed discovery config directory missing: {TESTER_RAM_DIR}"
        )
    return TESTER_RAM_DIR


def encode_symbol_path_segment(symbol: str) -> str:
    """Percent-encode path-unsafe bytes; keep A-Za-z0-9._- literal."""
    return quote(symbol, safe=".-_")


def decode_symbol_path_segment(segment: str) -> str:
    try:
        return unquote(segment)
    except Exception:  # noqa: BLE001
        return segment


def _data_volume() -> Path:
    return Path(os.environ.get("DATA_VOLUME", "/data"))


def _broker_dir() -> Path:
    return _data_volume() / "Broker"


def _load_default_broker_account(
    environ: Mapping[str, str],
    *,
    allow_common_auth_fallback: bool,
) -> BrokerAccountConfig | None:
    login = (environ.get("MT5_LOGIN") or "").strip()
    password = (environ.get("MT5_PASSWORD") or "").strip()
    server = (environ.get("MT5_SERVER") or "").strip()
    company = (
        environ.get("MT5_COMPANY") or environ.get("MT5_BROKER_COMPANY") or ""
    ).strip()
    # The Docker entrypoint deliberately removes MT5_PASSWORD from the worker
    # environment after writing the memory-backed tester auth file.
    if allow_common_auth_fallback and login and server and not password:
        common_auth = resolve_tester_common_auth()
        if (
            common_auth
            and common_auth.get("Login") == login
            and common_auth.get("Server") == server
        ):
            password = common_auth.get("Password", "").strip()
    if not (login and password and server):
        return None
    default_company = company or server
    return BrokerAccountConfig(
        id=_require_bounded_field("id", DEFAULT_ACCOUNT_ID, MAX_ACCOUNT_ID_LEN),
        company=_require_bounded_field("company", default_company, MAX_COMPANY_LEN),
        server=_require_bounded_field("server", server, MAX_SERVER_LEN),
        login=login,
        password=password,
        company_is_fallback=not bool(company),
    )


def _load_accounts_json(path: Path) -> list[BrokerAccountConfig]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrokerAccountsError(f"Invalid {path.name}: {exc}") from exc
    entries = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise BrokerAccountsError(f"{path.name} must contain an accounts array")
    accounts: list[BrokerAccountConfig] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise BrokerAccountsError("accounts.json entry must be an object")
        account_id = _require_bounded_field(
            "id", str(entry.get("id") or ""), MAX_ACCOUNT_ID_LEN
        )
        acct_company = _require_bounded_field(
            "company", str(entry.get("company") or ""), MAX_COMPANY_LEN
        )
        acct_server = _require_bounded_field(
            "server", str(entry.get("server") or ""), MAX_SERVER_LEN
        )
        acct_login = str(entry.get("login") or "").strip()
        acct_password = str(entry.get("password") or "").strip()
        if not all([acct_login, acct_password]):
            raise BrokerAccountsError(
                "accounts.json entries require id, company, server, login, password"
            )
        if account_id == DEFAULT_ACCOUNT_ID:
            raise BrokerAccountsError(
                f"accounts.json must not reuse reserved id {DEFAULT_ACCOUNT_ID!r}"
            )
        accounts.append(
            BrokerAccountConfig(
                id=account_id,
                company=acct_company,
                server=acct_server,
                login=acct_login,
                password=acct_password,
            )
        )
    return accounts


def load_broker_accounts(
    *,
    env: dict[str, str] | None = None,
    accounts_json_path: Path | None = None,
    omit_invalid_accounts_file: bool = False,
) -> tuple[list[BrokerAccountConfig], str | None]:
    """Load default account from env plus optional Broker/accounts.json.

    Returns ``(accounts, accounts_file_error)``. When
    ``omit_invalid_accounts_file`` is true, a malformed optional JSON file is
    skipped and reported via the second value instead of raising.
    """
    environ = env if env is not None else os.environ
    accounts: list[BrokerAccountConfig] = []
    default = _load_default_broker_account(
        environ, allow_common_auth_fallback=env is None
    )
    if default is not None:
        accounts.append(default)

    path = accounts_json_path or (_broker_dir() / ACCOUNTS_JSON_NAME)
    accounts_file_error: str | None = None
    if path.is_file():
        try:
            # Validate extras against the default before committing them so a
            # duplicate company/id cannot wipe a valid default account.
            combined = [*accounts, *_load_accounts_json(path)]
            _reject_duplicates(combined)
            accounts = combined
        except BrokerAccountsError as exc:
            if not omit_invalid_accounts_file:
                raise
            accounts_file_error = _bounded_error(str(exc))

    _reject_duplicates(accounts)
    return accounts, accounts_file_error


def _reject_duplicates(accounts: list[BrokerAccountConfig]) -> None:
    ids: set[str] = set()
    companies: set[str] = set()
    for account in accounts:
        if account.id in ids:
            raise BrokerAccountsError(f"Duplicate broker account id {account.id!r}")
        if account.company in companies:
            raise BrokerAccountsError(
                f"Duplicate broker company {account.company!r}"
            )
        ids.add(account.id)
        companies.add(account.company)


def write_active_auth_ini(
    account: BrokerAccountConfig,
    *,
    out_path: Path | None = None,
) -> Path:
    """Write Strategy Tester [Common] auth for the active account."""
    path = out_path or Path(
        os.environ.get("MT5_COMMON_AUTH_INI", str(DEFAULT_COMMON_AUTH_INI))
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "[Common]\n"
        f"Login={account.login}\n"
        f"Password={account.password}\n"
        f"Server={account.server}\n"
        "ProxyEnable=0\n"
        "KeepPrivate=1\n"
        "NewsEnable=0\n"
    )
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def parse_symbol_catalog_status(text: str) -> dict[str, Any]:
    company = ""
    server = ""
    symbols: list[str] = []
    ok = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("company="):
            company = line[8:].strip()
            continue
        if line.startswith("server="):
            server = line[7:].strip()
            continue
        if line.startswith("symbol="):
            symbol = line[7:].strip()
            if symbol and not _CONTROL_OR_SEP_RE.search(symbol):
                symbols.append(symbol)
            continue
        if line.startswith("ok="):
            ok = line[3:].strip() == "1"
            continue
    return {
        "company": company,
        "server": server,
        "symbols": symbols,
        "ok": ok and len(symbols) > 0,
    }


def ensure_symbol_catalog_script(*, terminal: Path, data_dir: Path) -> Path:
    """Compile SymbolCatalog if needed and copy .ex5 into the terminal Scripts folder."""
    scripts_dir = data_dir / "MQL5" / "Scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    dest = scripts_dir / f"{SCRIPT_NAME}.ex5"
    source = SCRIPT_SOURCE
    if not source.is_file():
        raise FileNotFoundError(f"SymbolCatalog source missing: {source}")

    build_dir = PACKAGE_ROOT / "mql5"
    compiled = build_dir / f"{SCRIPT_NAME}.ex5"
    editor = terminal.with_name("MetaEditor64.exe")
    need_compile = (
        not compiled.is_file()
        or compiled.stat().st_mtime + 1.0 < source.stat().st_mtime
    )
    if need_compile:
        compiled = compile_mql5(
            source_path=source,
            editor=editor,
            log_path=build_dir / "SymbolCatalog_compile.log",
        )
    if not dest.is_file() or dest.stat().st_mtime + 1.0 < compiled.stat().st_mtime:
        shutil.copy2(compiled, dest)
    return dest


def discover_symbol_catalog(
    *,
    account: BrokerAccountConfig,
    terminal: Path,
    data_dir: Path,
    timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """Run SymbolCatalog.mq5 with selected-account auth and parse Files status."""
    ensure_symbol_catalog_script(terminal=terminal, data_dir=data_dir)
    status_path = data_dir / "MQL5" / "Files" / STATUS_FILE_NAME
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.unlink(missing_ok=True)

    ini_path: Path | None = None
    fd: int | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix="mt5-symbol-catalog-",
            suffix=".ini",
            dir=str(_require_discovery_ini_dir()),
        )
        os.close(fd)
        fd = None
        ini_path = Path(temp_name)
        write_ini(
            ini_path,
            {},
            startup={
                "Script": SCRIPT_NAME,
                "Symbol": "EURUSD",
                "Period": "H1",
                "ShutdownTerminal": "1",
            },
            common={
                "Login": account.login,
                "Password": account.password,
                "Server": account.server,
                "ProxyEnable": "0",
                "KeepPrivate": "1",
                "NewsEnable": "0",
            },
        )
        install_dir = terminal.parent
        cmd = [str(terminal), "/portable", f"/config:{ini_path}"]
        force_kill_terminal64()
        proc = start_terminal(cmd, cwd=install_dir)
        try:
            proc.wait(timeout=timeout_seconds)
        except Exception:  # noqa: BLE001
            proc.kill()
            force_kill_terminal64()
            raise BrokerAccountsError("Symbol catalog discovery timed out") from None
        finally:
            wait_for_terminal_exit(force_kill=True)
    finally:
        if fd is not None:
            os.close(fd)
        if ini_path is not None:
            ini_path.unlink(missing_ok=True)

    if not status_path.is_file():
        raise BrokerAccountsError("Symbol catalog status file was not written")
    status_text = status_path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_symbol_catalog_status(status_text)
    if not parsed["ok"]:
        raise BrokerAccountsError("Symbol catalog discovery returned no symbols")
    return parsed


def safe_broker_state_payload(state: BrokerRuntimeState) -> dict[str, Any]:
    """Heartbeat / DB payload — never includes login or password."""
    error = state.error
    if error is not None:
        error = _bounded_error(error)
    return {
        "accounts": [
            {"id": a.id, "company": a.company, "server": a.server}
            for a in state.accounts
        ],
        "activeAccountId": state.active_account_id,
        "symbols": list(state.symbols),
        "catalogUpdatedAt": state.catalog_updated_at,
        "catalogStatus": state.catalog_status,
        "error": error,
    }


class BrokerAccountManager:
    """Owns configured accounts and the active catalog for one worker process."""

    def __init__(
        self,
        *,
        accounts: list[BrokerAccountConfig] | None = None,
        discover: Callable[..., dict[str, Any]] | None = None,
        write_auth: Callable[[BrokerAccountConfig], Path] | None = None,
        now_iso: Callable[[], str] | None = None,
        monotonic: Callable[[], float] | None = None,
        omit_invalid_accounts_file: bool = False,
    ) -> None:
        accounts_file_error: str | None = None
        if accounts is not None:
            self.accounts = accounts
        else:
            try:
                self.accounts, accounts_file_error = load_broker_accounts(
                    omit_invalid_accounts_file=omit_invalid_accounts_file,
                )
            except BrokerAccountsError as exc:
                self.accounts = []
                accounts_file_error = _bounded_error(str(exc))
        # Survives successful activate so operators still see optional-file issues.
        self._accounts_file_error = accounts_file_error
        self._discover = discover
        self._write_auth = write_auth or write_active_auth_ini
        self._now_iso = now_iso or (lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self._monotonic = monotonic or time.monotonic
        self.state = BrokerRuntimeState(accounts=list(self.accounts))
        if accounts_file_error:
            self.state.catalog_status = "error"
            self.state.error = accounts_file_error

    def get_account(self, account_id: str) -> BrokerAccountConfig:
        for account in self.accounts:
            if account.id == account_id:
                return account
        raise BrokerAccountsError(f"Unknown broker account id {account_id!r}")

    def activate(
        self,
        account_id: str,
        *,
        terminal: Path | None = None,
        data_dir: Path | None = None,
        skip_discovery: bool = False,
    ) -> dict[str, Any]:
        account = self.get_account(account_id)
        self._write_auth(account)
        if skip_discovery:
            self.state.active_account_id = account.id
            self.state.catalog_status = "missing"
            self.state.symbols = []
            self.state.error = None
            self.state.catalog_updated_at = None
            return safe_broker_state_payload(self.state)

        if self._discover is None:
            if terminal is None or data_dir is None:
                raise BrokerAccountsError("terminal and data_dir required for discovery")
            discovered = discover_symbol_catalog(
                account=account,
                terminal=terminal,
                data_dir=data_dir,
            )
        else:
            discovered = self._discover(account=account)

        mt5_company = _require_bounded_field(
            "company", str(discovered.get("company") or ""), MAX_COMPANY_LEN
        )
        mt5_server = _require_bounded_field(
            "server", str(discovered.get("server") or ""), MAX_SERVER_LEN
        )
        if mt5_server.casefold() != account.server.casefold():
            raise BrokerAccountsError(
                f"MT5 server {mt5_server!r} does not match configured {account.server!r}"
            )
        if not account.company_is_fallback and mt5_company.casefold() != account.company.casefold():
            raise BrokerAccountsError(
                f"MT5 company {mt5_company!r} does not match configured {account.company!r}"
            )

        symbols = _filter_catalog_symbols(discovered.get("symbols", []))
        if len(symbols) > MAX_CATALOG_SYMBOLS:
            raise BrokerAccountsError(
                f"Discovered symbol catalog exceeds {MAX_CATALOG_SYMBOLS} symbols"
            )
        if not symbols:
            raise BrokerAccountsError("Discovered symbol catalog is empty")

        if account.company_is_fallback:
            discovered_account = replace(
                account, company=mt5_company, company_is_fallback=False
            )
            updated_accounts = [
                discovered_account if item.id == account.id else item
                for item in self.accounts
            ]
            _reject_duplicates(updated_accounts)
            self.accounts = updated_accounts
            self.state.accounts = list(updated_accounts)

        self.state.active_account_id = account.id
        self.state.symbols = symbols
        self.state.catalog_status = "ready"
        self.state.catalog_updated_at = self._now_iso()
        self.state.error = self._accounts_file_error
        self.state.last_refresh_monotonic = self._monotonic()
        return safe_broker_state_payload(self.state)

    def mark_error(self, message: str) -> dict[str, Any]:
        self.state.catalog_status = "error"
        self.state.error = _bounded_error(message)
        return safe_broker_state_payload(self.state)

    def restore_after_failed_switch(self, message: str) -> dict[str, Any]:
        """Keep the previously active catalog and tester auth after a failed switch."""
        if not self.state.active_account_id:
            return self.mark_error(message)
        self._write_auth(self.get_account(self.state.active_account_id))
        self.state.error = _bounded_error(message)
        return safe_broker_state_payload(self.state)

    def maybe_refresh_idle(self, *, busy: bool, terminal: Path, data_dir: Path) -> dict[str, Any] | None:
        if busy or not self.state.active_account_id:
            return None
        if self.state.catalog_status != "ready":
            return None
        elapsed = self._monotonic() - self.state.last_refresh_monotonic
        if elapsed < CATALOG_REFRESH_SECONDS:
            return None
        try:
            return self.activate(
                self.state.active_account_id,
                terminal=terminal,
                data_dir=data_dir,
            )
        except BrokerAccountsError as exc:
            # Keep the last good catalog so the next idle interval can retry.
            self.state.error = _bounded_error(str(exc))
            self.state.last_refresh_monotonic = self._monotonic()
            return safe_broker_state_payload(self.state)
