"""Regression tests for the second 2026-12 review of DICOMweb: STOW-RS runs
the same per-SOP conflict detection as C-STORE (one object per SOP Instance
UID in the organized layout, whichever protocol brought either copy), and a
malformed number nested in a sequence costs WADO-RS metadata that attribute
only, not the whole top-level sequence.

Every dataset here is synthetic. Runs under pytest, or directly:
python3 tests/test_review2_dicomweb.py
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import pytest                                              # noqa: E402
from pydicom import dcmread                                # noqa: E402
from pydicom.dataset import Dataset                        # noqa: E402
from pydicom.uid import generate_uid                       # noqa: E402

from pacs.scp import INSTANCE_CONFLICT, StorageSCP         # noqa: E402
from test_conflict_preamble import Audit, quarantined      # noqa: E402
from test_dicomweb import (Env, _as_bytes, _get_json, _save, _seed,  # noqa: E402
                           _stow_body, make_dataset)
from test_review_store import Event, Log, files_under, free_port  # noqa: E402

STOW_CT = 'multipart/related; type="application/dicom"; boundary=carinotest'


def _stow(env, *datasets):
    return env.client.post("/dicom-web/studies",
                           data=_stow_body([_as_bytes(d) for d in datasets]),
                           content_type=STOW_CT)


def _qdir(env):
    return env.server.cfg.resolved("scp", "quarantine_dir")


def _warns(env):
    return [e["message"] for e in env.server.log.since(0) if e["level"] == "warn"]


def _instance(sop, patient="ALICE", study=None, series=None, **kw):
    return make_dataset(patient_id=patient, study_uid=study, series_uid=series,
                        sop_uid=sop, rows=4, cols=4, **kw)


# ------------------------------------------- STOW, organized, same SOP UID
@pytest.mark.parametrize("changed", ["patient", "study", "series"])
def test_stow_a_changed_header_under_a_stored_uid_is_a_conflict(changed):
    env = Env()
    try:
        env.server.audit = Audit()
        st, se, sop = generate_uid(), generate_uid(), generate_uid()
        assert _stow(env, _instance(sop, study=st, series=se)).status_code == 200
        root = env.server.storage
        first = files_under(root)
        other = {"patient": dict(patient="MALLORY", study=st, series=se),
                 "study": dict(study=generate_uid(), series=se),
                 "series": dict(study=st, series=generate_uid())}[changed]
        assert _stow(env, _instance(sop, **other)).status_code == 200
        # Still one copy in the archive, the first one; the other is held apart.
        assert files_under(root) == first
        assert str(dcmread(os.path.join(root, first[0])).PatientID) == "ALICE"
        assert len(quarantined(_qdir(env))) == 1
        assert len(env.server.reconciled) == 1
        assert env.server.index.get_instance_path(sop) == os.path.join(root, first[0])
        (action, rec), = env.server.audit.records
        assert action == INSTANCE_CONFLICT and rec["outcome"] == "kept" and rec["target"] == sop
    finally:
        env.close()


def test_stow_replace_moves_the_new_copy_to_its_own_folder_and_reindexes():
    env = Env()
    try:
        env.server.cfg.scp["on_conflict"] = "replace"
        st, se, sop = generate_uid(), generate_uid(), generate_uid()
        assert _stow(env, _instance(sop, study=st, series=se)).status_code == 200
        assert _stow(env, _instance(sop, patient="MALLORY", study=st, series=se)).status_code == 200
        root = env.server.storage
        new = os.path.join("MALLORY", st, se, sop + ".dcm")
        assert files_under(root) == [new]
        q = quarantined(_qdir(env))
        assert len(q) == 1 and q[0].endswith("_replaced.dcm")
        assert str(dcmread(os.path.join(_qdir(env), q[0])).PatientID) == "ALICE"
        env.server.index.flush()
        assert env.server.index.get_instance_path(sop) == os.path.join(root, new)
    finally:
        env.close()


def test_stow_the_patient_warning_says_what_happened():
    """It used to say "replaces" before the outcome was known, and under the
    default 'keep' the stored copy is the one that stays."""
    env = Env()
    try:
        sop = generate_uid()
        _stow(env, _instance(sop))
        _stow(env, _instance(sop, patient="MALLORY"))
        w = [m for m in _warns(env) if "different PatientID" in m]
        assert len(w) == 1 and "stored copy was kept" in w[0] and "replaces" not in w[0]
    finally:
        env.close()


def test_stow_an_identical_resend_is_still_just_a_resend():
    env = Env()
    try:
        env.server.audit = Audit()
        ds = _instance(generate_uid())
        assert _stow(env, ds).status_code == 200
        assert _stow(env, ds).status_code == 200
        assert len(files_under(env.server.storage)) == 1
        assert quarantined(_qdir(env)) == [] and env.server.audit.records == []
    finally:
        env.close()


# ------------------------------------------- C-STORE first, then STOW
def _receiver(env, index=None):
    scp = StorageSCP(aet="CARINO", bind="127.0.0.1", port=free_port(),
                     storage_dir=env.server.storage, organize=True, log=Log(),
                     min_free_mb=0, index=index,
                     quarantine_dir=_qdir(env))
    env.server.scp = scp
    return scp


def test_stow_after_c_store_finds_the_copy_through_the_receivers_memory():
    """With the receiver's index off, its memory is the only record of where
    it filed the UID; STOW asks it, and counts the conflict on it."""
    env = Env()
    try:
        scp = _receiver(env)
        ds = _instance(generate_uid())
        assert scp._handle_store(Event(ds)) == 0x0000
        first = files_under(env.server.storage)
        assert _stow(env, _instance(ds.SOPInstanceUID, patient="MALLORY")).status_code == 200
        assert files_under(env.server.storage) == first
        assert scp.conflict_count == 1 and len(quarantined(_qdir(env))) == 1
    finally:
        env.close()


def test_c_store_after_stow_is_still_caught():
    env = Env()
    try:
        scp = _receiver(env, index=env.server.index)
        sop = generate_uid()
        assert _stow(env, _instance(sop)).status_code == 200
        first = files_under(env.server.storage)
        assert scp._handle_store(Event(_instance(sop, patient="MALLORY"))) == 0x0000
        assert files_under(env.server.storage) == first
        assert scp.conflict_count == 1
    finally:
        env.close()


# ------------------------------------------- WADO metadata, nested numbers
def test_metadata_drops_only_the_malformed_attribute_inside_a_sequence():
    """A decimal comma in a DS nested in a functional group used to drop the
    whole top-level Shared Functional Groups Sequence, and with it every valid
    attribute beside it (the geometry of every frame)."""
    env = Env()
    try:
        seed = _seed(env)
        bad = seed["ct"][0]
        path = env.server.index.get_instance_path(bad.SOPInstanceUID)
        measures = Dataset()
        measures.PixelSpacing = ["0.7", "0.7"]
        measures.SliceThickness = "1.5"
        group = Dataset()
        group.PixelMeasuresSequence = [measures]
        bad.SharedFunctionalGroupsSequence = [group]
        _save(bad, path)
        with open(path, "rb") as fh:
            raw = fh.read()
        good_elem = b"\x28\x00\x30\x00DS\x08\x000.7\\0.7 "
        assert raw.count(good_elem) == 1
        with open(path, "wb") as fh:
            fh.write(raw.replace(good_elem, b"\x28\x00\x30\x00DS\x08\x000,7\\0,7 "))

        objs = _get_json(env.client.get(f"/dicom-web/studies/{seed['ct_study']}/metadata"))
        assert len(objs) == 3
        mine, = [o for o in objs if o["00080018"]["Value"] == [bad.SOPInstanceUID]]
        shared = mine["52009229"]["Value"][0]
        pm = shared["00289110"]["Value"][0]
        assert "00280030" not in pm
        assert pm["00180050"]["Value"] == [1.5]
    finally:
        env.close()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
