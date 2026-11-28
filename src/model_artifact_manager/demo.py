"""Deterministic offline demo used by CI and first-run evaluation."""

from __future__ import annotations

import json
from pathlib import Path

from .config import LocalDestination, Settings
from .errors import ModelCacheError
from .service import ModelCache
from .utils import format_bytes, safe_rmtree

DEMO_MODEL_ID = "acme/DemoLlama-0.1B"
DEMO_REVISION = "main"
DEMO_LICENSE = "apache-2.0"


class DemoError(ModelCacheError):
    error_type = "demo_failed"


def _create_fake_model(source: Path) -> None:
    ensure = [
        source,
        source / "nested",
    ]
    for directory in ensure:
        directory.mkdir(parents=True, exist_ok=True)
    (source / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["LlamaForCausalLM"],
                "hidden_size": 64,
                "model_type": "llama",
                "num_hidden_layers": 2,
                "torch_dtype": "bfloat16",
                "vocab_size": 128,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (source / "tokenizer.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "model": {"type": "BPE", "vocab": {"<unk>": 0, "<s>": 1, "</s>": 2}},
                "added_tokens": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (source / "model.safetensors").write_bytes(
        b"PAI-DEMO-SAFETENSORS\n" + bytes(range(64)) * 32
    )
    (source / "nested" / "config-extra.json").write_text('{"demo": true}\n', encoding="utf-8")
    (source / "README.md").write_text(
        "# Demo model artifact\n\nSynthetic fixture for the offline model-cache demo.\n",
        encoding="utf-8",
    )


def _print_step(number: int, title: str) -> None:
    print(f"\n[{number}] {title}")


def run_demo(output_dir: Path | None = None) -> dict[str, object]:
    output = (output_dir or Path.cwd() / ".model-cache-demo").expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    for name in ("source", "cache", "state", "peer"):
        safe_rmtree(output / name)
    source = output / "source" / "demo-model"
    _create_fake_model(source)
    cache_dir = output / "cache"
    state_dir = output / "state"
    peer_dir = output / "peer"
    settings = Settings(
        cache_dir=cache_dir,
        state_dir=state_dir,
        quota_bytes=1024**3,
        free_space_reserve_bytes=16 * 1024**2,
        lease_ttl_seconds=3600,
        max_workers=2,
        destinations={
            "peer-local": LocalDestination(
                name="peer-local",
                type="local",
                path=peer_dir,
            )
        },
    )
    manager = ModelCache(settings)
    print("model-cache demo (offline; synthetic model fixture)")
    print(f"workspace: {output}")

    _print_step(1, "create a fake model directory")
    files = sorted(
        path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file()
    )
    total = sum(path.stat().st_size for path in source.rglob("*") if path.is_file())
    print(f"source: {source}")
    print(f"files: {len(files)} ({format_bytes(total)})")

    _print_step(2, "import the model (local hashing, no network)")
    imported = manager.import_model(
        source,
        DEMO_MODEL_ID,
        DEMO_REVISION,
        license=DEMO_LICENSE,
    )
    print(f"imported: {imported.target_path}")
    print(
        f"files: {imported.file_count}; size: {format_bytes(imported.size_bytes)}; "
        f"verified: {imported.verified}; manifest: {(imported.manifest_hash or '')[:16]}..."
    )

    _print_step(3, "list the registry")
    listing = manager.list_models()
    if listing["total_models"] != 1:
        raise DemoError("demo expected exactly one registered model")
    for model in listing["models"]:
        print(
            f"{model['model_id']}@{model['revision']} "
            f"{format_bytes(int(model['size_bytes']))} "
            f"files={model['file_count']} verified={model['verified']}"
        )

    _print_step(4, "inspect model metadata")
    inspected = manager.inspect(DEMO_MODEL_ID, DEMO_REVISION)
    print(f"path: {inspected['path']}")
    print(f"license: {inspected['license']}")
    print(
        f"manifest hash match: {inspected['manifest_hash_match']}; "
        f"leases: {len(inspected['leases'])}"
    )

    _print_step(5, "verify checksums")
    verified = manager.verify(DEMO_MODEL_ID, DEMO_REVISION)
    print(
        f"status: {verified.status}; checked: {verified.checked_files}; "
        f"verified: {verified.verified_files}; size-only: {verified.size_only_files}"
    )
    if verified.status != "ok":
        raise DemoError(f"demo verification did not pass: {verified.status}")

    _print_step(6, "distribute to a local peer destination")
    distribution = manager.distribute(
        DEMO_MODEL_ID,
        DEMO_REVISION,
        "peer-local",
    )
    print(
        f"target: {distribution.target}\n"
        f"copied: {distribution.files_transferred}; skipped: {distribution.files_skipped}; "
        f"verified: {distribution.verified}"
    )
    second = manager.distribute(
        DEMO_MODEL_ID,
        DEMO_REVISION,
        "peer-local",
    )
    if second.files_transferred != 0 or second.files_skipped != distribution.files_transferred:
        raise DemoError("demo expected the second local distribution to skip every file")
    print(f"second distribution skipped all {second.files_skipped} files (resume check)")

    _print_step(7, "show storage accounting")
    storage = manager.storage(max_age_days=30)
    print(f"cache: {storage.cache_dir}")
    print(f"actual usage: {format_bytes(storage.actual_usage_bytes)}")
    print(f"free space: {format_bytes(storage.disk_free_bytes)}")
    print(f"quota: {format_bytes(storage.quota_bytes)}")
    print(f"registered models: {len(storage.models)}; unused: {len(storage.unused_models)}")

    _print_step(8, "lease the model and attempt prune (blocked)")
    lease = manager.mark_in_use(DEMO_MODEL_ID, DEMO_REVISION, owner="demo-runtime")
    print(f"lease owner: {lease['owner']}")
    blocked = manager.prune(max_age_days=0, dry_run=False, yes=True)
    if blocked.deleted:
        raise DemoError("active-lease protection failed: prune deleted a leased model")
    if not blocked.blocked:
        raise DemoError("demo expected prune to report a lease-blocked model")
    print(f"prune deleted 0 models; blocked: {blocked.blocked[0]['reason']}")

    _print_step(9, "release the lease and run prune dry-run")
    release = manager.release(DEMO_MODEL_ID, DEMO_REVISION, owner="demo-runtime")
    print(f"release status: {release['status']}; removed: {release['removed']}")
    dry = manager.prune(max_age_days=0, dry_run=True, yes=False)
    if len(dry.candidates) != 1:
        raise DemoError(f"demo expected one prune candidate, got {len(dry.candidates)}")
    candidate = dry.candidates[0]
    print(f"candidate: {candidate.model_id}@{candidate.revision}")
    print(f"reason: {candidate.reason}")
    print(f"dry-run only: model still present at {candidate.path}")

    _print_step(10, "demo complete")
    print("All steps passed without network access.")
    print("DEMO OK")
    return {
        "status": "ok",
        "workspace": str(output),
        "cache_dir": str(cache_dir),
        "state_dir": str(state_dir),
        "model_id": DEMO_MODEL_ID,
        "revision": DEMO_REVISION,
        "imported_path": imported.target_path,
        "distributed_path": distribution.target,
        "storage_bytes": storage.actual_usage_bytes,
        "prune_candidates": len(dry.candidates),
    }
