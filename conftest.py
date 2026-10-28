import json
from functools import lru_cache
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def _canonical_portfolio_ea() -> str | None:
    """Stem of the ``EAs/*.mq5`` whose revision matches the web app's canonical revision."""
    import mt5_portfolio_ea_generator as generator

    revision_file = _REPO_ROOT / "lib" / "optimizations" / "canonical-ea-revision.json"
    expected = json.loads(revision_file.read_text(encoding="utf-8"))["revision"]
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("EAS_SRC", raising=False)
        for source in sorted((_REPO_ROOT / "EAs").glob("*.mq5")):
            patch.setenv("PORTFOLIO_EA", source.stem)
            if generator.canonical_ea_revision() == expected:
                return source.stem
    return None


@pytest.fixture(autouse=True)
def _portfolio_ea(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI has no .env.local, so the portfolio EA is pinned from the repo, not MT5_EXPERT.
    name = _canonical_portfolio_ea()
    monkeypatch.delenv("EAS_SRC", raising=False)
    if name:
        monkeypatch.setenv("PORTFOLIO_EA", name)
