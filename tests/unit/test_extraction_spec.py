"""The contract's extracted fields: checks, their own versions, and no effect on coded versions.

The load-bearing test is the first one: adding ``[[extracted]]`` to the contract
must leave every annotation version as it was, or every stored annotation
would appear to belong to a different version.
"""

import copy
import tomllib
from pathlib import Path

import pytest

import fyp.annotation.annotation_contract as ac
import fyp.annotation.annotation_versioning as av
from fyp.annotation.extraction import spec

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "config" / "annotation_contract.toml"

# The Mac's local Qwen settings (its config variant qwen_local_8bit).
_QWEN_8BIT = {
    "model_id": "mlx-community/Qwen3-Omni-30B-A3B-Instruct-8bit",
    "video_input": "video",
    "fps": 1.0,
    "max_audio_seconds": 120,
    "speech_model": "mlx-community/Qwen3-ASR-1.7B-8bit",
    "max_tokens": 4096,
}


def _baked() -> dict:
    return tomllib.loads(CONTRACT.read_text())


def _without_extracted(contract: dict) -> dict:
    bare = copy.deepcopy(contract)
    bare.pop(spec.SECTION, None)
    return bare


def test_extracted_fields_leave_annotation_versions_unchanged():
    contract = _baked()
    assert contract.get(spec.SECTION), "the baked contract declares extracted fields"
    for selection, overrides in (("gemini", None), ("qwen_local", _QWEN_8BIT)):
        with_fields = av.contract_version_descriptor(contract, selection, overrides)[0]
        without = av.contract_version_descriptor(
            _without_extracted(contract), selection, overrides
        )[0]
        assert with_fields["annotation_version"] == without["annotation_version"]


def test_known_versions_still_match():
    """Gemini 3's and the Mac Qwen's versions as they were before extracted fields."""
    contract = _baked()
    assert av.contract_version_descriptor(contract, "gemini")[0]["annotation_version"] == (
        "av_28a765642412"
    )
    qwen = av.contract_version_descriptor(contract, "qwen_local", _QWEN_8BIT)[0]
    assert qwen["annotation_version"] == "av_83e63846ee11"


def test_prompt_and_answer_format_never_mention_extracted_fields():
    from fyp.annotation import annotation_schema as sch

    contract = _baked()
    prompt = sch.build_prompt(contract)
    schema = sch.get_annotation_json_schema(contract)
    for field in spec.extracted_fields(contract):
        assert field["name"] not in schema.get("properties", {})
        assert field["desc"] not in prompt


def test_baked_contract_is_valid_and_ordered():
    contract, errors = ac.parse_and_validate(CONTRACT.read_text())
    assert errors == []
    names = [f["name"] for f in spec.extracted_fields(contract)]
    assert names == ["stills", "soundtrack", "picture_vector", "sound_vector"]
    for field in spec.extracted_fields(contract):
        assert field["version"].startswith("ex_") and len(field["version"]) == 15


def _contract_with(entries: list[dict]) -> dict:
    contract = _without_extracted(_baked())
    contract[spec.SECTION] = entries
    return contract


_STILLS = {
    "name": "stills",
    "tool": "stills",
    "interval_seconds": 4,
    "min_count": 8,
    "max_count": 32,
    "slideshow_image_seconds": 2,
    "height": 512,
    "jpeg_quality": 4,
}
_PICTURE = {
    "name": "picture_vector",
    "tool": "siglip2",
    "from": "stills",
    "model": "google/siglip2-base-patch16-224",
}
_SOUND = {
    "name": "sound_vector",
    "tool": "clap",
    "model": "laion/larger_clap_music_and_speech",
    "sample_rate": 48000,
    "window_seconds": 10,
    "max_seconds": 180,
}


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([{**_STILLS, "tool": "magic"}], "unknown tool 'magic'"),
        ([_STILLS, {**_PICTURE, "from": None}], "needs 'from'"),
        ([{**_PICTURE}], "not an earlier extracted field"),
        ([_PICTURE, _STILLS], "not an earlier extracted field"),
        ([_STILLS, _SOUND, {**_PICTURE, "from": "sound_vector"}], "is not that"),
        ([{**_SOUND, "from": "stills"}, _STILLS], "reads the video file"),
        ([{**_STILLS, "heigth": 512}], "unknown setting 'heigth'"),
        ([{k: v for k, v in _STILLS.items() if k != "max_count"}], "missing setting 'max_count'"),
        ([{**_STILLS, "interval_seconds": "4"}], "must be a whole number"),
        ([{**_STILLS, "max_count": 0}], "between 1 and 64"),
        ([{**_STILLS, "min_count": 40}], "'min_count' must not be above 'max_count'"),
        ([{**_STILLS, "name": "objects"}], "already used by a coded field"),
        ([_STILLS, _STILLS], "duplicate extracted field name"),
        ([{**_SOUND, "model": ""}], "non-empty string"),
    ],
)
def test_invalid_entries_are_reported(entries, expected):
    contract = _contract_with([{k: v for k, v in e.items() if v is not None} for e in entries])
    errors = ac.validate_contract(contract)
    assert any(expected in e for e in errors), errors
    with pytest.raises(ValueError):
        spec.extracted_fields(contract)


def _versions(entries) -> dict:
    return {f["name"]: f["version"] for f in spec.extracted_fields(_contract_with(entries))}


def test_descriptions_are_not_part_of_the_version():
    plain = _versions([_STILLS, _PICTURE])
    described = _versions(
        [{**_STILLS, "desc": "Eight stills."}, {**_PICTURE, "description": "x", "desc": "y"}]
    )
    assert plain == described


def test_a_setting_changes_its_field_and_what_is_made_from_it_only():
    base = _versions([_STILLS, _PICTURE, _SOUND])
    taller = _versions([{**_STILLS, "height": 360}, _PICTURE, _SOUND])
    assert taller["stills"] != base["stills"]
    assert taller["picture_vector"] != base["picture_vector"]
    assert taller["sound_vector"] == base["sound_vector"]


def test_a_new_tool_revision_changes_the_versions(monkeypatch):
    base = _versions([_STILLS, _PICTURE, _SOUND])
    monkeypatch.setitem(spec.TOOLS["stills"], "revision", spec.TOOLS["stills"]["revision"] + 1)
    after = _versions([_STILLS, _PICTURE, _SOUND])
    assert after["stills"] != base["stills"]
    assert after["picture_vector"] != base["picture_vector"]
    assert after["sound_vector"] == base["sound_vector"]


def test_the_contract_shows_slideshow_images_as_long_as_the_hub_makes_them():
    from fyp.scrape.platform_scraper import SLIDESHOW_SECONDS_PER_IMAGE

    stills = next(f for f in spec.extracted_fields(_baked()) if f["tool"] == "stills")
    assert stills["settings"]["slideshow_image_seconds"] == SLIDESHOW_SECONDS_PER_IMAGE


def test_with_sources_adds_what_a_field_is_made_from():
    fields = spec.extracted_fields(_contract_with([_STILLS, _SOUND, _PICTURE]))
    names = [f["name"] for f in spec.with_sources(fields, ["picture_vector"])]
    assert names == ["stills", "picture_vector"]


def test_form_editor_round_trip_keeps_extracted_fields():
    text = CONTRACT.read_text()
    contract = tomllib.loads(text)
    assert ac.serialize_contract(contract, base_text=text) == text
    edited = copy.deepcopy(contract)
    edited[spec.SECTION][0]["height"] = 360
    again = tomllib.loads(ac.serialize_contract(edited, base_text=text))
    assert again[spec.SECTION][0]["height"] == 360
    assert again["fields"] == contract["fields"]
    assert "# Extracted fields." in ac.serialize_contract(edited, base_text=text)
