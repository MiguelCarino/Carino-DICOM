"""Non-DICOM ingestion — turn PDFs and images into real DICOM instances.

A lot of modalities (sonography suites, report printers, screenshot tools) emit
PDFs or JPEG/PNG images instead of DICOM.  Rather than invent a "dummy" object,
we wrap them in the *standard* SOP classes every PACS understands:

  * PDF   -> Encapsulated PDF Storage   (1.2.840.10008.5.1.4.1.1.104.1)
  * image -> Secondary Capture Storage  (1.2.840.10008.5.1.4.1.1.7)

The hard part is never the DICOM — it is the patient/study *identity*, which a
loose file can't supply.  Two entry points feed identity in:

  * the watcher siphons convertible files it finds beside a study into a review
    "pending" queue, pre-filling identity from a sibling DICOM header;
  * the dashboard "Attach" action inherits identity straight from the target
    study (so a report can be added to an already-sent study and re-sent).

This module owns the converters and the on-disk pending store; it deliberately
knows nothing about the watcher or the web layer.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid

from .dicomfs import save_dicom

CONVERTIBLE_EXTS = {
    ".pdf": "pdf",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
}

META_NAME = "meta.json"


# --------------------------------------------------------------------- detect
def _classify(head: bytes, filename: str = "") -> str | None:
    """'pdf' | 'image' | None, from the magic bytes ONLY.

    The extension used to be a fallback, so a '.pdf' that was not a PDF (a
    link to a private key, say) was staged, previewed and wrapped as one. What
    a file is decides what it is handled as; its name decides nothing."""
    if head[:4] == b"%PDF":
        return "pdf"
    if head[:3] == b"\xff\xd8\xff":                 # JPEG
        return "image"
    if head[:8] == b"\x89PNG\r\n\x1a\n":            # PNG
        return "image"
    return None


def media_type(head: bytes) -> str | None:
    """The served Content-Type for a staged payload, from its magic bytes."""
    if head[:4] == b"%PDF":
        return "application/pdf"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


def _regular_file(path: str) -> bool:
    """A real regular file, never followed through a link."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    import stat as _stat
    return _stat.S_ISREG(st.st_mode)


def detect_kind(path: str) -> str | None:
    """Classify a file on disk (see _classify). Anything not PDF/JPEG/PNG → None.
    A symlink or any other non-regular file is never classified — and so never
    staged, previewed or forwarded with its target's contents."""
    if not _regular_file(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    return _classify(head, path)


def detect_kind_bytes(data: bytes, filename: str = "") -> str | None:
    """Classify an in-memory upload (used by the dashboard Attach action)."""
    return _classify(data[:16], filename)


# ------------------------------------------------------------------- builders
def _norm_date(value) -> str:
    """Coerce a date to DICOM DA form (YYYYMMDD); '' if it isn't a full date."""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else ""


class PendingInputError(ValueError):
    """A review-form value the converter refuses, naming the form field so the
    dashboard can point at it rather than at a toast."""

    def __init__(self, message: str, field: str):
        super().__init__(message)
        self.field = field


def form_date(value) -> str:
    """A review-form study date as DICOM DA: '' stays '', YYYYMMDD and
    YYYY-MM-DD are accepted, anything else is refused.

    Refused rather than coerced the way _norm_date coerces: a typed "3/4/2026"
    or "2026-3-4" would otherwise lose its date silently (or, digits being
    digits, become a different one), and the operator who typed it would never
    learn that the study went out undated.
    """
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = s[:4] + s[5:7] + s[8:]
    if len(s) != 8 or not s.isdigit():
        raise PendingInputError("study date must be YYYY-MM-DD", "study_date")
    import datetime
    try:
        datetime.date(int(s[:4]), int(s[4:6]), int(s[6:]))
    except ValueError:
        raise PendingInputError("study date is not a real date", "study_date") from None
    return s


def _resolve_patient_name(meta: dict) -> str:
    """Best PatientName to write: keep the original 'Family^Given' structure when
    the form value is just its display form unchanged, otherwise use what the
    user typed (verbatim if it already contains a '^').

    The round-trip comparison is what protects the component structure. The
    review form is shown a display name, so writing back whatever it holds would
    flatten 'Doe^Jane' into the single component 'Jane Doe' — a name that no
    longer matches the one on the rest of the study this file was converted to
    join. Only a value the operator actually changed is worth that.
    """
    from .history import _fmt_name
    typed = str(meta.get("patient") or "").strip()
    raw = str(meta.get("patient_name") or "").strip()
    if not typed:
        return raw
    if "^" in typed:
        return typed
    if raw and _fmt_name(raw) == typed:
        return raw
    return typed


def _file_meta(sop_class: str, sop_inst: str):
    from pydicom.dataset import FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, PYDICOM_IMPLEMENTATION_UID

    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = sop_class
    fm.MediaStorageSOPInstanceUID = sop_inst
    fm.TransferSyntaxUID = ExplicitVRLittleEndian
    fm.ImplementationClassUID = PYDICOM_IMPLEMENTATION_UID
    return fm


def _base_dataset(sop_class: str, meta: dict):
    """A Dataset carrying the shared Patient/Study/Series identity, ready for a
    modality-specific module to be layered on top."""
    from pydicom.dataset import Dataset
    from pydicom.uid import generate_uid

    sop_inst = generate_uid()
    ds = Dataset()
    ds.file_meta = _file_meta(sop_class, sop_inst)
    ds.preamble = b"\x00" * 128
    ds.is_little_endian = True
    ds.is_implicit_VR = False

    ds.SpecificCharacterSet = "ISO_IR 192"          # UTF-8 → accented names survive
    ds.SOPClassUID = sop_class
    ds.SOPInstanceUID = sop_inst

    # Patient / Study — inherited identity (study_uid keeps it grouped correctly)
    ds.PatientName = _resolve_patient_name(meta)
    ds.PatientID = str(meta.get("patient_id") or "")
    ds.PatientBirthDate = _norm_date(meta.get("patient_birthdate"))
    ds.PatientSex = str(meta.get("patient_sex") or "")
    # A fresh UID when the identity carried none — never blank and never a
    # constant. The attribute is Type 1, and any fixed stand-in would collect
    # every identity-less import on the receiver into one ever-growing study.
    ds.StudyInstanceUID = str(meta.get("study_uid") or "") or generate_uid()
    ds.StudyDate = _norm_date(meta.get("study_date"))
    ds.StudyTime = ""
    ds.AccessionNumber = str(meta.get("accession") or "")
    ds.StudyID = str(meta.get("study_id") or "")
    ds.StudyDescription = str(meta.get("study_desc") or "")
    ds.ReferringPhysicianName = str(meta.get("referring") or "")

    # Series — always a NEW series so it slots beside the study's imaging series
    ds.SeriesInstanceUID = generate_uid()
    ds.SeriesNumber = "999"
    ds.InstanceNumber = "1"
    ds.SeriesDescription = str(meta.get("series_desc") or "")
    return ds


def build_encapsulated_pdf(pdf_bytes: bytes, meta: dict):
    """Wrap raw PDF bytes in an Encapsulated PDF Storage instance (verbatim, so
    the document stays selectable/searchable in a viewer)."""
    from pydicom.uid import EncapsulatedPDFStorage

    if not bytes(pdf_bytes[:5]).startswith(b"%PDF"):
        raise ValueError("not a PDF document (no %PDF header) — refusing to wrap it")
    ds = _base_dataset(EncapsulatedPDFStorage, meta)
    ds.Modality = "DOC"
    ds.ConversionType = "WSD"                        # Workstation
    ds.BurnedInAnnotation = "NO"
    ds.SeriesDescription = ds.SeriesDescription or "Encapsulated PDF"
    ds.DocumentTitle = str(meta.get("series_desc") or meta.get("study_desc") or "PDF document")
    ds.MIMETypeOfEncapsulatedDocument = "application/pdf"
    if len(pdf_bytes) % 2:                           # OB must be even length
        pdf_bytes = pdf_bytes + b"\x00"
    ds.EncapsulatedDocument = pdf_bytes
    return ds


def _gray16(im):
    """Little-endian unsigned 16-bit pixel bytes of a grayscale image in mode
    I;16*, I or F, and a (center, width) window over the values it holds.
    Values already in 0..65535 are kept as they are; anything else (negative,
    wider than 16 bits, or fractional) is scaled from its own min..max."""
    import numpy as np

    arr = np.asarray(im)
    if arr.ndim != 2:
        raise ValueError(f"unexpected {im.mode} image shape {arr.shape}")
    lo, hi = (float(arr.min()), float(arr.max())) if arr.size else (0.0, 0.0)
    integral = np.issubdtype(arr.dtype, np.integer)
    if integral and lo >= 0 and hi <= 65535:
        out = arr.astype("<u2")
    else:
        span = (hi - lo) or 1.0
        out = np.round((arr.astype("float64") - lo) * (65535.0 / span)).astype("<u2")
    vlo, vhi = int(out.min()) if out.size else 0, int(out.max()) if out.size else 0
    width = max(vhi - vlo + 1, 2)
    center = vlo + width // 2
    return out.tobytes(), (center, width)


def build_secondary_capture(img_bytes: bytes, meta: dict):
    """Decode an image (PIL) and store it as an uncompressed Secondary Capture."""
    import io

    from PIL import Image, ImageOps
    from pydicom.uid import SecondaryCaptureImageStorage

    bits = 8
    window = None
    with Image.open(io.BytesIO(img_bytes)) as im:
        im.load()
        # A phone or camera photo taken upright is usually stored sideways with
        # an EXIF Orientation tag saying how to turn it. DICOM viewers never
        # read EXIF, so turn the pixels here, the way the user saw the picture.
        im = ImageOps.exif_transpose(im) or im
        # The convert() calls are not cosmetic. tobytes() hands back whatever
        # the source mode packs — one byte per pixel for a palette image, four
        # for RGBA — while the header below states SamplesPerPixel and
        # PhotometricInterpretation as fact. Normalising to L or RGB first is
        # what keeps that statement and the bytes describing the same picture.
        # A mismatch is not rejected anywhere: the object is stored, forwarded
        # and opened, and renders as skewed garbage.
        if im.mode in ("I", "F") or im.mode.startswith("I;16"):
            # 16-bit (or wider) grayscale, as many imaging and measuring tools
            # export. convert("L") clips everything above 255 instead of
            # scaling it, which leaves an almost all-white picture, so these
            # are kept at 16 bits.
            pixels, window = _gray16(im)
            cols, rows = im.size
            bits = 16
            samples, photometric = 1, "MONOCHROME2"
        else:
            if im.mode in ("L", "1"):
                im = im.convert("L")
                samples, photometric = 1, "MONOCHROME2"
            else:
                im = im.convert("RGB")
                samples, photometric = 3, "RGB"
            cols, rows = im.size
            pixels = im.tobytes()

    ds = _base_dataset(SecondaryCaptureImageStorage, meta)
    ds.Modality = "OT"                              # Other
    ds.ConversionType = "WSD"
    ds.SeriesDescription = ds.SeriesDescription or "Imported image"
    ds.SamplesPerPixel = samples
    ds.PhotometricInterpretation = photometric
    if samples == 3:
        ds.PlanarConfiguration = 0                  # pixel-interleaved (RGBRGB…)
    ds.Rows = rows
    ds.Columns = cols
    ds.BitsAllocated = bits
    ds.BitsStored = bits
    ds.HighBit = bits - 1
    ds.PixelRepresentation = 0
    if window is not None:
        # Without a window a viewer may stretch the full 0..65535 range, and a
        # 12-bit picture then opens nearly black.
        ds.WindowCenter, ds.WindowWidth = window
    if len(pixels) % 2:
        pixels = pixels + b"\x00"
    ds.PixelData = pixels
    return ds


def build_from_bytes(data: bytes, kind: str, meta: dict):
    if kind == "pdf":
        return build_encapsulated_pdf(data, meta)
    if kind == "image":
        return build_secondary_capture(data, meta)
    raise ValueError(f"don't know how to convert kind={kind!r}")


def save_instance(ds, out_dir: str) -> str:
    """Write *ds* into *out_dir* as ``<SOPInstanceUID>.dcm`` and return the path."""
    # Written in place rather than to a temp name and renamed. The filename is
    # the UID _base_dataset generated moments ago, so it cannot collide with a
    # file already there and cannot overwrite one; and the only consumer that
    # watches a destination folder — the auto-send watcher on the outgoing
    # folder — refuses to forward a file until its size has held steady across
    # two polls, so a half-written instance is skipped rather than sent.
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"{ds.SOPInstanceUID}.dcm")
    save_dicom(ds, out)
    return out


# ------------------------------------------------------------- pending store
# Layout:  <pending_dir>/<id>/<original filename>   +   <pending_dir>/<id>/meta.json
def _safe_entry_dir(pending_dir: str, pid: str) -> str:
    """Resolve a pending id to its folder, refusing anything that escapes root."""
    # The id arrives from a query string. Rejecting the root itself is the half
    # that is easy to leave out: an empty id, "." and "anything/.." all resolve
    # to the pending folder, and discard_pending would then hand the entire
    # review queue to shutil.rmtree.
    if not isinstance(pid, str) or not pid or "\x00" in pid or "/" in pid or "\\" in pid \
            or pid in (".", ".."):
        raise ValueError("invalid pending id")
    base = os.path.realpath(pending_dir)
    raw = os.path.join(pending_dir, pid)
    if os.path.islink(raw):
        raise ValueError("invalid pending id")
    entry = os.path.realpath(raw)
    if entry == base or not entry.startswith(base + os.sep):
        raise ValueError("invalid pending id")
    return entry


def stage_pending(pending_dir: str, src: str, identity: dict, kind: str) -> str:
    """Move *src* into the pending store with an identity sidecar; return its id."""
    if os.path.islink(src) or not _regular_file(src):
        raise ValueError(f"{os.path.basename(src)} is not a regular file (links are never staged)")
    pid = uuid.uuid4().hex
    entry = os.path.join(pending_dir, pid)
    os.makedirs(entry, exist_ok=True)
    fname = os.path.basename(src)
    # Stored under a fixed name of our own, never the original: a file called
    # meta.json was overwritten by its own sidecar, and 'x.html' was served
    # back as text/html. The original name stays in the sidecar for display.
    try:
        with open(src, "rb") as fh:
            head = fh.read(16)
    except OSError:
        head = b""
    ext = {"application/pdf": ".pdf", "image/jpeg": ".jpg",
           "image/png": ".png"}.get(media_type(head) or "", ".bin")
    payload = "payload" + ext
    dst = os.path.join(entry, payload)
    # Move first, sidecar second. The move is what takes the file out of the
    # folder it was found in, so the watcher's next poll cannot queue the same
    # report into a second entry. A crash in the gap between the two leaves a
    # folder with no meta.json, which _load_entry refuses — the file is still on
    # disk and recoverable, and the review queue never lists an item it cannot
    # then open.
    shutil.move(src, dst)
    try:
        size = os.path.getsize(dst)
        staged_at = os.path.getmtime(dst)
    except OSError:
        size, staged_at = 0, 0.0
    meta = {
        "id": pid,
        "filename": fname,
        "payload": payload,
        "kind": kind,
        "size": size,
        "staged_at": staged_at,
        "patient": identity.get("patient", ""),
        "patient_name": identity.get("patient_name", ""),
        "patient_id": identity.get("patient_id", ""),
        "study_uid": identity.get("study_uid", ""),
        "study_date": identity.get("study_date", ""),
        "study_desc": identity.get("study_desc", ""),
        "series_desc": identity.get("series_desc", ""),
        "accession": identity.get("accession", ""),
        "source": identity.get("source", ""),
    }
    from .atomicio import atomic_write_text
    # Whole or not at all: a sidecar caught half-written reads as a broken item.
    atomic_write_text(os.path.join(entry, META_NAME), json.dumps(meta, indent=2), mode=0o600)
    return pid


def _load_entry(entry: str) -> dict | None:
    """The entry's metadata plus a '_path' handle, or None if it is not whole.

    An entry is real only when the sidecar parses AND the file it names is
    there. A half-staged folder, a sidecar caught mid-write and an item whose
    file was removed underneath us all read as absent rather than as an error,
    which is what lets list_pending skip one broken entry instead of taking the
    whole review queue off the dashboard with it.
    """
    try:
        with open(os.path.join(entry, META_NAME), "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    # Entries staged before the canonical payload name carry only 'filename'.
    fname = meta.get("payload") or meta.get("filename") or ""
    if not isinstance(fname, str) or not fname or os.path.basename(fname) != fname \
            or fname == META_NAME:
        return None
    fpath = os.path.join(entry, fname)
    # Never a link, and never anything that resolves outside the entry: the
    # bytes served and forwarded are the bytes that were staged here.
    if not _regular_file(fpath):
        return None
    real_entry = os.path.realpath(entry)
    if not os.path.realpath(fpath).startswith(real_entry + os.sep):
        return None
    meta["_path"] = fpath
    return meta


def list_pending(pending_dir: str) -> list[dict]:
    """Every reviewable item in the store (newest first); '_path' is stripped."""
    if not pending_dir or not os.path.isdir(pending_dir):
        return []
    out = []
    for name in os.listdir(pending_dir):
        entry = os.path.join(pending_dir, name)
        if name.startswith(".") or not os.path.isdir(entry):
            continue
        meta = _load_entry(entry)
        if meta:
            meta.pop("_path", None)
            out.append(meta)
    out.sort(key=lambda m: m.get("staged_at", 0), reverse=True)
    return out


def count_pending(pending_dir: str) -> int:
    return len(list_pending(pending_dir))


def preview_path(pending_dir: str, pid: str) -> tuple[str, str] | None:
    """(folder, stored filename) of a pending item's raw file, for a preview."""
    entry = _safe_entry_dir(pending_dir, pid)
    meta = _load_entry(entry)
    if not meta:
        return None
    return entry, os.path.basename(meta["_path"])


def _same_person_key(name: str) -> str:
    """A patient name reduced to what decides "is this the same person": the
    display form, case and spacing folded, so 'Doe^Jane' and 'JANE  DOE' agree."""
    from .history import _fmt_name
    return " ".join(_fmt_name(name).upper().split())


def _identity_changed(before: dict, after: dict) -> bool:
    """Did the review form put a DIFFERENT patient on this item?

    Only a stored value that was there to begin with can be contradicted. A
    print film usually arrives with no identity at all, and filling it in is
    identifying the film, not correcting it — dropping the study UID there would
    split a film the modality did tie to its study.
    """
    old_id = str(before.get("patient_id") or "").strip()
    new_id = str(after.get("patient_id") or "").strip()
    if old_id and new_id != old_id:
        return True
    old_name = _same_person_key(_resolve_patient_name(before))
    new_name = _same_person_key(_resolve_patient_name(after))
    return bool(old_name) and new_name != old_name


def _without_redacted(edits: dict) -> dict:
    """Drop every form value that is the redaction placeholder.

    A profile that may not see a field is shown the placeholder in its place,
    and a form posts back what it was shown. Written as typed, the placeholder
    becomes the PatientName of an instance that is then forwarded to the PACS.
    A withheld field therefore keeps its stored value — the profile was never
    in a position to correct it.
    """
    from .users import REDACTED
    return {k: v for k, v in (edits or {}).items()
            if not (isinstance(v, str) and v.strip() == REDACTED)}


def approve_pending(pending_dir: str, pid: str, edits: dict, out_dir: str, *,
                    keep_study: bool = False, identity: dict | None = None) -> str:
    """Convert a pending item to DICOM in *out_dir* (the watch folder, so the
    normal send+archive pipeline carries it), then remove the pending entry.

    *identity* (an order's patient and study, study UID included) replaces the
    item's identity outright; only the series description is still the form's.
    Without it the form's edits are merged over the stored identity, a patient
    name and ID are required, and a corrected patient loses the stored study UID
    unless *keep_study* says the operator chose to keep it.
    """
    entry = _safe_entry_dir(pending_dir, pid)
    meta = _load_entry(entry)
    if not meta:
        raise ValueError("pending item not found")
    edits = _without_redacted(edits)
    # Identity the operator corrected wins over the identity that was pre-filled
    # from a sibling header. The KIND does not: it is the sidecar's, decided when
    # the item was staged, so nothing coming back from a review form can talk the
    # converter into handing a PDF to the image path.
    if identity is not None:
        build_meta = {**meta, **identity}
        if edits.get("series_desc"):
            build_meta["series_desc"] = edits["series_desc"]
    else:
        if "study_date" in edits:
            edits["study_date"] = form_date(edits["study_date"])
        build_meta = {**meta, **edits}
        if not _resolve_patient_name(build_meta):
            raise PendingInputError("patient name is required", "patient")
        if not str(build_meta.get("patient_id") or "").strip():
            raise PendingInputError("patient ID is required", "patient_id")
        # An item siphoned from beside a study carries that study's UID. Put a
        # different patient under it and the receiving PACS files patient B's
        # document inside patient A's study, or refuses the whole study as a
        # conflict. A fresh UID (see _base_dataset) is the safe default; keeping
        # the old one is the operator's explicit call.
        if not keep_study and _identity_changed(meta, build_meta):
            build_meta["study_uid"] = ""
            # The rest of the study's identity goes with its UID: patient A's
            # accession on patient B's film reconciles B's image against A's
            # order downstream. A value the form CHANGED is the operator's; one
            # merely posted back as pre-filled is still patient A's.
            for k in ("accession", "study_date", "study_desc"):
                new = str(edits.get(k) or "").strip()
                if not new or new == str(meta.get(k) or "").strip():
                    build_meta[k] = ""
    with open(meta["_path"], "rb") as fh:
        data = fh.read()
    ds = build_from_bytes(data, meta["kind"], build_meta)
    out = save_instance(ds, out_dir)
    # The entry is destroyed only once the instance is on disk. Everything that
    # can fail above — an unreadable file, an image PIL will not decode, a full
    # volume — fails with the item still queued for review. The other order
    # trades an operator's only copy of a report for a traceback.
    shutil.rmtree(entry, ignore_errors=True)
    return out


def discard_pending(pending_dir: str, pid: str) -> bool:
    entry = _safe_entry_dir(pending_dir, pid)
    if not os.path.isdir(entry):
        return False
    shutil.rmtree(entry, ignore_errors=True)
    return True
