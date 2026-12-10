"""A second machine's result files wait until an admin has switched it on."""

import os

import pandas as pd
import pytest

import fyp.annotation.backends.settings as backend_settings
import fyp.core.data_io as data_io
from fyp.annotation import annotation_refinement as refinement
from web_interface.services import annotation_backlog as backlog

HUB = "machine_annotations_20261129101500123456"
MAC = "machine_annotations_20261129101500123456_macstudio"


def test_only_tagged_files_count_as_a_second_machines():
    assert refinement.is_second_machine_file(f"{MAC}.json")
    assert refinement.is_second_machine_file(f"{MAC}.parquet")
    assert not refinement.is_second_machine_file(f"{HUB}.json")
    assert not refinement.is_second_machine_file(f"{HUB}.parquet")
    # The archive and the view are not result files.
    assert not refinement.is_second_machine_file("machine_annotations_all_versions.parquet")
    assert not refinement.is_second_machine_file("machine_annotations_recoded.parquet")


def test_files_wait_while_the_switch_is_off_and_join_when_it_is_on(monkeypatch):
    names = [f"{HUB}.parquet", f"{MAC}.parquet"]
    monkeypatch.setattr(backend_settings, "second_machine_annotates", lambda: False)
    assert refinement.files_to_consolidate(names) == [f"{HUB}.parquet"]
    monkeypatch.setattr(backend_settings, "second_machine_annotates", lambda: True)
    assert refinement.files_to_consolidate(names) == names


def test_an_unreadable_switch_holds(monkeypatch):
    def _boom():
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(backend_settings, "second_machine_annotates", _boom)
    assert refinement.second_machine_files_held() is True
    assert refinement.files_to_consolidate([f"{MAC}.json"]) == []


@pytest.fixture
def store(tmp_path, monkeypatch):
    def _resolve(storage_location="cache", filename=""):
        return (os.path.join(tmp_path, filename), None, "local", None)

    monkeypatch.setattr(data_io, "resolve_paths", _resolve)
    return tmp_path


def test_finished_videos_are_not_listed_again_while_their_results_wait(store, monkeypatch):
    from web_interface.services import collection_enrichment as ce

    ids = [f"70000000000000{i:05d}" for i in range(6)]
    # Enrichment status knows nothing of the waiting results: all six look unannotated.
    monkeypatch.setattr(ce, "load_status", lambda item_ids=None, **_: pd.DataFrame(index=ids))
    monkeypatch.setattr(
        ce, "annotation_eligible", lambda candidates, status, retry_failed=False: list(candidates)
    )

    backlog.set_backlog(ids)
    first = backlog.claim(4)
    backlog.complete(first["claim_id"], ok_ids=first["items"][:3], fail_ids=first["items"][3:])
    assert backlog.done_ids() == {"ok": set(ids[:3]), "fail": {ids[3]}}

    # Listing everything again adds only the two videos nobody has worked on.
    assert backlog.eligible_ids(ids) == ids[4:]
    # A failed video comes back only when a retry is asked for ...
    assert backlog.eligible_ids(ids, retry_ids=[ids[3]]) == ids[3:]
    # ... and a later success clears the failure.
    backlog._record_done([ids[3]], [])
    assert backlog.done_ids() == {"ok": set(ids[:4]), "fail": set()}
    assert backlog.eligible_ids(ids, retry_ids=[ids[3]]) == ids[4:]
