from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import model_artifact_manager.service as service_module
from model_artifact_manager.cli import app
from model_artifact_manager.paths import model_path
from tests.support import FakeHubSource

runner = CliRunner()


def _json_lines(output: str) -> list[dict[str, object]]:
    lines = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            lines.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue
    return lines


def _common(cache: Path, state: Path) -> list[str]:
    return ["--cache-dir", str(cache), "--state-dir", str(state)]


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert "model-cache 0.1.0" in result.output
    result = runner.invoke(app, ["version", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload == {"name": "model-cache", "version": "0.1.0"}


def test_help_explains_worker_limit_and_sampled_verification() -> None:
    download_help = runner.invoke(app, ["download", "--help"])
    assert download_help.exit_code == 0
    assert "Parallel workers (1-64)." in download_help.output
    assert "worker count defaults to the configured max_workers" in download_help.output.lower()

    verify_help = runner.invoke(app, ["verify", "--help"])
    assert verify_help.exit_code == 0
    assert "Sample N files; check all sizes." in verify_help.output


def test_import_list_inspect_verify_storage_cli(tmp_path: Path, fixture_model: Path) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    common = _common(cache, state)
    imported = runner.invoke(
        app,
        [
            "import",
            "--source",
            str(fixture_model),
            "--model-id",
            "acme/cli-model",
            "--license",
            "mit",
            "--json",
            *common,
        ],
    )
    assert imported.exit_code == 0, imported.output
    payload = json.loads(imported.output)
    assert payload["status"] == "imported"
    assert payload["verified"] is True
    target = model_path(cache, "acme/cli-model", "main")
    assert target.is_dir()

    listed = runner.invoke(app, ["list", "--json", *common])
    assert listed.exit_code == 0, listed.output
    listing = json.loads(listed.output)
    assert listing["total_models"] == 1
    assert listing["models"][0]["model_id"] == "acme/cli-model"

    inspected = runner.invoke(
        app, ["inspect", "acme/cli-model", "--json", *common]
    )
    assert inspected.exit_code == 0, inspected.output
    detail = json.loads(inspected.output)
    assert detail["license"] == "mit"
    assert detail["verified"] is True

    verified = runner.invoke(
        app, ["verify", "acme/cli-model", "--json", *common]
    )
    assert verified.exit_code == 0, verified.output
    verification = json.loads(verified.output)
    assert verification["status"] == "ok"
    assert verification["checked_files"] == 5

    storage = runner.invoke(app, ["storage", "--json", *common])
    assert storage.exit_code == 0, storage.output
    report = json.loads(storage.output)
    assert report["quota_bytes"] is None or isinstance(report["quota_bytes"], int)
    assert len(report["models"]) == 1

    (target / "config.json").write_text("changed")
    failed = runner.invoke(app, ["verify", "acme/cli-model", "--json", *common])
    assert failed.exit_code == 1
    failed_payload = json.loads(failed.output)
    assert failed_payload["status"] == "failed"
    assert failed_payload["problems"]


def test_download_cli_with_fake_hub(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    fake = FakeHubSource(fixture_model)
    monkeypatch.setattr(service_module, "HuggingFaceSource", lambda: fake)
    common = _common(cache, state)

    dry = runner.invoke(
        app,
        ["download", "acme/cli-download", "--dry-run", "--json", *common],
    )
    assert dry.exit_code == 0, dry.output
    dry_lines = _json_lines(dry.output)
    assert dry_lines
    dry_payload = dry_lines[-1]
    assert dry_payload["status"] == "dry_run"
    assert dry_payload["plan"]["total_files"] == 5

    downloaded = runner.invoke(
        app,
        ["download", "acme/cli-download", "--json", *common],
    )
    assert downloaded.exit_code == 0, downloaded.output
    lines = _json_lines(downloaded.output)
    assert lines
    assert lines[-1]["status"] == "downloaded"
    assert any(line.get("event") == "download.file_progress" for line in lines)
    assert model_path(cache, "acme/cli-download", "main").is_dir()

    duplicate = runner.invoke(
        app, ["download", "acme/cli-download", "--json", *common]
    )
    assert duplicate.exit_code == 0
    assert _json_lines(duplicate.output)[-1]["status"] == "already_present"


def test_prune_and_remove_cli(
    tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    common = _common(cache, state)
    imported = runner.invoke(
        app,
        [
            "import",
            "--source",
            str(fixture_model),
            "--model-id",
            "acme/prune-model",
            "--json",
            *common,
        ],
    )
    assert imported.exit_code == 0, imported.output

    lease = runner.invoke(
        app,
        [
            "mark-in-use",
            "acme/prune-model",
            "--owner",
            "cli-runtime",
            "--json",
            *common,
        ],
    )
    assert lease.exit_code == 0, lease.output
    blocked = runner.invoke(
        app,
        ["prune", "--max-age-days", "0", "--yes", "--json", *common],
    )
    assert blocked.exit_code == 0, blocked.output
    blocked_payload = json.loads(blocked.output)
    assert blocked_payload["deleted"] == []
    assert blocked_payload["blocked"]
    assert model_path(cache, "acme/prune-model", "main").is_dir()

    released = runner.invoke(
        app,
        [
            "release",
            "acme/prune-model",
            "--owner",
            "cli-runtime",
            "--json",
            *common,
        ],
    )
    assert released.exit_code == 0, released.output
    dry = runner.invoke(
        app,
        ["prune", "--max-age-days", "0", "--dry-run", "--json", *common],
    )
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.output)["candidates"]

    refused = runner.invoke(
        app,
        ["remove", "acme/prune-model", "--yes", "--json", *common],
    )
    assert refused.exit_code == 0, refused.output
    removed = json.loads(refused.output)
    assert removed["status"] == "removed"
    assert not model_path(cache, "acme/prune-model", "main").exists()


def test_remove_requires_yes_and_dry_run(tmp_path: Path, fixture_model: Path) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    common = _common(cache, state)
    runner.invoke(
        app,
        [
            "import",
            "--source",
            str(fixture_model),
            "--model-id",
            "acme/remove-model",
            "--json",
            *common,
        ],
    )
    missing_yes = runner.invoke(
        app, ["remove", "acme/remove-model", "--json", *common]
    )
    assert missing_yes.exit_code == 1
    assert "requires --yes" in missing_yes.stderr
    dry = runner.invoke(
        app,
        ["remove", "acme/remove-model", "--dry-run", "--json", *common],
    )
    assert dry.exit_code == 0
    assert json.loads(dry.output)["status"] == "dry_run"
    assert model_path(cache, "acme/remove-model", "main").is_dir()


def test_distribute_cli_with_config(
    tmp_path: Path, fixture_model: Path
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    peer = tmp_path / "peer"
    config = tmp_path / "config.yaml"
    config.write_text(
        f"""
apiVersion: pai/v1
kind: ModelCacheConfig
metadata:
  name: cli-test
spec:
  cache_dir: {cache}
  state_dir: {state}
  quota_bytes: 1000000000
  free_space_reserve_bytes: 0
  destinations:
    - name: peer
      type: local
      path: {peer}
""".strip()
        + "\n"
    )
    imported = runner.invoke(
        app,
        [
            "import",
            "--source",
            str(fixture_model),
            "--model-id",
            "acme/dist-model",
            "--config",
            str(config),
            "--json",
        ],
    )
    assert imported.exit_code == 0, imported.output
    dry = runner.invoke(
        app,
        [
            "distribute",
            "acme/dist-model",
            "--destination",
            "peer",
            "--config",
            str(config),
            "--dry-run",
            "--json",
        ],
    )
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.output)["files_transferred"] == 5
    assert not (peer / "acme" / "dist-model" / "main").exists()
    actual = runner.invoke(
        app,
        [
            "distribute",
            "acme/dist-model",
            "--destination",
            "peer",
            "--config",
            str(config),
            "--json",
        ],
    )
    assert actual.exit_code == 0, actual.output
    payload = json.loads(actual.output)
    assert payload["files_transferred"] == 5
    assert Path(payload["target"]).is_dir()


def test_config_validate_cli(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        f"""
apiVersion: pai/v1
kind: ModelCacheConfig
metadata:
  name: validation
spec:
  cache_dir: {tmp_path / "cache"}
  state_dir: {tmp_path / "state"}
  quota_bytes: 0
  free_space_reserve_bytes: 0
""".strip()
        + "\n"
    )
    result = runner.invoke(app, ["config", "validate", "--config", str(config), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["config_name"] == "validation"
    assert payload["quota_bytes"] is None

    bad = tmp_path / "bad.yaml"
    bad.write_text("apiVersion: pai/v2\nkind: ModelCacheConfig\nmetadata:\n  name: x\n")
    result = runner.invoke(app, ["config", "validate", "--config", str(bad), "--json"])
    assert result.exit_code == 1
    assert "config_error" in result.stderr


def test_json_error_redacts_token(
    tmp_path: Path, fixture_model: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHubSource(fixture_model)
    fake.token_error = True
    monkeypatch.setattr(service_module, "HuggingFaceSource", lambda: fake)
    token = "hf_" + "z" * 30
    token_file = tmp_path / "token"
    token_file.write_text(token)
    token_file.chmod(0o600)
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    result = runner.invoke(
        app,
        [
            "download",
            "acme/private-model",
            "--token-file",
            str(token_file),
            "--json",
            *_common(cache, state),
        ],
    )
    assert result.exit_code == 1
    assert token not in result.output
    assert token not in result.stderr
    assert "redacted" in result.stderr.lower()


def test_demo_cli(tmp_path: Path) -> None:
    output = tmp_path / "demo"
    result = runner.invoke(app, ["demo", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert "DEMO OK" in result.output
    assert (output / "cache" / "acme" / "DemoLlama-0.1B" / "main" / "pai-manifest.json").is_file()


def test_verify_sample_cli(tmp_path: Path, fixture_model: Path) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    common = _common(cache, state)
    runner.invoke(
        app,
        [
            "import",
            "--source",
            str(fixture_model),
            "--model-id",
            "acme/sample-model",
            "--json",
            *common,
        ],
    )
    result = runner.invoke(
        app,
        ["verify", "acme/sample-model", "--sample", "2", "--json", *common],
    )
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["scope"] == "sample"
    assert payload["status"] == "partial"


def test_import_move_without_yes_is_refused(tmp_path: Path, fixture_model: Path) -> None:
    source = tmp_path / "move-source"
    import shutil

    shutil.copytree(fixture_model, source)
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    result = runner.invoke(
        app,
        [
            "import",
            "--source",
            str(source),
            "--model-id",
            "acme/move-model",
            "--move",
            "--json",
            *_common(cache, state),
        ],
    )
    assert result.exit_code == 1
    assert source.is_dir()
