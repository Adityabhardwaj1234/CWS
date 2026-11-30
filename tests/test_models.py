"""Model discovery, alias resolution and the picker."""

from __future__ import annotations

import json

from claudebridge.models import (
    FALLBACK_MODELS,
    ModelCatalog,
    family_of,
    normalize_models,
    version_of,
)


def test_normalize_from_uuid_list():
    raw = [
        {"uuid": "claude-sonnet-4-5-20250929", "display_name": "Sonnet 4.5", "description": "x"},
        {"uuid": "claude-opus-4-5-20251101", "display_name": "Opus 4.5"},
    ]
    models = normalize_models(raw)
    assert {m.id for m in models} == {"claude-sonnet-4-5-20250929", "claude-opus-4-5-20251101"}
    assert models[0].family in ("sonnet", "opus")


def test_normalize_from_wrapped_dict():
    raw = {"models": [{"name": "Sonnet 4.5", "model": "sonnet-4-5"}]}
    models = normalize_models(raw)
    assert len(models) == 1
    assert models[0].family == "sonnet"


def test_normalize_from_bootstrap_shape():
    raw = {"account": {"models": [{"display_name": "Haiku 4.5", "id": "haiku-4-5"}]}}
    models = normalize_models(raw)
    assert models[0].family == "haiku"


def test_normalize_ignores_unknown_families_and_dupes():
    raw = [{"name": "Some Other Model", "id": "other"}, {"name": "Sonnet 4.5", "id": "s1"},
           {"name": "Sonnet 4.5", "id": "s1"}]
    models = normalize_models(raw)
    assert len(models) == 1


def test_normalize_from_strings():
    models = normalize_models(["Opus 4.5", "Haiku 4.5"])
    assert [m.family for m in models] == ["opus", "haiku"]


def test_family_and_version_parsing():
    assert family_of("claude-3-5-sonnet-20241022") == "sonnet"
    assert family_of("Opus 4.5") == "opus"
    assert family_of("nope") == ""
    assert version_of("Sonnet 4.5") == (4, 5)
    assert version_of("claude-sonnet-4-5-20250929") == (4, 5)
    assert version_of("Opus 4.1") == (4, 1)
    assert version_of("claude-3-7-sonnet") == (3, 7)


def test_catalog_resolves_exact_id_and_aliases():
    catalog = ModelCatalog()
    catalog.merge(FALLBACK_MODELS)
    assert catalog.resolve("claude-sonnet-4-5-20250929").display_name == "Sonnet 4.5"
    assert catalog.resolve("sonnet").family == "sonnet"
    assert catalog.resolve("opus").family == "opus"
    assert catalog.resolve("haiku").family == "haiku"
    assert catalog.resolve("Sonnet 4.5").family == "sonnet"


def test_catalog_unknown_model_falls_back_to_sonnet():
    catalog = ModelCatalog()
    catalog.merge(FALLBACK_MODELS)
    assert catalog.resolve("gpt-oss-120b").family == "sonnet"


def test_catalog_picks_newest_version_in_family():
    catalog = ModelCatalog()
    catalog.merge(
        [
            type(FALLBACK_MODELS[0])("claude-sonnet-9-0", "Sonnet 9", "sonnet"),
            type(FALLBACK_MODELS[0])("claude-sonnet-4-5", "Sonnet 4.5", "sonnet"),
        ]
    )
    assert catalog.resolve("sonnet").display_name == "Sonnet 9"
    assert catalog.resolve("claude-sonnet-4-5").display_name == "Sonnet 4.5"


def test_model_ids_sort_newest_first():
    catalog = ModelCatalog()
    catalog.merge(FALLBACK_MODELS)
    families = [m.family for m in catalog.all()]
    assert families.index("opus") <= families.index("sonnet")


def test_catalog_persists_cache(tmp_path):
    path = tmp_path / "models.json"
    catalog = ModelCatalog(path)
    catalog.merge(FALLBACK_MODELS)
    assert path.exists()
    reloaded = ModelCatalog(path)
    assert {m.id for m in reloaded.all()} == {m.id for m in FALLBACK_MODELS}


def test_catalog_without_cache_still_works():
    catalog = ModelCatalog(None)
    assert len(catalog.all()) == len(FALLBACK_MODELS)
    assert catalog.is_live() is False


def test_merge_deduplicates():
    catalog = ModelCatalog()
    assert catalog.merge(FALLBACK_MODELS) == len(FALLBACK_MODELS)
    assert catalog.merge(FALLBACK_MODELS) == 0


def test_public_payload_shape():
    catalog = ModelCatalog()
    catalog.merge(FALLBACK_MODELS)
    public = catalog.public()
    assert {"id", "display_name", "family", "description", "source"} <= set(public[0])
    assert json.dumps(public)  # serialisable


def test_default_model_setting_is_respected():
    catalog = ModelCatalog(default_model="claude-haiku-4-5-20251001")
    catalog.merge(FALLBACK_MODELS)
    assert catalog.default().family == "haiku"


def test_empty_request_uses_sonnet_default():
    catalog = ModelCatalog()
    catalog.merge(FALLBACK_MODELS)
    assert catalog.resolve(None).family == "sonnet"
    assert catalog.display_name(None) in ("Sonnet 4.5",)


def test_refresh_from_transport_merges(tmp_path):
    import asyncio

    class T:
        async def models(self, account_id):
            from claudebridge.transport.base import ModelInfo

            return [ModelInfo("brand-new-model", "Sonnet 9.9", "sonnet")]

    catalog = ModelCatalog(tmp_path / "m.json")
    asyncio.run(catalog.refresh_from(T(), ["a"]))
    assert catalog.is_live()
    assert catalog.resolve("sonnet").display_name == "Sonnet 9.9"
