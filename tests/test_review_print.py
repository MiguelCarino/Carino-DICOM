"""Regression tests for the print SCP: where each image lands on the film, and
how much image data a modality can make the printer hold.

Runs under pytest, or directly:  python3 tests/test_review_print.py
"""

from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest                                              # noqa: E402
from pydicom.dataset import Dataset                        # noqa: E402

from pacs import print_scp as P                            # noqa: E402
from pacs.logbuf import LogBuffer                          # noqa: E402

ns = types.SimpleNamespace


def _printer():
    return P.PrintSCP(aet="PRINT", bind="127.0.0.1", port=1, log=LogBuffer(),
                      on_output=lambda *a: None)


def _assoc(name="CT1"):
    return ns(requestor=ns(ae_title=name, address="127.0.0.1"))


def _film(scp, assoc, fmt="STANDARD\\2,2"):
    """A film box on *assoc*'s job, as an N-CREATE would have left it."""
    job = scp._job(ns(assoc=assoc))
    fb = P._FilmBox(P.uid_gen(), fmt, "PORTRAIT", False)
    job.film_boxes[fb.uid] = fb
    for buid in fb.box_uids:
        job.box_to_film[buid] = fb.uid
    return fb


def _gray(value, rows=64, cols=64, pixel=None):
    it = Dataset()
    it.Rows, it.Columns = rows, cols
    it.SamplesPerPixel = 1
    it.BitsAllocated = 8
    it.PhotometricInterpretation = "MONOCHROME2"
    it.PixelData = pixel if pixel is not None else bytes([value]) * (rows * cols)
    return it


def _n_set(scp, assoc, box_uid, item, position=None, sop=P.BasicGrayscaleImageBox):
    m = Dataset()
    if position is not None:
        m.ImageBoxPosition = position
    seq_kw = "BasicColorImageSequence" if sop == P.BasicColorImageBox else "BasicGrayscaleImageSequence"
    setattr(m, seq_kw, [item])
    ev = ns(assoc=assoc, modification_list=m,
            request=ns(RequestedSOPInstanceUID=box_uid, RequestedSOPClassUID=sop))
    return scp._handle_n_set(ev)[0]


def _cell_pixel(page, fb, idx):
    """The colour at the middle of layout cell *idx* on a rendered page."""
    cx, cy, cw, ch = fb.cells[idx]
    return page.getpixel((int(page.width * (cx + cw / 2)), int(page.height * (cy + ch / 2))))


# ------------------------------------------------------------- placement
def test_an_empty_box_stays_blank_and_later_images_keep_their_cell():
    scp, a = _printer(), _assoc()
    fb = _film(scp, a)
    assert _n_set(scp, a, fb.box_uids[0], _gray(0), position=1) == 0
    assert _n_set(scp, a, fb.box_uids[3], _gray(0), position=4) == 0
    page = P._render_page(fb)
    assert _cell_pixel(page, fb, 0) == (0, 0, 0)
    assert _cell_pixel(page, fb, 1) == (255, 255, 255), "position 4 slid into cell 2"
    assert _cell_pixel(page, fb, 2) == (255, 255, 255)
    assert _cell_pixel(page, fb, 3) == (0, 0, 0), "position 4 is not in the bottom-right cell"


def test_an_unreadable_box_is_left_blank_where_it_was():
    scp, a = _printer(), _assoc()
    fb = _film(scp, a)
    # A large claim with almost no pixels behind it: refused by the decoder.
    bad = _gray(0, rows=1000, cols=1000, pixel=b"\0\0")
    for i in range(4):
        item = bad if i == 1 else _gray(0)
        assert _n_set(scp, a, fb.box_uids[i], item, position=i + 1) == 0
    page = P._render_page(fb)
    assert _cell_pixel(page, fb, 1) == (255, 255, 255), "the failed box's cell was filled"
    assert all(_cell_pixel(page, fb, i) == (0, 0, 0) for i in (0, 2, 3))


def test_an_unstated_position_uses_the_box_it_was_sent_to():
    scp, a = _printer(), _assoc()
    fb = _film(scp, a)
    assert _n_set(scp, a, fb.box_uids[2], _gray(0)) == 0
    page = P._render_page(fb)
    assert _cell_pixel(page, fb, 2) == (0, 0, 0)
    assert _cell_pixel(page, fb, 0) == (255, 255, 255)


# ---------------------------------------------------------------- memory
def test_a_few_bytes_are_not_padded_out_to_a_megabyte():
    it = Dataset()
    it.Rows = it.Columns = 577
    it.SamplesPerPixel = 3
    it.BitsAllocated = 8
    it.PhotometricInterpretation = "RGB"
    it.PixelData = b"\0\0"
    assert P._image_from_item(it) is None
    # A small truncated box is still padded and still prints.
    assert P._image_from_item(_gray(0, rows=16, cols=16, pixel=b"\xff\xff")) is not None


def test_one_association_cannot_hold_more_than_its_share(monkeypatch):
    monkeypatch.setattr(P, "MAX_IMAGE_BYTES_PER_ASSOCIATION", 64 * 64 * 3)
    scp, a = _printer(), _assoc()
    fb = _film(scp, a)
    for i in range(3):
        assert _n_set(scp, a, fb.box_uids[i], _gray(0), position=i + 1) == 0
    assert _n_set(scp, a, fb.box_uids[3], _gray(0), position=4) == 0xC605
    assert fb.box_uids[3] not in fb.images
    # Re-sending a box replaces what it held rather than counting it twice.
    assert _n_set(scp, a, fb.box_uids[0], _gray(10), position=1) == 0
    assert scp.error_count >= 1


def test_the_printer_as_a_whole_has_a_ceiling(monkeypatch):
    monkeypatch.setattr(P, "MAX_IMAGE_BYTES_HELD", 64 * 64 * 3)
    scp = _printer()
    a, b = _assoc("CT1"), _assoc("CT2")
    fa, fb = _film(scp, a), _film(scp, b)
    assert _n_set(scp, a, fa.box_uids[0], _gray(0), position=1) == 0
    assert _n_set(scp, a, fa.box_uids[1], _gray(0), position=2) == 0
    assert _n_set(scp, b, fb.box_uids[0], _gray(0), position=1) == 0
    assert _n_set(scp, b, fb.box_uids[1], _gray(0), position=2) == 0xC605
    # Once the first association goes away, its share is free again.
    scp._drop_job(ns(assoc=a))
    assert _n_set(scp, b, fb.box_uids[1], _gray(0), position=2) == 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
