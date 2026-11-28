from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from typer.testing import CliRunner

from model_artifact_manager.cli import app
from model_artifact_manager.manifest import Manifest, manifest_hash, read_manifest
from model_artifact_manager.paths import model_path

runner = CliRunner()


def _common(cache: Path, state: Path) -> list[str]:
    return ["--cache-dir", str(cache), "--state-dir", str(state)]


def _import(
    source: Path,
    model_id: str,
    *,
    revision: str,
    cache: Path,
    state: Path,
) -> dict[str, object]:
    result = runner.invoke(
        app,
        [
            "import",
            "--source",
            str(source),
            "--model-id",
            model_id,
            "--revision",
            revision,
            "--json",
            *_common(cache, state),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    return json.loads(result.output)


def _export(
    model_id: str,
    *,
    revision: str,
    cache: Path,
    state: Path,
    output: Path | None = None,
    as_json: bool = False,
) -> object:
    args = ["export-manifest", model_id, "--revision", revision]
    if output is not None:
        args.extend(["--output", str(output)])
    if as_json:
        args.append("--json")
    args.extend(_common(cache, state))
    return runner.invoke(app, args)


def test_export_manifest_to_stdout(tmp_path: Path, fixture_model: Path) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    imported = _import(
        fixture_model, "acme/export-model", revision="main", cache=cache, state=state
    )

    result = _export("acme/export-model", revision="main", cache=cache, state=state)
    assert result.exit_code == 0, result.output + result.stderr
    payload = json.loads(result.output)
    assert payload["schema_version"] == "1"
    assert payload["model_id"] == "acme/export-model"
    assert payload["revision"] == "main"
    assert payload["source"] == "import"
    assert len(payload["files"]) == 5
    parsed = Manifest.model_validate(payload)
    assert manifest_hash(parsed) == imported["manifest_hash"]
    assert result.stderr == ""


def test_export_manifest_to_file_is_atomic_and_owner_only(
    tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    imported = _import(
        fixture_model, "acme/export-file", revision="main", cache=cache, state=state
    )
    output = tmp_path / "handoff" / "pai-manifest.json"
    output.parent.mkdir()
    output.write_text("stale")
    output.chmod(0o644)

    result = _export(
        "acme/export-file",
        revision="main",
        cache=cache,
        state=state,
        output=output,
    )
    assert result.exit_code == 0, result.output + result.stderr
    assert "exported: acme/export-file@main" in result.output
    assert str(output) in result.output
    assert imported["manifest_hash"] in result.output

    manifest = read_manifest(output)
    assert manifest.model_id == "acme/export-file"
    assert manifest_hash(manifest) == imported["manifest_hash"]
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_export_manifest_json_and_revision_selection(
    tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    _import(fixture_model, "acme/multi-rev", revision="v1", cache=cache, state=state)
    _import(fixture_model, "acme/multi-rev", revision="v2", cache=cache, state=state)

    v1 = _export(
        "acme/multi-rev", revision="v1", cache=cache, state=state, as_json=True
    )
    assert v1.exit_code == 0, v1.output + v1.stderr
    v1_payload = json.loads(v1.output)
    assert v1_payload["status"] == "exported"
    assert v1_payload["revision"] == "v1"
    assert v1_payload["output"] is None
    assert v1_payload["manifest"]["revision"] == "v1"

    output = tmp_path / "v2-manifest.json"
    v2 = _export(
        "acme/multi-rev",
        revision="v2",
        cache=cache,
        state=state,
        output=output,
        as_json=True,
    )
    assert v2.exit_code == 0, v2.output + v2.stderr
    v2_payload = json.loads(v2.output)
    assert v2_payload["revision"] == "v2"
    assert v2_payload["output"] == str(output)
    assert read_manifest(output).revision == "v2"
    assert model_path(cache, "acme/multi-rev", "v2").is_dir()

    wrong = _export("acme/multi-rev", revision="main", cache=cache, state=state)
    assert wrong.exit_code == 1
    assert "not registered" in wrong.stderr


def test_export_manifest_missing_model_is_an_error(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    result = _export("acme/absent", revision="main", cache=cache, state=state)
    assert result.exit_code == 1
    assert "not registered" in result.stderr

    as_json = _export(
        "acme/absent", revision="main", cache=cache, state=state, as_json=True
    )
    assert as_json.exit_code == 1
    error = json.loads(as_json.stderr)
    assert error["ok"] is False
    assert error["error"]["type"] == "model_not_found"
    assert "not registered" in error["error"]["message"]


def test_export_manifest_fails_when_cache_is_inconsistent(
    tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    _import(fixture_model, "acme/broken", revision="main", cache=cache, state=state)
    target = model_path(cache, "acme/broken", "main")

    (target / "unexpected.txt").write_text("not in the manifest")
    extra = _export("acme/broken", revision="main", cache=cache, state=state)
    assert extra.exit_code == 1
    assert "files not listed in the manifest" in extra.stderr

    (target / "unexpected.txt").unlink()
    manifest_path = target / "pai-manifest.json"
    tampered = json.loads(manifest_path.read_text(encoding="utf-8"))
    tampered["license"] = "tampered"
    manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
    changed = _export("acme/broken", revision="main", cache=cache, state=state)
    assert changed.exit_code == 1
    assert "manifest hash" in changed.stderr

    target.rename(tmp_path / "moved-model")
    missing = _export("acme/broken", revision="main", cache=cache, state=state)
    assert missing.exit_code == 1
    assert "directory is missing" in missing.stderr


def test_exported_manifest_round_trips_through_import(
    tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    imported = _import(
        fixture_model, "acme/roundtrip", revision="main", cache=cache, state=state
    )
    output = tmp_path / "pai-manifest.json"
    exported = _export(
        "acme/roundtrip",
        revision="main",
        cache=cache,
        state=state,
        output=output,
    )
    assert exported.exit_code == 0, exported.output + exported.stderr
    round_tripped = read_manifest(output)
    assert manifest_hash(round_tripped) == imported["manifest_hash"]

    fresh_cache = tmp_path / "fresh-cache"
    fresh_state = tmp_path / "fresh-state"
    reimported = runner.invoke(
        app,
        [
            "import",
            "--source",
            str(fixture_model),
            "--model-id",
            "acme/roundtrip",
            "--revision",
            "main",
            "--manifest",
            str(output),
            "--verify-checksums",
            "--json",
            *_common(fresh_cache, fresh_state),
        ],
    )
    assert reimported.exit_code == 0, reimported.output + reimported.stderr
    reimported_payload = json.loads(reimported.output)
    assert reimported_payload["status"] == "imported"
    assert reimported_payload["verified"] is True
    assert reimported_payload["file_count"] == 5

    verified = runner.invoke(
        app,
        ["verify", "acme/roundtrip", "--json", *_common(fresh_cache, fresh_state)],
    )
    assert verified.exit_code == 0, verified.output + verified.stderr
    assert json.loads(verified.output)["status"] == "ok"
