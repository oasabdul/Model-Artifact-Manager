"""Minimal structured logging for the CLI.

Normal command output goes to stdout and is not a log.  Diagnostic logs go to
stderr as JSON Lines by default, with ``PAI_LOG_FORMAT=text`` for development.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime

from . import __version__
from .redact import redact_text

SERVICE_NAME = "model-artifact-manager"
_CONFIGURED = False


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "service": SERVICE_NAME,
            "version": __version__,
            "message": redact_text(record.getMessage()),
        }
        for key in ("request_id", "tenant_id", "model", "event_id", "node_id", "error_type"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = redact_text(str(value))
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"{stamp} {record.levelname.lower()} {redact_text(record.getMessage())}"


def configure_logging() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True
    level_name = os.environ.get("PAI_LOG_LEVEL", "warning").lower()
    level = getattr(logging, level_name.upper(), logging.WARNING)
    output_format = os.environ.get("PAI_LOG_FORMAT", "json").lower()
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(JsonFormatter() if output_format != "text" else TextFormatter())
    root = logging.getLogger("model_artifact_manager")
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)
    root.propagate = False
    logging.getLogger("huggingface_hub").setLevel(max(level, logging.WARNING))


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    return logging.getLogger(f"model_artifact_manager.{name}")
