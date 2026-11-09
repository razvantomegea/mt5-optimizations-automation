"""Tests for optimizer heartbeat command handling."""

from __future__ import annotations

from unittest.mock import ANY, MagicMock

from mt5_heartbeat_core import (
    OptimizeConfig,
    _resolve_run_id,
    build_optimize_argv,
    create_optimizer_heartbeat,
    read_favorite_payload,
    read_robustness_check_payload,
    read_start_payload,
    scaled_max_equity_drawdown_percent,
)

def _start_payload() -> dict:
    return {
        "fromDate": "2016.07.02",
        "toDate": "2026.07.02",
        "symbols": ["EURUSD"],
        "timeframes": ["H1"],
        "strategies": ["Classic"],
        "optimizationMode": "2",
    }


def test_build_optimize_argv_includes_resume_flag() -> None:
    config = OptimizeConfig(
        from_date="2016.07.02",
        to_date="2026.07.02",
        symbols=["EURUSD"],
        timeframes=["H1"],
        strategies=["Classic"],
        optimization_mode="1",
        resume=True,
    )
    argv = build_optimize_argv(
        config,
        script_path="mt5_batch_optimize.py",
        expert="MyEA.ex5",
    )
    assert argv[-1] == "--resume"


def test_build_optimize_argv_includes_no_robustness_check() -> None:
    config = OptimizeConfig(
        from_date="2016.07.02",
        to_date="2026.07.02",
        symbols=["EURUSD"],
        timeframes=["H1"],
        strategies=["Classic"],
        optimization_mode="2",
        resume=False,
        robustness_check=False,
    )
    argv = build_optimize_argv(
        config,
        script_path="mt5_batch_optimize.py",
        expert="MyEA.ex5",
    )
    assert "--no-robustness-check" in argv


def test_build_optimize_argv_omits_no_robustness_check_by_default() -> None:
    config = OptimizeConfig(
        from_date="2016.07.02",
        to_date="2026.07.02",
        symbols=["EURUSD"],
        timeframes=["H1"],
        strategies=["Classic"],
        optimization_mode="2",
        resume=False,
    )
    argv = build_optimize_argv(
        config,
        script_path="mt5_batch_optimize.py",
        expert="MyEA.ex5",
    )
    assert "--no-robustness-check" not in argv
    assert config.robustness_check is True


def test_build_optimize_argv_resume_and_no_robustness_check() -> None:
    config = OptimizeConfig(
        from_date="2016.07.02",
        to_date="2026.07.02",
        symbols=["EURUSD"],
        timeframes=["H1"],
        strategies=["Classic"],
        optimization_mode="1",
        resume=True,
        robustness_check=False,
    )
    argv = build_optimize_argv(
        config,
        script_path="mt5_batch_optimize.py",
        expert="MyEA.ex5",
    )
    assert "--resume" in argv
    assert "--no-robustness-check" in argv


def test_scaled_max_equity_drawdown_percent() -> None:
    assert scaled_max_equity_drawdown_percent(15.0) == 16.8
    assert scaled_max_equity_drawdown_percent(10.0) == 11.2
    assert scaled_max_equity_drawdown_percent(20.0) == 22.4
    assert scaled_max_equity_drawdown_percent(4.0) == 4.48


def test_build_optimize_argv_includes_account_settings() -> None:
    config = OptimizeConfig(
        from_date="2016.07.02",
        to_date="2026.07.02",
        symbols=["EURUSD"],
        timeframes=["H1"],
        strategies=["Classic"],
        optimization_mode="2",
        resume=False,
        deposit="25000",
        currency="EUR",
        max_equity_drawdown_percent=10.0,
    )
    argv = build_optimize_argv(
        config,
        script_path="mt5_batch_optimize.py",
        expert="MyEA.ex5",
    )
    assert argv[argv.index("--deposit") + 1] == "25000"
    assert argv[argv.index("--currency") + 1] == "EUR"
    assert argv[argv.index("--target-equity-dd") + 1] == "10.0"
    assert argv[argv.index("--max-equity-dd") + 1] == "11.2"


def test_read_start_payload_normalizes_strategies() -> None:
    config = read_start_payload(
        action="start",
        payload={
            **_start_payload(),
            "strategies": ["classic", "CLASSIC"],
        },
    )
    assert config.strategies == ["Classic"]
    assert config.robustness_check is True


def test_read_start_payload_robustness_check_false() -> None:
    config = read_start_payload(
        action="start",
        payload={**_start_payload(), "robustnessCheck": False},
    )
    assert config.robustness_check is False


def test_read_start_payload_rejects_non_bool_robustness_check() -> None:
    import pytest

    with pytest.raises(ValueError, match="robustnessCheck"):
        read_start_payload(
            action="start",
            payload={**_start_payload(), "robustnessCheck": "false"},
        )


def test_read_start_payload_defaults_account_settings() -> None:
    config = read_start_payload(action="start", payload=_start_payload())
    assert config.deposit == "100000"
    assert config.currency == "USD"
    assert config.max_equity_drawdown_percent == 15.0


def test_read_start_payload_account_settings() -> None:
    config = read_start_payload(
        action="start",
        payload={
            **_start_payload(),
            "deposit": 25000,
            "currency": "eur",
            "maxEquityDrawdownPercent": 10,
        },
    )
    assert config.deposit == "25000"
    assert config.currency == "EUR"
    assert config.max_equity_drawdown_percent == 10.0


def test_read_start_payload_rejects_invalid_account_settings() -> None:
    import pytest

    with pytest.raises(ValueError, match="currency"):
        read_start_payload(
            action="start",
            payload={**_start_payload(), "currency": "XYZ"},
        )
    with pytest.raises(ValueError, match="deposit"):
        read_start_payload(
            action="start",
            payload={**_start_payload(), "deposit": 0},
        )
    with pytest.raises(ValueError, match="deposit"):
        read_start_payload(
            action="start",
            payload={**_start_payload(), "deposit": ""},
        )
    with pytest.raises(ValueError, match="maxEquityDrawdownPercent"):
        read_start_payload(
            action="start",
            payload={**_start_payload(), "maxEquityDrawdownPercent": -1},
        )


def test_process_start_command_launches_optimize_without_blocking() -> None:
    worker_store = MagicMock()
    server_run_id = "00000000-0000-0000-0000-000000000099"
    worker_store.start_run.return_value = server_run_id
    run_optimize = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=run_optimize,
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        random_id=lambda: "00000000-0000-0000-0000-000000000001",
    )

    heartbeat.process_command(
        {
            "id": "cmd-1",
            "action": "start",
            "payload": _start_payload(),
        }
    )

    worker_store.start_run.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-1",
        status="done",
    )
    heartbeat.await_active_run()
    run_optimize.assert_called_once()
    assert run_optimize.call_args.args[1] == server_run_id
    worker_store.set_worker_idle.assert_called()


def test_process_start_command_uses_server_returned_run_id() -> None:
    """Server mint must win when it differs from the client provisional uuid."""
    client_run_id = "00000000-0000-0000-0000-000000000001"
    server_run_id = "00000000-0000-0000-0000-0000000000aa"
    worker_store = MagicMock()
    worker_store.start_run.return_value = server_run_id
    run_optimize = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=run_optimize,
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        random_id=lambda: client_run_id,
    )

    heartbeat.process_command(
        {
            "id": "cmd-1",
            "action": "start",
            "payload": _start_payload(),
        }
    )
    heartbeat.await_active_run()

    assert worker_store.start_run.call_args.kwargs["run_id"] == client_run_id
    assert run_optimize.call_args.args[1] == server_run_id
    assert run_optimize.call_args.args[1] != client_run_id


def test_process_stop_command_runs_stop_steps() -> None:
    worker_store = MagicMock()
    run_stop = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=run_stop,
        run_clean=MagicMock(),
    )

    heartbeat.process_command({"id": "cmd-stop", "action": "stop"})

    run_stop.assert_called_once()
    worker_store.mark_running_runs_stopped.assert_called_once()
    worker_store.fail_interrupted_commands_on_stop.assert_called_once()
    worker_store.set_worker_idle.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-stop",
        status="done",
    )


def test_process_favorite_command_moves_files() -> None:
    worker_store = MagicMock()
    run_favorite = MagicMock()
    run_portfolio_build = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=run_favorite,
        run_portfolio_build=run_portfolio_build,
    )

    heartbeat.process_command(
        {
            "id": "cmd-favorite",
            "action": "favorite",
            "payload": {
                "setFile": "foo.set",
                "symbol": "EURUSD",
            },
        }
    )
    heartbeat.await_active_run(timeout=2)

    run_favorite.assert_called_with(
        "foo.set",
        "EURUSD",
        False,
    )
    run_portfolio_build.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-favorite",
        status="done",
    )


def test_process_favorite_command_failure_does_not_fail_running_runs() -> None:
    worker_store = MagicMock()
    run_favorite = MagicMock(side_effect=RuntimeError("Set file not found"))
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=run_favorite,
    )

    heartbeat.process_command(
        {
            "id": "cmd-favorite",
            "action": "favorite",
            "payload": {
                "setFile": "missing.set",
                "symbol": "EURUSD",
            },
        }
    )

    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-favorite",
        status="failed",
        error="Set file not found",
    )
    worker_store.fail_running_runs.assert_not_called()
    worker_store.set_worker_idle.assert_not_called()


def test_process_favorite_command_marks_failed_when_portfolio_refresh_fails() -> None:
    worker_store = MagicMock()
    run_favorite = MagicMock()
    run_portfolio_build = MagicMock(side_effect=RuntimeError("Portfolio build failed"))
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=run_favorite,
        run_portfolio_build=run_portfolio_build,
    )

    heartbeat.process_command(
        {
            "id": "cmd-favorite",
            "action": "favorite",
            "payload": {
                "setFile": "foo.set",
                "symbol": "EURUSD",
            },
        }
    )
    heartbeat.await_active_run(timeout=2)

    run_favorite.assert_called_once()
    run_portfolio_build.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-favorite",
        status="failed",
        error="Portfolio build failed",
    )


def test_process_rebuild_portfolio_syncs_then_builds() -> None:
    worker_store = MagicMock()
    run_sync_favorites = MagicMock()
    run_portfolio_build = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_portfolio_build=run_portfolio_build,
        run_sync_favorites=run_sync_favorites,
    )

    heartbeat.process_command(
        {
            "id": "cmd-rebuild",
            "action": "rebuild_portfolio",
            "payload": {"source": "dashboard"},
        }
    )
    heartbeat.await_active_run(timeout=2)

    run_sync_favorites.assert_called_once()
    run_portfolio_build.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-rebuild",
        status="done",
    )


def test_process_rebuild_portfolio_marks_failed_when_sync_fails() -> None:
    worker_store = MagicMock()
    run_sync_favorites = MagicMock(side_effect=RuntimeError("sync failed"))
    run_portfolio_build = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_portfolio_build=run_portfolio_build,
        run_sync_favorites=run_sync_favorites,
    )

    heartbeat.process_command(
        {
            "id": "cmd-rebuild",
            "action": "rebuild_portfolio",
            "payload": {"source": "dashboard"},
        }
    )
    heartbeat.await_active_run(timeout=2)

    run_sync_favorites.assert_called_once()
    run_portfolio_build.assert_not_called()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-rebuild",
        status="failed",
        error="sync failed",
    )


def test_switch_broker_syncs_and_builds_only_active_company() -> None:
    worker_store = MagicMock()
    order: list[str] = []
    broker_state = {
        "activeAccountId": "tradeslide",
        "accounts": [
            {"id": "pepperstone", "company": "Pepperstone EU Limited"},
            {"id": "tradeslide", "company": "Tradeslide Trading Tech Limited"},
        ],
    }
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_switch_broker=lambda account_id: (
            order.append(f"switch:{account_id}") or broker_state
        ),
        run_sync_favorites=lambda: order.append("sync"),
        run_company_portfolio_build=lambda company: order.append(f"build:{company}"),
    )

    heartbeat.process_command(
        {"id": "cmd-switch", "action": "switch_broker", "payload": {"accountId": "tradeslide"}}
    )
    heartbeat.await_active_run(timeout=2)

    assert order == [
        "switch:tradeslide",
        "sync",
        "build:Tradeslide Trading Tech Limited",
    ]
    worker_store.mark_command_done.assert_called_once_with(
        command_id="cmd-switch", status="done"
    )


def test_switch_broker_reports_portfolio_refresh_failure() -> None:
    worker_store = MagicMock()
    build = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_switch_broker=lambda _account_id: {
            "activeAccountId": "pepperstone",
            "accounts": [{"id": "pepperstone", "company": "Pepperstone EU Limited"}],
        },
        run_sync_favorites=MagicMock(side_effect=RuntimeError("reports unavailable")),
        run_company_portfolio_build=build,
    )

    heartbeat.process_command(
        {"id": "cmd-switch", "action": "switch_broker", "payload": {"accountId": "pepperstone"}}
    )
    heartbeat.await_active_run(timeout=2)

    build.assert_not_called()
    worker_store.mark_command_done.assert_called_once_with(
        command_id="cmd-switch", status="failed", error="reports unavailable"
    )


def test_poll_coalesces_adjacent_favorite_changes_into_one_build() -> None:
    from threading import Event

    worker_store = MagicMock()
    worker_store.claim_pending_command.side_effect = [
        {"id": "add", "action": "favorite", "payload": {"setFile": "foo.set", "symbol": "EURUSD"}},
        {"id": "remove", "action": "unfavorite", "payload": {"setFile": "foo.set", "symbol": "EURUSD"}},
        None,
        None,
    ]
    building = Event()
    release = Event()

    def run_portfolio_build() -> None:
        building.set()
        assert release.wait(2)

    run_favorite = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=run_favorite,
        run_portfolio_build=run_portfolio_build,
    )
    heartbeat.poll_commands()
    assert building.wait(2)
    heartbeat.poll_commands()
    assert worker_store.claim_pending_command.call_count == 4
    worker_store.claim_pending_command.assert_any_call(stop_only=True)
    release.set()
    heartbeat.await_active_run(timeout=2)
    assert run_favorite.call_count == 2
    worker_store.mark_command_done.assert_any_call(command_id="add", status="done")
    worker_store.mark_command_done.assert_any_call(command_id="remove", status="done")


def test_read_favorite_payload_preserves_exact_symbol_case() -> None:
    set_file, symbol = read_favorite_payload(
        {"setFile": "foo.set", "symbol": "EURUSD.a"},
    )
    assert set_file == "foo.set"
    assert symbol == "EURUSD.a"


def test_read_favorite_payload_rejects_path_like_set_file() -> None:
    import pytest

    with pytest.raises(ValueError, match="valid setFile"):
        read_favorite_payload(
            {"setFile": r"C:\reports\Best\sets\foo.set", "symbol": "EURUSD"},
        )


def test_resolve_run_id_reuses_payload_on_resume() -> None:
    resume_id = "00000000-0000-0000-0000-000000000099"
    assert (
        _resolve_run_id(
            action="resume",
            payload={"runId": resume_id},
            random_id=lambda: "00000000-0000-0000-0000-000000000001",
        )
        == resume_id
    )
    assert (
        _resolve_run_id(
            action="start",
            payload={"runId": resume_id},
            random_id=lambda: "00000000-0000-0000-0000-000000000001",
        )
        == "00000000-0000-0000-0000-000000000001"
    )


def test_resolve_run_id_requires_run_id_on_resume() -> None:
    try:
        _resolve_run_id(
            action="resume",
            payload={},
            random_id=lambda: "00000000-0000-0000-0000-000000000001",
        )
        raise AssertionError("expected ValueError")
    except ValueError as error:
        assert "runId" in str(error)


def test_poll_commands_allows_stop_while_portfolio_busy() -> None:
    from threading import Event

    worker_store = MagicMock()
    worker_store.claim_pending_command.side_effect = [
        {
            "id": "add",
            "action": "favorite",
            "payload": {"setFile": "foo.set", "symbol": "EURUSD"},
        },
        None,
        {"id": "cmd-stop", "action": "stop"},
        None,
    ]
    building = Event()
    release = Event()
    run_stop = MagicMock()

    def run_portfolio_build() -> None:
        building.set()
        assert release.wait(2)

    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=run_stop,
        run_clean=MagicMock(),
        run_favorite=MagicMock(),
        run_portfolio_build=run_portfolio_build,
    )
    heartbeat.poll_commands()
    assert building.wait(2)

    heartbeat.poll_commands()
    run_stop.assert_called_once()
    worker_store.fail_interrupted_commands_on_stop.assert_called_once()
    worker_store.mark_command_done.assert_any_call(
        command_id="cmd-stop", status="done"
    )
    worker_store.claim_pending_command.assert_any_call(stop_only=True)

    release.set()
    heartbeat.await_active_run(timeout=2)


def test_poll_commands_skips_clean_while_portfolio_busy() -> None:
    from threading import Event

    worker_store = MagicMock()
    worker_store.claim_pending_command.side_effect = [
        {
            "id": "add",
            "action": "favorite",
            "payload": {"setFile": "foo.set", "symbol": "EURUSD"},
        },
        None,
        None,
    ]
    building = Event()
    release = Event()
    run_clean = MagicMock()

    def run_portfolio_build() -> None:
        building.set()
        assert release.wait(2)

    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=run_clean,
        run_favorite=MagicMock(),
        run_portfolio_build=run_portfolio_build,
    )
    heartbeat.poll_commands()
    assert building.wait(2)

    heartbeat.poll_commands()
    run_clean.assert_not_called()
    worker_store.claim_pending_command.assert_any_call(stop_only=True)

    release.set()
    heartbeat.await_active_run(timeout=2)


def test_poll_commands_fails_invalid_resume_payload() -> None:
    worker_store = MagicMock()
    worker_store.claim_pending_command.return_value = {
        "id": "cmd-resume",
        "action": "resume",
        "payload": {},
    }
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
    )

    heartbeat.poll_commands()

    worker_store.fail_running_runs.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-resume",
        status="failed",
        error=ANY,
    )


def _skip_payload() -> dict:
    return {
        "setFile": "foo.set",
        "symbol": "EURUSD",
        "timeframe": "H1",
        "fromDate": "2016.07.02",
        "toDate": "2026.07.02",
        "baselineDd": 11.4,
        "scaledRisk": 2.0,
        "resultId": "abc",
    }


def test_read_robustness_check_payload_rejects_negative_baseline() -> None:
    import pytest

    with pytest.raises(ValueError, match="baselineDd"):
        read_robustness_check_payload({**_skip_payload(), "baselineDd": -1.5})


def test_read_robustness_check_payload_accepts_zero_baseline() -> None:
    parsed = read_robustness_check_payload({**_skip_payload(), "baselineDd": 0})
    assert parsed.baseline_dd == 0.0


def test_read_robustness_check_payload_accepts_positive_baseline() -> None:
    parsed = read_robustness_check_payload(_skip_payload())
    assert parsed.baseline_dd == 11.4
    assert parsed.deposit is None
    assert parsed.currency is None


def test_read_robustness_check_payload_inherits_account_settings() -> None:
    parsed = read_robustness_check_payload(
        {**_skip_payload(), "deposit": "25000", "currency": "eur"}
    )
    assert parsed.deposit == "25000"
    assert parsed.currency == "EUR"
    assert parsed.scaled_risk == 2.0


def test_read_robustness_check_payload_rejects_non_positive_scaled_risk() -> None:
    import pytest

    with pytest.raises(ValueError, match="scaledRisk"):
        read_robustness_check_payload({**_skip_payload(), "scaledRisk": 0})
    with pytest.raises(ValueError, match="scaledRisk"):
        read_robustness_check_payload({**_skip_payload(), "scaledRisk": -1})
    with pytest.raises(ValueError, match="scaledRisk"):
        read_robustness_check_payload({**_skip_payload(), "scaledRisk": True})


def test_process_robustness_check_launches_without_blocking() -> None:
    import threading

    worker_store = MagicMock()
    started = threading.Event()
    release = threading.Event()

    def run_skip(_command: object) -> None:
        started.set()
        assert release.wait(timeout=2)

    run_portfolio = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=MagicMock(),
        run_portfolio_build=run_portfolio,
        run_robustness_check=run_skip,
    )

    heartbeat.process_command(
        {
            "id": "cmd-skip",
            "action": "robustness_check",
            "payload": _skip_payload(),
        }
    )

    assert started.wait(timeout=2)
    worker_store.mark_command_done.assert_not_called()
    release.set()
    heartbeat.await_active_run()
    run_portfolio.assert_called_once()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-skip",
        status="done",
    )


def test_process_robustness_check_marks_failed_on_error() -> None:
    worker_store = MagicMock()
    run_skip = MagicMock(side_effect=RuntimeError("stress boom"))
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=MagicMock(),
        run_robustness_check=run_skip,
    )

    heartbeat.process_command(
        {
            "id": "cmd-skip-fail",
            "action": "robustness_check",
            "payload": _skip_payload(),
        }
    )
    heartbeat.await_active_run()
    worker_store.mark_command_done.assert_called_with(
        command_id="cmd-skip-fail",
        status="failed",
        error="stress boom",
    )


def _activity_calls(worker_store: MagicMock) -> list[str | None]:
    return [
        call.kwargs.get("activity")
        for call in worker_store.touch_heartbeat.call_args_list
        if "activity" in call.kwargs
    ]


def test_rebuild_publishes_sync_then_build_then_idle() -> None:
    worker_store = MagicMock()
    stages: list[str | None] = []

    def run_sync() -> None:
        stages.append(heartbeat._portfolio_activity)

    def run_build() -> None:
        stages.append(heartbeat._portfolio_activity)

    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_portfolio_build=run_build,
        run_sync_favorites=run_sync,
    )
    heartbeat.process_command(
        {
            "id": "cmd-rebuild",
            "action": "rebuild_portfolio",
            "payload": {"source": "dashboard"},
        }
    )
    heartbeat.await_active_run(timeout=2)

    assert stages == ["syncing_favorites", "building_portfolio"]
    assert heartbeat._portfolio_activity is None
    assert heartbeat._portfolio_busy is False
    assert _activity_calls(worker_store)[-1] is None
    idle_call = worker_store.touch_heartbeat.call_args_list[-1]
    assert idle_call.kwargs["busy"] is False


def test_rebuild_clears_activity_when_sync_fails() -> None:
    worker_store = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_portfolio_build=MagicMock(),
        run_sync_favorites=MagicMock(side_effect=RuntimeError("sync failed")),
    )
    heartbeat.process_command(
        {
            "id": "cmd-rebuild",
            "action": "rebuild_portfolio",
            "payload": {"source": "dashboard"},
        }
    )
    heartbeat.await_active_run(timeout=2)

    assert heartbeat._portfolio_activity is None
    assert heartbeat._portfolio_busy is False
    assert _activity_calls(worker_store)[-1] is None


def test_stop_activity_outranks_portfolio_while_stopping() -> None:
    from threading import Event

    worker_store = MagicMock()
    building = Event()
    release = Event()
    seen_while_stopping: list[str | None] = []

    def run_portfolio_build() -> None:
        building.set()
        assert release.wait(2)

    def run_stop() -> None:
        seen_while_stopping.append(heartbeat._command_activity)
        # Priority: command activity wins over portfolio stage.
        heartbeat.touch_heartbeat()
        seen_while_stopping.append(
            worker_store.touch_heartbeat.call_args.kwargs.get("activity")
        )

    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=run_stop,
        run_clean=MagicMock(),
        run_favorite=MagicMock(),
        run_portfolio_build=run_portfolio_build,
    )
    heartbeat.process_command(
        {
            "id": "cmd-fav",
            "action": "favorite",
            "payload": {"setFile": "foo.set", "symbol": "EURUSD"},
        }
    )
    assert building.wait(2)
    assert heartbeat._portfolio_activity == "building_portfolio"

    heartbeat.process_command({"id": "cmd-stop", "action": "stop"})
    assert seen_while_stopping == ["stopping", "stopping"]
    assert heartbeat._command_activity is None

    release.set()
    heartbeat.await_active_run(timeout=2)


def test_start_publishes_optimizing_then_clears() -> None:
    from threading import Event

    worker_store = MagicMock()
    worker_store.start_run.return_value = "00000000-0000-0000-0000-000000000001"
    started = Event()
    release = Event()

    def run_optimize(_config: object, _run_id: str) -> None:
        started.set()
        assert release.wait(2)

    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=run_optimize,
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        random_id=lambda: "00000000-0000-0000-0000-000000000001",
    )
    heartbeat.process_command(
        {"id": "cmd-1", "action": "start", "payload": _start_payload()}
    )
    assert started.wait(2)
    assert heartbeat._child_activity == "optimizing"
    assert any(
        call.kwargs.get("activity") == "optimizing"
        for call in worker_store.touch_heartbeat.call_args_list
    )
    release.set()
    heartbeat.await_active_run(timeout=2)
    assert heartbeat._child_activity is None
    assert heartbeat._child_busy is False


def test_favorite_move_failure_clears_command_activity() -> None:
    worker_store = MagicMock()
    heartbeat = create_optimizer_heartbeat(
        worker_store=worker_store,
        run_optimize=MagicMock(),
        run_stop=MagicMock(),
        run_clean=MagicMock(),
        run_favorite=MagicMock(side_effect=RuntimeError("Set file not found")),
    )
    heartbeat.process_command(
        {
            "id": "cmd-favorite",
            "action": "favorite",
            "payload": {"setFile": "missing.set", "symbol": "EURUSD"},
        }
    )
    assert heartbeat._command_activity is None
    assert any(
        call.kwargs.get("activity") == "moving_favorites"
        for call in worker_store.touch_heartbeat.call_args_list
    )
    assert _activity_calls(worker_store)[-1] is None
