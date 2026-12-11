"""Regression tests for the 2026-12 review of the instance index: long UID
lists in a query, PatientName groups padded with empty components, and a study
deleted while a rescan is walking it.

Runs under pytest, or directly:  python3 tests/test_review_index_matching.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pydicom.dataset import Dataset, FileDataset, FileMetaDataset  # noqa: E402
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid  # noqa: E402

from pacs import index as index_mod                        # noqa: E402
from pacs.index import InstanceIndex                       # noqa: E402


def _ds(study: str, series: str, sop: str, name: str = "DOE^JANE",
        modality: str = "CT", number: int = 1) -> Dataset:
    ds = Dataset()
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = sop
    ds.StudyInstanceUID = study
    ds.SeriesInstanceUID = series
    ds.PatientName = name
    ds.PatientID = "P1"
    ds.StudyDate = "20240115"
    ds.Modality = modality
    ds.InstanceNumber = number
    return ds


def _save(ds: Dataset, path: str) -> None:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = ds.SOPClassUID
    meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    fds = FileDataset(path, ds, file_meta=meta, preamble=b"\0" * 128)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fds.save_as(path, enforce_file_format=True)      # pydicom >= 3
    except TypeError:
        fds.save_as(path, write_like_original=False)     # pydicom 2.x


def _big_series(idx: InstanceIndex, n: int) -> tuple[str, str, list[str]]:
    study, series = generate_uid(), generate_uid()
    sops = [generate_uid() for _ in range(n)]

    def work(c):
        for i, sop in enumerate(sops):
            row = idx._row(_ds(study, series, sop, number=i + 1),
                           f"/archive/{study}/{sop}.dcm", "received")
            c.execute(index_mod._INSERT, row)
    idx._write(work)
    return study, series, sops


# ---------------------------------------------------- long lists of values
def test_an_image_level_retrieve_of_a_large_series_by_uid_list():
    """A viewer fetching the images it misses names each SOP Instance UID. One
    "col = ?" per value joined by OR made a tree as deep as the list, and SQLite
    refuses one 1000 deep: the C-MOVE was refused as an unreadable identifier."""
    idx = InstanceIndex(":memory:")
    try:
        study, series, sops = _big_series(idx, 1500)
        wanted = sops[:1200]
        filters = {"StudyInstanceUID": study, "SeriesInstanceUID": series,
                   "SOPInstanceUID": wanted}
        rows = idx.query_instances(filters=filters, limit=0)
        assert sorted(r["SOPInstanceUID"] for r in rows) == sorted(wanted)
        # The same list sent the C-FIND way, as one backslash-separated value.
        rows = idx.query_instances(filters={"SOPInstanceUID": "\\".join(wanted)}, limit=0)
        assert len(rows) == 1200
    finally:
        idx.close()


def test_a_study_level_query_with_a_long_study_uid_list():
    idx = InstanceIndex(":memory:")
    try:
        study, _series, _sops = _big_series(idx, 3)
        uids = [generate_uid() for _ in range(40000)] + [study]
        got = idx.query_studies({"StudyInstanceUID": uids}, limit=0)
        assert [s["StudyInstanceUID"] for s in got] == [study]
        assert idx.query_series(filters={"StudyInstanceUID": uids}, limit=0)
    finally:
        idx.close()


def test_many_wildcard_values_and_a_mixed_list():
    """Wildcards cannot go into an IN list; they are OR'd as a balanced tree,
    which stays shallow however many there are."""
    idx = InstanceIndex(":memory:")
    try:
        _study, _series, sops = _big_series(idx, 5)
        patterns = [f"9.9.{i}*" for i in range(1200)] + [sops[0][:-1] + "?"]
        assert len(idx.query_instances(filters={"SOPInstanceUID": patterns}, limit=0)) == 1
        mixed = [sops[1], sops[2], sops[3][:-1] + "*", "8.8.*"]
        got = {r["SOPInstanceUID"] for r in idx.query_instances(filters={"SOPInstanceUID": mixed},
                                                         limit=0)}
        assert got == {sops[1], sops[2], sops[3]}
    finally:
        idx.close()


def test_value_lists_keep_each_kinds_matching_rules():
    """The exact-value list carries the collation and normalisation of its kind:
    CS and PN ignore case, UIDs and text do not, numbers compare as numbers."""
    idx = InstanceIndex(":memory:")
    try:
        study, series = generate_uid(), generate_uid()
        idx.add_dataset(_ds(study, series, generate_uid(), name="DOE^JANE^^",
                            modality="CT", number=3), "/a/1.dcm", "received")
        assert idx.query_studies({"Modality": ["mr", "ct"]})
        assert idx.query_studies({"Modality": "mr\\ct"})
        assert idx.query_studies({"PatientName": ["SMITH^JOHN", "doe^jane"]})
        assert idx.query_studies({"PatientID": ["p1", "P2"]}) == []
        assert idx.query_studies({"PatientID": ["P1", "P2"]})
        assert idx.query_studies({"StudyInstanceUID": [study.upper() + "x", study]})
        assert idx.query_instances(filters={"InstanceNumber": ["003", "7"]}, limit=0)
        assert idx.query_instances(filters={"InstanceNumber": ["4", "7"]}, limit=0) == []
        assert idx.query_studies({"StudyDate": ["20240115", "20200101"]})
    finally:
        idx.close()


# ------------------------------------------------------------ PatientName
def test_an_exact_patient_name_matches_a_name_padded_inside_its_groups():
    """Some CJK equipment pads every component group. The column was only
    rtrim'd at the very end, the query value per group, so the two could never
    meet: not even the name echoed back from a previous C-FIND answer matched."""
    idx = InstanceIndex(":memory:")
    try:
        padded = "YAMADA^TAROU^^^=山田^太郎^^^=やまだ^たろう^^^"
        idx.add_dataset(_ds(generate_uid(), generate_uid(), generate_uid(), name=padded),
                        "/a/1.dcm", "received")
        idx.add_dataset(_ds(generate_uid(), generate_uid(), generate_uid(),
                            name="DOE^JOHN^^=ドウ^ジョン"), "/a/2.dcm", "received")
        assert len(idx.query_studies({"PatientName": padded})) == 1
        assert len(idx.query_studies({"PatientName": "YAMADA^TAROU=山田^太郎=やまだ^たろう"})) == 1
        assert len(idx.query_studies({"PatientName": "yamada^tarou=山田^太郎=やまだ^たろう^"})) == 1
        assert len(idx.query_studies({"PatientName": "DOE^JOHN=ドウ^ジョン"})) == 1
        assert len(idx.query_studies({"PatientName": ["X^Y", "DOE^JOHN^^=ドウ^ジョン^"]})) == 1
        # Still a whole-name match, not a prefix one.
        assert idx.query_studies({"PatientName": "YAMADA^TAROU"}) == []
    finally:
        idx.close()


def test_pn_norm_is_there_on_every_threads_connection():
    """Each thread opens its own connection to a file index; the SQL function
    an exact PatientName match calls must be registered on all of them."""
    import threading
    d = tempfile.mkdtemp(prefix="carino-index-pn-")
    idx = InstanceIndex(os.path.join(d, "index.sqlite3"))
    try:
        idx.add_dataset(_ds(generate_uid(), generate_uid(), generate_uid(),
                            name="A^B^^=C^D"), "/a/1.dcm", "received")
        out = []
        t = threading.Thread(target=lambda: out.append(
            len(idx.query_studies({"PatientName": "A^B=C^D"}))))
        t.start()
        t.join(10)
        assert out == [1]
    finally:
        idx.close()
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ rescan
def test_a_study_deleted_while_a_rescan_reads_it_stays_deleted():
    """The rescan holds up to a batch of parsed rows before it writes them. A
    study deleted in that window (files removed, then remove_under) used to come
    back when the batch was written, and stayed findable until the next rescan."""
    d = tempfile.mkdtemp(prefix="carino-index-race-")
    root = os.path.join(d, "received")
    study_dir = os.path.join(root, "P1", "study")
    keep_dir = os.path.join(root, "P2", "study")
    gone_study, kept_study = generate_uid(), generate_uid()
    for i in range(3):
        _save(_ds(gone_study, "1.2.3", generate_uid(), number=i + 1),
              os.path.join(study_dir, f"{i}.dcm"))
    _save(_ds(kept_study, "1.2.4", generate_uid()), os.path.join(keep_dir, "0.dcm"))
    idx = InstanceIndex(os.path.join(d, "index.sqlite3"))
    real = idx._row_from_file
    fired = []

    def deleting_read(path, group):
        row = real(path, group)
        if not fired and path.startswith(study_dir + os.sep):
            fired.append(path)
            # What delete_study does: the files first, then the rows.
            shutil.rmtree(study_dir)
            idx.remove_under(study_dir)
        return row

    idx._row_from_file = deleting_read
    try:
        counts = idx.rescan({"received": root})
        assert fired, "the walk never reached the study"
        assert counts["errors"] == 0
        assert not os.path.exists(study_dir)
        uids = [s["StudyInstanceUID"] for s in idx.query_studies({}, limit=0)]
        assert uids == [kept_study], "the deleted study came back"
        assert idx.stats()["files"] == 1
    finally:
        idx.close()
        shutil.rmtree(d, ignore_errors=True)


def test_a_rescan_still_indexes_the_files_that_are_there():
    """The existence check must not drop a row for a file that is still there."""
    d = tempfile.mkdtemp(prefix="carino-index-race-")
    root = os.path.join(d, "received")
    study = generate_uid()
    for i in range(3):
        _save(_ds(study, "1.2.3", generate_uid(), number=i + 1),
              os.path.join(root, "P1", f"{i}.dcm"))
    idx = InstanceIndex(os.path.join(d, "index.sqlite3"))
    try:
        assert idx.rescan({"received": root})["added"] == 3
        assert idx.stats()["files"] == 3
    finally:
        idx.close()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    fns = [(n, f) for n, f in sorted(globals().items())
           if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in fns:
        t0 = time.time()
        try:
            fn()
            print(f"  ok   {name}  ({time.time() - t0:.2f}s)")
        except BaseException as exc:
            failed += 1
            print(f"  FAIL {name}: {type(exc).__name__}: {exc}")
            import traceback
            traceback.print_exc()
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
