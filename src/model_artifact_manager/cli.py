"""The ``model-cache`` command-line interface."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from . import __version__
from .config import Settings, load_settings
from .demo import run_demo
from .download import DownloadResult
from .errors import ModelCacheError, ValidationError
from .logging import get_logger
from .redact import redact_data, redact_text
from .service import ModelCache
from .tokens import resolve_token
from .utils import format_bytes, json_default

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help=(
        "Download, verify, cache, account for, distribute, import, export manifests for, "
        "and prune model artifacts."
    ),
)
config_app = typer.Typer(help="Validate and display resolved configuration.")
app.add_typer(config_app, name="config")

ConfigOpt = Annotated[
    Path | None,
    typer.Option("--config", help="YAML configuration file (pai/v1 ModelCacheConfig)."),
]
CacheOpt = Annotated[
    Path | None,
    typer.Option("--cache-dir", help="Override the model cache directory."),
]
StateOpt = Annotated[
    Path | None,
    typer.Option("--state-dir", help="Override the registry/state directory."),
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")]
RevisionOpt = Annotated[
    str,
    typer.Option("--revision", help="Git branch, tag, or commit; default main."),
]

logger = get_logger("cli")


def _emit_json(payload: Any, *, stream: Any = None) -> None:
    target = stream or sys.stdout
    target.write(json.dumps(redact_data(payload), default=json_default, ensure_ascii=False) + "\n")
    target.flush()


def _fail(exc: ModelCacheError, as_json: bool) -> NoReturn:
    message = redact_text(str(exc))
    if as_json:
        _emit_json(
            {
                "event": "error",
                "ok": False,
                "error": {
                    "type": exc.error_type,
                    "message": message,
                },
            },
            stream=sys.stderr,
        )
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=exc.exit_code)


def _internal_error(exc: Exception, as_json: bool) -> NoReturn:
    logger.error("unexpected failure", exc_info=exc)
    message = f"unexpected failure: {redact_text(str(exc))}"
    if as_json:
        _emit_json(
            {
                "event": "error",
                "ok": False,
                "error": {"type": "internal_error", "message": message},
            },
            stream=sys.stderr,
        )
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _manager(
    config: Path | None,
    cache_dir: Path | None,
    state_dir: Path | None,
) -> ModelCache:
    settings = load_settings(
        config_path=config,
        cache_dir=cache_dir,
        state_dir=state_dir,
    )
    return ModelCache(settings)


def _confirm(replace: bool, yes: bool, as_json: bool, message: str) -> None:
    if not replace or yes:
        return
    if as_json or not sys.stdin.isatty():
        raise ValidationError("--replace requires --yes in non-interactive mode")
    if not typer.confirm(message):
        raise typer.Exit(code=1)


def _print_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        typer.echo(f"warning: {warning}", err=True)


def _print_download(result: DownloadResult) -> None:
    if result.status == "already_present":
        typer.echo(f"Already present: {result.model_id}@{result.revision}")
    elif result.status == "dry_run":
        typer.echo(f"Dry run: {result.model_id}@{result.revision}")
        if result.plan is not None:
            typer.echo(f"  would download: {result.plan.total_files} files, "
                       f"{format_bytes(result.plan.total_bytes)}")
            typer.echo(f"  target: {result.plan.target_path}")
            typer.echo(f"  staging: {result.plan.staging_path}")
            typer.echo(f"  resumed staging: {result.plan.resumed}")
            for item in result.plan.files[:20]:
                typer.echo(f"  {item.path} ({format_bytes(item.size_bytes)}, "
                           f"sha256={'yes' if item.sha256 else 'unavailable'})")
            remaining = len(result.plan.files) - 20
            if remaining > 0:
                typer.echo(f"  ... {remaining} more file(s)")
    else:
        typer.echo(f"Downloaded: {result.model_id}@{result.revision}")
        typer.echo(f"  path: {result.path}")
        typer.echo(f"  files: {result.file_count}; size: {format_bytes(result.size_bytes)}")
        typer.echo(f"  checksum verified: {result.verified}; "
                   f"unverified files: {result.unverified_files}")
        typer.echo(f"  resumed: {result.resumed}; manifest: {result.manifest_hash}")
        if result.replaced_manifest_hash:
            typer.echo(f"  replaced manifest: {result.replaced_manifest_hash}")
    _print_warnings(result.warnings)


@app.command("download")
def download_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    token_file: Annotated[
        Path | None,
        typer.Option("--token-file", help="Owner-only file containing a Hugging Face token."),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Redownload even when a valid copy exists.")
    ] = False,
    replace: Annotated[
        bool, typer.Option("--replace", help="Back up and replace existing content.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Skip the --replace confirmation.")] = False,
    allow_pattern: Annotated[
        list[str] | None, typer.Option("--allow-pattern", help="Hub allow pattern (repeatable).")
    ] = None,
    ignore_pattern: Annotated[
        list[str] | None, typer.Option("--ignore-pattern", help="Hub ignore pattern (repeatable).")
    ] = None,
    max_workers: Annotated[
        int | None,
        typer.Option(
            "--max-workers",
            min=1,
            max=64,
            help="Parallel workers (1-64).",
        ),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Download a model snapshot through huggingface_hub into a deterministic cache path.

    The worker count defaults to the configured max_workers value and must be between 1 and 64.
    """

    def progress(event: dict[str, object]) -> None:
        if as_json:
            _emit_json(event)
            return
        if event.get("event") == "download.file_progress":
            completed = int(str(event.get("completed", 0)))
            total = int(str(event.get("total", 0)))
            step = max(1, total // 5)
            if total and (completed == total or completed % step == 0):
                typer.echo(f"progress: {completed}/{total} files", err=True)

    try:
        if not dry_run:
            _confirm(
                replace,
                yes,
                as_json,
                "Replace existing cached content for this model revision?",
            )
        token = resolve_token(token_file)
        manager = _manager(config, cache_dir, state_dir)
        if not as_json:
            typer.echo(f"Resolving {model}@{revision} ...", err=True)
        result = manager.download(
            model,
            revision,
            token=token,
            allow_patterns=allow_pattern,
            ignore_patterns=ignore_pattern,
            max_workers=max_workers,
            dry_run=dry_run,
            force=force,
            replace=replace,
            progress=progress if as_json else None,
        )
        if as_json:
            _emit_json(result.as_dict())
        else:
            _print_download(result)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover - defensive boundary
        _internal_error(exc, as_json)


@app.command("list")
def list_command(
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """List registered models, cache totals, free space, quota, and unused models."""

    try:
        listing = _manager(config, cache_dir, state_dir).list_models()
        if as_json:
            _emit_json(listing)
            return
        typer.echo(
            f"cache: {listing['cache_dir']} | models: {listing['total_models']} | "
            f"size: {listing['total_size_human']} | free: {listing['free_space_human']}"
        )
        quota = listing["quota_bytes"]
        typer.echo(f"quota: {format_bytes(quota) if quota else 'unlimited'}")
        if listing["unused_models"]:
            typer.echo("unused (no lease, not accessed in 30 days): "
                       + ", ".join(listing["unused_models"]))
        if not listing["models"]:
            typer.echo("no registered models")
        for model in listing["models"]:
            verified = model.get("verified")
            verified_text = "unknown" if verified is None else str(verified)
            typer.echo(
                f"{model['model_id']}@{model['revision']}  "
                f"{model['size_human']}  files={model['file_count']}  "
                f"verified={verified_text}  leases={model['active_leases']} "
                f"(stale {model['stale_leases']})  unused={model['unused']}"
            )
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("inspect")
def inspect_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Show model metadata, verification state, leases, and recent usage."""

    try:
        inspected = _manager(config, cache_dir, state_dir).inspect(model, revision)
        if as_json:
            _emit_json(inspected)
            return
        for key in (
            "model_id",
            "revision",
            "source",
            "path",
            "path_exists",
            "status",
            "size_human",
            "file_count",
            "license",
            "downloaded_at",
            "last_verified_at",
            "last_accessed_at",
            "verified",
            "unverified_files",
            "complete",
            "allow_patterns",
            "ignore_patterns",
            "manifest_hash",
            "manifest_hash_match",
            "manifest_error",
        ):
            typer.echo(f"{key}: {inspected.get(key)}")
        warnings = inspected.get("warnings", [])
        if warnings:
            typer.echo("warnings:")
            for warning in warnings:
                typer.echo(f"  {warning}")
        typer.echo("leases:")
        leases = inspected.get("leases", [])
        if not leases:
            typer.echo("  (none)")
        for lease in leases:
            typer.echo(
                f"  {lease['owner']} active={lease['active']} stale={lease['stale']} "
                f"heartbeat={lease['heartbeat_at']}"
            )
        typer.echo("recent usage:")
        usage = inspected.get("recent_usage", [])
        if not usage:
            typer.echo("  (none)")
        for item in usage:
            typer.echo(f"  {item['at']} {item['action']}")
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("verify")
def verify_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    sample: Annotated[
        int | None,
        typer.Option(
            "--sample",
            min=1,
            help="Sample N files; check all sizes.",
        ),
    ] = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Recompute recorded SHA-256 checksums and report missing or modified files."""

    try:
        result = _manager(config, cache_dir, state_dir).verify(model, revision, sample=sample)
        if as_json:
            _emit_json(result.as_dict())
        else:
            scope = "sample" if result.scope == "sample" else "full"
            typer.echo(f"{result.model_id}@{result.revision}: {result.status} ({scope})")
            typer.echo(
                f"files: {result.file_count}; hashed: {result.checked_files}; "
                f"verified: {result.verified_files}; size-only: {result.size_only_files}; "
                f"missing: {result.missing_files}"
            )
            typer.echo(f"complete file selection: {result.complete}")
            if result.manifest_hash_match is False:
                typer.echo("warning: manifest hash does not match the registry", err=True)
            for problem in result.problems:
                typer.echo(f"problem [{problem.kind}] {problem.path}: {problem.message}", err=True)
            if result.status == "partial":
                typer.echo(
                    "note: verification is partial because some files have no source checksum; "
                    "only their sizes were checked. Re-download from a source that publishes "
                    "SHA-256 to claim checksum coverage.",
                    err=True,
                )
        if result.status == "failed":
            raise typer.Exit(code=1)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("export-manifest")
def export_manifest_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Write the manifest to FILE instead of stdout."),
    ] = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Export a cached model's canonical manifest for offline handoff."""

    try:
        result = _manager(config, cache_dir, state_dir).export_manifest(
            model, revision, output=output
        )
        if as_json:
            _emit_json(result.as_dict())
            return
        if result.output is None:
            sys.stdout.write(result.manifest_bytes().decode("utf-8"))
            sys.stdout.flush()
            _print_warnings(result.warnings)
            return
        typer.echo(f"exported: {result.model_id}@{result.revision}")
        typer.echo(f"  output: {result.output}")
        typer.echo(f"  files: {result.file_count}; size: {result.size_human}")
        typer.echo(f"  verified: {result.verified}; complete: {result.complete}")
        typer.echo(f"  manifest hash: {result.manifest_hash}")
        _print_warnings(result.warnings)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("distribute")
def distribute_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    destination: Annotated[
        str, typer.Option("--destination", help="Destination name from configuration.")
    ],
    revision: RevisionOpt = "main",
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    replace: Annotated[
        bool, typer.Option("--replace", help="Replace differing destination content.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Skip the --replace confirmation.")] = False,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Copy a model to a configured local or S3 destination."""

    try:
        if not dry_run:
            _confirm(
                replace,
                yes,
                as_json,
                f"Replace differing destination content '{destination}'?",
            )
        result = _manager(config, cache_dir, state_dir).distribute(
            model,
            revision,
            destination,
            dry_run=dry_run,
            replace=replace,
        )
        if as_json:
            _emit_json(result.as_dict())
            return
        typer.echo(f"Destination: {result.destination} ({result.destination_type})")
        typer.echo(f"Target: {result.target}")
        typer.echo(
            f"transferred: {result.files_transferred} files, "
            f"{result.bytes_transferred_human}; skipped: {result.files_skipped}; "
            f"verified: {result.verified}"
        )
        if dry_run:
            typer.echo("Dry run: no files were written.")
        for item in result.items[:20]:
            typer.echo(f"  {item.action}: {item.path} ({item.reason})")
        remaining = len(result.items) - 20
        if remaining > 0:
            typer.echo(f"  ... {remaining} more")
        _print_warnings(result.warnings)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("storage")
def storage_command(
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    max_age_days: Annotated[int, typer.Option("--max-age-days", min=0)] = 30,
    as_json: JsonOpt = False,
) -> None:
    """Show per-model and total storage accounting."""

    try:
        report = _manager(config, cache_dir, state_dir).storage(max_age_days=max_age_days)
        if as_json:
            _emit_json(report.as_dict())
            return
        typer.echo(f"cache: {report.cache_dir}")
        typer.echo(f"actual usage: {format_bytes(report.actual_usage_bytes)}")
        typer.echo(f"registered: {format_bytes(report.registered_usage_bytes)}")
        typer.echo(f"unregistered/other: {format_bytes(report.unregistered_bytes)}")
        typer.echo(
            f"disk free: {format_bytes(report.disk_free_bytes)}; reserve: "
            f"{format_bytes(report.free_space_reserve_bytes)}"
        )
        typer.echo(
            f"quota: {format_bytes(report.quota_bytes) if report.quota_bytes else 'unlimited'}"
        )
        if not report.models:
            typer.echo("no registered models")
        for model in report.models:
            typer.echo(
                f"{model.model_id}@{model.revision}  "
                f"actual={format_bytes(model.actual_size_bytes)} "
                f"registry={format_bytes(model.registry_size_bytes)} files={model.file_count} "
                f"leases={','.join(model.lease_owners) or 'none'} unused={model.unused}"
            )
            if model.issue:
                typer.echo(f"  issue: {model.issue}", err=True)
        if report.unused_models:
            typer.echo("unused: " + ", ".join(report.unused_models))
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("prune")
def prune_command(
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm deletion.")] = False,
    max_age_days: Annotated[int, typer.Option("--max-age-days", min=0)] = 30,
    expire_leases: Annotated[
        bool,
        typer.Option("--expire-leases", help="Explicitly expire stale leases only."),
    ] = False,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Delete unleased, old models; never deletes active-lease models."""

    try:
        result = _manager(config, cache_dir, state_dir).prune(
            max_age_days=max_age_days,
            dry_run=dry_run,
            yes=yes,
            expire_leases=expire_leases,
        )
        if as_json:
            _emit_json(result.as_dict())
        else:
            typer.echo(
                f"prune {'dry-run' if dry_run else 'completed'}: "
                f"candidates={len(result.candidates)} deleted={len(result.deleted)} "
                f"blocked={len(result.blocked)}"
            )
            for candidate in result.candidates:
                typer.echo(
                    f"  candidate {candidate.model_id}@{candidate.revision} "
                    f"{candidate.size_human}: {candidate.reason}"
                )
            for blocked in result.blocked:
                typer.echo(
                    f"  blocked {blocked['model_id']}@{blocked['revision']}: "
                    f"{blocked['reason']}"
                )
            for deleted in result.deleted:
                typer.echo(
                    f"  deleted {deleted['model_id']}@{deleted['revision']} "
                    f"({deleted['size_human']})"
                )
            for expired in result.expired_leases:
                typer.echo(
                    f"  expired stale lease {expired['owner']} on "
                    f"{expired['model_id']}@{expired['revision']}"
                )
            if dry_run:
                typer.echo("Dry run: no files were deleted.")
        if result.errors:
            for error in result.errors:
                typer.echo(f"error: {error}", err=True)
            raise typer.Exit(code=1)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("import")
def import_command(
    source: Annotated[Path, typer.Option("--source", help="Model directory to import.")],
    model_id: Annotated[str, typer.Option("--model-id", help="Target model ID.")],
    revision: RevisionOpt = "main",
    move: Annotated[bool, typer.Option("--move", help="Remove the source after success.")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm --move or --replace.")] = False,
    manifest: Annotated[
        Path | None, typer.Option("--manifest", help="Expected manifest for air-gapped checks.")
    ] = None,
    verify_checksums: Annotated[
        bool, typer.Option("--verify-checksums", help="Verify against --manifest before import.")
    ] = False,
    replace: Annotated[bool, typer.Option("--replace")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    license: Annotated[
        str | None, typer.Option("--license", help="Recorded license metadata.")
    ] = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Import a local model directory without network access."""

    try:
        if move and not yes and not dry_run:
            if as_json or not sys.stdin.isatty():
                raise ValidationError("--move requires --yes in non-interactive mode")
            if not typer.confirm(f"Move (delete) source directory {source} after import?"):
                raise typer.Exit(code=1)
        if not dry_run:
            _confirm(
                replace,
                yes,
                as_json,
                "Replace existing cached content for this model revision?",
            )
        result = _manager(config, cache_dir, state_dir).import_model(
            source,
            model_id,
            revision,
            move=move,
            replace=replace,
            dry_run=dry_run,
            manifest_path=manifest,
            verify_checksums=verify_checksums,
            license=license,
        )
        if as_json:
            _emit_json(result.as_dict())
            return
        typer.echo(f"{result.status}: {result.model_id}@{result.revision}")
        typer.echo(f"  source: {result.source_path}")
        typer.echo(f"  target: {result.target_path}")
        typer.echo(
            f"  files: {result.file_count}; size: {result.size_human}; "
            f"verified: {result.verified}; unverified: {result.unverified_files}"
        )
        typer.echo(f"  manifest: {result.manifest_hash}")
        if dry_run:
            typer.echo("  dry run: no files were copied")
        if result.move_error:
            typer.echo(f"warning: {result.move_error}", err=True)
        _print_warnings(result.warnings)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("remove")
def remove_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    yes: Annotated[bool, typer.Option("--yes", help="Confirm deletion.")] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Override active leases (prints a warning).")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Remove a model from the cache; requires --yes and protects active leases."""

    try:
        result = _manager(config, cache_dir, state_dir).remove(
            model,
            revision,
            dry_run=dry_run,
            yes=yes,
            force=force,
        )
        if as_json:
            _emit_json(result.as_dict())
            return
        typer.echo(f"{result.status}: {result.model_id}@{result.revision}")
        typer.echo(f"  path: {result.path} (existed={result.path_existed})")
        action = "would delete" if dry_run else "deleted"
        typer.echo(
            f"  {action}: {result.file_count} files, {result.size_human}"
        )
        if result.leases:
            typer.echo("  leases: " + ", ".join(str(lease["owner"]) for lease in result.leases))
        if dry_run:
            typer.echo("  dry run: nothing was deleted")
        _print_warnings(result.warnings)
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("mark-in-use")
def mark_in_use_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Lease owner (defaults to user@hostname)."),
    ] = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Acquire or heartbeat a lease that protects a model from pruning."""

    try:
        result = _manager(config, cache_dir, state_dir).mark_in_use(
            model, revision, owner=owner
        )
        if as_json:
            _emit_json(result)
            return
        typer.echo(
            f"leased {result['model_id']}@{result['revision']} to {result['owner']} "
            f"(heartbeat {result['heartbeat_at']})"
        )
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("release")
def release_command(
    model: Annotated[str, typer.Argument(help="Model ID: publisher/model.")],
    revision: RevisionOpt = "main",
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Lease owner (defaults to user@hostname)."),
    ] = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Release a lease owned by this process or the given owner."""

    try:
        result = _manager(config, cache_dir, state_dir).release(
            model, revision, owner=owner
        )
        if as_json:
            _emit_json(result)
            return
        if result["removed"]:
            typer.echo(
                f"released {result['model_id']}@{result['revision']} "
                f"for {result['owner']}"
            )
        else:
            typer.echo(
                f"no lease found for {result['model_id']}@{result['revision']} "
                f"owned by {result['owner']}",
                err=True,
            )
        if result["remaining_leases"]:
            typer.echo("remaining owners: " + ", ".join(result["remaining_leases"]))
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@app.command("demo")
def demo_command(
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Demo workspace directory (default .model-cache-demo)."),
    ] = None,
) -> None:
    """Run a deterministic, offline end-to-end demonstration."""

    try:
        run_demo(output)
    except ModelCacheError as exc:
        _fail(exc, False)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, False)


@app.command("version")
def version_command(as_json: JsonOpt = False) -> None:
    """Print the CLI version."""

    if as_json:
        _emit_json({"name": "model-cache", "version": __version__})
    else:
        typer.echo(f"model-cache {__version__}")


@config_app.command("validate")
def config_validate_command(
    config: ConfigOpt = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Validate configuration, environment interpolation, and unknown keys."""

    try:
        settings: Settings = load_settings(
            config_path=config,
            cache_dir=cache_dir,
            state_dir=state_dir,
        )
        payload = settings.public_dict()
        if as_json:
            _emit_json(payload)
            return
        typer.echo("configuration valid")
        typer.echo(f"config: {payload['config_path'] or 'built-in defaults'}")
        typer.echo(f"cache_dir: {payload['cache_dir']}")
        typer.echo(f"state_dir: {payload['state_dir']}")
        quota = payload["quota_bytes"]
        typer.echo(f"quota: {format_bytes(quota) if quota else 'unlimited'}")
        typer.echo(f"free_space_reserve: {format_bytes(payload['free_space_reserve_bytes'])}")
        typer.echo(f"lease_ttl_seconds: {payload['lease_ttl_seconds']}")
        destinations = payload["destinations"]
        if not destinations:
            typer.echo("destinations: none")
        for destination in destinations:
            typer.echo(f"destination {destination['name']}: {destination}")
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


@config_app.command("show")
def config_show_command(
    config: ConfigOpt = None,
    cache_dir: CacheOpt = None,
    state_dir: StateOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Show the resolved configuration with secrets absent by construction."""

    try:
        settings = load_settings(
            config_path=config,
            cache_dir=cache_dir,
            state_dir=state_dir,
        )
        payload = settings.public_dict()
        if as_json:
            _emit_json(payload)
            return
        typer.echo(json.dumps(redact_data(payload), indent=2, default=json_default))
    except ModelCacheError as exc:
        _fail(exc, as_json)
    except Exception as exc:  # pragma: no cover
        _internal_error(exc, as_json)


def main() -> None:
    app()
