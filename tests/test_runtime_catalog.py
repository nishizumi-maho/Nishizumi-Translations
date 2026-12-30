"""The catalog: every download pinned, and the right suggestion for each machine."""
import re

import pytest

from jp2subs import hardware
from jp2subs.runtime import catalog
from jp2subs.runtime.catalog import CT2, GGML, GGUF


def test_keys_are_unique(windows):
    keys = [item.key for item in catalog._everything()]

    assert len(keys) == len(set(keys))


def test_every_download_is_pinned(windows):
    for item in catalog.all_components():
        assert item.files, item.key
        for file in item.files:
            assert file.size > 0, f"{item.key}: {file.name} has no size"
            assert re.fullmatch(r"[0-9a-f]{64}", file.sha256), f"{item.key}: {file.name} has no hash"
            # The CUDA wheel's address is looked up on PyPI, by its pinned name.
            assert file.url.startswith("https://") or item.wheels, f"{item.key}: {file.name}"
            if "huggingface.co" in file.url:
                assert f"/resolve/{item.revision}/" in file.url or item.key.startswith("engine:")
                assert "/resolve/main/" not in file.url


def test_speech_models_say_what_they_are():
    for item in catalog.models():
        assert item.kind is catalog.ComponentKind.MODEL and item.repo_id and item.summary and item.license, item.key
        assert item.engine in (GGML, CT2)
        assert item.model_alias.startswith("ggml:") == (item.engine == GGML)


@pytest.mark.parametrize("engine", [GGML, CT2])
def test_each_engine_has_one_recommended_model(engine):
    recommended = [item for item in catalog.models(engine) if item.recommended]

    assert [item.key for item in recommended] == [catalog.recommended_model_key(engine)]


def test_models_are_found_by_alias_and_key():
    assert catalog.model_for_alias("large-v3").key == "model:large-v3"
    assert catalog.model_for_alias("GGML:Large-V3").key == "ggml:large-v3"
    assert catalog.model_for_alias("nonsense") is None
    assert catalog.model_for_alias("") is None


def test_models_of_version_2_are_still_recognised():
    for alias in ("tiny", "base", "medium", "kotoba-v2", "kotoba-bilingual", "large-v2-ja"):
        item = catalog.model_for_alias(alias)
        assert item is not None and item.retired, alias
        assert item not in catalog.models()


def test_the_graphics_card_decides_the_engine(radeon):
    assert catalog.recommended_model_key() == "ggml:large-v3-turbo"
    assert catalog.recommended_translation_key() == "translate:hy-mt3-7b"


def test_without_a_card_the_processor_gets_what_suits_it(windows):
    assert catalog.recommended_model_key() == "model:large-v3-turbo"
    assert catalog.recommended_translation_key() == "translate:hy-mt3-1.8b"


def test_a_small_card_gets_the_small_translator(windows, monkeypatch):
    monkeypatch.setattr(hardware, "gpus", lambda: (hardware.Gpu("GeForce GTX 1650", "nvidia", 4 * hardware.GiB),))

    assert catalog.recommended_translation_key() == "translate:hy-mt3-1.8b"


def test_what_only_exists_for_windows(monkeypatch, windows):
    assert catalog.engine_component() and catalog.cuda_component()

    monkeypatch.setattr(catalog, "is_windows", lambda: False)
    assert catalog.engine_component() is None
    assert catalog.cuda_component() is None
    assert catalog.preferred_engine() == CT2


def test_nothing_is_offered_that_cannot_run(monkeypatch, windows):
    assert {item.engine for item in catalog.all_components()} >= {GGML, CT2, GGUF}

    monkeypatch.setattr(catalog, "is_windows", lambda: False)
    monkeypatch.setattr(catalog.shutil, "which", lambda name: None)
    assert {item.engine for item in catalog.all_components()} == {"", CT2}
    assert catalog.component("ggml:small")  # still known, in case a folder comes from another computer
    # Somebody who installed whisper.cpp from a package has a program for them.
    monkeypatch.setattr(catalog.shutil, "which", lambda name: "/usr/bin/whisper-cli" if name == "whisper-cli" else None)
    assert {item.engine for item in catalog.all_components()} == {"", CT2, GGML}


def test_translators_run_on_the_engine():
    offered = catalog.translation_models()

    assert offered and all(item.engine == GGUF and item.license == "Apache-2.0" for item in offered)
    assert any(item.retired for item in catalog.translation_models(include_retired=True))


def test_a_repository_becomes_a_safe_folder_name():
    assert catalog.custom_slug("owner/name") == "owner__name"
    assert catalog.custom_slug("owner/na:me?") == "owner__na_me"
    assert catalog.custom_slug("///") == "custom-model"
