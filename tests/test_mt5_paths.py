from pathlib import Path

import mt5_paths


def test_resolve_set_dir_prefers_host_then_repo_then_explicit_override(
    monkeypatch, tmp_path: Path
) -> None:
    host_root = tmp_path / "optimizer"
    host_sets = host_root / "SetFiles"
    repo_sets = tmp_path / "EAs" / "SetFiles"
    explicit_sets = tmp_path / "custom"
    for folder in (host_sets, repo_sets, explicit_sets):
        folder.mkdir(parents=True)
        (folder / "grid.set").write_text("grid", encoding="utf-8")

    monkeypatch.setattr(mt5_paths, "DEFAULT_OPTIMIZER_ROOT", host_root)
    monkeypatch.setattr(mt5_paths, "EAS_SET_FILES_DIR", repo_sets)
    monkeypatch.delenv("MT5_SET_DIR", raising=False)
    monkeypatch.delenv("POSITIONRELAY_OPTIMIZER_DIR", raising=False)
    assert mt5_paths.resolve_set_dir(required=True) == host_sets.resolve()

    monkeypatch.setenv("POSITIONRELAY_OPTIMIZER_DIR", str(tmp_path / "other"))
    assert mt5_paths.resolve_set_dir(required=True) == repo_sets.resolve()

    monkeypatch.setenv("MT5_SET_DIR", str(explicit_sets))
    assert mt5_paths.resolve_set_dir(required=True) == explicit_sets.resolve()
