"""PositionRelay optimizer HTTP API client (x-user-id auth, no direct Postgres)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from mt5_env import load_repo_env
from mt5_position_relay_auth import (
    optimizer_request_headers,
    resolve_position_relay_api_base,
    resolve_position_relay_user_id,
)


class PositionRelayOptimizerApi:
    def __init__(self, *, user_id: str, base_url: str) -> None:
        self._user_id = user_id
        self._base_url = base_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "PositionRelayOptimizerApi":
        load_repo_env()
        return cls(
            user_id=resolve_position_relay_user_id(),
            base_url=resolve_position_relay_api_base(),
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        data = None
        headers = optimizer_request_headers(self._user_id)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read().decode("utf-8")
                if not raw.strip():
                    return {}
                return json.loads(raw)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace").strip()
            try:
                parsed = json.loads(detail)
                if isinstance(parsed, dict) and parsed.get("error"):
                    detail = str(parsed["error"])
            except json.JSONDecodeError:
                pass
            raise RuntimeError(
                f"PositionRelay API {method} {path} failed (HTTP {error.code}): "
                f"{detail or error.reason}"
            ) from error
        except urllib.error.URLError as error:
            raise RuntimeError(
                f"Could not reach PositionRelay API ({url}): {error.reason}"
            ) from error

    def get_favorites(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/api/optimizer/favorites")
        favorites = payload.get("favorites")
        if not isinstance(favorites, list):
            return []
        return favorites

    def upsert_portfolio(self, portfolio: dict[str, Any]) -> str | None:
        response = self._request("PUT", "/api/optimizer/portfolio", body=portfolio)
        generated_at = response.get("generatedAt")
        return generated_at if isinstance(generated_at, str) else None

    def upload_portfolio_sample(
        self,
        *,
        portfolio_id: str,
        ex5_path: Path,
        meta: dict[str, Any],
        portfolio_generated_at: str,
    ) -> None:
        """Attest and upload an operator-built sample for one portfolio snapshot."""
        secret = os.environ.get("BACKTEST_SAMPLE_SIGNING_SECRET", "").strip()
        if len(secret.encode("utf-8")) < 32:
            raise RuntimeError("Operator Backtest Sample signing secret is not configured")
        data = ex5_path.read_bytes()
        signed_payload = json.dumps(
            {
                "userId": self._user_id,
                "portfolioId": portfolio_id,
                "portfolioGeneratedAt": portfolio_generated_at,
                "sha256": hashlib.sha256(data).hexdigest(),
                "meta": meta,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        body: dict[str, Any] = {
            "contentBase64": base64.b64encode(data).decode("ascii"),
            "signedPayload": signed_payload,
            "signature": hmac.new(
                secret.encode("utf-8"), signed_payload.encode("utf-8"), hashlib.sha256
            ).hexdigest(),
        }
        self._request("PUT", "/api/optimizer/portfolio/sample", body=body)

    def clear_portfolio(
        self,
        *,
        portfolio_id: str | None = None,
        all_portfolios: bool = False,
    ) -> None:
        if all_portfolios:
            self._request("DELETE", "/api/optimizer/portfolio?all=1")
            return
        if not portfolio_id:
            raise ValueError("clear_portfolio requires portfolio_id or all_portfolios=True")
        from urllib.parse import quote

        self._request(
            "DELETE",
            f"/api/optimizer/portfolio?portfolioId={quote(portfolio_id, safe='')}",
        )

    def reconcile_portfolios(self, *, keep_portfolio_ids: list[str]) -> None:
        """Delete legacy + company portfolios not listed in keep_portfolio_ids."""
        from urllib.parse import urlencode

        if not keep_portfolio_ids:
            self.clear_portfolio(all_portfolios=True)
            return
        query = urlencode([("keep", portfolio_id) for portfolio_id in keep_portfolio_ids])
        self._request("DELETE", f"/api/optimizer/portfolio?{query}")

    def post_run_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self._request(
            "POST",
            f"/api/optimizer/runs/{run_id}/events",
            body={"type": event_type, "payload": payload},
        )

    def mark_worker_running(self, run_id: str) -> None:
        self._request(
            "POST",
            "/api/optimizer/worker",
            body={"op": "markRunning", "runId": run_id},
        )

    def touch_heartbeat(
        self,
        *,
        busy: bool = False,
        activity: str | None = None,
        broker_state: dict | None = None,
    ) -> None:
        body: dict[str, Any] = {"op": "heartbeat", "busy": busy}
        if activity is not None:
            body["activity"] = activity
        if broker_state is not None:
            body["brokerState"] = broker_state
        self._request(
            "POST",
            "/api/optimizer/worker",
            body=body,
        )

    def mark_command_done(
        self,
        *,
        command_id: str,
        status: str,
        error: str | None = None,
    ) -> None:
        body: dict[str, Any] = {
            "op": "markCommandDone",
            "commandId": command_id,
            "status": status,
        }
        if error is not None:
            body["error"] = error
        self._request("POST", "/api/optimizer/worker", body=body)

    def fail_orphaned_broker_switches(self) -> int:
        payload = self._request(
            "POST",
            "/api/optimizer/worker",
            body={"op": "failOrphanedBrokerSwitches"},
        )
        raw = payload.get("failedCount") if isinstance(payload, dict) else 0
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def fail_orphaned_portfolio_commands(self) -> int:
        payload = self._request(
            "POST",
            "/api/optimizer/worker",
            body={"op": "failOrphanedPortfolioCommands"},
        )
        raw = payload.get("failedCount") if isinstance(payload, dict) else 0
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def fail_orphaned_robustness_commands(self) -> int:
        payload = self._request(
            "POST",
            "/api/optimizer/worker",
            body={"op": "failOrphanedRobustnessCommands"},
        )
        raw = payload.get("failedCount") if isinstance(payload, dict) else 0
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def fail_interrupted_commands_on_stop(self) -> int:
        payload = self._request(
            "POST",
            "/api/optimizer/worker",
            body={"op": "failInterruptedOnStop"},
        )
        raw = payload.get("failedCount") if isinstance(payload, dict) else 0
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def start_run(
        self,
        *,
        command_id: str,
        from_date: str,
        to_date: str,
        symbols: list[str],
        timeframes: list[str],
        resume: bool,
        run_id: str,
    ) -> str:
        payload = self._request(
            "POST",
            "/api/optimizer/worker",
            body={
                "op": "startRun",
                "commandId": command_id,
                "fromDate": from_date,
                "toDate": to_date,
                "symbols": symbols,
                "timeframes": timeframes,
                "resume": resume,
                "runId": run_id,
            },
        )
        return str(payload.get("runId") or run_id)

    def set_worker_idle(self) -> None:
        self._request("POST", "/api/optimizer/worker", body={"op": "setIdle"})

    def mark_running_runs_stopped(self) -> None:
        self._request("POST", "/api/optimizer/worker", body={"op": "stopRuns"})

    def fail_running_runs(self, *, error: str) -> None:
        self._request(
            "POST",
            "/api/optimizer/worker",
            body={"op": "failRuns", "error": error},
        )

    def clear_optimization_data(self) -> None:
        self._request("POST", "/api/optimizer/worker", body={"op": "clearData"})

    def apply_robustness_check(
        self,
        *,
        result_id: str,
        passed: bool,
        reject_reason: str | None,
        max_combo_dd_pct: float | None,
        combo_count: int,
        baseline_dd_pct: float,
        ceiling_dd_pct: float,
    ) -> None:
        body: dict[str, Any] = {
            "op": "applyRobustnessCheck",
            "resultId": result_id,
            "passed": passed,
            "comboCount": combo_count,
            "baselineDdPct": baseline_dd_pct,
            "ceilingDdPct": ceiling_dd_pct,
        }
        if reject_reason is not None:
            body["rejectReason"] = reject_reason
        if max_combo_dd_pct is not None:
            body["maxComboDdPct"] = max_combo_dd_pct
        self._request("POST", "/api/optimizer/worker", body=body)

    def report_workload(
        self,
        *,
        command_ids: list[str],
        segment: str,
        sequence: int,
        status: str,
        phase: str | None,
        elapsed_ms: int,
        context_key: str | None,
        display: dict[str, Any],
    ) -> None:
        """Best-effort command telemetry. Failures are logged and never raised."""
        body: dict[str, Any] = {
            "op": "workloadProgress",
            "commandIds": command_ids,
            "segment": segment,
            "sequence": sequence,
            "status": status,
            "phase": phase,
            "elapsedMs": elapsed_ms,
            "contextKey": context_key,
            "display": display,
        }
        try:
            self._request("POST", "/api/optimizer/worker", body=body)
        except Exception as exc:  # noqa: BLE001 — telemetry must not change command outcome
            print(f"WARNING: workloadProgress failed: {exc}", file=sys.stderr)

    def claim_pending_command(
        self, *, interruptible_only: bool = False, favorite_only: bool = False,
        stop_only: bool = False,
    ) -> dict[str, Any] | None:
        payload = self._request(
            "POST",
            "/api/optimizer/worker",
            body={
                "op": "poll",
                "interruptibleOnly": interruptible_only,
                "favoriteOnly": favorite_only,
                "stopOnly": stop_only,
            },
        )
        command = payload.get("command")
        return command if isinstance(command, dict) else None


def resolve_optimization_run_id() -> str:
    run_id = os.environ.get("OPTIMIZATION_RUN_ID", "").strip()
    if not run_id:
        return ""
    return run_id
