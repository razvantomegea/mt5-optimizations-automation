"""Sample attestation contract between the operator worker and upload API."""

import base64
import hashlib
import hmac
import json
from unittest.mock import MagicMock

import pytest

from mt5_position_relay_api import PositionRelayOptimizerApi


def test_operator_upload_signs_exact_binary_owner_and_snapshot(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "operator-only-signing-secret-long-enough"
    monkeypatch.setenv("BACKTEST_SAMPLE_SIGNING_SECRET", secret)
    binary = tmp_path / "sample.ex5"
    binary.write_bytes(b"compiled sample")
    api = PositionRelayOptimizerApi(
        user_id="123e4567-e89b-42d3-a456-426614174000",
        base_url="https://example.test",
    )
    api._request = MagicMock(return_value={})

    api.upload_portfolio_sample(
        portfolio_id="company:ftmo",
        ex5_path=binary,
        meta={"cutoffDate": "2026-10-22"},
        portfolio_generated_at="2026-10-22T12:00:00.000Z",
    )

    body = api._request.call_args.kwargs["body"]
    assert base64.b64decode(body["contentBase64"]) == b"compiled sample"
    signed = json.loads(body["signedPayload"])
    assert signed["userId"] == "123e4567-e89b-42d3-a456-426614174000"
    assert signed["portfolioGeneratedAt"] == "2026-10-22T12:00:00.000Z"
    assert signed["sha256"] == hashlib.sha256(b"compiled sample").hexdigest()
    assert body["signature"] == hmac.new(
        secret.encode(), body["signedPayload"].encode(), hashlib.sha256
    ).hexdigest()


def test_provider_without_operator_secret_cannot_upload(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BACKTEST_SAMPLE_SIGNING_SECRET", raising=False)
    binary = tmp_path / "sample.ex5"
    binary.write_bytes(b"compiled sample")
    api = PositionRelayOptimizerApi(user_id="user-1", base_url="https://example.test")
    api._request = MagicMock(return_value={})

    with pytest.raises(RuntimeError, match="signing secret"):
        api.upload_portfolio_sample(
            portfolio_id="company:ftmo",
            ex5_path=binary,
            meta={},
            portfolio_generated_at="2026-10-22T12:00:00.000Z",
        )
    api._request.assert_not_called()
