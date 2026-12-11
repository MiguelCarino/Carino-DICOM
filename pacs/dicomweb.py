"""DICOMweb (PS3.18) — QIDO-RS, WADO-RS and STOW-RS as a Flask blueprint.

This is the cheap half of "make Carino visible to modern viewers": OHIF, Weasis
and friends speak HTTP to /dicom-web and never negotiate a DIMSE association.
Queries are answered from the sqlite instance index (``pacs.index``), retrievals
stream files straight off disk, and stores go through the *same* filing that a
C-STORE uses so a study posted by a viewer is indistinguishable from one pushed
by a modality.

Deliberately NOT implemented, because a half-working viewer is worse than an
absent feature: /rendered (needs a windowing pipeline), /thumbnail and bulkdata
URIs. Anything we cannot produce is answered 406, never faked.

Transfer syntaxes are converted on request, within pacs.transcode's rules and
nowhere else: an instance retrieve whose Accept names a ``transfer-syntax=``
other than the stored one gets an in-memory copy decompressed to Explicit (or
Implicit) VR Little Endian, or losslessly re-encoded as RLE, JPEG-LS, JPEG 2000
or HTJ2K Lossless where this install has the encoder, under the same SOP
Instance UID. Frames of a compressed instance can likewise be had as native
``application/octet-stream``. A lossy target, a codec that is not installed or
an image too large to decode in memory is still a 406, and the message says
which. ``transfer-syntax=*`` — and no parameter at all — still means "as
stored", which is always the cheapest answer and never touches a pixel.

Missing for the same reason but less visibly: the OPTIONS capabilities
description of PS3.18 8.9, DELETE, patient-level resources, UPS-RS, matching on
a sequence path, and fuzzy matching. The ones a client can ask for by accident
say so — fuzzymatching=true is answered with exact matching and a Warning header
— because a query that silently answers a different question from the one asked
is how the wrong study reaches a screen.

Access control is not this module's job. pacs.auth gates /dicom-web with the
same token as /api, and web.py exempts it from the X-Carino header because no
conforming DICOMweb client can send one. What is here is the CORS allow-list,
which decides which browser pages get to spend that token.
"""

from __future__ import annotations

import inspect
import io
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Iterator, Optional

from flask import Blueprint, Response, request
from werkzeug.exceptions import RequestEntityTooLarge
from pydicom import dcmread
from pydicom.datadict import keyword_for_tag, tag_for_keyword
from pydicom.dataset import Dataset

from . import transcode
from .connections import ts_name
from .dicomfs import servable as _servable
from .scp import _RESOURCE_ERRNOS, dest_path, valid_uid
from .dicomfs import clear_preamble, servable_chunks

URL_PREFIX = "/dicom-web"

# Hard ceiling on a QIDO page. A viewer asking for the instances of a 3000-image
# CT must get all of them, so this is generous rather than tidy; past it the
# response carries a Warning header saying it was truncated (silently short
# results are how viewers end up displaying half a study).
_QIDO_MAX = 5000

# includefield beyond what the index stores costs one header read per row, so it
# is capped separately from the row limit.
_HEADER_READ_MAX = 500

# STOW bodies are parsed in memory (multipart/related cannot be streamed without
# a parser far larger than this module), so the read itself is capped here — see
# stow(). Generous: a whole CT study arrives in one POST from some viewers.
_STOW_MAX_BYTES = 1024 * 1024 * 1024

_CHUNK = 256 * 1024

# Binary values above this are dropped from metadata responses rather than
# base64'd into them: there is no bulkdata endpoint to point a BulkDataURI at,
# and a multi-megabyte InlineBinary would break every client that asked for
# "metadata". Omission is legal; a broken response is not.
_INLINE_BULK_MAX = 8192

_JSON_CT = "application/dicom+json"

# pydicom 3 renamed the "write a proper Part 10 file" switch. Resolved once so
# the store path neither warns per instance nor breaks on either major version.
_SAVE_KW = ({"enforce_file_format": True}
            if "enforce_file_format" in inspect.signature(Dataset.save_as).parameters
            else {"write_like_original": False})

_UNCOMPRESSED_TS = {
    "1.2.840.10008.1.2",        # Implicit VR LE
    "1.2.840.10008.1.2.1",      # Explicit VR LE
    "1.2.840.10008.1.2.1.99",   # Deflated Explicit VR LE
    "1.2.840.10008.1.2.2",      # Explicit VR BE
}

# PS3.18 Table 8.7.3-5: encapsulated pixel data is handed back as-stored under
# the media type of its encoding. Frames are only ever re-encoded the other way
# — decoded to application/octet-stream — so this map is also the whole of the
# compressed frame formats we serve.
_TS_MEDIA = {
    "1.2.840.10008.1.2.4.50": "image/jpeg",
    "1.2.840.10008.1.2.4.51": "image/jpeg",
    "1.2.840.10008.1.2.4.57": "image/jpeg",
    "1.2.840.10008.1.2.4.70": "image/jpeg",
    "1.2.840.10008.1.2.4.80": "image/jls",
    "1.2.840.10008.1.2.4.81": "image/jls",
    "1.2.840.10008.1.2.4.90": "image/jp2",
    "1.2.840.10008.1.2.4.91": "image/jp2",
    "1.2.840.10008.1.2.4.92": "image/jpx",
    "1.2.840.10008.1.2.4.93": "image/jpx",
    "1.2.840.10008.1.2.4.201": "image/jphc",
    "1.2.840.10008.1.2.4.202": "image/jphc",
    "1.2.840.10008.1.2.4.203": "image/jphc",
    "1.2.840.10008.1.2.5": "image/dicom-rle",
}

# Matching keys the index can actually answer (mirrors index._FIELDS). Anything
# else a client sends is reported back in a Warning header instead of being
# quietly ignored — a filter that does nothing returns too MANY studies, which
# looks like the query worked.
_MATCHABLE = {
    "StudyInstanceUID", "PatientID", "PatientName", "StudyDate", "StudyTime",
    "AccessionNumber", "StudyDescription", "SeriesInstanceUID", "Modality",
    "ModalitiesInStudy", "SeriesNumber", "SeriesDescription", "SOPInstanceUID",
    "SOPClassUID", "SOPClassesInStudy", "InstanceNumber", "TransferSyntaxUID",
}

# The matching keys with VR UI. PS3.18 8.3.4.1 lets a client send a UID list as
# comma-separated values as well as in DICOM's backslash form, and viewers that
# look up several studies at once send the comma one; see _uid_list.
_UID_KEYS = {"StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID",
             "SOPClassUID", "SOPClassesInStudy", "TransferSyntaxUID"}

_RESERVED_PARAMS = {"limit", "offset", "includefield", "fuzzymatching", "orderby",
                    "_", "accept"}

# PS3.18 Table 10.6.1-5 requires these in every QIDO response at their level, and
# the index has no column for any of them (it stores what DIMSE matching needs).
# They go out zero-length rather than absent: an empty value is the standard's way
# of saying "we hold no value for this", while an absent required attribute is
# indistinguishable from a server that does not implement it, and viewers that key
# on the presence of, say, Rows read the whole row as malformed. includefield=all
# replaces them with the real values off the instance header — always reading the
# header would turn a 3000-instance query into 3000 file opens.
_REQUIRED_BLANK = {
    "study": ("ReferringPhysicianName", "PatientBirthDate", "PatientSex",
              "StudyID", "TimezoneOffsetFromUTC"),
    "series": ("TimezoneOffsetFromUTC", "PerformedProcedureStepStartDate",
               "PerformedProcedureStepStartTime", "RequestAttributesSequence"),
    "instance": ("TimezoneOffsetFromUTC", "Rows", "Columns", "BitsAllocated",
                 "NumberOfFrames"),
}

# includefield=all: attributes worth reading off the representative instance's
# header, per level. Kept to the level's own modules so a study result never
# grows instance-specific attributes it cannot speak for.
_EXTRA_ALL = {
    "study": ("PatientBirthDate", "PatientSex", "PatientAge", "IssuerOfPatientID",
              "ReferringPhysicianName", "StudyID", "InstitutionName"),
    "series": ("SeriesDate", "SeriesTime", "BodyPartExamined", "Laterality",
               "ProtocolName", "PatientPosition", "Manufacturer",
               "ManufacturerModelName", "StationName",
               "PerformedProcedureStepStartDate", "PerformedProcedureStepStartTime"),
    "instance": ("Rows", "Columns", "BitsAllocated", "BitsStored", "HighBit",
                 "PixelRepresentation", "SamplesPerPixel", "PhotometricInterpretation",
                 "NumberOfFrames", "ContentDate", "ContentTime", "ImageType",
                 "AcquisitionNumber", "SliceThickness", "SliceLocation",
                 "ImagePositionPatient", "ImageOrientationPatient", "PixelSpacing",
                 "WindowCenter", "WindowWidth", "RescaleIntercept", "RescaleSlope"),
}

_HEX8 = re.compile(r"^[0-9A-Fa-f]{8}$")
_KEYWORD = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")


class DicomWebStats:
    """Counters for the dashboard. Not persisted — they describe this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.queries = 0
        self.retrieved = 0      # instances handed to a WADO client
        self.stored = 0         # instances accepted by STOW
        self.failed = 0         # instances STOW refused
        self.errors = 0

    def bump(self, field: str, n: int = 1) -> None:
        with self._lock:
            setattr(self, field, getattr(self, field) + n)

    def snapshot(self) -> dict:
        with self._lock:
            return {"since": int(self.started_at), "queries": self.queries,
                    "retrieved": self.retrieved, "stored": self.stored,
                    "failed": self.failed, "errors": self.errors}


# --------------------------------------------------------------- content types
def _split_outside_quotes(value: str, sep: str) -> list[str]:
    """Split on *sep* but not inside a quoted string — `type="a/b, c"` is one
    parameter, and a naive split on ',' would turn it into two media ranges."""
    out, buf, quoted = [], [], False
    for ch in value:
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def _params(bits: list[str]) -> dict:
    """Media-type parameters as {lowercase name: unquoted value}.

    Names are folded because RFC 7231 makes them case-insensitive; values are
    left alone, because a boundary and a transfer-syntax UID both mean exactly
    the bytes they were written with."""
    p = {}
    for bit in bits:
        k, _, v = bit.partition("=")
        p[k.strip().lower()] = v.strip().strip('"')
    return p


def _media_ranges(header: str) -> list[tuple[str, dict, float]]:
    """Accept header -> [(mime, params, q)] best first. An empty header means
    "anything", which every caller here treats as "our default"."""
    out: list[tuple[str, dict, float]] = []
    for item in _split_outside_quotes(header or "", ","):
        bits = _split_outside_quotes(item, ";")
        if not bits:
            continue
        p = _params(bits[1:])
        try:
            q = float(p.get("q", "1"))
        except ValueError:
            q = 1.0
        out.append((bits[0].strip().lower(), p, q))
    out.sort(key=lambda r: -r[2])
    return out


def _accepts_json(header: str) -> bool:
    """Whether the client will take DICOM JSON, the only representation this
    server produces for a query or for metadata.

    Plain ``application/json`` is honoured alongside ``application/dicom+json``,
    which PS3.18 does not require; the response is labelled dicom+json either
    way, so nothing is misdescribed. There is no q-value arithmetic because
    there is nothing to choose between: the only question a q asks here is
    whether JSON was refused outright."""
    ranges = _media_ranges(header)
    if not ranges:
        return True
    for mime, _p, q in ranges:
        if q <= 0:
            continue
        if mime in ("*/*", "application/*", "application/json", _JSON_CT):
            return True
    return False


def _accepts_dicom_parts(header: str) -> tuple[bool, Optional[list]]:
    """(acceptable, transfer syntaxes the client will take).

    The second value is None when any syntax will do, else the list of every
    syntax named by an acceptable range, in preference order. Every range is
    considered (RFC 9110 12.5.1): a first range naming a syntax we do not hold
    no longer hides a later '*' or a '*/*' that would take what is on disk."""
    ranges = _media_ranges(header)
    if not ranges:
        return True, None
    named: list = []
    ok = False
    for mime, p, q in ranges:
        if q <= 0:
            continue
        if mime in ("*/*", "multipart/*"):
            return True, None
        if mime == "multipart/related":
            t = (p.get("type") or "").lower()
            if t in ("", "application/dicom"):
                ts = p.get("transfer-syntax") or None
                if ts is None or ts == "*":
                    return True, None
                ok = True
                named.append(ts)
    return ok, (named if ok else None)


def _accepts_frames(header: str, media: str, ts: str = "") -> bool:
    """Whether the client will take frames as multipart/related of *media*.

    *media* is decided by how the instance was stored, never by preference, so
    this only asks whether the client will accept what we hold — a client that
    names a different type gets a 406 instead of frames of one codec wearing
    another's label. A multipart/related range with no type parameter counts as
    acceptance: it says "multipart", not "not that one". A transfer-syntax
    parameter, when present, has to name the syntax the frames are in."""
    ranges = _media_ranges(header)
    if not ranges:
        return True
    for mime, p, q in ranges:
        if q <= 0:
            continue
        if mime in ("*/*", "multipart/*"):
            return True
        if mime == "multipart/related":
            t = (p.get("type") or "").lower()
            if t in ("", media):
                want = p.get("transfer-syntax") or ""
                if not want or want == "*" or not ts or want == ts:
                    return True
    return False


# --------------------------------------------------------------- DICOM JSON
def _clean_bulk(ds: Dataset) -> None:
    """Drop bulk values a metadata response cannot carry (see _INLINE_BULK_MAX).
    Recurses into sequences because that is exactly where icon images and
    private blobs hide."""
    for elem in list(ds):
        if elem.VR == "SQ":
            for item in (elem.value or []):
                _clean_bulk(item)
            continue
        val = elem.value
        if isinstance(val, (bytes, bytearray, memoryview)) and len(val) > _INLINE_BULK_MAX:
            del ds[elem.tag]


def _no_empty_values(obj: dict) -> dict:
    """Drop the ``"Value": []`` members pydicom exports for empty attributes.

    PS3.18 F.2.5 is explicit that an attribute we hold no value for carries no
    "Value", "InlineBinary" or "BulkDataURI" member at all — an empty array is a
    third thing, and a strict reader is entitled to reject it. Every zero-length
    attribute this module writes by hand is already encoded that way; pydicom's
    JSON export is what reintroduces the empty list, for empty sequences (the
    RequestAttributesSequence placeholder in _REQUIRED_BLANK) and for any empty
    multi-value that came off a file. Doing it here rather than at the one known
    site covers QIDO at all three levels and WADO metadata, which is where the
    sequences a modality actually sent empty turn up.
    """
    for entry in obj.values():
        if not isinstance(entry, dict):
            continue
        value = entry.get("Value")
        if isinstance(value, list) and not value:
            del entry["Value"]
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):        # sequence item: recurse
                    _no_empty_values(item)
    return obj


def _json_dict(ds: Dataset) -> dict:
    """pydicom's Dataset.to_json_dict(suppress_invalid_tags=True), except that
    the suppression reaches into sequence items. pydicom's only covers the
    top-level elements: a nested value it cannot write makes the whole top-level
    sequence fail, so one bad PixelSpacing inside a functional group used to
    take the Shared or Per-frame Functional Groups Sequence, and with it every
    frame's geometry, out of the answer. Here only the bad attribute goes."""
    out: dict = {}
    for key in ds.keys():
        try:
            elem = ds[key]
            if elem.VR == "SQ":
                entry = {"vr": "SQ", "Value": [_json_dict(item) for item in elem.value]}
            else:
                entry = elem.to_json_dict(bulk_data_element_handler=None,
                                          bulk_data_threshold=1024)
        except Exception:
            continue
        out[f"{key:08X}"] = entry
    return out


def _to_json(ds: Dataset) -> dict:
    """Serialise *ds*, modifying it in place — every caller here builds a Dataset
    to be turned into JSON once and then drops it.

    An element whose value cannot be written as JSON is dropped instead of
    raising, at any depth (see _json_dict). Modalities send IS/DS values such
    as "1,5" (a decimal comma) and C-STORE stores them as they are; pydicom
    reads them, but to_json_dict converts IS/DS to numbers and raised on them,
    which turned one such instance into a 500 for its whole study's metadata.
    Losing that one attribute is the lesser harm: the viewer still gets the
    instance, and the rest of any sequence the attribute sat in. Strict reading,
    as pydicom's own suppress_invalid_tags does, so a value that cannot be read
    raises here rather than going out as something it is not."""
    _clean_bulk(ds)
    from pydicom import config as _pydicom_config
    with _pydicom_config.strict_reading():
        return _no_empty_values(_json_dict(ds))


def _warning_header(warnings: list[str]) -> str:
    """RFC 7234 warn-text. The strip is not cosmetic: warnings quote query
    parameters the client chose, and a quote or a newline in one of those would
    forge a header."""
    safe = ("".join(ch for ch in w if ch.isprintable() and ch != '"')[:120] for w in warnings)
    return ", ".join(f'299 carino-dicom "{w}"' for w in safe)


def _json_response(payload: Any, status: int = 200, warnings: Optional[list[str]] = None) -> Response:
    resp = Response(json.dumps(payload), status=status, mimetype=_JSON_CT)
    if warnings:
        resp.headers["Warning"] = _warning_header(warnings)
    return resp


def _error(status: int, message: str) -> Response:
    return Response(json.dumps({"error": message}), status=status,
                    mimetype="application/json")


def _set(ds: Dataset, keyword: str, value: Any) -> None:
    """Set an attribute, tolerating a value the dictionary considers malformed.

    Files in the wild carry over-long SH values and junk IS values; a query must
    still return the study (with the attribute dropped) rather than 500."""
    try:
        setattr(ds, keyword, value)
    except Exception:
        pass


def _blank(ds: Dataset, level: str) -> None:
    """Seed the level's required returns as zero-length (see _REQUIRED_BLANK).

    Called before the values we do have, so anything the index can source simply
    overwrites its own placeholder."""
    for kw in _REQUIRED_BLANK.get(level, ()):
        _set(ds, kw, None)


# --------------------------------------------------------------- QIDO parsing
def _to_keyword(name: str) -> Optional[str]:
    """QIDO matching key -> DICOM keyword. Accepts keywords and 8-hex tags;
    sequence paths ("0040A730.00080100") are not indexed, so they return None
    and are reported as unsupported."""
    n = (name or "").strip()
    if _HEX8.match(n):
        return keyword_for_tag(int(n, 16)) or None
    if _KEYWORD.match(n) and tag_for_keyword(n):
        return n
    return None


def _parse_filters(args) -> tuple[dict, list[str]]:
    """Query parameters -> (filters the index can answer, warnings).

    A key we cannot match on is warned about rather than rejected: PS3.18
    8.3.4.2 lets a server ignore an unsupported matching key, and a viewer that
    sent one still wants its results. The warning is not politeness — dropping a
    filter WIDENS the result set, so staying silent would be indistinguishable
    from a query that worked.

    An empty value is DICOM's universal match and so contributes no filter at
    all, which is a different thing from matching the empty string."""
    filters: dict = {}
    warns: list[str] = []
    for raw_key in args.keys():
        if raw_key.lower() in _RESERVED_PARAMS:
            continue
        kw = _to_keyword(raw_key)
        values = [v for v in args.getlist(raw_key) if v != ""]
        if kw is None:
            warns.append(f"unsupported query parameter '{raw_key}' was ignored")
            continue
        if kw not in _MATCHABLE:
            warns.append(f"matching on {kw} is not supported and was ignored")
            continue
        if kw in _UID_KEYS:
            values = _uid_list(values)
        if not values:
            continue        # universal match: nothing to add
        filters[kw] = values if len(values) > 1 else values[0]
    if str(args.get("fuzzymatching", "")).lower() == "true":
        warns.append("fuzzymatching is not supported; exact/wildcard matching was used")
    return filters, warns


def _uid_list(values: list[str]) -> list[str]:
    """Split UID matching values on ',' as well as on a backslash.

    The index splits a single string on backslash only, so "uid1,uid2" used to
    reach it as one UID that matches nothing: the client got 204 for two studies
    the server holds, with no warning to say the list was not understood. A list
    from repeated parameters is not split by the index at all, so both
    separators are handled here. A comma can never be part of a UID."""
    out: list[str] = []
    for v in values:
        for item in v.replace("\\", ",").split(","):
            item = item.strip()
            if item:
                out.append(item)
    return out


def _parse_include(args, level: str) -> tuple[list[str], bool]:
    """(extra keywords, wants_all). Values may repeat and may be comma-joined."""
    wants_all = False
    out: list[str] = []
    for raw in args.getlist("includefield"):
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            if item.lower() == "all":
                wants_all = True
                continue
            kw = _to_keyword(item)
            if kw:
                out.append(kw)
    if wants_all:
        out.extend(_EXTRA_ALL.get(level, ()))
    # Deduplicate, keep order.
    seen, ordered = set(), []
    for kw in out:
        if kw not in seen:
            seen.add(kw)
            ordered.append(kw)
    return ordered, wants_all


def _parse_paging(args) -> tuple[int, int, list[str]]:
    """(limit, offset, warnings), clamped to what this server will serve.

    An absent limit, a zero and a negative all mean _QIDO_MAX: QIDO has no way
    to spell "no limit", and a client that omitted it wants the list rather than
    an argument about it. What the client got wrong is warned about — a
    non-number, or a value past the ceiling — because those change an answer it
    explicitly asked for."""
    warns: list[str] = []
    try:
        limit = int(args.get("limit", _QIDO_MAX))
    except ValueError:
        limit = _QIDO_MAX
        warns.append("limit was not a number; the server default was used")
    try:
        offset = max(0, int(args.get("offset", 0)))
    except ValueError:
        offset = 0
        warns.append("offset was not a number; 0 was used")
    if limit <= 0 or limit > _QIDO_MAX:
        if limit > _QIDO_MAX:
            warns.append(f"limit capped at {_QIDO_MAX}")
        limit = _QIDO_MAX
    return limit, offset, warns


# --------------------------------------------------------------- multipart out
def _multipart_headers(boundary: str, content_type: str) -> bytes:
    return (f"--{boundary}\r\nContent-Type: {content_type}\r\n\r\n").encode("ascii")


def _stream_parts(parts: list[tuple[str, str]], boundary: str, log, stats) -> Iterator[bytes]:
    """Yield a multipart/related body, one file per part, read in chunks.

    Deliberately no per-part Content-Length: the length would have to be stat'ed
    before the read, and a file that changed size in between would corrupt the
    stream. Boundaries alone delimit the parts, which is what the standard
    requires anyway.
    """
    for part in parts:
        path, content_type = part[0], part[1]
        # A third member, when present, makes the part's bytes instead of the
        # file: a callable (a transcode done as the stream reaches it, so a
        # study converts one instance at a time) or bytes already made.
        make = part[2] if len(part) > 2 else None
        yield _multipart_headers(boundary, content_type)
        try:
            if make is None:
                # servable_chunks zeroes a preamble that is not already zero: the
                # files in the outgoing and sent folders were written by somebody else.
                for chunk in servable_chunks(path, _CHUNK):
                    yield chunk
            else:
                data = make if isinstance(make, (bytes, bytearray)) else make()
                view = memoryview(data)
                for at in range(0, len(view), _CHUNK):
                    yield bytes(view[at:at + _CHUNK])
        except (OSError, transcode.TranscodeError) as exc:
            # Aborting mid-body leaves the client with an unterminated multipart,
            # which is exactly right: it must fail loudly, not silently receive a
            # study with an image missing — or one in a syntax it did not ask for.
            stats.bump("errors")
            log.error(f"DICOMweb retrieve aborted — could not "
                      f"{'read' if make is None else 'convert'} {path}: {exc}", kind="dicomweb")
            raise
        yield b"\r\n"
        stats.bump("retrieved")
    yield f"--{boundary}--\r\n".encode("ascii")


def _multipart_response(parts: list[tuple[str, str]], part_type: str, status: int,
                        log, stats) -> Response:
    """Stream *parts* as one multipart/related body.

    The boundary is fresh random hex per response rather than a constant: the
    parts are whole DICOM files whose bytes are arbitrary, and any delimiter
    fixed in the source is one that some instance's pixel data eventually
    contains. The body stays a generator, so a study is never assembled in
    memory to be measured."""
    boundary = uuid.uuid4().hex
    body = _stream_parts(parts, boundary, log, stats)
    ct = f'multipart/related; type="{part_type}"; boundary={boundary}'
    return Response(body, status=status, mimetype=None, content_type=ct)


# --------------------------------------------------------------- transcoding
def _pick_target(stored: str, wanted: list) -> tuple[Optional[str], str]:
    """The first syntax in *wanted* (the client's preference order) that an
    instance stored as *stored* can be converted to here, or (None, why the
    most preferred one cannot). Header-free: transcode.check() rules on the
    two UIDs and on which codecs are installed, nothing else."""
    first = ""
    for want in wanted:
        try:
            transcode.check(stored, want)
            return want, ""
        except transcode.TranscodeError as exc:
            first = first or str(exc)
    return None, first


def _transcoded_bytes(path: str, target: str) -> bytes:
    """The Part 10 bytes of the instance at *path* converted to *target*.

    The file is read, the copy is converted in memory and written to a buffer;
    the file itself is never opened for writing. The preamble is zeroed on the
    way out for the same reason servable_chunks() zeroes it. Raises
    TranscodeError, or OSError for a file that cannot be read."""
    try:
        ds = dcmread(path)
    except OSError:
        raise
    except Exception as exc:
        raise transcode.TranscodeError("failed", f"unreadable ({exc})") from exc
    out = transcode.transcode(ds, target, in_place=True)
    clear_preamble(out)
    buf = io.BytesIO()
    out.save_as(buf, **_SAVE_KW)
    return buf.getvalue()


# 406 for what cannot be produced, 500 for what should have been and was not.
_TRANSCODE_STATUS = {"failed": 500, "not_lossless": 500}


# --------------------------------------------------------------- multipart in
def _parse_multipart_related(body: bytes, boundary: bytes,
                             complete: Optional[list] = None) -> list[tuple[dict, memoryview]]:
    """Parse a multipart/related body into [(headers, content)].

    Werkzeug only parses multipart/form-data, so this is ours. Strictly CRLF, per
    RFC 2046: a lenient parser would have to normalise line endings, and the
    parts here are binary DICOM where a rewritten 0x0A is a corrupted image.

    A trailing part with no boundary after it is dropped, not returned short —
    a body that was cut off must not parse into a plausible-looking instance.
    When *complete* is a list, ``complete[0]`` is set to whether the mandatory
    close-delimiter was seen, so the caller can refuse a truncated body rather
    than answer 200 for the parts that happened to survive.
    Preamble and epilogue are ignored, as RFC 2046 requires.

    Parts are returned as memoryviews over *body* rather than slices: a slice
    per part (and the CRLF-prefixed copy of the whole body this used to make)
    held three or four copies of a 1 GB upload at once.
    """
    parts: list[tuple[dict, memoryview]] = []
    sep = b"\r\n--" + boundary
    view = memoryview(body)
    closed = False
    # The opening boundary may sit at offset 0 with no CRLF in front of it.
    first = b"--" + boundary
    if body.startswith(first):
        pos, seplen = 0, len(first)
    else:
        pos = body.find(sep)
        seplen = len(sep)
    while pos != -1:
        cursor = pos + seplen
        if body[cursor:cursor + 2] == b"--":
            closed = True
            break                  # closing boundary
        eol = body.find(b"\r\n", cursor)
        if eol == -1:
            break
        cursor = eol + 2
        if body[cursor:cursor + 2] == b"\r\n":
            headers, cursor = {}, cursor + 2
        else:
            end = body.find(b"\r\n\r\n", cursor)
            if end == -1:
                break
            headers = {}
            for line in body[cursor:end].split(b"\r\n"):
                k, _, v = line.partition(b":")
                if v:
                    headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
            cursor = end + 4
        nxt = body.find(sep, cursor)
        if nxt == -1:
            break
        parts.append((headers, view[cursor:nxt]))
        pos, seplen = nxt, len(sep)
    if complete is not None:
        complete[:] = [closed]
    return parts


class _ViewReader(io.RawIOBase):
    """A read-only, seekable file over a memoryview that copies only what is
    read: each read() returns exactly one new bytes object, which pydicom keeps
    as the element value, so parsing a part costs the part once rather than
    twice (io.BytesIO(memoryview) copies the whole part up front)."""

    def __init__(self, view: memoryview):
        super().__init__()
        self._v = view
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        end = len(self._v) if n is None or n < 0 else min(len(self._v), self._pos + n)
        out = self._v[self._pos:end].tobytes()
        self._pos = end
        return out

    def readinto(self, b) -> int:
        data = self.read(len(b))
        b[:len(data)] = data
        return len(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self._pos, 2: len(self._v)}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def tell(self) -> int:
        return self._pos


def _boundary_of(content_type: str) -> tuple[Optional[bytes], str]:
    """(boundary, declared part type) from a multipart/related Content-Type."""
    bits = _split_outside_quotes(content_type or "", ";")
    if not bits or bits[0].strip().lower() != "multipart/related":
        return None, ""
    p = _params(bits[1:])
    b = p.get("boundary") or ""
    return (b.encode("latin-1") if b else None), (p.get("type") or "").lower()


# --------------------------------------------------------------- storage
def store_instance(server, ds: Dataset, source: str = "STOW-RS") -> str:
    """File one instance exactly as a C-STORE would and return its path.

    Same layout function (``scp.dest_path``), same storage root, same free-space
    floor, same ``_reconcile_study`` callback the receiver fires — so RIS
    matching, emergency hold-and-forward and indexing all behave identically no
    matter which protocol carried the image. Raises OSError on a refusal or a
    write failure; the caller turns that into a FailedSOPSequence entry.
    """
    cfg = server.cfg
    root = cfg.resolved("scp", "storage_dir")
    min_free_mb = int(float(cfg.scp.get("min_free_gb", 2) or 0) * 1024)
    if not _space_ok(root, min_free_mb):
        raise OSError(f"storage volume below the {min_free_mb} MB free-space floor")

    organize = bool(cfg.scp.get("organize", True))
    path = dest_path(root, ds, organize)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # A posted part is a whole Part 10 file, preamble included, which a C-STORE
    # never carries. It is zeroed on the way to disk (dicomfs.clear_preamble);
    # one that held anything is worth a line in the log.
    if clear_preamble(ds):
        server.log.warn(f"{source}: {os.path.basename(path)} arrived with a non-empty "
                        f"preamble from {_remote()} — stored with the preamble zeroed",
                        kind="store", path=path)
    # Through the same code as C-STORE (scp.store_once): crash-safe, one store
    # per SOP Instance UID at a time across both protocols, and a different
    # object under a stored UID never silently replaces it or, with organize
    # on, gets a second folder of its own.
    from .scp import CONFLICT_POLICIES, KEPT, default_quarantine_dir, store_once
    qdir = cfg.resolve_path(str(cfg.scp.get("quarantine_dir", "") or "")) \
        or default_quarantine_dir(root)
    policy = cfg.scp.get("on_conflict", "keep")
    index = getattr(server, "index", None)
    # The running receiver, when it files into this same root: its memory of
    # where it put each UID is the only record with the index off, and its
    # conflict count is the one the dashboard shows.
    receiver = getattr(server, "scp", None)
    if receiver is not None and os.path.abspath(str(getattr(receiver, "storage_dir", ""))) \
            != os.path.abspath(root):
        receiver = None
    outcome, path = store_once(ds, path, storage_dir=root, organize=organize,
                               quarantine_dir=qdir,
                               policy=policy if policy in CONFLICT_POLICIES else "keep",
                               log=server.log, audit=getattr(server, "audit", None),
                               index=index, receiver=receiver,
                               source=source, sender=_remote())
    if outcome == KEPT:
        # The archive is unchanged, so neither the index nor order matching
        # hears about a copy that was not stored. The client is told it was
        # stored: it is, in quarantine, and the error in the log says where.
        return path

    # The index is written synchronously here, unlike the C-STORE path's queued
    # write: a STOW client routinely queries for what it just posted, and a
    # background write would make that round trip a race. It is an upsert keyed
    # on the path, so the queued write that _reconcile_study may also schedule is
    # harmless.
    if index is not None:
        try:
            index.add_dataset(ds, path, "received")
        except Exception as exc:
            server.log.warn(f"{source}: stored {os.path.basename(path)} but could not index it: {exc}",
                            kind="dicomweb")

    reconcile = getattr(server, "_reconcile_study", None)
    if reconcile is not None:
        try:
            reconcile(ds, path)
        except Exception:
            pass        # the image is on disk; order matching is never worth losing it

    server.log.info(
        f"Stored {getattr(ds, 'Modality', '?')} {os.path.basename(path)} "
        f"via {source} from {_remote()}",
        kind="store", path=path,
    )
    return path


def _remote() -> str:
    try:
        return request.remote_addr or "?"
    except RuntimeError:        # called outside a request (tests, scripts)
        return "?"


def _space_ok(storage_dir: str, min_free_mb: int) -> bool:
    """Mirrors StorageSCP's disk guard: refuse before writing rather than leave a
    half-written object. Fails open when the volume can't be probed."""
    if min_free_mb <= 0:
        return True
    import shutil
    try:
        probe = storage_dir if os.path.isdir(storage_dir) else (os.path.dirname(storage_dir) or ".")
        return int(shutil.disk_usage(probe).free // (1024 * 1024)) >= min_free_mb
    except OSError:
        return True


# --------------------------------------------------------------- frames
_NATIVE_FRAME_TS = "1.2.840.10008.1.2.1"
_BIG_ENDIAN_TS = "1.2.840.10008.1.2.2"
# A frame list is a URL, and each entry used to cost a copy of the frame: a
# few kilobytes of URL could make the server allocate gigabytes.
_MAX_FRAMES_PER_REQUEST = 4096


def _frame_media(ts: str) -> Optional[str]:
    if ts == _BIG_ENDIAN_TS:
        return None             # PS3.18 8.7.3.2: Big Endian is not used with web services
    if ts in _UNCOMPRESSED_TS:
        return "application/octet-stream"
    return _TS_MEDIA.get(ts)


def _uncompressed_frames(ds: Dataset, wanted: list[int]) -> list:
    """Slice native pixel data into the requested 1-based frames, in that order.

    The bytes are handed back as stored: no windowing, no rescale, no
    photometric conversion — this is retrieval, not rendering. Raises IndexError
    for a frame number the instance does not have and ValueError when the file
    cannot be sliced at all. A frame the file is too short to hold is one of
    those: returning the bytes that are present would decode into a picture, and
    a picture that is wrong is worse than an error."""
    rows = int(getattr(ds, "Rows", 0) or 0)
    cols = int(getattr(ds, "Columns", 0) or 0)
    samples = int(getattr(ds, "SamplesPerPixel", 1) or 1)
    bits = int(getattr(ds, "BitsAllocated", 8) or 8)
    total = int(getattr(ds, "NumberOfFrames", 1) or 1)
    px = ds.get("PixelData")
    if not rows or not cols or px is None:
        raise ValueError("instance has no pixel data")
    pixels = bytes(px.value if hasattr(px, "value") else px)
    if bits == 1:
        # Bit-packed frames run into each other with no byte padding, so a frame
        # can start mid-byte. Slicing that correctly means re-packing, which is
        # image processing, not retrieval — refuse instead of returning a shifted
        # image that looks plausible.
        raise ValueError("single-bit pixel data cannot be split into frames")
    size = rows * cols * samples * (bits // 8)
    if str(getattr(ds, "PhotometricInterpretation", "") or "").strip().upper() == "YBR_FULL_422":
        # PS3.3 C.7.6.3.1.2: two values per pixel (Y plus a shared CbCr pair).
        size = rows * cols * 2 * (bits // 8)
    view = memoryview(pixels)
    out = []
    for n in wanted:
        if n < 1 or n > total:
            raise IndexError(f"frame {n} is out of range (1-{total})")
        start = (n - 1) * size
        frame = view[start:start + size]     # a view, not a copy: repeats cost nothing
        if len(frame) != size:
            raise ValueError(f"frame {n} is truncated in the stored file")
        out.append(frame)
    return out


def _encapsulated_frames(ds: Dataset, wanted: list[int]) -> list[bytes]:
    """Encapsulated frames handed back byte-for-byte as stored — no decoding, so
    no codec dependency and no re-encoding loss."""
    from pydicom import encaps
    px = ds.get("PixelData")
    if px is None:
        raise ValueError("instance has no pixel data")
    raw = bytes(px.value if hasattr(px, "value") else px)
    total = int(getattr(ds, "NumberOfFrames", 1) or 1)
    for n in wanted:
        if n < 1 or n > total:
            raise IndexError(f"frame {n} is out of range (1-{total})")
    if hasattr(encaps, "get_frame"):          # pydicom >= 3
        return [encaps.get_frame(raw, n - 1, number_of_frames=total) for n in wanted]
    frames = list(encaps.generate_pixel_data_frame(raw, total))   # pydicom 2.x
    return [frames[n - 1] for n in wanted]


# --------------------------------------------------------------- blueprint
def create_blueprint(server) -> Blueprint:
    """The /dicom-web blueprint. *server* is the PacsServer (cfg, log, index)."""
    bp = Blueprint("dicomweb", __name__, url_prefix=URL_PREFIX)
    stats = DicomWebStats()
    bp.stats = stats                     # the dashboard reads this via status()

    def cfg():
        return server.cfg

    def index():
        idx = getattr(server, "index", None)
        if idx is None:
            raise RuntimeError("the instance index is not available")
        return idx

    def base_url() -> str:
        return request.url_root.rstrip("/") + URL_PREFIX

    def roots() -> list[str]:
        """Every folder we are allowed to serve a file from — see
        Config.storage_roots() for which they are and why the outgoing folder
        is among them. Nothing extra is exposed by including it: servable()
        only ever serves a path the index holds, and the index holds parsed
        DICOM files rather than whatever else the folder contains.
        """
        return cfg().storage_roots()

    def servable(path: str) -> bool:
        """The index is a cache, not an authority: a poisoned or stale row must
        never talk us into reading outside the storage roots. The check itself
        is dicomfs.servable(), shared with the Query/Retrieve SCP so the two
        retrieval paths cannot answer it differently."""
        return _servable(path, roots())

    # ---- gate + CORS ------------------------------------------------------
    @bp.before_request
    def _gate():
        if request.method == "OPTIONS":
            return None                  # preflight is answered even when disabled
        if not cfg().dicomweb.get("enabled", False):
            return _error(503, "DICOMweb is disabled (config: dicomweb.enabled)")
        if getattr(server, "index", None) is None:
            return _error(503, "the instance index is not available")
        return None

    def _allowed_origin() -> Optional[str]:
        """Exact-match against dicomweb.cors_origins. A wildcard would let any
        page the operator has open read their whole archive off localhost, so
        '*' is honoured only if the operator wrote it themselves."""
        origin = request.headers.get("Origin")
        if not origin:
            return None
        allowed = cfg().dicomweb.get("cors_origins") or []
        if not isinstance(allowed, list):
            return None
        allowed = [str(a).strip() for a in allowed]
        if origin in allowed:
            return origin
        return origin if "*" in allowed else None

    @bp.after_request
    def _cors(resp):
        origin = _allowed_origin()
        if origin:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Private-Network"] = "true"
            resp.headers["Access-Control-Expose-Headers"] = "Content-Type, Warning"
            resp.headers["Vary"] = "Origin"
            if request.method == "OPTIONS":
                resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
                resp.headers["Access-Control-Allow-Headers"] = \
                    "Content-Type, Accept, Authorization, X-Carino, X-Carino-Token"
                resp.headers["Access-Control-Max-Age"] = "600"
        return resp

    # ---- QIDO-RS ----------------------------------------------------------
    def _header_extras(ds_out: Dataset, path: str, keywords: list[str]) -> None:
        """Copy *keywords* off the instance header on disk into *ds_out*.

        This is the only point at which answering a query opens an instance
        file, which is what _HEADER_READ_MAX is budgeting. Every failure
        is silent — an unreadable file, a file outside the storage roots, an
        element the dictionary refuses — because includefield asks for extras
        and no extra is worth failing a query over. An attribute the file does
        not carry is skipped rather than blanked, so the placeholder _blank()
        seeded survives instead of being replaced by something invented.
        """
        if not keywords or not servable(path):
            return
        try:
            hdr = dcmread(path, stop_before_pixels=True)
        except Exception:
            return
        for kw in keywords:
            tag = tag_for_keyword(kw)
            if tag is None or tag not in hdr:
                continue
            try:
                ds_out[tag] = hdr[tag]
            except Exception:
                pass

    # The three builders below share one shape: seed the level's required returns
    # blank, write whatever the index row can answer over the top, and only then
    # spend a header read on includefield extras. The order is the contract — a
    # real value has to be able to overwrite its own placeholder, and the read
    # comes last because it is the only step that costs a file open. *reads_left*
    # is the shared budget described in _qido.
    def _study_object(row: dict, extras: list[str], reads_left: list[int]) -> dict:
        ds = Dataset()
        _blank(ds, "study")
        _set(ds, "StudyInstanceUID", row.get("StudyInstanceUID", ""))
        _set(ds, "StudyDate", row.get("StudyDate", ""))
        _set(ds, "StudyTime", row.get("StudyTime", ""))
        _set(ds, "AccessionNumber", row.get("AccessionNumber", ""))
        _set(ds, "ModalitiesInStudy", row.get("ModalitiesInStudy") or [])
        _set(ds, "StudyDescription", row.get("StudyDescription", ""))
        _set(ds, "PatientName", row.get("PatientName", ""))
        _set(ds, "PatientID", row.get("PatientID", ""))
        _set(ds, "NumberOfStudyRelatedSeries", int(row.get("NumberOfStudyRelatedSeries", 0)))
        _set(ds, "NumberOfStudyRelatedInstances", int(row.get("NumberOfStudyRelatedInstances", 0)))
        _set(ds, "InstanceAvailability", "ONLINE")
        _set(ds, "RetrieveURL", f"{base_url()}/studies/{row.get('StudyInstanceUID', '')}")
        if extras and reads_left[0] > 0:
            rows = index().query_instances(study_uid=row.get("StudyInstanceUID"), limit=1)
            if rows:
                reads_left[0] -= 1
                _header_extras(ds, rows[0]["path"], extras)
        return _to_json(ds)

    def _series_object(row: dict, extras: list[str], reads_left: list[int]) -> dict:
        ds = Dataset()
        _blank(ds, "series")
        _set(ds, "StudyInstanceUID", row.get("StudyInstanceUID", ""))
        _set(ds, "SeriesInstanceUID", row.get("SeriesInstanceUID", ""))
        _set(ds, "Modality", row.get("Modality", ""))
        _set(ds, "SeriesNumber", row.get("SeriesNumber"))
        _set(ds, "SeriesDescription", row.get("SeriesDescription", ""))
        _set(ds, "NumberOfSeriesRelatedInstances", int(row.get("NumberOfSeriesRelatedInstances", 0)))
        _set(ds, "InstanceAvailability", "ONLINE")
        _set(ds, "RetrieveURL", f"{base_url()}/studies/{row.get('StudyInstanceUID', '')}"
                                f"/series/{row.get('SeriesInstanceUID', '')}")
        if extras and reads_left[0] > 0:
            rows = index().query_instances(series_uid=row.get("SeriesInstanceUID"), limit=1)
            if rows:
                reads_left[0] -= 1
                _header_extras(ds, rows[0]["path"], extras)
        return _to_json(ds)

    def _instance_object(row: dict, extras: list[str], reads_left: list[int]) -> dict:
        ds = Dataset()
        _blank(ds, "instance")
        _set(ds, "StudyInstanceUID", row.get("StudyInstanceUID", ""))
        _set(ds, "SeriesInstanceUID", row.get("SeriesInstanceUID", ""))
        _set(ds, "SOPInstanceUID", row.get("SOPInstanceUID", ""))
        _set(ds, "SOPClassUID", row.get("SOPClassUID", ""))
        _set(ds, "InstanceNumber", row.get("InstanceNumber"))
        _set(ds, "Modality", row.get("Modality", ""))
        _set(ds, "InstanceAvailability", "ONLINE")
        # 00083002, not the file-meta 00020010: this is the "what you would get
        # if you retrieved me" advertisement, which is what a viewer needs.
        _set(ds, "AvailableTransferSyntaxUID", row.get("TransferSyntaxUID", ""))
        _set(ds, "RetrieveURL", f"{base_url()}/studies/{row.get('StudyInstanceUID', '')}"
                                f"/series/{row.get('SeriesInstanceUID', '')}"
                                f"/instances/{row.get('SOPInstanceUID', '')}")
        if extras and reads_left[0] > 0:
            reads_left[0] -= 1
            _header_extras(ds, row.get("path", ""), extras)
        return _to_json(ds)

    def _qido(level: str, study_uid: Optional[str] = None, series_uid: Optional[str] = None):
        """All of QIDO-RS: every route below is this function with a level.

        204 with no body when nothing matches, 406 when the client will not take
        DICOM JSON, 500 only when the index itself failed. Everything softer than
        that — an ignored matching key, a capped limit — travels in a Warning
        header on an otherwise normal response, because each of those still
        describes an answer the client can use. A row that cannot be rendered is
        the one exception: it is logged and reduced to its Study Instance UID so
        the study stays retrievable, and the response says nothing about it.
        """
        if not _accepts_json(request.headers.get("Accept", "")):
            return _error(406, "only application/dicom+json is available for QIDO-RS")
        filters, warns = _parse_filters(request.args)
        limit, offset, pw = _parse_paging(request.args)
        warns += pw
        extras, _wants_all = _parse_include(request.args, level)
        idx = index()
        try:
            # One row past the page, so "truncated" is said only when there is
            # really more — not when the result exactly fills the limit.
            if level == "study":
                rows = idx.query_studies(filters, limit=limit + 1, offset=offset)
            elif level == "series":
                rows = idx.query_series(study_uid, filters, limit=limit + 1, offset=offset)
            else:
                rows = idx.query_instances(study_uid, series_uid, filters,
                                           limit=limit + 1, offset=offset)
        except Exception as exc:
            stats.bump("errors")
            server.log.error(f"DICOMweb query failed: {exc}", kind="dicomweb")
            return _error(500, f"query failed: {exc}")
        stats.bump("queries")
        if len(rows) > limit:
            rows = rows[:limit]
            warns.append(f"result truncated at {limit}; use offset to page")
        # One mutable budget shared by every row rather than one per row:
        # includefield is what turns a query into file opens, and the cost that
        # has to be capped is the whole page's.
        reads_left = [_HEADER_READ_MAX]
        build = {"study": _study_object, "series": _series_object}.get(level, _instance_object)
        objs = []
        for row in rows:
            try:
                objs.append(build(row, extras, reads_left))
            except Exception as exc:
                # A single unrepresentable row must not blank the whole query;
                # emit its identity so the study is still retrievable and say so.
                stats.bump("errors")
                server.log.warn(f"DICOMweb: could not render a {level} result: {exc}", kind="dicomweb")
                objs.append({"0020000D": {"vr": "UI", "Value": [row.get("StudyInstanceUID", "")]}})
        if not objs:
            # PS3.18: no match is 204 with no body, NOT 200 with an empty array.
            resp = Response(status=204)
            if warns:
                resp.headers["Warning"] = _warning_header(warns)
            return resp
        return _json_response(objs, warnings=warns)

    @bp.get("/studies", strict_slashes=False)
    def qido_studies():
        return _qido("study")

    @bp.get("/studies/<study>/series", strict_slashes=False)
    def qido_study_series(study):
        return _qido("series", study_uid=study)

    @bp.get("/studies/<study>/series/<series>/instances", strict_slashes=False)
    def qido_series_instances(study, series):
        return _qido("instance", study_uid=study, series_uid=series)

    @bp.get("/studies/<study>/instances", strict_slashes=False)
    def qido_study_instances(study):
        return _qido("instance", study_uid=study)

    @bp.get("/series", strict_slashes=False)
    def qido_series():
        return _qido("series")

    @bp.get("/instances", strict_slashes=False)
    def qido_instances():
        return _qido("instance")

    # ---- WADO-RS retrieve -------------------------------------------------
    def _rows_for(study=None, series=None, sop=None) -> list[dict]:
        """Index rows for a WADO target, ordered the way the study reads.

        limit=0 is the index's "everything". Retrieval is the one place paging
        must not happen: a page boundary here would hand a viewer a study short
        by however many instances, with a 200 on it and nothing to notice.
        """
        if sop is not None and (not sop or any(c in sop for c in "*?\\")):
            # {instance} is one SOP Instance UID (PS3.18 10.4.1), never a
            # pattern: '*' used to return every instance in the series.
            return []
        idx = index()
        rows = idx.query_instances(study_uid=study, series_uid=series,
                                   filters={"SOPInstanceUID": sop} if sop else None,
                                   limit=0)
        if sop:
            rows = [r for r in rows if r.get("SOPInstanceUID") == sop]
        # The index picks the newest copy of each instance; when that file has
        # gone and an older copy still exists, serve the one that is there.
        for r in rows:
            p = r.get("path", "")
            if p and not os.path.isfile(p):
                alt = None
                try:
                    alt = idx.get_instance_path(r.get("SOPInstanceUID") or "")
                except Exception:
                    alt = None
                if alt:
                    r["path"] = alt
        # The index orders instances by InstanceNumber alone, which at study level
        # interleaves the series: slice 1 of every series, then slice 2 of every
        # series. Nothing is lost — each part is a complete Part 10 object and a
        # viewer re-sorts after parsing — but viewers that render parts as they
        # arrive show a study assembling itself out of order for the whole
        # download. Series-then-instance costs one sort and makes the stream read
        # the way the study does. None sorts last, as in the index.
        def rank(v: Any) -> tuple:
            # Junk in a number column must not raise here: a TypeError mid-sort
            # would 500 a retrieve, which is a study not delivered.
            try:
                return (0, int(v))
            except (TypeError, ValueError):
                return (1, 0)

        def order(row: dict) -> tuple:
            return (rank(row.get("SeriesNumber")), row.get("SeriesInstanceUID") or "",
                    rank(row.get("InstanceNumber")), row.get("SOPInstanceUID") or "")
        return sorted(rows, key=order)

    def _retrieve(rows: list[dict], label: str):
        """Answer a WADO-RS retrieve for *rows* as one multipart/related body.

        404 when the resource is unknown or nothing under it can be read, 406
        when the client insists on a media type or a transfer syntax we do not
        hold, 206 when instances are missing, and 200 only when the response
        really is everything the resource contains. The transfer-syntax check is
        per row, so a study stored in mixed syntaxes refuses on the first
        instance that disagrees rather than sending the matching half.
        """
        ok, wanted_ts = _accepts_dicom_parts(request.headers.get("Accept", ""))
        if not ok:
            return _error(406, 'only multipart/related; type="application/dicom" is available')
        if not rows:
            return _error(404, f"no instances found for {label}")
        parts, missing, converting = [], 0, 0
        for row in rows:
            path = row.get("path", "")
            ts = row.get("TransferSyntaxUID") or "1.2.840.10008.1.2.1"
            target = None
            if wanted_ts is not None and ts not in wanted_ts:
                # Decided for every row before a byte is sent, so a study in
                # mixed syntaxes is refused whole on the first instance that
                # cannot be converted, never half-delivered.
                target, why = _pick_target(ts, wanted_ts)
                if target is None:
                    return _error(406, f"an instance is stored as {ts_name(ts)} ({ts}) and "
                                       f"cannot be converted to what was asked for: {why}")
            if not servable(path):
                missing += 1
                server.log.warn(f"DICOMweb retrieve: {label} references a file that is gone "
                                f"or outside the storage folders ({path})", kind="dicomweb")
                continue
            if target is None:
                parts.append((path, f'application/dicom; transfer-syntax={ts}'))
                continue
            try:
                # The size cap needs the header, so it is asked here too: a
                # study is refused up front rather than cut off at the one
                # instance too large to decode.
                transcode.check_size(dcmread(path, stop_before_pixels=True))
            except transcode.TranscodeError as exc:
                return _error(406, f"an instance stored as {ts_name(ts)} cannot be converted "
                                   f"to {ts_name(target)}: {exc}")
            except Exception:
                pass                    # unreadable: the conversion below says so
            converting += 1
            parts.append((path, f'application/dicom; transfer-syntax={target}',
                          (lambda p=path, t=target: _transcoded_bytes(p, t))))
        if not parts:
            return _error(404, f"no readable instances for {label}")
        if len(parts) == 1 and len(parts[0]) > 2:
            # One instance: converted before the status line goes out, so a
            # failure is a status the client can read instead of a cut stream.
            try:
                parts = [(parts[0][0], parts[0][1], parts[0][2]())]
            except transcode.TranscodeError as exc:
                stats.bump("errors")
                server.log.warn(f"DICOMweb retrieve: {label}: {exc}", kind="dicomweb")
                return _error(_TRANSCODE_STATUS.get(exc.reason, 406), str(exc))
            except OSError as exc:
                stats.bump("errors")
                return _error(404, f"no readable instances for {label} ({exc})")
        if converting:
            server.log.info(f"DICOMweb retrieve: {label}: {converting} instance(s) converted "
                            f"to the transfer syntax the client asked for", kind="dicomweb")
        # 206 is the standard's way of saying "this is the study, minus what we
        # could not read" — better than a 200 that quietly under-delivers.
        return _multipart_response(parts, "application/dicom",
                                   206 if missing else 200, server.log, stats)

    @bp.get("/studies/<study>")
    def wado_study(study):
        return _retrieve(_rows_for(study=study), f"study {study}")

    @bp.get("/studies/<study>/series/<series>")
    def wado_series(study, series):
        return _retrieve(_rows_for(study=study, series=series), f"series {series}")

    @bp.get("/studies/<study>/series/<series>/instances/<sop>")
    def wado_instance(study, series, sop):
        return _retrieve(_rows_for(study=study, series=series, sop=sop), f"instance {sop}")

    # ---- WADO-RS metadata -------------------------------------------------
    def _metadata(rows: list[dict], label: str):
        """Instance metadata as DICOM JSON: the whole header of every instance.

        Read from the files, not from the index: metadata means everything the
        modality sent, and the index holds only the columns queries match on. A file that cannot be read is skipped and logged, and — unlike the
        retrieve path next door — the response does not say so; only a resource
        with nothing readable in it becomes a 404.
        """
        if not _accepts_json(request.headers.get("Accept", "")):
            return _error(406, "only application/dicom+json metadata is available")
        if not rows:
            return _error(404, f"no instances found for {label}")
        out = []
        for row in rows:
            path = row.get("path", "")
            if not servable(path):
                continue
            # The JSON rendering is inside the try as well as the read: a file
            # pydicom reads can still fail to serialise, and outside the try
            # that failure was a 500 for every instance in the study.
            try:
                ds = dcmread(path, stop_before_pixels=True)
                obj = _to_json(ds)
            except Exception as exc:
                stats.bump("errors")
                server.log.warn(f"DICOMweb metadata: could not read {path}: {exc}", kind="dicomweb")
                continue
            # Bulk data (pixels) is omitted, so the transfer syntax is the only
            # way a viewer can tell how the frames it fetches next are encoded.
            ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
            if ts:
                obj["00020010"] = {"vr": "UI", "Value": [str(ts)]}
            out.append(obj)
        if not out:
            return _error(404, f"no readable instances for {label}")
        return _json_response(out)

    @bp.get("/studies/<study>/metadata")
    def wado_study_metadata(study):
        return _metadata(_rows_for(study=study), f"study {study}")

    @bp.get("/studies/<study>/series/<series>/metadata")
    def wado_series_metadata(study, series):
        return _metadata(_rows_for(study=study, series=series), f"series {series}")

    @bp.get("/studies/<study>/series/<series>/instances/<sop>/metadata")
    def wado_instance_metadata(study, series, sop):
        return _metadata(_rows_for(study=study, series=series, sop=sop), f"instance {sop}")

    # ---- WADO-RS frames ---------------------------------------------------
    @bp.get("/studies/<study>/series/<series>/instances/<sop>/frames/<frames>")
    def wado_frames(study, series, sop, frames):
        """WADO-RS frame retrieval. Frame numbers are 1-based, as in PS3.3.

        The part media type follows the instance's transfer syntax, with one
        exception: frames of a compressed instance are decoded to native
        application/octet-stream (Explicit VR Little Endian, PS3.18 Table
        8.7.3-4) when that is what the client asks for and the codec is
        installed (pacs.transcode.decode_frames, which also refuses a YBR source
        whose decoded colour space would not match its metadata). Any other
        media type is a 406 — frames are never re-compressed. A frame number
        the instance does not have is a 404 —
        the frame genuinely does not exist — while a list that is not numbers is
        a 400, because that request never parsed.
        """
        try:
            wanted = [int(n) for n in frames.split(",") if n.strip()]
        except ValueError:
            return _error(400, "frame list must be comma-separated numbers")
        if not wanted:
            return _error(400, "no frames requested")
        if len(wanted) > _MAX_FRAMES_PER_REQUEST:
            return _error(400, f"at most {_MAX_FRAMES_PER_REQUEST} frames per request")
        rows = _rows_for(study=study, series=series, sop=sop)
        if len(rows) != 1 or not servable(rows[0].get("path", "")):
            return _error(404, f"instance {sop} not found")
        row = rows[0]
        ts = row.get("TransferSyntaxUID") or ""
        accept = request.headers.get("Accept", "")
        media = _frame_media(ts)
        # Labelled with the syntax the BYTES are in: native pixels are always
        # handed back little-endian explicit (pydicom has already inflated a
        # deflated file), which is the one syntax Table 8.7.3-4 allows here.
        part_ts = _NATIVE_FRAME_TS if ts in _UNCOMPRESSED_TS else ts
        decode = False
        if media is None or not _accepts_frames(accept, media, part_ts):
            native = "application/octet-stream"
            if (media is not None and ts not in _UNCOMPRESSED_TS
                    and _accepts_frames(accept, native, _NATIVE_FRAME_TS)):
                try:
                    transcode.check(ts, _NATIVE_FRAME_TS)
                except transcode.TranscodeError as exc:
                    return _error(406, f"frames of this {ts_name(ts)} instance cannot be "
                                       f"decoded to {native}: {exc}")
                decode, media, part_ts = True, native, _NATIVE_FRAME_TS
            elif media is None:
                return _error(406, f"frames of {ts_name(ts)} ({ts}) instances are not served")
            else:
                also = (f', or type="application/octet-stream"; transfer-syntax={_NATIVE_FRAME_TS}'
                        if ts not in _UNCOMPRESSED_TS and transcode.can_decode(ts) else "")
                return _error(406, f'only multipart/related; type="{media}"; transfer-syntax={part_ts}'
                                   f'{also} is available for these frames (frames are never '
                                   f're-compressed)')
        try:
            ds = dcmread(row["path"])
            total = int(getattr(ds, "NumberOfFrames", 1) or 1)
            if len(wanted) > max(total, 1) * 4:
                return _error(400, f"{len(wanted)} frames requested from a {total}-frame instance")
            if decode:
                for n in wanted:
                    if n < 1 or n > total:
                        raise IndexError(f"frame {n} is out of range (1-{total})")
                data = transcode.decode_frames(ds, wanted)
            else:
                data = (_uncompressed_frames(ds, wanted) if ts in _UNCOMPRESSED_TS
                        else _encapsulated_frames(ds, wanted))
        except IndexError as exc:
            return _error(404, str(exc))
        except transcode.TranscodeError as exc:
            stats.bump("errors")
            server.log.warn(f"DICOMweb frames: {row['path']}: {exc}", kind="dicomweb")
            return _error(_TRANSCODE_STATUS.get(exc.reason, 406), str(exc))
        except Exception as exc:
            stats.bump("errors")
            server.log.warn(f"DICOMweb frames: {row['path']}: {exc}", kind="dicomweb")
            return _error(500, f"could not extract frames: {exc}")

        boundary = uuid.uuid4().hex
        # Raw octets describe nothing about themselves: the transfer syntax is
        # what tells the client the byte order and the packing of what it just
        # received. A compressed part needs no such parameter — image/jpeg
        # already says how to decode the bytes.
        ct = f'{media}; transfer-syntax={part_ts}'

        def gen():
            for frame in data:
                yield _multipart_headers(boundary, ct)
                yield frame.tobytes() if isinstance(frame, memoryview) else frame
                yield b"\r\n"
            yield f"--{boundary}--\r\n".encode("ascii")

        stats.bump("retrieved")
        return Response(gen(), status=200,
                        content_type=f'multipart/related; type="{media}"; boundary={boundary}')

    # ---- STOW-RS ----------------------------------------------------------
    def _sop_ref(ds: Dataset, study_uid: str) -> dict:
        """One ReferencedSOPSequence item: SOP Class (0008,1150), SOP Instance
        (0008,1155) and the RetrieveURL (0008,1190) that fetches it back."""
        return {
            "00081150": {"vr": "UI", "Value": [str(getattr(ds, "SOPClassUID", "") or "")]},
            "00081155": {"vr": "UI", "Value": [str(getattr(ds, "SOPInstanceUID", "") or "")]},
            "00081190": {"vr": "UR", "Value": [
                f"{base_url()}/studies/{study_uid}"
                f"/series/{getattr(ds, 'SeriesInstanceUID', '')}"
                f"/instances/{getattr(ds, 'SOPInstanceUID', '')}"]},
        }

    def _fail(failed: list, other: list, ds: Optional[Dataset], reason: int) -> None:
        """File one failure into the sequence PS3.18 Annex I has for it.

        FailedSOPSequence items are SOP Instance References, where
        ReferencedSOPClassUID and ReferencedSOPInstanceUID are both Type 1 — so a
        part we could not parse, or one whose UIDs are missing, has nothing to put
        in an item there. Table I.1-1 gives OtherFailuresSequence (0008,119A) for
        exactly that: failures not associated with a specific SOP Instance, each
        item carrying the Failure Reason alone. Emitting a reference to the empty
        UID instead would be a malformed item AND a claim that some instance with
        no identity failed, which no client can act on.
        """
        cls = str(getattr(ds, "SOPClassUID", "") or "") if ds is not None else ""
        sop = str(getattr(ds, "SOPInstanceUID", "") or "") if ds is not None else ""
        if cls and sop:
            failed.append({
                "00081150": {"vr": "UI", "Value": [cls]},
                "00081155": {"vr": "UI", "Value": [sop]},
                "00081197": {"vr": "US", "Value": [reason]},
            })
        else:
            other.append({"00081197": {"vr": "US", "Value": [reason]}})

    try:
        stow_limit = max(1, int(server.cfg.dicomweb.get("max_concurrent_stow", 2) or 2))
    except Exception:
        stow_limit = 2
    stow_slots = threading.BoundedSemaphore(stow_limit)

    @bp.post("/studies", strict_slashes=False)
    @bp.post("/studies/<study>")
    def stow(study: Optional[str] = None):
        """STOW-RS: file the instances carried in a multipart/related body.

        200 when every part landed, 202 when some did, 409 when none did.
        Instances are filed one at a time and a failure never unwinds what
        already succeeded: there is no transaction across a multipart body, and
        most of a study on disk is worth more than none of it. 415 is a body we
        cannot read as application/dicom parts and 413 one we refuse to read at
        all; both happen before anything is written.

        With a study in the path, a part belonging to a different one is refused
        instead of being filed where it truly belongs — the client asserted
        where it was posting, and that assertion is either true or worth an
        error.
        """
        if not cfg().dicomweb.get("allow_stow", True):
            return _error(403, "STOW-RS is disabled (config: dicomweb.allow_stow)")
        boundary, declared = _boundary_of(request.headers.get("Content-Type", ""))
        if boundary is None:
            return _error(415, 'STOW-RS requires multipart/related; type="application/dicom"')
        if declared and declared != "application/dicom":
            return _error(415, f"unsupported part type '{declared}'; only application/dicom is accepted")
        # Bound the READ, not the result. Content-Length is absent under
        # Transfer-Encoding: chunked, so a size check after get_data() is a check
        # on memory already committed — an unbounded chunked POST buffers until the
        # OOM killer takes this process, and with it the SCP, the forwarder and
        # every other DICOM service in it. _read_stow_body does the bounding
        # itself, because the per-request limit below does not exist on every
        # Flask requirements.txt allows.
        #
        # Flask 3.1 and later let a request raise its own max_content_length,
        # which overrides an app-wide MAX_CONTENT_LENGTH that would otherwise cut
        # the stream short; it must be set before anything touches
        # request.stream (which caches the limited wrapper on first use). Before
        # 3.1 the attribute is a read-only property over the app config, and
        # assigning it raised AttributeError: every STOW answered 500.
        try:
            request.max_content_length = _STOW_MAX_BYTES + 1
        except AttributeError:
            pass
        # Each STOW holds its body in memory while it is parsed, so the number
        # in flight at once is bounded: a handful of parallel 1 GB uploads would
        # otherwise take the whole process — and the receiver with it — down.
        if not stow_slots.acquire(blocking=False):
            server.log.warn(f"STOW-RS: refused an upload from {request.remote_addr or '?'} — "
                            f"{stow_limit} already in progress", kind="dicomweb")
            resp = _error(503, f"too many concurrent STOW-RS uploads (limit {stow_limit}); retry shortly")
            resp.headers["Retry-After"] = "5"
            return resp
        try:
            return _stow_body(study, boundary)
        finally:
            stow_slots.release()

    def _read_stow_body() -> tuple[bytes | bytearray, bool]:
        """(body, over the limit). Reads at most _STOW_MAX_BYTES + 1 bytes.

        The extra byte is load-bearing: a read that stopped AT the ceiling would
        hand back a body of exactly the ceiling, silently truncated. One byte
        past it turns that into a length we can test — a truncated multipart
        would otherwise parse into fewer instances than the client sent and be
        answered 200.

        A bytearray rather than bytes: the multipart parser only searches and
        slices it, and bytes() would copy up to a gigabyte once more."""
        declared = request.content_length
        if declared is not None and declared > _STOW_MAX_BYTES:
            return b"", True                # refused before a byte is read
        cap = _STOW_MAX_BYTES + 1
        buf = bytearray()
        try:
            stream = request.stream
            while len(buf) < cap:
                chunk = stream.read(min(_CHUNK, cap - len(buf)))
                if not chunk:
                    break
                buf += chunk
        except RequestEntityTooLarge:
            return b"", True                # werkzeug's own limit, where it has one
        return buf, len(buf) > _STOW_MAX_BYTES

    def _stow_body(study: Optional[str], boundary: bytes):
        body, over = _read_stow_body()
        if over:
            server.log.warn(f"STOW-RS: refused a body over the "
                            f"{_STOW_MAX_BYTES // (1024 * 1024)} MB limit from "
                            f"{request.remote_addr or '?'}", kind="dicomweb")
            return _error(413, f"request larger than the {_STOW_MAX_BYTES // (1024 * 1024)} MB STOW limit")
        complete: list = [False]
        parts = _parse_multipart_related(body, boundary, complete)
        if not parts:
            return _error(400, "no multipart/related parts found (CRLF boundaries are required)")
        if not complete[0]:
            # RFC 2046: the close-delimiter is mandatory. A body without one was
            # cut off in transit, and answering 200 for the parts that survived
            # would tell the client every instance it sent was stored.
            server.log.warn(f"STOW-RS: refused a truncated body (no closing boundary) from "
                            f"{request.remote_addr or '?'}", kind="dicomweb")
            return _error(400, "multipart/related body has no closing boundary — it was truncated")

        stored: list[dict] = []
        failed: list[dict] = []
        other: list[dict] = []
        # A study in the PATH is an assertion every part must satisfy. Without
        # one, POST /studies accepts instances of any number of studies.
        required = study or ""
        target = study or ""
        for headers, content in parts:
            ctype = (headers.get("content-type") or "application/dicom").split(";")[0].strip().lower()
            if ctype != "application/dicom":
                stats.bump("failed")
                _fail(failed, other, None, 0x0122)          # SOP Class not supported
                continue
            try:
                ds = dcmread(_ViewReader(content))
            except Exception as exc:
                stats.bump("failed")
                _fail(failed, other, None, 0xC000)          # cannot understand
                server.log.warn(f"STOW-RS: rejected an unreadable part: {exc}", kind="dicomweb")
                continue
            # Identity before anything is written: an instance with no (or no
            # valid) SOP Instance / SOP Class / Study / Series UID cannot be
            # filed under a name of its own, and used to overwrite its siblings
            # as unknown.dcm while every one was reported stored.
            bad = [k for k in ("SOPClassUID", "SOPInstanceUID", "StudyInstanceUID",
                               "SeriesInstanceUID")
                   if not valid_uid(getattr(ds, k, ""))]
            meta_sop = str(getattr(getattr(ds, "file_meta", None),
                                   "MediaStorageSOPInstanceUID", "") or "").strip().rstrip("\x00")
            if not bad and meta_sop and meta_sop != str(ds.SOPInstanceUID).strip():
                bad.append("MediaStorageSOPInstanceUID (does not match SOPInstanceUID)")
            if bad:
                stats.bump("failed")
                _fail(failed, other, ds if "SOPInstanceUID" not in bad and "SOPClassUID" not in bad
                      else None, 0xA900)                    # does not match SOP Class
                server.log.warn(f"STOW-RS: rejected a part with missing or invalid "
                                f"{', '.join(bad)}", kind="dicomweb")
                continue
            uid = str(getattr(ds, "StudyInstanceUID", "") or "")
            if required and uid != required:
                stats.bump("failed")
                _fail(failed, other, ds, 0x0110)            # processing failure
                server.log.warn(f"STOW-RS: instance belongs to study {uid}, "
                                f"not the requested {required}", kind="dicomweb")
                continue
            try:
                store_instance(server, ds, source="STOW-RS")
            except Exception as exc:
                stats.bump("failed")
                resource = isinstance(exc, OSError) and getattr(exc, "errno", None) in _RESOURCE_ERRNOS
                floor = isinstance(exc, OSError) and "free-space floor" in str(exc)
                _fail(failed, other, ds, 0xA700 if (resource or floor) else 0x0110)
                server.log.error(f"STOW-RS: could not store {getattr(ds, 'SOPInstanceUID', '?')}: {exc}",
                                 kind="dicomweb")
                continue
            stats.bump("stored")
            stored.append(_sop_ref(ds, uid))
            if not target:
                target = uid

        # RetrieveURL is Type 2 in Table I.1-1: it must be PRESENT, and may be
        # zero-length. So it always ships — but with no value when every part
        # failed and there is no study UID, because ".../studies/" would send a
        # client chasing a URL that cannot resolve. Zero-length says "no study to
        # retrieve" in the standard's own vocabulary; omitting it says "this
        # server does not implement the attribute", which is a different claim.
        payload: dict = {"00081190": {"vr": "UR"}}
        if target:
            payload["00081190"]["Value"] = [f"{base_url()}/studies/{target}"]
        if stored:
            payload["00081199"] = {"vr": "SQ", "Value": stored}
        if failed:
            payload["00081198"] = {"vr": "SQ", "Value": failed}
        if other:
            payload["0008119A"] = {"vr": "SQ", "Value": other}
        status = 200 if stored and not (failed or other) else (202 if stored else 409)
        return _json_response(payload, status=status)

    return bp
