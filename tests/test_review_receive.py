"""Regression tests for the 2026-12 review of the receive path: a different
object under a stored SOP Instance UID is caught in the organized layout too,
the PatientID warning says what really happened, and imported images keep
their 16-bit grey levels and their EXIF orientation.

Every dataset here is synthetic. Runs under pytest, or directly:
python3 tests/test_review_receive.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import numpy as np                                         # noqa: E402
import pytest                                              # noqa: E402
from PIL import Image                                      # noqa: E402
from pydicom import dcmread                                # noqa: E402

from pacs.index import InstanceIndex                       # noqa: E402
from pacs.ingest import build_from_bytes                   # noqa: E402
from pacs.scp import INSTANCE_CONFLICT                     # noqa: E402
from test_conflict_preamble import Audit, quarantined      # noqa: E402
from test_review_store import Event, ct, files_under, scp_for  # noqa: E402

SOP = "1.2.826.0.1.3680043.8.498.3001"


def warns(scp):
    return [m for lvl, m, _k in scp.log.lines if lvl == "warn"]


def errors(scp):
    return [m for lvl, m, _k in scp.log.lines if lvl == "error"]


# ------------------------------------------- organized layout, same SOP UID
@pytest.mark.parametrize("changed", [
    {"patient": "MALLORY"},
    {"study": "1.2.9"},
    {"series": "1.2.3.9"},
])
def test_organized_a_changed_header_under_a_stored_uid_is_a_conflict(changed):
    with tempfile.TemporaryDirectory() as tmp:
        calls = []
        scp = scp_for(tmp, organize=True, audit=Audit(),
                      on_received=lambda ds, p: calls.append(p))
        root = os.path.join(tmp, "received")
        assert scp._handle_store(Event(ct(sop=SOP, patient="ALICE"))) == 0x0000
        first = files_under(root)
        assert scp._handle_store(Event(ct(sop=SOP, **{"patient": "ALICE", **changed}))) == 0x0000
        # Still one copy in the archive, the first one; the other is held apart.
        assert files_under(root) == first
        assert str(dcmread(os.path.join(root, first[0])).PatientID) == "ALICE"
        assert len(quarantined(scp)) == 1
        assert scp.conflict_count == 1 and scp.received_count == 1 and len(calls) == 1
        assert any("stored copy was kept" in m for m in errors(scp))
        (action, rec), = scp.audit.records
        assert action == INSTANCE_CONFLICT and rec["outcome"] == "kept" and rec["target"] == SOP


def test_organized_an_identical_resend_is_still_just_a_resend():
    with tempfile.TemporaryDirectory() as tmp:
        scp = scp_for(tmp, organize=True, audit=Audit())
        assert scp._handle_store(Event(ct(sop=SOP, patient="ALICE"))) == 0x0000
        assert scp._handle_store(Event(ct(sop=SOP, patient="ALICE"))) == 0x0000
        assert scp.conflict_count == 0 and scp.received_count == 2
        assert quarantined(scp) == [] and scp.audit.records == []


def test_organized_replace_moves_the_new_copy_to_its_own_folder():
    with tempfile.TemporaryDirectory() as tmp:
        scp = scp_for(tmp, organize=True, on_conflict="replace", audit=Audit())
        root = os.path.join(tmp, "received")
        scp._handle_store(Event(ct(sop=SOP, patient="ALICE")))
        assert scp._handle_store(Event(ct(sop=SOP, patient="MALLORY"))) == 0x0000
        assert files_under(root) == [os.path.join("MALLORY", "1.2.3", "1.2.3.4", SOP + ".dcm")]
        q = quarantined(scp)
        assert len(q) == 1 and q[0].endswith("_replaced.dcm")
        assert str(dcmread(os.path.join(scp.quarantine_dir, q[0])).PatientID) == "ALICE"
        assert scp.audit.records[0][1]["outcome"] == "replaced"
        assert any("replaced the stored copy" in m for m in warns(scp))


def test_organized_a_stored_copy_is_found_through_the_index_after_a_restart():
    """A new receiver (a config save builds one) remembers nothing; the index
    is what knows where the UID was filed."""
    with tempfile.TemporaryDirectory() as tmp:
        idx = InstanceIndex(":memory:")
        try:
            first = scp_for(tmp, organize=True, index=idx)
            first._handle_store(Event(ct(sop=SOP, patient="ALICE")))
            idx.flush()
            scp = scp_for(tmp, organize=True, index=idx, audit=Audit())
            assert scp._handle_store(Event(ct(sop=SOP, patient="MALLORY"))) == 0x0000
            assert files_under(os.path.join(tmp, "received")) == [
                os.path.join("ALICE", "1.2.3", "1.2.3.4", SOP + ".dcm")]
            assert scp.conflict_count == 1 and len(quarantined(scp)) == 1
        finally:
            idx.close()


# ------------------------------------------------ the PatientID warning
def test_the_patient_warning_does_not_say_replaced_when_the_copy_was_kept():
    with tempfile.TemporaryDirectory() as tmp:
        scp = scp_for(tmp)                           # flat layout, policy keep
        scp._handle_store(Event(ct(sop=SOP, patient="ALICE")))
        scp._handle_store(Event(ct(sop=SOP, patient="MALLORY")))
        w = [m for m in warns(scp) if "different PatientID" in m]
        assert len(w) == 1
        assert "replace" not in w[0] and "stored copy was kept" in w[0]
        assert str(dcmread(os.path.join(tmp, "received", SOP + ".dcm")).PatientID) == "ALICE"


def test_the_patient_warning_says_replaced_under_the_replace_policy():
    with tempfile.TemporaryDirectory() as tmp:
        scp = scp_for(tmp, on_conflict="replace")
        scp._handle_store(Event(ct(sop=SOP, patient="ALICE")))
        scp._handle_store(Event(ct(sop=SOP, patient="MALLORY")))
        w = [m for m in warns(scp) if "different PatientID" in m]
        assert len(w) == 1 and "replaced the stored copy" in w[0]


# ------------------------------------------------ imported images
META = {"patient_id": "P1", "patient_name": "DOE^JANE"}


def png_bytes(im):
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_a_16_bit_grayscale_png_keeps_its_grey_levels():
    ramp = (np.arange(64 * 64, dtype=np.uint32) * 16).reshape(64, 64).astype(np.uint16)
    data = png_bytes(Image.fromarray(ramp))
    assert Image.open(io.BytesIO(data)).mode.startswith("I")
    ds = build_from_bytes(data, "image", META)
    assert ds.PhotometricInterpretation == "MONOCHROME2" and ds.SamplesPerPixel == 1
    assert ds.BitsAllocated == 16 and ds.BitsStored == 16 and ds.HighBit == 15
    px = np.frombuffer(ds.PixelData, dtype="<u2").reshape(ds.Rows, ds.Columns)
    assert np.array_equal(px, ramp)
    assert int(ds.WindowWidth) >= int(ramp.max()) - int(ramp.min())


def test_a_32_bit_grayscale_image_is_scaled_not_clipped():
    vals = np.linspace(-1000, 200000, 32 * 32).reshape(32, 32).astype(np.int32)
    buf = io.BytesIO()
    Image.fromarray(vals, mode="I").save(buf, format="TIFF")
    ds = build_from_bytes(buf.getvalue(), "image", META)
    assert ds.BitsAllocated == 16 and ds.SamplesPerPixel == 1
    px = np.frombuffer(ds.PixelData, dtype="<u2")
    assert px.min() == 0 and px.max() == 65535
    assert len(np.unique(px)) > 1000


def test_an_8_bit_grayscale_png_is_unchanged():
    g = Image.fromarray(np.arange(256, dtype=np.uint8).reshape(16, 16))
    ds = build_from_bytes(png_bytes(g), "image", META)
    assert ds.BitsAllocated == 8 and ds.PixelData == g.tobytes()
    assert "WindowCenter" not in ds


def test_a_jpeg_follows_its_exif_orientation():
    im = Image.new("RGB", (40, 20), (200, 30, 30))
    exif = Image.Exif()
    exif[0x0112] = 6                                 # rotate 90 CW to display
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())
    ds = build_from_bytes(buf.getvalue(), "image", META)
    assert (ds.Rows, ds.Columns) == (40, 20)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
