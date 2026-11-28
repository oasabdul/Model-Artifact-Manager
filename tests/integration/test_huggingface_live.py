from __future__ import annotations

import os

import pytest

from model_artifact_manager.source import HuggingFaceSource

pytestmark = pytest.mark.integration


@pytest.mark.skipif(
    not os.environ.get("PAI_RUN_HF_INTEGRATION"),
    reason="set PAI_RUN_HF_INTEGRATION=1 to contact the real Hugging Face Hub",
)
def test_real_huggingface_metadata() -> None:
    source = HuggingFaceSource()
    model = source.metadata("hf-internal-testing/tiny-random-gpt2", "main")
    assert model.model_id == "hf-internal-testing/tiny-random-gpt2"
    assert model.files
    assert any(item.path == "config.json" for item in model.files)
