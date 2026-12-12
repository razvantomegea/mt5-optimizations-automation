"""Workload telemetry stays best-effort and does not change batch or command outcomes."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import mt5_batch_optimize as batch
import mt5_portfolio_favorites as favorites
from mt5_batch_optimize import Job, _publish_batch_workload, _run_batch_jobs
from mt5_db_report import OptimizationApiReporter, TimingsCsvReporter
from mt5_heartbeat import HeartbeatHost
from mt5_heartbeat_core import create_optimizer_heartbeat
from mt5_position_relay_api import PositionRelayOptimizerApi
from mt5_portfolio_favorites import (
    empty_portfolio_workload_digest,
    portfolio_manifest_workload_digest,
    prepare_company_verified_portfolio,
    refresh_company_favorites_portfolios,
)

ATTEMPT = "11111111-1111-4111-8111-111111111111"
RUN = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
CMD = [
    "11111111-1111-4111-8111-111111111111",
    "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333",
]
DIGEST = "ab" * 32


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Recorder:
    def __init__(self, *, boom: bool = False) -> None:
        self.events: list[tuple[str, dict]] = []
        self.boom = boom

    def job_started(self, **kwargs) -> None:
        self.events.append(("job_started", kwargs))

    def job_completed(self, **kwargs) -> None:
        self.events.append(("job_completed", kwargs))

    def workload_progress(self, **kwargs) -> None:
        if self.boom:
            raise RuntimeError("telemetry down")
        self.events.append(("progress", kwargs))


def _args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "resume": False,
        "forward_mode": "0",
        "delay_seconds": 5.0,
        "login": "",
        "model": "1",
        "execution_mode": "-1",
        "optimization": "2",
        "criterion": "6",
        "from_date": "2020.01.01",
        "to_date": "2024.01.01",
        "forward_date": "",
        "replace_report": "1",
        "shutdown_terminal": "1",
        "deposit": "100000",
        "currency": "USD",
        "leverage": "1:100",
        "use_local": "1",
        "use_remote": "0",
        "visual": "0",
        "port": "",
        "expert": "EA.ex5",
        "portable": False,
        "timeout_minutes": 0.0,
        "no_robustness_check": False,
        "target_equity_dd": 15.0,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _job(tmp_path: Path) -> Job:
    report = tmp_path / "job"
    report.with_suffix(".xml").write_text("<xml/>", encoding="utf-8")
    return Job(
        index=1,
        symbol="EURUSD",
        timeframe="H1",
        param_file="Classic.set",
        report_stem="001",
        ini_path=str(tmp_path / "job.ini"),
        report_path=str(report),
    )


def _install_terminal(monkeypatch, *, code: int = 0) -> None:
    class Proc:
        def __init__(self) -> None:
            self.returncode = code

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def kill(self) -> None:
            return None

    monkeypatch.setattr(batch, "optimization_reports_complete", lambda *_a, **_k: False)
    monkeypatch.setattr(batch, "delete_incomplete_forward_reports", lambda *_a, **_k: [])
    monkeypatch.setattr(batch, "incomplete_forward_reports", lambda *_a, **_k: False)
    monkeypatch.setattr(batch, "ensure_ticks", lambda **_k: None)
    monkeypatch.setattr(batch, "ensure_terminal_available", lambda: None)
    monkeypatch.setattr(batch, "prepare_tester_ini", lambda path, *_a, **_k: path)
    monkeypatch.setattr(batch, "start_terminal", lambda *_a, **_k: Proc())
    monkeypatch.setattr(batch, "wait_for_terminal_exit", lambda **_k: None)
    monkeypatch.setattr(batch, "cleanup_tester_ini", lambda *_a, **_k: None)
    monkeypatch.setattr(batch, "resolve_tester_login", lambda *_a, **_k: "")
    monkeypatch.setattr(batch, "resolve_tester_common_auth", lambda: {})
    monkeypatch.setattr(batch, "resolve_optimization_xml", lambda _path: Path("opt.xml"))
    monkeypatch.setattr(
        batch, "_validate_job_config_from_args", lambda *_a, **_k: SimpleNamespace()
    )


def _run(tmp_path: Path, monkeypatch, recorder: Recorder, **kwargs) -> int:
    clock = Clock()
    monkeypatch.setattr(batch.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(batch.time, "sleep", clock.sleep)
    return _run_batch_jobs(
        args=_args(**kwargs.pop("args", {})),
        jobs=[_job(tmp_path)],
        terminal=tmp_path / "terminal64.exe",
        install_dir=tmp_path,
        data_dir=tmp_path,
        work_dir=tmp_path,
        set_dir=tmp_path,
        set_index={},
        best_dir=tmp_path / "Best",
        auto_validate=kwargs.pop("auto_validate", True),
        run_log_path=tmp_path / "runs.csv",
        batch_started=0.0,
        best_dir_initialized=True,
        db_reporter=recorder,
        workload_context_by_index={1: kwargs.pop("context_key", None)},
    )


def _progress(recorder: Recorder) -> list[dict]:
    return [payload for kind, payload in recorder.events if kind == "progress"]


def _favorite(command_id: str) -> dict:
    return {
        "id": command_id,
        "action": "favorite",
        "payload": {"setFile": "Classic.set", "symbol": "EURUSD"},
    }


def _heartbeat(**kwargs):
    store = kwargs.pop("worker_store", MagicMock())
    heartbeat = create_optimizer_heartbeat(
        worker_store=store,
        run_optimize=kwargs.pop("run_optimize", MagicMock()),
        run_stop=kwargs.pop("run_stop", MagicMock()),
        run_clean=kwargs.pop("run_clean", MagicMock()),
        run_favorite=kwargs.pop("run_favorite", MagicMock()),
        run_portfolio_build=kwargs.pop("run_portfolio_build", MagicMock()),
        run_robustness_check=kwargs.pop("run_robustness_check", MagicMock()),
        run_sync_favorites=kwargs.pop("run_sync_favorites", MagicMock()),
        run_company_portfolio_build=kwargs.pop("run_company_portfolio_build", None),
        run_switch_broker=kwargs.pop("run_switch_broker", None),
    )
    return heartbeat, store


def _workload(store: MagicMock) -> list[dict]:
    return [call.kwargs for call in store.report_workload.call_args_list]


def test_manifest_chunk_retries_once_per_progress_and_stops(monkeypatch) -> None:
    monkeypatch.setenv("POSITIONRELAY_WORKLOAD_ATTEMPT_ID", ATTEMPT)
    api = MagicMock()
    posts: list[str] = []

    def post(_run_id: str, event_type: str, payload: dict) -> None:
        posts.append(event_type)
        if event_type == "workload_manifest" and posts.count("workload_manifest") == 1:
            raise RuntimeError("down")
        if event_type == "workload_progress" and posts.count("workload_progress") == 1:
            raise RuntimeError(
                "PositionRelay API POST failed (HTTP 409): Workload manifest missing for progress"
            )

    api.post_run_event.side_effect = post
    reporter = OptimizationApiReporter(run_id=RUN, api=api)
    reporter.publish_workload_manifest(
        [
            {
                "index": 1,
                "symbol": "EURUSD",
                "timeframe": "H1",
                "paramFile": "Classic.set",
                "contextKey": None,
            }
        ]
    )
    reporter.workload_progress(
        job_index=1,
        sequence=1,
        status="running",
        phase="optimizing",
        elapsed_ms=0,
        context_key=None,
    )
    assert posts.count("workload_manifest") == 2
    assert posts.count("workload_progress") == 2
    reporter.workload_progress(
        job_index=1,
        sequence=2,
        status="running",
        phase="validating",
        elapsed_ms=10,
        context_key=None,
    )
    assert posts.count("workload_progress") == 3


def test_command_workload_transport_error_is_swallowed() -> None:
    api = PositionRelayOptimizerApi(user_id="user", base_url="https://example.test")
    api._request = MagicMock(side_effect=RuntimeError("down"))  # noqa: SLF001
    api.report_workload(
        command_ids=[CMD[0]],
        segment="work",
        sequence=1,
        status="running",
        phase="working",
        elapsed_ms=0,
        context_key=None,
        display={"action": "robustness_check"},
    )


def test_missing_attempt_disables_detailed_telemetry(monkeypatch) -> None:
    monkeypatch.delenv("POSITIONRELAY_WORKLOAD_ATTEMPT_ID", raising=False)
    api = MagicMock()
    reporter = OptimizationApiReporter(run_id=RUN, api=api)
    reporter.publish_workload_manifest([])
    reporter.workload_progress(
        job_index=1,
        sequence=1,
        status="running",
        phase=None,
        elapsed_ms=0,
        context_key=None,
    )
    api.post_run_event.assert_not_called()


def test_final_validation_stays_running_until_delay_ends(tmp_path: Path, monkeypatch) -> None:
    recorder = Recorder()
    during: dict = {}

    def validate_job(_cfg) -> list[dict]:
        progress = _progress(recorder)
        during["status"] = progress[-1]["status"]
        during["phase"] = progress[-1]["phase"]
        during["succeeded"] = any(item["status"] == "succeeded" for item in progress)
        during["legacy"] = any(kind == "job_completed" for kind, _payload in recorder.events)
        return [{"keep": False}]

    _install_terminal(monkeypatch)
    monkeypatch.setattr(batch, "validate_job", validate_job)
    code = _run(tmp_path, monkeypatch, recorder, args={"no_robustness_check": True})
    finished = _progress(recorder)[-1]
    assert code == 0
    assert during == {
        "status": "running",
        "phase": "validating",
        "succeeded": False,
        "legacy": True,
    }
    assert finished["status"] == "succeeded"
    assert finished["phase"] == "waiting"
    assert finished["elapsed_ms"] == 5000


def test_resume_skip_is_excluded(tmp_path: Path, monkeypatch) -> None:
    recorder = Recorder()
    _install_terminal(monkeypatch)
    monkeypatch.setattr(batch, "optimization_reports_complete", lambda *_a, **_k: True)
    code = _run(tmp_path, monkeypatch, recorder, args={"resume": True})
    assert code == 0
    assert _progress(recorder)[-1]["status"] == "skipped"
    assert _progress(recorder)[-1]["elapsed_ms"] == 0


def test_missing_xml_is_terminal_failure(tmp_path: Path, monkeypatch) -> None:
    recorder = Recorder()
    _install_terminal(monkeypatch)

    def missing(_path: Path) -> Path:
        raise FileNotFoundError("optimization xml missing")

    monkeypatch.setattr(batch, "resolve_optimization_xml", missing)
    code = _run(tmp_path, monkeypatch, recorder)
    assert code == 1
    assert _progress(recorder)[-1]["status"] == "failed"
    assert _progress(recorder)[-1]["phase"] == "validating"


def test_robustness_exception_is_terminal_failure(tmp_path: Path, monkeypatch) -> None:
    recorder = Recorder()
    _install_terminal(monkeypatch)
    monkeypatch.setattr(batch, "validate_job", lambda _cfg: [{"keep": True}])

    def explode(*_args, **_kwargs):
        raise RuntimeError("robustness crashed")

    monkeypatch.setattr(
        "mt5_robustness_check.stress_auto_top_survivors", explode, raising=False
    )
    code = _run(tmp_path, monkeypatch, recorder)
    assert code == 1
    finished = _progress(recorder)[-1]
    assert finished["status"] == "failed"
    assert finished["elapsed_ms"] == 5000


def test_strategy_reject_is_not_infrastructure_failure(tmp_path: Path, monkeypatch) -> None:
    recorder = Recorder()
    _install_terminal(monkeypatch)
    monkeypatch.setattr(batch, "validate_job", lambda _cfg: [{"keep": True}])
    monkeypatch.setattr(
        "mt5_robustness_check.stress_auto_top_survivors",
        lambda **_kwargs: [SimpleNamespace(passed=False)],
        raising=False,
    )
    code = _run(tmp_path, monkeypatch, recorder)
    assert code == 1
    assert _progress(recorder)[-1]["status"] == "succeeded"


def test_telemetry_failure_does_not_halt_batch(tmp_path: Path, monkeypatch) -> None:
    recorder = Recorder(boom=True)
    _install_terminal(monkeypatch)
    monkeypatch.setattr(batch, "validate_job", lambda _cfg: [{"keep": False}])
    code = _run(tmp_path, monkeypatch, recorder, args={"no_robustness_check": True})
    assert code == 0


def test_manifest_uses_set_hash_and_basename(tmp_path: Path, monkeypatch) -> None:
    set_file = tmp_path / "Classic.set"
    set_file.write_bytes(b"RISK=1\n")
    published: list[list[dict]] = []

    class Publisher:
        def publish_workload_manifest(self, jobs: list[dict]) -> None:
            published.append(jobs)

    monkeypatch.setenv("POSITIONRELAY_WORKLOAD_BROKER_ID", "broker-1")
    contexts = _publish_batch_workload(
        Publisher(),
        jobs=[_job(tmp_path)],
        set_index={"Classic.set": set_file},
        args=_args(),
        auto_validate=True,
    )
    assert published[0][0]["paramFile"] == "Classic.set"
    assert published[0][0]["contextKey"] == contexts[1]
    assert contexts[1] is not None and len(contexts[1]) == 64


def test_verified_portfolio_digest_is_published_before_combined(monkeypatch) -> None:
    manifest = MagicMock()
    manifest.to_dict.return_value = {
        "portfolio_id": "company:one",
        "company": "Pepperstone",
        "strategies": [
            {
                "result_id": "abc",
                "symbol": "EURUSD",
                "magic": 4,
                "report_stem": "stem",
                "timeframe": "H1",
            }
        ],
    }
    order: list[object] = []
    monkeypatch.setattr(favorites, "build_portfolio_manifest", lambda *_a, **_k: manifest)

    def combined(_manifest):
        order.append("combined")
        return SimpleNamespace(
            payload={},
            summary={"company": "Pepperstone"},
            sample_ex5_path=None,
            sample_meta=None,
        )

    monkeypatch.setattr(favorites, "run_combined_portfolio", combined)
    prepare_company_verified_portfolio(
        company="Pepperstone",
        rows=[{"id": "1"}],
        on_workload_context=order.append,
    )
    first = portfolio_manifest_workload_digest(manifest)
    manifest.to_dict.return_value = {
        **manifest.to_dict.return_value,
        "portfolio_id": "company:other",
    }
    assert order == [first, "combined"]
    assert portfolio_manifest_workload_digest(manifest) == first


def test_workload_callback_failure_does_not_change_portfolio(monkeypatch) -> None:
    manifest = MagicMock()
    manifest.to_dict.return_value = {"portfolio_id": "x", "strategies": []}
    monkeypatch.setattr(favorites, "build_portfolio_manifest", lambda *_a, **_k: manifest)
    monkeypatch.setattr(
        favorites,
        "run_combined_portfolio",
        lambda _manifest: SimpleNamespace(
            payload={"ok": True},
            summary={"company": "Pepperstone", "strategy_count": 1},
            sample_ex5_path=None,
            sample_meta=None,
        ),
    )

    def explode(_digest: str) -> None:
        raise RuntimeError("telemetry down")

    prepared = prepare_company_verified_portfolio(
        company="Pepperstone",
        rows=[{"id": "1"}],
        on_workload_context=explode,
    )
    assert prepared.summary["strategy_count"] == 1


def test_empty_portfolio_digest_is_stable() -> None:
    api = MagicMock()
    api.get_favorites.return_value = []
    seen: list[str] = []
    refresh_company_favorites_portfolios(
        api, company="Pepperstone", on_workload_context=seen.append
    )
    assert seen == [empty_portfolio_workload_digest()]
    assert empty_portfolio_workload_digest() == empty_portfolio_workload_digest()


def test_three_successful_favorites_share_one_build() -> None:
    def run_portfolio_build(on_workload_context=None) -> None:
        return None

    heartbeat, store = _heartbeat(run_portfolio_build=run_portfolio_build)
    store.claim_pending_command.side_effect = [
        _favorite(CMD[0]),
        _favorite(CMD[1]),
        _favorite(CMD[2]),
        None,
    ]
    heartbeat.poll_commands()
    heartbeat.await_active_run(timeout=2)
    builds = [
        event
        for event in _workload(store)
        if event["segment"] == "build" and event["status"] == "succeeded"
    ]
    moves = [
        event["command_ids"][0]
        for event in _workload(store)
        if event["segment"] == "move" and event["status"] == "succeeded"
    ]
    assert moves == CMD
    assert len(builds) == 1
    assert builds[0]["command_ids"] == CMD


def test_failed_favorite_members_leave_the_sibling_rebuild_live() -> None:
    order: list[tuple] = []

    def run_favorite(*_args, **_kwargs) -> None:
        if len([item for item in order if item[0] == "move-call"]) == 0:
            order.append(("move-call",))
            raise RuntimeError("first move failed")
        order.append(("move-call",))

    def run_portfolio_build(on_workload_context=None) -> None:
        return None

    heartbeat, store = _heartbeat(
        run_favorite=run_favorite, run_portfolio_build=run_portfolio_build
    )
    store.report_workload.side_effect = lambda **kwargs: order.append(
        ("wl", kwargs["segment"], kwargs["status"], tuple(kwargs["command_ids"]))
    )
    store.mark_command_done.side_effect = lambda **kwargs: order.append(
        ("done", kwargs["command_id"], kwargs["status"])
    )
    store.claim_pending_command.side_effect = [_favorite(CMD[0]), _favorite(CMD[1]), None]
    heartbeat.poll_commands()
    heartbeat.await_active_run(timeout=2)
    failed_at = order.index(("wl", "move", "failed", (CMD[0],)))
    done_at = order.index(("done", CMD[0], "failed"))
    assert failed_at < done_at
    builds = [
        event
        for event in _workload(store)
        if event["segment"] == "build" and event["status"] == "succeeded"
    ]
    assert builds[0]["command_ids"] == [CMD[1]]

    order.clear()

    def later_favorite(*_args, **_kwargs) -> None:
        if not any(item[0] == "move-call" for item in order):
            order.append(("move-call",))
            return None
        raise RuntimeError("later move failed")

    heartbeat, store = _heartbeat(
        run_favorite=later_favorite, run_portfolio_build=run_portfolio_build
    )
    store.claim_pending_command.side_effect = [_favorite(CMD[0]), _favorite(CMD[1]), None]
    heartbeat.poll_commands()
    heartbeat.await_active_run(timeout=2)
    builds = [
        event
        for event in _workload(store)
        if event["segment"] == "build" and event["status"] == "succeeded"
    ]
    assert builds[0]["command_ids"] == [CMD[0]]


def test_all_failed_favorites_publish_no_rebuild() -> None:
    heartbeat, store = _heartbeat(run_favorite=MagicMock(side_effect=RuntimeError("no")))
    store.claim_pending_command.side_effect = [_favorite(CMD[0]), _favorite(CMD[1]), None]
    heartbeat.poll_commands()
    assert not any(event["segment"] == "build" for event in _workload(store))
    assert store.mark_command_done.call_count == 2


def test_stop_cancels_open_work_and_still_fails_interrupted() -> None:
    from threading import Event

    started = Event()
    release = Event()

    def run_portfolio_build(on_workload_context=None) -> None:
        started.set()
        assert release.wait(2)

    heartbeat, store = _heartbeat(run_portfolio_build=run_portfolio_build)
    store.claim_pending_command.side_effect = [_favorite(CMD[0]), None]
    heartbeat.poll_commands()
    assert started.wait(2)
    heartbeat.process_command({"id": CMD[1], "action": "stop"})
    release.set()
    heartbeat.await_active_run(timeout=2)
    statuses = [
        event["status"] for event in _workload(store) if event["segment"] == "build"
    ]
    assert "cancelled" in statuses
    assert "succeeded" not in statuses
    store.fail_interrupted_commands_on_stop.assert_called_once()


def test_clean_stays_deferred_and_is_not_a_succeeded_sample() -> None:
    heartbeat, store = _heartbeat()
    heartbeat._portfolio_busy = True
    store.claim_pending_command.return_value = None
    heartbeat.poll_commands()
    store.claim_pending_command.assert_called_with(stop_only=True)

    heartbeat._portfolio_busy = False
    heartbeat.process_command({"id": CMD[0], "action": "clean"})
    assert not any(event["status"] == "succeeded" for event in _workload(store))
    store.fail_interrupted_commands_on_stop.assert_called_once()
    store.clear_optimization_data.assert_called_once()


def test_incomplete_robustness_is_failed_telemetry_not_sample() -> None:
    class _Gate:
        incomplete = True
        passed = False

    heartbeat, store = _heartbeat(
        run_robustness_check=lambda *_args, **_kwargs: _Gate(),
        run_portfolio_build=MagicMock(),
    )
    heartbeat.process_command(
        {
            "id": CMD[0],
            "action": "robustness_check",
            "payload": {
                "setFile": "Classic.set",
                "symbol": "EURUSD",
                "timeframe": "H1",
                "fromDate": "2024.01.01",
                "toDate": "2024.06.01",
                "baselineDd": 10,
                "resultId": DIGEST,
            },
        }
    )
    heartbeat.await_active_run(timeout=2)
    store.mark_command_done.assert_called_once_with(command_id=CMD[0], status="done")
    work = [event for event in _workload(store) if event["segment"] == "work"]
    assert any(event["status"] == "failed" for event in work)
    assert not any(event["status"] == "succeeded" for event in work)


def test_best_effort_rebuild_failure_keeps_command_done() -> None:
    heartbeat, store = _heartbeat(
        run_robustness_check=lambda *_args, **_kwargs: None,
        run_portfolio_build=MagicMock(side_effect=RuntimeError("rebuild down")),
    )
    heartbeat.process_command(
        {
            "id": CMD[0],
            "action": "robustness_check",
            "payload": {
                "setFile": "Classic.set",
                "symbol": "EURUSD",
                "timeframe": "H1",
                "fromDate": "2024.01.01",
                "toDate": "2024.06.01",
                "baselineDd": 10,
                "resultId": DIGEST,
            },
        }
    )
    heartbeat.await_active_run(timeout=2)
    store.mark_command_done.assert_called_once_with(command_id=CMD[0], status="done")
    work = [event for event in _workload(store) if event["segment"] == "work"]
    assert any(event["status"] == "failed" for event in work)
    assert not any(event["status"] == "succeeded" for event in work)


def test_start_keeps_authoritative_run_id_and_passes_attempt() -> None:
    seen: dict[str, str | None] = {}

    def run_optimize(_config, run_id: str, attempt_id: str | None = None) -> None:
        seen["run_id"] = run_id
        seen["attempt_id"] = attempt_id

    heartbeat, store = _heartbeat(run_optimize=run_optimize)
    store.start_run.return_value = RUN
    heartbeat.process_command(
        {
            "id": CMD[0],
            "action": "start",
            "payload": {
                "fromDate": "2024.01.01",
                "toDate": "2024.06.01",
                "symbols": ["EURUSD"],
                "timeframes": ["H1"],
                "strategies": ["Classic"],
                "optimizationMode": "2",
            },
        }
    )
    heartbeat.await_active_run(timeout=2)
    assert seen["run_id"] == RUN
    assert seen["attempt_id"] == CMD[0]


def test_command_context_waits_for_broker_and_digest() -> None:
    def run_portfolio_build(on_workload_context=None) -> None:
        if on_workload_context is not None:
            on_workload_context(DIGEST)

    heartbeat, store = _heartbeat(run_portfolio_build=run_portfolio_build)
    heartbeat.set_broker_state({"activeAccountId": "broker-1"})
    store.claim_pending_command.side_effect = [_favorite(CMD[0]), None]
    heartbeat.poll_commands()
    heartbeat.await_active_run(timeout=2)
    keys = [
        event["context_key"]
        for event in _workload(store)
        if event["segment"] == "build" and event["context_key"]
    ]
    assert keys and len(keys[-1]) == 64

    heartbeat, store = _heartbeat(run_portfolio_build=run_portfolio_build)
    store.claim_pending_command.side_effect = [_favorite(CMD[0]), None]
    heartbeat.poll_commands()
    heartbeat.await_active_run(timeout=2)
    assert all(
        event["context_key"] is None
        for event in _workload(store)
        if event["segment"] == "build"
    )


def test_optimizer_env_adds_attempt_and_broker_without_replacing_run_id(monkeypatch) -> None:
    monkeypatch.setenv("POSITIONRELAY_WORKLOAD_ATTEMPT_ID", "stale")
    monkeypatch.setenv("POSITIONRELAY_WORKLOAD_BROKER_ID", "stale-broker")
    host = HeartbeatHost.__new__(HeartbeatHost)
    host._broker_accounts = SimpleNamespace(
        state=SimpleNamespace(active_account_id="broker-1")
    )
    env = host._optimizer_env(RUN, ATTEMPT)
    assert env["OPTIMIZATION_RUN_ID"] == RUN
    assert env["POSITIONRELAY_WORKLOAD_ATTEMPT_ID"] == ATTEMPT
    assert env["POSITIONRELAY_WORKLOAD_BROKER_ID"] == "broker-1"
    cleared = host._optimizer_env(RUN, None)
    assert cleared["OPTIMIZATION_RUN_ID"] == RUN
    assert "POSITIONRELAY_WORKLOAD_ATTEMPT_ID" not in cleared
    assert cleared["POSITIONRELAY_WORKLOAD_BROKER_ID"] == "broker-1"


def test_timings_csv_records_job_phases_in_order(tmp_path: Path, monkeypatch) -> None:
    timings = tmp_path / "bench" / "timings.csv"
    recorder = Recorder()
    _install_terminal(monkeypatch)
    monkeypatch.setattr(batch, "validate_job", lambda _cfg: [{"keep": False}])

    wrapped = TimingsCsvReporter(recorder, timings)
    code = _run(tmp_path, monkeypatch, wrapped, args={"no_robustness_check": True})

    phases = [line.split(",")[1] for line in timings.read_text(encoding="utf-8").splitlines()[1:]]
    assert code == 0
    assert phases.index("optimizing") < phases.index("validating")
    assert len(phases) == len(_progress(recorder))


def test_mql5_cloud_flag_is_not_accepted(monkeypatch, capsys) -> None:
    monkeypatch.setattr(batch.sys, "argv", ["mt5_batch_optimize.py", "--use-cloud", "1"])
    try:
        batch.main()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("--use-cloud must be rejected")
    assert "unrecognized arguments: --use-cloud" in capsys.readouterr().err


def test_validate_only_records_validating_timings_per_report(tmp_path: Path, monkeypatch) -> None:
    timings = tmp_path / "bench" / "val.csv"
    reports = tmp_path / "reports"
    reports.mkdir()
    sets = tmp_path / "sets"
    sets.mkdir()
    xmls = [reports / "001.xml", reports / "002.xml"]
    monkeypatch.setattr(batch, "ensure_exists", lambda *_a, **_k: None)
    monkeypatch.setattr(batch, "resolve_mt5_data_dir", lambda **_k: tmp_path)
    monkeypatch.setattr(batch, "discover_set_files", lambda _d: {"Classic.set": tmp_path})
    monkeypatch.setattr(batch, "optimization_xml_paths", lambda _d: xmls)
    monkeypatch.setattr(batch, "filter_optimization_xml_paths", lambda paths, **_k: paths)
    monkeypatch.setattr(batch, "incomplete_forward_reports", lambda *_a, **_k: False)
    monkeypatch.setattr(
        batch, "_validate_job_config_from_args", lambda *_a, **_k: SimpleNamespace()
    )
    monkeypatch.setattr(batch, "validate_job", lambda _cfg: [{"keep": True}])
    args = _args(
        terminal=str(tmp_path / "terminal64.exe"),
        mt5_data="",
        work_dir=str(tmp_path),
        reports_dir="reports",
        validate_set_dir=str(sets),
        best_dir=str(tmp_path / "Best"),
        symbols=None,
        timeframes=None,
        timings_csv=str(timings),
    )

    assert batch.run_validate_only(args) == 0

    rows = [line.split(",") for line in timings.read_text(encoding="utf-8").splitlines()[1:]]
    by_job = {index: [(phase, status) for i, phase, status, *_ in rows if i == index] for index in ("1", "2")}
    assert by_job == {
        "1": [("", "running"), ("validating", "running"), ("validating", "succeeded")],
        "2": [("", "running"), ("validating", "running"), ("validating", "succeeded")],
    }
