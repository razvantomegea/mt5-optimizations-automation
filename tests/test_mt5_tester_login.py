"""Regression: Strategy Tester must receive Login= from MT5_LOGIN / --login."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from mt5_batch_optimize import resolve_tester_login, run_single_backtest
from mt5_tester_runtime import (
    cleanup_tester_ini,
    prepare_tester_ini,
    resolve_tester_common_auth,
    scrub_ini_secrets,
    write_ini,
)


def test_resolve_tester_login_uses_mt5_login_when_explicit_none(
    monkeypatch,
) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    assert resolve_tester_login(None) == "4000036365"


def test_resolve_tester_login_explicit_overrides_env(monkeypatch) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    assert resolve_tester_login("999") == "999"


def test_resolve_tester_login_explicit_empty_omits_env(monkeypatch) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    assert resolve_tester_login("") == ""


def test_resolve_tester_login_missing_env(monkeypatch) -> None:
    monkeypatch.delenv("MT5_LOGIN", raising=False)
    assert resolve_tester_login(None) == ""


def test_write_ini_includes_login_when_set(tmp_path: Path) -> None:
    path = tmp_path / "tester.ini"
    write_ini(path, {"Expert": "X.ex5", "Login": "4000036365", "Symbol": "EURUSD"})
    text = path.read_text(encoding="utf-8")
    assert "Login=4000036365" in text


def test_write_ini_omits_empty_login(tmp_path: Path) -> None:
    path = tmp_path / "tester.ini"
    write_ini(path, {"Expert": "X.ex5", "Login": "", "Symbol": "EURUSD"})
    text = path.read_text(encoding="utf-8")
    assert "Login=" not in text


def test_write_ini_common_block_precedes_tester(tmp_path: Path) -> None:
    path = tmp_path / "tester.ini"
    write_ini(
        path,
        {"Expert": "X.ex5", "Login": "4000036365", "Symbol": "EURUSD"},
        common={
            "Login": "4000036365",
            "Password": "secret",
            "Server": "Darwinex-Live",
            "ProxyEnable": "0",
            "KeepPrivate": "1",
            "NewsEnable": "0",
        },
    )
    text = path.read_text(encoding="utf-8")
    assert text.index("[Common]") < text.index("[Tester]")
    assert "Password=secret" in text
    assert "Server=Darwinex-Live" in text
    assert "Login=4000036365" in text


def test_resolve_tester_common_auth_from_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    monkeypatch.setenv("MT5_PASSWORD", "secret")
    monkeypatch.setenv("MT5_SERVER", "Darwinex-Live")
    monkeypatch.setenv("MT5_COMMON_AUTH_INI", str(tmp_path / "missing.ini"))
    auth = resolve_tester_common_auth()
    assert auth is not None
    assert auth["Login"] == "4000036365"
    assert auth["Password"] == "secret"
    assert auth["Server"] == "Darwinex-Live"


def test_resolve_tester_common_auth_prefers_shm(
    monkeypatch, tmp_path: Path
) -> None:
    shm = tmp_path / "mt5_common_auth.ini"
    shm.write_text(
        "[Common]\nLogin=1\nPassword=from-shm\nServer=Srv\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MT5_COMMON_AUTH_INI", str(shm))
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    monkeypatch.setenv("MT5_PASSWORD", "from-env")
    monkeypatch.setenv("MT5_SERVER", "Darwinex-Live")
    auth = resolve_tester_common_auth()
    assert auth is not None
    assert auth["Password"] == "from-shm"
    assert auth["Login"] == "1"


def test_resolve_tester_common_auth_missing_password(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    monkeypatch.delenv("MT5_PASSWORD", raising=False)
    monkeypatch.setenv("MT5_SERVER", "Darwinex-Live")
    monkeypatch.setenv("MT5_COMMON_AUTH_INI", str(tmp_path / "missing.ini"))
    assert resolve_tester_common_auth() is None


def test_scrub_ini_secrets_removes_password(tmp_path: Path) -> None:
    path = tmp_path / "tester.ini"
    path.write_text(
        "[Common]\nLogin=1\nPassword=secret\nServer=S\n\n[Tester]\nLogin=1\n",
        encoding="utf-8",
    )
    scrub_ini_secrets(path)
    text = path.read_text(encoding="utf-8")
    assert "Password=" not in text
    assert "Login=1" in text


def test_wine_tester_ini_keeps_password_only_in_ram(tmp_path: Path) -> None:
    persisted = tmp_path / "job.ini"
    ram_dir = tmp_path / "ram"
    ram_dir.mkdir()
    common = {"Login": "1", "Password": "secret", "Server": "Broker"}

    with (
        patch("mt5_tester_runtime.TESTER_RAM_DIR", ram_dir),
        patch("mt5_tester_runtime._is_windows", return_value=False),
    ):
        launch = prepare_tester_ini(persisted, {"Login": "1"}, common=common)
        try:
            # This holds even before cleanup, such as after a hard worker kill.
            assert "Password=" not in persisted.read_text(encoding="utf-8")
            assert "Password=secret" in launch.read_text(encoding="utf-8")
        finally:
            cleanup_tester_ini(persisted, launch)
    assert not launch.exists()


def test_wine_tester_ini_fails_without_ram_directory(tmp_path: Path) -> None:
    persisted = tmp_path / "job.ini"
    with (
        patch("mt5_tester_runtime.TESTER_RAM_DIR", tmp_path / "missing"),
        patch("mt5_tester_runtime._is_windows", return_value=False),
    ):
        import pytest

        with pytest.raises(RuntimeError, match="Memory-backed tester config"):
            prepare_tester_ini(
                persisted,
                {"Login": "1"},
                common={"Login": "1", "Password": "secret", "Server": "Broker"},
            )
    assert not persisted.exists()


def test_run_single_backtest_writes_login_from_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    monkeypatch.setenv("MT5_PASSWORD", "secret")
    monkeypatch.setenv("MT5_SERVER", "Darwinex-Live")
    monkeypatch.setenv("MT5_COMMON_AUTH_INI", str(tmp_path / "missing.ini"))
    ram_dir = tmp_path / "ram"
    ram_dir.mkdir()
    report = tmp_path / "reports" / "x_m1.htm"
    report.parent.mkdir(parents=True)
    report.write_text("<html></html>", encoding="utf-8")
    written: list[Path] = []
    launch_paths: list[Path] = []
    write_kwargs: list[dict] = []

    def capture_prepare_ini(path: Path, cfg: dict, **kwargs) -> Path:
        written.append(path)
        write_kwargs.append(kwargs)
        launch_path = prepare_tester_ini(path, cfg, **kwargs)
        launch_paths.append(launch_path)
        return launch_path

    def wait_for_tester(**_kwargs) -> int:
        assert "Password=secret" in launch_paths[0].read_text(encoding="utf-8")
        return 0

    with (
        patch("mt5_tester_runtime.TESTER_RAM_DIR", ram_dir),
        patch("mt5_tester_runtime._is_windows", return_value=False),
        patch("mt5_batch_optimize.prepare_tester_ini", side_effect=capture_prepare_ini),
        patch("mt5_batch_optimize.start_terminal") as start,
        patch("mt5_batch_optimize.resolve_report_path", return_value=report),
        patch("mt5_batch_optimize.assert_backtest_report_usable"),
        patch("mt5_batch_optimize.wait_for_terminal_exit"),
        patch("mt5_batch_optimize.clear_report_artifacts"),
        patch("mt5_batch_optimize.build_tester_report_target") as build_target,
    ):
        build_target.return_value = (tmp_path / "reports" / "x_m1", "reports\\x_m1")
        proc = MagicMock()
        proc.wait.side_effect = wait_for_tester
        proc.returncode = 0
        start.return_value = proc

        run_single_backtest(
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
            portable=True,
            timeout_seconds=30.0,
            model=1,
        )

    assert written
    text = written[0].read_text(encoding="utf-8")
    assert "Login=4000036365" in text
    assert "Password=" not in text
    assert launch_paths[0] != written[0]
    assert not launch_paths[0].exists()
    assert write_kwargs[0].get("common") is not None
    assert write_kwargs[0]["common"]["Password"] == "secret"


def test_run_single_backtest_explicit_login_overrides_env(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("MT5_LOGIN", "4000036365")
    monkeypatch.delenv("MT5_PASSWORD", raising=False)
    monkeypatch.setenv("MT5_COMMON_AUTH_INI", str(tmp_path / "missing.ini"))
    report = tmp_path / "reports" / "x_m1.htm"
    report.parent.mkdir(parents=True)
    report.write_text("<html></html>", encoding="utf-8")
    written: list[Path] = []

    def capture_prepare_ini(path: Path, cfg: dict, **kwargs) -> Path:
        written.append(path)
        return prepare_tester_ini(path, cfg, **kwargs)

    with (
        patch("mt5_batch_optimize.prepare_tester_ini", side_effect=capture_prepare_ini),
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

        run_single_backtest(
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
            portable=True,
            timeout_seconds=30.0,
            model=1,
            login="111",
        )

    text = written[0].read_text(encoding="utf-8")
    assert "Login=111" in text
    assert "Login=4000036365" not in text
