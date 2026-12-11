"""Print SCP — a virtual DICOM film printer (the "capture print jobs" half).

Some modalities can only *print* a study (to a laser imager / film printer);
they never do a C-STORE.  This module pretends to be that printer: it accepts
the DICOM **Basic Grayscale Print Management** conversation (and optionally
Color), reassembles each film sheet from the image boxes the modality sends,
rasterises it to a **PDF**, and hands the result off to the pending-review
queue — exactly where a loose PDF would land, since a print job carries no
reliable patient identity for us to trust.

Shape mirrors ``scp.py`` (StorageSCP): a non-blocking ``pynetdicom`` server with
the same TLS / allowed-AET / counter / start-stop surface.  The difference is
the DIMSE verbs — print is DIMSE-**N** (N-CREATE/N-SET/N-ACTION/N-GET/N-DELETE)
driving a little Film Session -> Film Box -> Image Box object tree, rather than
a single C-STORE.  We also answer the optional **Basic Annotation Box** (text
strings the modality wants printed on the film — captured, rendered as a caption,
and used as an identity hint) and **Print Job** (a done-status object SCUs poll)
SOP classes, so a fuller-featured print SCU negotiates cleanly.

Identity gap (important): a film carries burned-in pixels, not a structured
PatientID / StudyInstanceUID.  So the render is staged into the review queue for
an operator to identify + approve, never auto-sent.  That reuses the whole
ingest/pending/approve pipeline already in the app.

Who names the objects: an N-CREATE may carry the Affected SOP Instance UID or
leave it to the printer (PS3.7 10.1.5.1.4), and most modalities leave it — so
the Film Session and Film Box UIDs are minted here whenever the request has
none, and handed back in the response. pynetdicom refuses a create that
returns no UID with a bare 0x0110 and says why only in its own logger, which is
how a print that failed at the very first step left nothing in our log. The
Image Box UIDs are always ours; they go back in the Film Box N-CREATE
response's Referenced Image Box Sequence.
"""

from __future__ import annotations

import io
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from typing import Callable, Optional

from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    BasicAnnotationBox,
    BasicColorImageBox,
    BasicColorPrintManagementMeta,
    BasicFilmBox,
    BasicFilmSession,
    BasicGrayscaleImageBox,
    BasicGrayscalePrintManagementMeta,
    PresentationLUT,
    PrintJob,
    PrinterConfigurationRetrieval,
    PrinterInstance,
    Verification,
)

from .connections import listener_handlers
from .logbuf import LogBuffer
from .netclaim import cap_per_host, claim, limit_listener

_LOG = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")

# The image-box "content" sequences (grayscale / colour variants).
_GRAYSCALE_IMAGE_SEQ = "BasicGrayscaleImageSequence"   # (2020,0110)
_COLOR_IMAGE_SEQ = "BasicColorImageSequence"           # (2020,0111)

# A comfortable film page in pixels (portrait, ~200 dpi A4-ish). Only used as a
# rendering canvas — the actual film size the modality asked for is cosmetic
# once we are producing a document.
_PAGE_W, _PAGE_H = 1654, 2339
_MARGIN = 32

# How many Basic Annotation Boxes we create per film box when a modality asks
# for annotations (via AnnotationDisplayFormatID). The count is printer-defined
# in DICOM print; we publish a generous fixed pool and simply capture whichever
# positions the SCU fills in.
_ANNOTATION_POOL = 6


def _safe(component: str, fallback: str) -> str:
    """Filename-safe form of *component*, or *fallback* when nothing survives.

    What gets passed in is a remote AE title — whatever the modality on the far
    end chose to call itself — and it goes straight into a filename, so this is
    the boundary that keeps a path separator out of one.
    """
    s = _UNSAFE.sub("_", str(component or "").strip()).strip("._")
    return (s or fallback)[:64]


def _peer_addr(event) -> str:
    try:
        addr = event.assoc.requestor.address
        return str(addr) if addr else "?"
    except Exception:
        return "?"


# --------------------------------------------------------------------- layout
# A printer's own limits. ImageDisplayFormat is a request field, and each cell
# used to mint a UID and a response item: 'STANDARD\\65535,65535' asked for 4e9.
MAX_CELLS_PER_FILM = 64
MAX_FILMS_PER_ASSOCIATION = 32
# Pixels one image box may claim, and how much of that claim the bytes actually
# sent must cover: Rows/Columns of 65535 with two bytes of PixelData used to be
# padded out to gigabytes before decoding.
MAX_IMAGE_PIXELS = 8192 * 8192
MIN_PIXEL_FILL = 0.5
# Below this many bytes of claimed geometry, padding is cheap and kept. It is
# small on purpose: every padded box is held until the film prints, so at 1 MB
# two bytes of PixelData bought a megabyte each, and a few thousand boxes on
# open associations were enough to run the appliance out of memory.
_PAD_FREELY_BYTES = 64 * 1024
# Decoded image bytes the boxes waiting to print may hold, per association and
# for the whole printer. A real print (a few dozen CT frames, or four
# mammograms) is tens of MB; past these the N-SET is refused with C605
# ("insufficient memory in printer") instead of growing until the system
# kills the process, and the storage and dashboard running in it with it.
MAX_IMAGE_BYTES_PER_ASSOCIATION = 512 * 1024 * 1024
MAX_IMAGE_BYTES_HELD = 1024 * 1024 * 1024


def _decoded_bytes(item) -> int:
    """What *item* will occupy once decoded (an 8-bit L or RGB image), worked
    out from its geometry alone so the budget is checked before decoding."""
    try:
        rows = max(0, int(getattr(item, "Rows", 0) or 0))
        cols = max(0, int(getattr(item, "Columns", 0) or 0))
        samples = int(getattr(item, "SamplesPerPixel", 1) or 1)
    except (TypeError, ValueError):
        return 0
    return rows * cols * (3 if samples >= 3 else 1)


def _cell_count(fmt: str) -> int:
    """How many image boxes *fmt* asks for, computed without building them."""
    parts = str(fmt or "").upper().split("\\")
    kind = parts[0].strip() if parts else ""
    spec = parts[1] if len(parts) > 1 else ""
    nums = []
    for tok in spec.split(","):
        tok = tok.strip()
        if tok.isdigit() and int(tok) > 0:
            nums.append(int(tok))
    if kind == "STANDARD" and "," in spec and len(nums) == 2:
        return nums[0] * nums[1]
    if kind in ("ROW", "COL", "COLUMN") and nums:
        return sum(nums)
    return 1


def _layout_cells(fmt: str) -> list[tuple[float, float, float, float]]:
    """Fractional (x, y, w, h) page rectangles, one per image box, for a DICOM
    Image Display Format.  Position N (1-based) uses cell N-1.  Handles the
    common STANDARD\\C,R plus ROW\\... and COL\\... ; anything else falls back to
    a single full-page cell."""
    parts = str(fmt or "").upper().split("\\")
    kind = parts[0].strip() if parts else ""
    spec = parts[1] if len(parts) > 1 else ""

    def _ints(s: str) -> list[int]:
        out = []
        for tok in s.split(","):
            tok = tok.strip()
            if tok.isdigit() and int(tok) > 0:
                out.append(int(tok))
        return out

    cells: list[tuple[float, float, float, float]] = []
    # STANDARD is columns first, then rows: STANDARD\2,3 is three rows of two.
    # Reading that pair the other way round transposes every multi-image film
    # and nothing fails — the sheet just comes out wrong.
    if kind == "STANDARD" and "," in spec:
        nums = _ints(spec)
        if len(nums) == 2:
            cols, rows = nums
            for r in range(rows):
                for c in range(cols):
                    cells.append((c / cols, r / rows, 1 / cols, 1 / rows))
            return cells
    # ROW and COL are not grids: each number is how many images that one row (or
    # column) holds, so ROW\2,3 is two rows, the first with two images and the
    # second with three. Rows may therefore differ in width, which is why the
    # cell width below divides by that row's own count and not by a global one.
    if kind == "ROW":
        rows_spec = _ints(spec)
        if rows_spec:
            nrows = len(rows_spec)
            for r, ncols in enumerate(rows_spec):
                for c in range(ncols):
                    cells.append((c / ncols, r / nrows, 1 / ncols, 1 / nrows))
            return cells
    if kind in ("COL", "COLUMN"):
        cols_spec = _ints(spec)
        if cols_spec:
            ncols = len(cols_spec)
            for c, nrows in enumerate(cols_spec):
                for r in range(nrows):
                    cells.append((c / ncols, r / nrows, 1 / ncols, 1 / nrows))
            return cells
    # Unknown / SLIDE / SUPERSLIDE / CUSTOM — one full-page image.
    # The length of this list is how many Image Boxes the SCU is handed back, so
    # a format we do not recognise still prints; it just prints one per sheet
    # rather than refusing the film box and failing the print.
    return [(0.0, 0.0, 1.0, 1.0)]


# --------------------------------------------------------------- image decode
def _describe_item(item) -> str:
    """The geometry an image box claimed, for a log line about why it failed."""
    def g(name):
        return getattr(item, name, None)
    size = len(bytes(g("PixelData") or b""))
    return (f"{g('Rows') or '?'}x{g('Columns') or '?'}, {g('SamplesPerPixel') or 1} sample(s), "
            f"{g('BitsAllocated') or '?'}-bit, {g('PhotometricInterpretation') or 'no photometric'}, "
            f"{size} bytes of pixels")


def _image_from_item(item):
    """A PIL image (mode 'L' or 'RGB') from a Basic Grayscale/Color Image
    Sequence item, or None if it can't be decoded."""
    from PIL import Image, ImageOps

    try:
        rows = int(getattr(item, "Rows", 0))
        cols = int(getattr(item, "Columns", 0))
        pixel = bytes(getattr(item, "PixelData", b"") or b"")
        if rows <= 0 or cols <= 0 or not pixel:
            return None
        samples = int(getattr(item, "SamplesPerPixel", 1) or 1)
        if rows * cols > MAX_IMAGE_PIXELS:
            return None
        claimed = rows * cols * (3 if samples >= 3 else 1) * \
            (2 if int(getattr(item, "BitsAllocated", 8) or 8) > 8 and samples < 3 else 1)
        if claimed > _PAD_FREELY_BYTES and len(pixel) < claimed * MIN_PIXEL_FILL:
            # Far shorter than its own (large) geometry: a decompression bomb,
            # not a truncated image worth padding. Small boxes are still padded,
            # so a short fragment renders partly blank rather than not at all.
            return None
        bits = int(getattr(item, "BitsAllocated", 8) or 8)
        stored = int(getattr(item, "BitsStored", bits) or bits)
        photometric = str(getattr(item, "PhotometricInterpretation", "") or "").upper()

        # Every branch below pads or truncates the buffer to exactly the length
        # the geometry implies. A short fragment then renders, part of it blank,
        # instead of making Image.frombytes raise into the catch below and
        # costing that picture altogether — a truncated image box is still an
        # image the operator can read most of.
        if samples >= 3:
            need = rows * cols * 3
            pixel = (pixel + b"\x00" * need)[:need]
            planar = int(getattr(item, "PlanarConfiguration", 0) or 0)
            if planar == 1:
                # RRR…GGG…BBB → interleave into RGBRGB… so PIL reads it right
                n = rows * cols
                inter = bytearray(3 * n)
                inter[0::3], inter[1::3], inter[2::3] = pixel[:n], pixel[n:2 * n], pixel[2 * n:3 * n]
                pixel = bytes(inter)
            im = Image.frombytes("RGB", (cols, rows), pixel)
            return im

        # single-sample (grayscale)
        if bits > 8:
            # Scale the *used* range (BitsStored) down to 8 bits — a plain
            # ">>8" would render 10/12-bit film data almost black.
            need = rows * cols * 2
            pixel = (pixel + b"\x00" * need)[:need]
            shift = max(0, stored - 8)
            # In C, not a Python loop per pixel: "I;16" is little-endian, as
            # DICOM print is, and converting to L clamps exactly as min(255, v)
            # did.
            im16 = Image.frombytes("I;16", (cols, rows), pixel)
            scale = 1.0 / (1 << shift)
            im = im16.point(lambda v: v * scale).convert("L")
        else:
            need = rows * cols
            pixel = (pixel + b"\x00" * need)[:need]
            im = Image.frombytes("L", (cols, rows), pixel)
        if photometric == "MONOCHROME1":          # 0 = white -> invert for display
            im = ImageOps.invert(im)
        return im
    except Exception:
        # An image box we cannot decode is dropped, never fatal: the caller
        # stores nothing for that box and the rest of the sheet still prints.
        # Letting the exception out would fail the N-SET and take a film the
        # operator can still read down with it.
        return None


# ---------------------------------------------------------- association state
class _FilmBox:
    """One film sheet being built: the layout the SCU asked for, the Image Box
    UIDs we minted for it, and whatever it has N-SET into them so far.

    The UIDs are generated in the constructor because the SCU cannot fill a
    sheet until it has them — they go straight back in the Film Box N-CREATE
    response, and until that reply lands there is nothing for it to address.
    """

    __slots__ = ("uid", "fmt", "orientation", "cells", "box_uids", "images",
                 "sizes", "is_color", "anno_uids", "annotations")

    def __init__(self, uid: str, fmt: str, orientation: str, is_color: bool):
        self.uid = uid
        self.fmt = fmt
        self.orientation = orientation
        self.is_color = is_color
        self.cells = _layout_cells(fmt)
        # one image-box UID per layout cell
        self.box_uids = [uid_gen() for _ in range(max(1, len(self.cells)))]
        # box_uid -> (cell index, PIL image). The cell is fixed when the image
        # arrives, so a box left empty (or one that failed to decode) stays a
        # blank cell instead of the later images sliding up into it.
        self.images: dict[str, tuple[int, object]] = {}
        self.sizes: dict[str, int] = {}                   # box_uid -> decoded bytes counted
        self.anno_uids: list[str] = []                    # allocated annotation-box UIDs
        self.annotations: dict[str, tuple[int, str]] = {} # anno_uid -> (position, text)

    def annotation_lines(self) -> list[str]:
        """Captured annotation text strings, ordered by AnnotationPosition."""
        return [t for _p, t in sorted(self.annotations.values(), key=lambda x: x[0]) if t]

    def cell_for(self, box_uid: str, position: int) -> int:
        """The layout cell an image box fills. ImageBoxPosition says it when it
        names a real cell; otherwise the box's own place in the Referenced Image
        Box Sequence we handed out, which is the same cell for a conformant SCU."""
        if 1 <= position <= len(self.cells):
            return position - 1
        try:
            return self.box_uids.index(box_uid)
        except ValueError:
            return len(self.images)

    def held_bytes(self) -> int:
        return sum(self.sizes.values())


# Print attributes a (non-conformant but common) modality may carry that let us
# pre-fill identity instead of leaving the operator a blank pending form.
_IDENTITY_TAGS = {
    "PatientName": "patient_name",
    "PatientID": "patient_id",
    "StudyInstanceUID": "study_uid",
    "StudyDescription": "study_desc",
    "StudyDate": "study_date",
    "AccessionNumber": "accession",
}


def _scrape_identity(ds, into: dict) -> None:
    """Copy any present identity attributes from a print dataset into *into*
    (best-effort — most print jobs carry none, so this is usually a no-op)."""
    if ds is None:
        return
    for tag, key in _IDENTITY_TAGS.items():
        val = getattr(ds, tag, None)
        if not val:
            continue
        sval = str(val).strip()
        # Hints from a print request are untrusted: a value that is not valid
        # for its VR is dropped here, so a fresh one is minted downstream rather
        # than an invalid Study Instance UID being built into the instance.
        if tag == "StudyInstanceUID":
            from .scp import valid_uid
            if not valid_uid(sval):
                continue
        elif tag == "StudyDate":
            if not (len(sval) == 8 and sval.isdigit()):
                continue
        elif len(sval) > 64:
            continue
        into[key] = sval
        if tag == "PatientName":
            from .history import _fmt_name
            into["patient"] = _fmt_name(val)


class _Job:
    """Everything a single association is building up."""

    def __init__(self):
        self.session_label = ""
        self.identity_hints: dict = {}                 # scraped Patient/Study fields (usually empty)
        self.film_boxes: dict[str, _FilmBox] = {}      # film-box uid -> _FilmBox
        self.box_to_film: dict[str, str] = {}          # image-box uid -> film-box uid
        self.anno_to_film: dict[str, str] = {}         # annotation-box uid -> film-box uid
        self.last_film: str = ""                       # most-recent film box (lenient annotation fallback)
        self.print_jobs: set = set()                   # print-job UIDs we handed back

    def film_of_anno(self, anno_uid: str) -> Optional[str]:
        """Film box an annotation box belongs to; fall back to the latest film
        box for SCUs that N-SET an annotation UID we didn't pre-reference."""
        return self.anno_to_film.get(anno_uid) or (self.last_film or None)


def uid_gen() -> str:
    from pydicom.uid import generate_uid
    return generate_uid()


class _PynetdicomBridge(logging.Handler):
    """Copies pynetdicom's own errors for this printer's connections into the
    app log.

    Some failures never reach a handler of ours: pynetdicom answers them itself
    (an N-CREATE it considers incomplete, a reply it cannot encode, an
    exception raised inside one of our handlers) and explains only in its
    logger, which the dashboard does not show. Its association threads carry
    the AE that accepted them, which is how a record is matched to this
    printer and not to the receiver or the worklist running beside it.
    """

    # pynetdicom reports one failure as a burst of records on the association
    # thread — "Exception in handler bound to ..." and then the exception itself
    # — so records from one thread this close together are one failure: every
    # line is logged, only the first is counted.
    _BURST = 0.25

    def __init__(self, ae, scp: "PrintSCP"):
        super().__init__(level=logging.ERROR)
        self._ae = ae
        self._scp = scp
        self._last: dict[int, float] = {}       # thread ident -> last counted record

    def emit(self, record: logging.LogRecord) -> None:
        try:
            thread = threading.current_thread()
            if getattr(thread, "ae", None) is not self._ae:
                return
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                msg = f"{msg}: {type(exc).__name__}: {exc}"
            now = time.monotonic()
            prev = self._last.get(thread.ident)
            fresh = prev is None or now - prev > self._BURST
            if fresh:
                if len(self._last) > 256:       # association threads come and go
                    self._last.clear()
                self._last[thread.ident] = now
            self._scp._problem(f"Print: {msg}", level="error", count=fresh)
        except Exception:
            pass


class PrintSCP:
    """The listening printer, and the state machine behind it.

    A print conversation is always the same four moves: N-CREATE a Film Session
    (a label and, on generous modalities, some patient attributes), N-CREATE one
    Film Box per sheet (which is where the layout is decided and where we hand
    back the Image Box UIDs), N-SET a bitmap into each of those boxes, then
    N-ACTION to print. Only the last of those produces anything.

    ``on_output(payload, kind, identity, filename)`` is the sole way a rendered
    film leaves this class. *kind* is "pdf" or "image"; *identity* is a bag of
    hints scraped off the print attributes, never trusted facts, which is why
    the sink is the pending-review queue rather than storage.

    ``layout`` chooses the rendering: "pdf" emits one document with a page per
    sheet, "image" emits one PNG per sheet. Any other value is read as "pdf".
    """

    def __init__(
        self,
        aet: str,
        bind: str,
        port: int,
        log: LogBuffer,
        on_output: Callable[[bytes, str, dict, str], None],
        color: bool = False,
        layout: str = "pdf",
        allowed_aets: Optional[list[str]] = None,
        tls: bool = False,
        tls_cert: str = "",
        tls_key: str = "",
        tls_ca: str = "",
        journal=None,
        max_associations: Optional[int] = None,
        max_per_host: Optional[int] = None,
    ):
        self.aet = aet
        # connections.ConnectionJournal, or None outside PacsServer.
        self.journal = journal
        self.max_associations = max_associations
        self.max_per_host = max_per_host
        if isinstance(allowed_aets, str):
            # A bare string used to be iterated character by character, so
            # "CT1" became an allow-list of 'C', 'T' and '1'.
            raise ValueError("allowed_aets must be a list of AE titles, not a string")
        self.bind = bind
        self.port = port
        self.log = log
        self.on_output = on_output
        self.color = bool(color)
        self.layout = "image" if str(layout).lower() in ("image", "secondary_capture", "sc") else "pdf"
        self.allowed_aets = [a for a in (allowed_aets or []) if str(a).strip()]
        self.tls = tls
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.tls_ca = tls_ca
        self._server = None
        self._bridge: Optional[logging.Handler] = None
        self._lock = threading.Lock()
        self._jobs: dict[int, _Job] = {}
        self.printed_count = 0
        self.error_count = 0
        self.last_problem: Optional[dict] = None     # {"message", "at"} for the card
        self.last_print: Optional[dict] = None       # {"films", "source", "at"}

    # ---- per-association state --------------------------------------------
    def _job(self, event) -> _Job:
        """State for the calling association, created on first use.

        Nothing a print SCU builds outlives its association: a Film Session, the
        Film Boxes hanging off it and the bitmaps inside those are only
        addressable by UIDs handed out in this one conversation, so the whole
        tree is dropped when it releases or aborts (``_handle_close``).
        """
        key = id(event.assoc)
        with self._lock:
            job = self._jobs.get(key)
            if job is None:
                job = _Job()
                self._jobs[key] = job
            return job

    def _reserve(self, job: _Job, fb: _FilmBox, box_uid: str, nbytes: int) -> bool:
        """Count *nbytes* of decoded image against the association's and the
        printer's budgets for this box, replacing what the box held before, or
        say no if either would be exceeded. Done under the lock and before the
        decode, so associations N-SETting at once cannot all slip past it."""
        with self._lock:
            old = fb.sizes.get(box_uid, 0)
            mine = sum(f.held_bytes() for f in job.film_boxes.values()) - old + nbytes
            everyone = sum(f.held_bytes() for j in self._jobs.values()
                           for f in j.film_boxes.values()) - old + nbytes
            if mine > MAX_IMAGE_BYTES_PER_ASSOCIATION or everyone > MAX_IMAGE_BYTES_HELD:
                return False
            fb.sizes[box_uid] = nbytes
            return True

    def _drop_job(self, event) -> None:
        with self._lock:
            self._jobs.pop(id(event.assoc), None)

    def _problem(self, message: str, level: str = "warn", count: bool = True) -> None:
        """Log a print problem and keep it as the card's "last problem".

        The modality only ever shows its user a status code, so the dashboard
        card is where the reason has to be readable — and it has to count:
        a print turned away at the door is as much a failed print as one that
        could not be rendered, and an Errors counter stuck at 0 beside a
        modality reporting failures says the opposite of what happened.
        """
        getattr(self.log, level)(message, kind="print")
        with self._lock:
            if count:
                self.error_count += 1
            self.last_problem = {"message": message, "at": time.time()}

    # ---- DIMSE handlers ----------------------------------------------------
    def _handle_echo(self, event) -> int:
        who = event.assoc.requestor.ae_title
        self.log.info(f"C-ECHO from {who} @ {_peer_addr(event)}", kind="print")
        return 0x0000

    def _handle_n_get(self, event):
        """Status query — a healthy printer, or a finished print job."""
        from pydicom.dataset import Dataset
        req = event.request
        sop_class = str(getattr(req, "RequestedSOPClassUID", "") or "")
        ds = Dataset()
        if sop_class == PrintJob:
            # SCUs that poll the job they were handed back: report it's done.
            ds.ExecutionStatus = "DONE"
            ds.ExecutionStatusInfo = "NORMAL"
            ds.PrintJobID = str(getattr(req, "RequestedSOPInstanceUID", "") or "")[:16]
            ds.PrinterName = self.aet
        elif sop_class == PrinterConfigurationRetrieval:
            # Asked before printing by modalities that size their films to the
            # printer. The bit depths are what the renderer actually keeps.
            cfg = Dataset()
            cfg.SOPClassesSupported = [BasicGrayscalePrintManagementMeta] + (
                [BasicColorPrintManagementMeta] if self.color else []) + [
                BasicAnnotationBox, PrintJob, PresentationLUT]
            cfg.MemoryBitDepth = 16
            cfg.PrintingBitDepth = 8
            ds.PrinterConfigurationSequence = [cfg]
        else:
            ds.PrinterStatus = "NORMAL"
            ds.PrinterStatusInfo = "NORMAL"
            ds.PrinterName = self.aet
            ds.Manufacturer = "Carino"
            ds.ManufacturerModelName = "Carino DICOM Print"
        return 0x0000, ds

    def _handle_n_create(self, event):
        """Create a Film Session or Film Box.  For a Film Box we also allocate
        its Image Boxes and return their UIDs so the SCU can N-SET them."""
        from pydicom.dataset import Dataset
        req = event.request
        sop_class = str(getattr(req, "AffectedSOPClassUID", "") or "")
        job = self._job(event)
        try:
            attrs = event.attribute_list
        except Exception:
            attrs = Dataset()

        # The UID of the object being created: the SCU's if it sent one,
        # otherwise ours. A minted one has to travel back in the response, or
        # pynetdicom fails the create (see the module docstring).
        given = str(getattr(req, "AffectedSOPInstanceUID", "") or "")
        new_uid = given or uid_gen()

        def _reply(ds):
            if not given:
                ds.AffectedSOPInstanceUID = new_uid
            return 0x0000, ds

        if sop_class == BasicFilmSession:
            job.session_label = str(getattr(attrs, "FilmSessionLabel", "") or "")
            # A new session is a new patient as far as anyone knows: the
            # previous session's hints must not label this one's film.
            job.identity_hints = {}
            _scrape_identity(attrs, job.identity_hints)
            # The label stays on the job (it titles the pending item) but not in
            # the log: modalities commonly put the patient's name in it, and the
            # log is readable by profiles that may not see names.
            self.log.info(
                f"Print session from {event.assoc.requestor.ae_title} @ {_peer_addr(event)}",
                kind="print")
            return _reply(Dataset())

        if sop_class == BasicFilmBox:
            film_uid = new_uid
            fmt = str(getattr(attrs, "ImageDisplayFormat", "") or "STANDARD\\1,1")
            cells = _cell_count(fmt)
            if cells > MAX_CELLS_PER_FILM:
                self._problem(f"Print from {event.assoc.requestor.ae_title}: film box format "
                              f"{fmt[:32]} asks for {cells} images (limit {MAX_CELLS_PER_FILM}); refused")
                return 0x0106, Dataset()   # invalid attribute value
            if len(job.film_boxes) >= MAX_FILMS_PER_ASSOCIATION:
                self._problem(f"Print from {event.assoc.requestor.ae_title}: more than "
                              f"{MAX_FILMS_PER_ASSOCIATION} unprinted film boxes on one "
                              f"association; refused")
                return 0xC605, Dataset()   # insufficient memory in printer
            orientation = str(getattr(attrs, "FilmOrientation", "") or "PORTRAIT")
            _scrape_identity(attrs, job.identity_hints)
            # Colour or grayscale is decided by which meta context this arrived
            # on, so the Referenced Image Box class we hand back is the matching
            # one even when the printer advertises both.
            try:
                is_color = str(event.context.abstract_syntax) == BasicColorPrintManagementMeta
            except Exception:
                is_color = False
            fb = _FilmBox(film_uid, fmt, orientation, is_color)
            box_cls = BasicColorImageBox if is_color else BasicGrayscaleImageBox
            seq = []
            for buid in fb.box_uids:
                job.box_to_film[buid] = film_uid
                item = Dataset()
                item.ReferencedSOPClassUID = box_cls
                item.ReferencedSOPInstanceUID = buid
                seq.append(item)
            # Under the lock: _reserve sums every association's film boxes, and
            # a dict growing under another thread's loop makes that loop raise.
            with self._lock:
                job.film_boxes[film_uid] = fb
            job.last_film = film_uid
            resp = Dataset()
            resp.ImageDisplayFormat = fmt
            resp.ReferencedImageBoxSequence = seq
            # If the modality wants text annotations printed, allocate a pool of
            # Basic Annotation Boxes and hand back their UIDs for it to N-SET.
            if getattr(attrs, "AnnotationDisplayFormatID", None):
                anno_seq = []
                for _ in range(_ANNOTATION_POOL):
                    auid = uid_gen()
                    fb.anno_uids.append(auid)
                    job.anno_to_film[auid] = film_uid
                    a = Dataset()
                    a.ReferencedSOPClassUID = BasicAnnotationBox
                    a.ReferencedSOPInstanceUID = auid
                    anno_seq.append(a)
                resp.ReferencedBasicAnnotationBoxSequence = anno_seq
            self.log.info(
                f"Film box {fmt} ({len(fb.box_uids)} image(s)"
                f"{', +annotations' if fb.anno_uids else ''}) from "
                f"{event.assoc.requestor.ae_title}", kind="print")
            return _reply(resp)

        # Presentation LUT / other creatable objects — acknowledge without
        # state. A Presentation LUT only shapes the density curve of a real
        # film; a captured document has none, so it is accepted and ignored.
        return _reply(Dataset())

    def _handle_n_set(self, event):
        """Populate an Image Box (the bitmap for film) or an Annotation Box
        (a text string to caption the film) with what the modality sends."""
        from pydicom.dataset import Dataset
        req = event.request
        box_uid = str(getattr(req, "RequestedSOPInstanceUID", "") or "")
        sop_class = str(getattr(req, "RequestedSOPClassUID", "") or "")
        try:
            mods = event.modification_list
        except Exception:
            mods = Dataset()

        job = self._job(event)

        # Annotation box — a text string to print on the film. Matched on the
        # UID as well as the SOP class, so a box we allocated is recognised
        # whichever presentation context the SCU chose to N-SET it on.
        if sop_class == BasicAnnotationBox or box_uid in job.anno_to_film:
            film_uid = job.film_of_anno(box_uid)
            if film_uid and film_uid in job.film_boxes:
                text = str(getattr(mods, "TextString", "") or "").strip()
                position = int(getattr(mods, "AnnotationPosition", 0) or 0)
                if text:
                    fb = job.film_boxes[film_uid]
                    fb.annotations[box_uid] = (position or (len(fb.annotations) + 1), text)
            return 0x0000, Dataset()

        # Film Session / Film Box / Presentation LUT — a modality may change
        # copies, priority or the label after creating them. None of it shapes
        # a captured document except the label and identity, which are kept.
        if sop_class not in (BasicGrayscaleImageBox, BasicColorImageBox) \
                and box_uid not in job.box_to_film:
            if sop_class == BasicFilmSession:
                label = str(getattr(mods, "FilmSessionLabel", "") or "")
                if label:
                    job.session_label = label
                _scrape_identity(mods, job.identity_hints)
            return 0x0000, Dataset()

        # Image box — the bitmap the modality wants on film.
        film_uid = job.box_to_film.get(box_uid)
        if not (film_uid and film_uid in job.film_boxes):
            # Answering success here would let the modality believe the image
            # went onto film, and the print would end as "no image data" with
            # nothing to say which step lost it.
            self._problem(
                f"Print: {event.assoc.requestor.ae_title} sent an image for a box this "
                f"printer never handed out ({box_uid or 'no UID'}); refused")
            return 0x0112, Dataset()   # no such SOP instance
        fb = job.film_boxes[film_uid]
        # Positions are 1-based in DICOM, so a zero or absent one is
        # "unstated", not "the first cell"; such a box goes in the cell its UID
        # was handed out for (_FilmBox.cell_for).
        position = int(getattr(mods, "ImageBoxPosition", 0) or 0)
        seq = getattr(mods, _GRAYSCALE_IMAGE_SEQ, None) or getattr(mods, _COLOR_IMAGE_SEQ, None)
        item = seq[0] if seq else None
        if item is not None:
            try:
                too_big = int(getattr(item, "Rows", 0) or 0) * int(getattr(item, "Columns", 0) or 0) \
                    > MAX_IMAGE_PIXELS
            except (TypeError, ValueError):
                too_big = False
            if too_big:
                self._problem(f"Print: image {position or '?'} from {event.assoc.requestor.ae_title} "
                              f"claims {_describe_item(item)} — larger than this printer accepts")
                return 0xC603, Dataset()   # image size larger than image box size
            if not self._reserve(job, fb, box_uid, _decoded_bytes(item)):
                self._problem(f"Print: image {position or '?'} from {event.assoc.requestor.ae_title} "
                              f"({_describe_item(item)}) refused: the films waiting to print "
                              f"already hold as much image data as this printer keeps")
                return 0xC605, Dataset()   # insufficient memory in printer
            img = _image_from_item(item)
            if img is not None:
                fb.images[box_uid] = (fb.cell_for(box_uid, position), img)
            else:
                # Drop whatever this box held before too: the warning below
                # says the cell is blank, so it must be.
                with self._lock:
                    fb.sizes.pop(box_uid, None)
                fb.images.pop(box_uid, None)
                # Not fatal (the rest of the sheet still prints), but said, so a
                # film that comes out with a hole in it has a line explaining it.
                self._problem(
                    f"Print: could not read image {position or '?'} from "
                    f"{event.assoc.requestor.ae_title} ({_describe_item(item)}); "
                    f"it is left blank on the film")
        # Echo back the modified attributes (SCUs may re-read them).
        return 0x0000, Dataset()

    def _handle_n_action(self, event):
        """The print trigger — render the referenced film box(es) to a PDF.
        (Under the "image" layout it is one PNG per sheet instead.)

        Aimed at a Film Box, this prints that one sheet; aimed at anything else
        — normally the Film Session — it prints every sheet built so far on this
        association. Sheets with no image data are dropped rather than emitted
        as blank pages, and a request that leaves nothing at all to print
        returns 0xB603 instead of an error, because the SCU must be able to
        carry on and print a real film on the same association afterwards
        (test_print.py::test_empty_job_survives pins that down).

        What was printed is then forgotten, so a second N-ACTION on the same
        association starts from empty instead of reprinting the sheet.
        """
        from pydicom.dataset import Dataset
        req = event.request
        sop_class = str(getattr(req, "RequestedSOPClassUID", "") or "")
        target = str(getattr(req, "RequestedSOPInstanceUID", "") or "")
        job = self._job(event)

        if sop_class == BasicFilmBox:
            films = [job.film_boxes[target]] if target in job.film_boxes else []
        else:  # Film Session (print the whole session) or anything else
            films = list(job.film_boxes.values())

        who = event.assoc.requestor.ae_title
        asked = len(films)
        films = [f for f in films if f.images]
        if not films:
            # Say which of the three ways this happens, because each has a
            # different fix on the modality's side.
            if sop_class == BasicFilmBox and target not in job.film_boxes:
                why = f"the film it named ({target or 'no UID'}) was never created here"
            elif not asked:
                why = "no film was created first"
            else:
                why = f"{asked} film(s) were created but no image was sent into them"
            self._problem(f"Print from {who}: nothing to print — {why}")
            # The Film Session codes for a Film Session N-ACTION, the Film Box
            # one for a Film Box (PS3.4 H.4): B602 = film boxes without image
            # boxes, C600 = no film boxes at all. Still non-fatal for B6xx, so
            # the SCU can go on and print a real film on this association.
            if sop_class == BasicFilmBox:
                return 0xB603, Dataset()
            return (0xB602 if asked else 0xC600), Dataset()

        identity = {
            "source": f"{who} @ {_peer_addr(event)}",
            "series_desc": "Printed film",
        }
        # Scraped Patient/Study fields (if the modality sent any) win over the
        # generic label fallback; captured annotation text is the next-best hint.
        identity.update({k: v for k, v in job.identity_hints.items() if v})
        anno = [ln for fb in films for ln in fb.annotation_lines()]
        study_desc = job.session_label or (anno[0] if anno else "") or "Printed film"
        identity.setdefault("study_desc", study_desc)
        try:
            stamp = uuid.uuid4().hex[:8]
            if self.layout == "image":
                # One Secondary-Capture image per film sheet.
                for i, fb in enumerate(films, start=1):
                    png = _render_png(fb)
                    suffix = f"-{i}" if len(films) > 1 else ""
                    name = f"Print-{_safe(who, 'FILM')}-{stamp}{suffix}.png"
                    self.on_output(png, "image", identity, name)
            else:
                # One (possibly multi-page) PDF document for the whole print.
                pdf_bytes = _render_pdf(films)
                name = f"Print-{_safe(who, 'FILM')}-{stamp}.pdf"
                self.on_output(pdf_bytes, "pdf", identity, name)
            with self._lock:
                self.printed_count += 1
                self.last_print = {"films": len(films), "source": identity["source"],
                                   "at": time.time()}
            self.log.info(f"Captured print job from {who} → {len(films)} film(s) queued for review",
                          kind="print", path=name)
        except Exception as exc:
            self._problem(f"Failed to render or queue the print job from {who}: "
                          f"{type(exc).__name__}: {exc}", level="error")
            _LOG.exception("print job from %s failed", who)
            return 0x0110, Dataset()   # processing failure

        # Clear the printed film boxes so a re-print in the same association is
        # clean, and hand back a Print Job reference (SCUs may N-GET its status).
        pj_uid = uid_gen()
        job.print_jobs.add(pj_uid)
        for f in films:
            with self._lock:       # see N-CREATE: _reserve reads these dicts
                job.film_boxes.pop(f.uid, None)
            for buid, fuid in list(job.box_to_film.items()):
                if fuid == f.uid:
                    job.box_to_film.pop(buid, None)
            for auid, fuid in list(job.anno_to_film.items()):
                if fuid == f.uid:
                    job.anno_to_film.pop(auid, None)
            if job.last_film == f.uid:
                job.last_film = ""
        reply = Dataset()
        pj = Dataset()
        pj.ReferencedSOPClassUID = PrintJob
        pj.ReferencedSOPInstanceUID = pj_uid
        reply.ReferencedPrintJobSequence = [pj]
        return 0x0000, reply

    def _handle_n_delete(self, event) -> int:
        """Discard a Film Box the SCU says it is finished with.

        N-DELETE of a Film Session lands here too and is a no-op: a session
        holds nothing but a label and some identity hints, and both of those die
        with the association anyway.
        """
        req = event.request
        target = str(getattr(req, "RequestedSOPInstanceUID", "") or "")
        job = self._job(event)
        if target and target not in job.film_boxes and not job.film_boxes.get(target):
            sop_class = str(getattr(req, "RequestedSOPClassUID", "") or "")
            if sop_class == BasicFilmSession:
                job.identity_hints = {}
                job.session_label = ""
        with self._lock:           # see N-CREATE: _reserve reads these dicts
            job.film_boxes.pop(target, None)
        for buid, fuid in list(job.box_to_film.items()):
            if fuid == target:
                job.box_to_film.pop(buid, None)
        for auid, fuid in list(job.anno_to_film.items()):
            if fuid == target:
                job.anno_to_film.pop(auid, None)
        if job.last_film == target:
            job.last_film = ""
        return 0x0000

    def _handle_close(self, event) -> None:
        self._drop_job(event)

    def _handle_accepted(self, event) -> None:
        """Name every service the modality asked for and did not get.

        The association still opens, so nothing failed yet — but a modality
        that needs one of these (colour print on a grayscale-only printer is
        the usual one) gives up a step later with an error of its own, and this
        line is the only place the reason is visible from this side.
        """
        try:
            refused = event.assoc.rejected_contexts
        except Exception:
            return
        if not refused:
            return
        from pydicom.uid import UID
        # A context is per (abstract syntax, transfer syntaxes) proposal, and a
        # modality may propose one class several times; only a class with NO
        # accepted context is actually missing.
        try:
            got = {str(cx.abstract_syntax) for cx in event.assoc.accepted_contexts}
        except Exception:
            got = set()
        missing = {str(cx.abstract_syntax) for cx in refused} - got
        if not missing:
            return
        who = f"{event.assoc.requestor.ae_title} @ {_peer_addr(event)}"
        if missing == {BasicColorPrintManagementMeta} \
                and BasicGrayscalePrintManagementMeta in got:
            # Proposed colour and grayscale both and got grayscale: it prints,
            # in grayscale. Worth a line, not a problem on the card.
            self.log.info(f"Print: {who} offered colour too; printing in grayscale "
                          f"(colour printing is off in the print receiver settings)",
                          kind="print")
            return
        names = sorted(UID(a).name for a in missing)
        hint = ""
        if BasicColorPrintManagementMeta in missing:
            hint = " — turn on colour printing in the print receiver settings if it needs colour"
        # Not counted as an error: the association is up, and the modality may
        # still manage with what it got.
        self._problem(
            f"Print: {who} asked for {', '.join(names)}, which this printer does not "
            f"offer{hint}", count=False)

    def _handle_rejected(self, event) -> None:
        """Say why a modality was turned away, which pynetdicom does not."""
        from .assocwords import caller_of, listener_refusal
        who, addr = caller_of(event)
        why = listener_refusal(event, self.allowed_aets)
        self._problem(f"Print: refused {who or 'a modality'} @ {addr} — {why}")

    # ---- lifecycle ---------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self) -> None:
        if self.running:
            return
        ae = AE(ae_title=self.aet)
        limit_listener(ae, self.max_associations)
        ae.add_supported_context(BasicGrayscalePrintManagementMeta)
        if self.color:
            ae.add_supported_context(BasicColorPrintManagementMeta)
        # Annotation Box + Print Job are separate SOP classes some modalities
        # negotiate alongside the print meta (text overlays, job-status polling).
        ae.add_supported_context(BasicAnnotationBox)
        ae.add_supported_context(PrintJob)
        # Many modalities propose a Presentation LUT with every print and some
        # will not print without one; it costs nothing to accept and ignore.
        ae.add_supported_context(PresentationLUT)
        ae.add_supported_context(PrinterConfigurationRetrieval)
        ae.add_supported_context(Verification)
        if self.allowed_aets:
            ae.require_calling_aet = list(self.allowed_aets)
        handlers = [
            (evt.EVT_C_ECHO, self._handle_echo),
            (evt.EVT_N_CREATE, self._handle_n_create),
            (evt.EVT_N_SET, self._handle_n_set),
            (evt.EVT_N_ACTION, self._handle_n_action),
            (evt.EVT_N_GET, self._handle_n_get),
            (evt.EVT_N_DELETE, self._handle_n_delete),
            (evt.EVT_RELEASED, self._handle_close),
            (evt.EVT_ABORTED, self._handle_close),
            (evt.EVT_ACCEPTED, self._handle_accepted),
            (evt.EVT_REJECTED, self._handle_rejected),
        ]
        handlers += listener_handlers(self.journal, "printer", self.aet, self.port, bool(self.tls))
        ssl_context = None
        if self.tls:
            from .tlsutil import server_context
            ssl_context = server_context(self.tls_cert, self.tls_key, self.tls_ca)
        # Nothing else may already hold this port. On Windows a plain bind
        # would silently join an existing listener instead of refusing it;
        # netclaim explains why that costs images.
        claim(self.bind, self.port)
        self._server = ae.start_server(
            (self.bind, self.port), block=False, evt_handlers=handlers, ssl_context=ssl_context
        )
        cap_per_host(self._server, self.max_per_host, log=self.log, label="Print")
        self._bridge = _PynetdicomBridge(ae, self)
        logging.getLogger("pynetdicom").addHandler(self._bridge)
        allow = ", ".join(self.allowed_aets) if self.allowed_aets else "any"
        proto = "DICOM-TLS" + (" (mutual)" if self.tls and self.tls_ca else "") if self.tls else "plain DICOM"
        mode = "grayscale+color" if self.color else "grayscale"
        out = "→ Secondary Capture" if self.layout == "image" else "→ PDF"
        self.log.info(
            f"Print receiver listening on {self.bind}:{self.port} as {self.aet} "
            f"[{proto}, {mode} {out}] (accept: {allow})",
            kind="print",
        )

    def stop(self) -> None:
        if not self.running:
            return
        try:
            self._server.shutdown()
        finally:
            self._server = None
            if self._bridge is not None:
                logging.getLogger("pynetdicom").removeHandler(self._bridge)
                self._bridge = None
            with self._lock:
                self._jobs.clear()
            self.log.info("Print receiver stopped", kind="print")


# ------------------------------------------------------------------ rendering
def _render_page(fb) -> "object":
    """Composite one film box's image boxes onto a single white page (PIL RGB),
    laid out per its Image Display Format, with any captured annotation text
    printed as a caption band at the foot of the page."""
    from PIL import Image

    landscape = str(fb.orientation).upper().startswith("LAND")
    pw, ph = (_PAGE_H, _PAGE_W) if landscape else (_PAGE_W, _PAGE_H)
    canvas = Image.new("RGB", (pw, ph), "white")

    lines = fb.annotation_lines()
    cap_h = min(len(lines) * 34 + 20, ph // 4) if lines else 0
    content_h = ph - cap_h            # reserve the foot for the caption band

    # Cell fractions are applied to content_h rather than the full page height,
    # so a bottom-row image shrinks to make room for the caption band instead of
    # being printed over by it. Horizontal fractions still use the full width.
    # Each image goes in the cell its box stands for, not the next free one:
    # an empty box is a blank cell on the original print too.
    placed = sorted(fb.images.values(), key=lambda t: t[0])
    cells = fb.cells or [(0.0, 0.0, 1.0, 1.0)]
    for cell, img in placed:
        cx, cy, cwf, chf = cells[cell] if 0 <= cell < len(cells) else cells[-1]
        cell_w = int(pw * cwf) - 2 * _MARGIN
        cell_h = int(content_h * chf) - 2 * _MARGIN
        if cell_w <= 0 or cell_h <= 0:
            continue
        fitted = img.convert("RGB").copy()
        fitted.thumbnail((cell_w, cell_h), Image.LANCZOS)
        ox = int(pw * cx) + _MARGIN + (cell_w - fitted.width) // 2
        oy = int(content_h * cy) + _MARGIN + (cell_h - fitted.height) // 2
        canvas.paste(fitted, (ox, oy))

    if lines:
        _draw_caption(canvas, lines, content_h, pw, ph)
    return canvas


def _draw_caption(canvas, lines: list, top: int, pw: int, ph: int) -> None:
    """Draw annotation strings in the reserved foot band of the page."""
    from PIL import ImageDraw, ImageFont
    try:
        font = ImageFont.load_default(size=26)      # Pillow ≥10.1 sizes the builtin
    except TypeError:
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(canvas)
    draw.line([(_MARGIN, top + 4), (pw - _MARGIN, top + 4)], fill=(140, 140, 140), width=1)
    y = top + 12
    for line in lines:
        draw.text((_MARGIN, y), line, fill=(0, 0, 0), font=font)
        y += 34
        if y > ph - 20:
            break


def _render_pdf(films: list) -> bytes:
    """A (possibly multi-page) PDF — one page per film box — as bytes.

    Assumes *films* is non-empty; the caller has already dropped the sheets with
    no image data and returned a warning if that left nothing.
    """
    pages = [_render_page(fb) for fb in films]
    buf = io.BytesIO()
    pages[0].save(buf, format="PDF", resolution=200.0, save_all=True, append_images=pages[1:])
    return buf.getvalue()


def _render_png(fb) -> bytes:
    """One film box as a PNG image (for the Secondary-Capture layout)."""
    buf = io.BytesIO()
    _render_page(fb).save(buf, format="PNG")
    return buf.getvalue()
