from __future__ import annotations

import json
from pathlib import Path

from model_artifact_manager.demo import run_demo
from model_artifact_manager.manifest import MANIFEST_FILENAME, read_manifest


def test_demo_runs_offline_and_is_repeatable(tmp_path: Path, capsys) -> None:
    output = tmp_path / "demo"
    first = run_demo(output)
    captured = capsys.readouterr()
    assert "DEMO OK" in captured.out
    assert first["status"] == "ok"
    target = Path(first["imported_path"])
    assert (target / MANIFEST_FILENAME).is_file()
    assert read_manifest(target / MANIFEST_FILENAME).verified is True
    assert Path(first["distributed_path"]).is_dir()
    assert first["prune_candidates"] == 1
    assert not list((output / "cache" / ".trash").glob("*"))

    second = run_demo(output)
    capsys.readouterr()
    assert second["status"] == "ok"
    assert second["model_id"] == first["model_id"]


def test_demo_summary_is_json_serializable(tmp_path: Path) -> None:
    result = run_demo(tmp_path / "demo")
    rendered = json.dumps(result)
    assert "DemoLlama" in rendered
