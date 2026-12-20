"""Emergency RIS — order intake (HL7 v2 over MLLP + manual entry) and study
reconciliation.

Purpose is two-fold:

  * **Testing** — a lightweight endpoint that receives HL7 ``ORM^O01`` order
    messages (over MLLP) so you can exercise a RIS→PACS feed without a real RIS,
    and lets you hand-key orders in from the dashboard.
  * **Emergency fallback** — when the real RIS (or its worklist feed to the
    modality) is down, orders still land here.  A technician reads the order,
    types the demographics into the modality **by hand**, and — critically —
    keys the order's short **Accession Number** into the modality so the study
    that comes back can be matched to the order.

Flow (see the module design notes):

  1. Order arrives — via ``ORM^O01`` on the MLLP listener, or the manual "New
     order" form.  It lands in the :class:`OrderStore` with status ``open``.
     A message about an order already here is an **amendment or a cancellation**,
     not a second order: :meth:`OrderStore.apply` recognises it by placer/filler
     order number or accession and honours ORC-1.  This matters more than it
     looks — two open orders for one accession carry two different Study
     Instance UIDs, and the modality can then burn the wrong one into the exam.
  2. The dashboard displays open orders + the accession the tech must type in.
  3. When the study is C-STORE'd to the receiver, :meth:`OrderStore.match`
     looks for an open order by Accession Number (primary) or Patient ID
     (fallback).  On a hit the order is **closed and archived** — never erased,
     so there's an audit trail — and the match is logged.
  4. Image delivery is **never gated** on a match: the study is stored (and
     forwarded by the existing pipeline) regardless.  A no-match study simply
     leaves its order open, flagged for manual reconciliation.

HL7 note: parsing is a deliberately small, dependency-free pipe-delimited
reader (MSH / PID / ORC / OBR) — enough for order intake and a conformant ACK.
It is intentionally lenient (real-world ORMs vary wildly); swap in ``hl7apy`` /
``python-hl7`` later if you need full segment validation.  Framing is MLLP:
each message is wrapped ``<VT> … <FS><CR>`` (0x0B … 0x1C 0x0D) on a plain TCP
stream.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import threading
import time
import uuid
from typing import Callable, Optional

from .logbuf import LogBuffer
from .netclaim import claim

# ---- MLLP framing bytes (Minimal Lower Layer Protocol) --------------------
VT = 0x0B          # <SB> start-block, precedes the message
FS = 0x1C          # <EB> end-block, follows the message
CR = 0x0D          # carriage return, terminates the frame

# Fields we lift out of an HL7 order and keep on an order record.  Names match
# the identity dict used by the ingest/pending pipeline so a matched order can
# later coerce a study's tags with no translation layer.  The scheduling fields
# (station_aet … study_uid) feed the Modality Worklist and make study↔order
# matching exact — see docs/ris-emergency-design.md.
ORDER_FIELDS = (
    "accession", "patient_id", "patient", "patient_name",
    "patient_birthdate", "patient_sex",
    # For the patient whose date of birth nobody knows. A birth year alone is
    # not a date, and a day and month made up to complete one would be burned
    # into every image of the exam. Whole years as typed ("65") or a DICOM age
    # ("065Y", "018M"); mwl._age_value decides what a worklist can carry.
    "patient_age",
    "study_desc", "modality", "scheduled_dt", "referring", "priority",
    # Why the exam was requested, in the requester's words. Served as Reason
    # for the Requested Procedure (0040,1002). Neither this nor patient_age is
    # read from HL7: parse_order lifts neither, so an amendment leaves both
    # as they were.
    "indication",
    "station_aet", "station_name", "sps_id", "procedure_id", "study_uid",
    # The order's identity as the sending system knows it. ORC-2 is assigned by
    # the placer (the ordering system), ORC-3 by the filler (the performing
    # one, often later). They are what make a second message about the same
    # order recognisable as such — see IDENTITY_FIELDS.
    "placer_order_number", "filler_order_number",
)

# Who created an order — and therefore who may end it.
#
# This is an authority boundary, not a label. Carino owns what it created: it
# may complete those orders and it may cancel them. An order the real RIS
# created belongs to the RIS. Carino will serve it on a worklist and will notice
# the study arriving, but it will not cancel it on its own initiative, and an
# order the RIS never completes is the RIS's business rather than a fault here.
ORIGIN_RIS = "ris"                 # arrived as HL7 from the real RIS
ORIGIN_MANUAL = "carino-manual"    # typed in here during an outage — a real patient
ORIGIN_TEST = "carino-test"        # generated here to exercise the chain — nobody's exam
ORIGINS = (ORIGIN_RIS, ORIGIN_MANUAL, ORIGIN_TEST)

# Stem of the accession an order typed here is given when none was typed
# (OrderStore._next_accession_locked): EM-20261220-001.
ACCESSION_PREFIX = "EM"

# The reasons an order stops being open. Constants rather than free text,
# because the difference between them is the whole point: "the study arrived"
# and "somebody gave up on it" both used to render as `closed`, and a panel that
# cannot tell them apart cannot be used to troubleshoot anything.
CLOSE_MATCHED = "matched"            # a study arrived and reconciled to it
CLOSE_CAPTURED = "captured"          # film captured against it and sent on
CLOSE_BY_RIS = "cancelled-by-ris"    # ORC-1 cancel, relayed — the RIS's decision
CLOSE_BY_OPERATOR = "cancelled-here" # somebody here withdrew a Carino order

def may_cancel_here(order: dict) -> bool:
    """Whether this appliance may withdraw this order.

    Only its own. Relaying a cancellation the RIS itself sent is not covered by
    this — that is repeating the owner's decision, not making one, and it is
    recorded as CLOSE_BY_RIS so the panel never credits it to us."""
    return str((order or {}).get("origin") or "") in (ORIGIN_MANUAL, ORIGIN_TEST)


def origin_of(order: dict) -> str:
    """The origin of a stored order, inferred for rows written before the field
    existed. `source` was doing this work as a display string ('manual' or
    'HL7 <peer>'); reading it here keeps old orders.json files loadable."""
    o = (order or {})
    known = str(o.get("origin") or "")
    if known in ORIGINS:
        return known
    return ORIGIN_RIS if str(o.get("source") or "").upper().startswith("HL7") else ORIGIN_MANUAL


def open_orders_stranded_here(store) -> int:
    """How many OPEN orders nothing but this appliance's worklist can serve.

    Manual orders only, and that distinction is the whole point: ORIGIN_MANUAL
    means somebody typed a real patient in here during an outage, precisely
    because the RIS could not be reached — so the RIS does not have that order,
    will not have it when it comes back, and no other worklist in the hospital
    can put the patient in front of a tech. An order that arrived as HL7 belongs
    to the RIS and is the RIS's to re-serve once the link is up; a test order is
    nobody's exam. Neither is a reason to hold a port open.

    It lives here rather than in either caller because two of them ask it — the
    server, deciding whether a configuration change may take the worklist down,
    and the emergency controller, deciding the same about standing down — and
    the two answering it differently is exactly the hole it exists to close.

    A store that cannot be read answers 0. An unreadable store is not evidence
    that somebody is waiting, and with no evidence the decision belongs to
    configuration rather than to a guess made here.
    """
    try:
        return sum(1 for o in (store.list("open") or [])
                   if origin_of(o) == ORIGIN_MANUAL)
    except Exception:
        return 0


# How two messages are recognised as being about ONE order, strongest first.
# The accession is last because it is the weakest of the three: it is derived
# from whichever of four fields the sender populated, and some feeds do not
# assign one until the exam is scheduled.
IDENTITY_FIELDS = ("filler_order_number", "placer_order_number", "accession")

# ORC-1 order control codes that mean "stop this order". Everything else is
# treated as an upsert, deliberately: real feeds carry codes this list has never
# seen, and the asymmetry matters. An unrecognised code that we treat as an
# upsert leaves an extra open order, which is visible and cancellable by hand.
# An unrecognised code that we treated as a cancel would close a live order
# silently, and a technologist would never perform the exam.
CANCEL_CONTROLS = frozenset({
    "CA",   # cancel order request
    "OC",   # order cancelled
    "CR",   # cancelled as requested
    "DC",   # discontinue order request
    "OD",   # order discontinued
})


# --------------------------------------------------------------------- HL7
class HL7Message:
    """A parsed HL7 v2 message — segments split on their field separator.

    Deliberately minimal. ``field(seg, n)`` and ``component`` return what was on
    the wire, which is right for MSH and for anything echoed back to the
    sender. Values that are stored or shown go through ``text``/``name``
    instead, which take the first repetition and decode HL7's escape sequences.
    Encoding characters come from MSH-2.
    """

    def __init__(self, raw: str):
        self.raw = raw
        # HL7 segments are separated by <CR>; tolerate <LF>/<CRLF> too.
        self.segments: list[list[str]] = []
        self.field_sep = "|"
        self.comp_sep = "^"
        self.rep_sep = "~"
        self.esc = "\\"
        self.sub_sep = "&"
        for line in raw.replace("\r\n", "\r").replace("\n", "\r").split("\r"):
            if not line:
                continue
            if line[:3] == "MSH":
                # MSH is special: MSH-1 *is* the field separator character.
                self.field_sep = line[3]
                enc = line[4:line.find(self.field_sep, 4)] if self.field_sep in line[4:] else line[4:8]
                if len(enc) >= 1:
                    self.comp_sep = enc[0]
                if len(enc) >= 2:
                    self.rep_sep = enc[1]
                if len(enc) >= 3:
                    self.esc = enc[2]
                if len(enc) >= 4:
                    self.sub_sep = enc[3]
                fields = line.split(self.field_sep)
                # Re-insert the separator as MSH-1 so field(2)=encoding chars,
                # field(9)=message type, etc. line up with the HL7 numbering.
                self.segments.append(["MSH", self.field_sep] + fields[1:])
            else:
                self.segments.append(line.split(self.field_sep))

    def seg(self, name: str) -> Optional[list[str]]:
        for s in self.segments:
            if s and s[0] == name:
                return s
        return None

    def field(self, seg_name: str, index: int) -> str:
        """HL7 field by 1-based position (MSH-9, PID-3, …); '' if absent."""
        s = self.seg(seg_name)
        if not s or index >= len(s):
            return ""
        return s[index].strip()

    def component(self, seg_name: str, index: int, comp: int = 1) -> str:
        """One ``^``-component of a field (1-based comp); '' if absent."""
        raw = self.field(seg_name, index)
        if not raw:
            return ""
        parts = raw.split(self.comp_sep)
        return parts[comp - 1].strip() if comp - 1 < len(parts) else ""

    # ---- decoded values ----------------------------------------------------
    # A RIS writes "CT ABDOMEN & PELVIS" as "CT ABDOMEN \T\ PELVIS". Stored raw,
    # the worklist dropped the backslashes DICOM cannot carry and the modality
    # burned "CT ABDOMEN T PELVIS" into the exam. The order of the steps
    # matters: split on the separators first and decode each piece after, so an
    # escaped "^" stays text and never becomes a component break.

    def components(self, seg_name: str, index: int) -> list[str]:
        """The decoded components of a field's FIRST repetition.

        Only the first, because a repeating field is several values: PID-5
        "DOE^JOHN~DOE^J" (a name and an alias) kept whole went out with
        "JOHN~DOE" as the given name."""
        raw = self.field(seg_name, index)
        if not raw:
            return []
        first = raw.split(self.rep_sep, 1)[0] if self.rep_sep else raw
        return [self.unescape(p).strip() for p in first.split(self.comp_sep)]

    def text(self, seg_name: str, index: int, comp: int = 1) -> str:
        """One decoded component (1-based) of a field's first repetition."""
        parts = self.components(seg_name, index)
        return parts[comp - 1] if comp - 1 < len(parts) else ""

    def name(self, seg_name: str, index: int) -> str:
        """An XPN/XCN name, decoded, as a "^"-joined string.

        Joined with "^" whatever separator the sender used, because that is
        what everything downstream (and DICOM PN) splits on. A "^" that was
        escaped inside one component becomes a space for the same reason: it is
        text, and left as it was it would read as a component break."""
        parts = [p.replace("^", " ").strip() for p in self.components(seg_name, index)]
        return "^".join(parts).rstrip("^")

    def unescape(self, value: str) -> str:
        """Decode the HL7 v2 escape sequences in one component.

        \\F\\ \\S\\ \\T\\ \\R\\ \\E\\ give back the delimiter characters, \\.br\\ a
        space (a stored field is one line) and \\Xhh…\\ the bytes it spells.
        The formatting ones (\\H\\, \\N\\, \\.sp\\ and the rest) are dropped:
        they style the text and are not part of it. An escape character with
        no closing one is kept as it is rather than guessed at."""
        esc = self.esc
        if not esc or esc not in value:
            return value
        plain = {"F": self.field_sep, "S": self.comp_sep, "T": self.sub_sep,
                 "R": self.rep_sep, "E": esc, ".br": " "}
        out, i = [], 0
        while i < len(value):
            end = value.find(esc, i + 1) if value[i] == esc else -1
            if end == -1:
                out.append(value[i])
                i += 1
                continue
            seq = value[i + 1:end]
            if seq in plain:
                out.append(plain[seq])
            elif seq[:1] == "X" and len(seq) > 1:
                try:
                    data = bytes.fromhex(seq[1:])
                except ValueError:
                    data = b""
                try:
                    out.append(data.decode("utf-8"))
                except UnicodeDecodeError:
                    out.append(data.decode("latin-1"))
            i = end + 1
        return "".join(out)

    def order_groups(self) -> list["HL7Message"]:
        """One message per ORDER group, each with the segments they share.

        An ORM^O01 may repeat its order group (an ORC and the OBR that details
        it), and a RIS that batches one patient's procedures sends them that
        way. Every reader here looks at the first segment of a name, so every
        procedure after the first used to vanish while the sender was told the
        whole message had been accepted.

        A group starts at each ORC, or at an OBR when the current group already
        has one (a sender that leaves ORC out, or one ORC that carries several
        OBRs). The segments before the first group (MSH, PID, PV1…) belong to
        every group. A message with at most one group comes back as itself.

        A group that starts at an OBR gets a copy of the last ORC seen, so it
        keeps the order control code: without it, the second OBR under
        'ORC|CA' read as a new order and a cancel put a fresh exam on the
        worklist. ORC-2 and ORC-3 are left out of the copy, since they number
        the first order, not this one; the OBR carries its own.

        The groups of one message are separate procedures even when they share
        a number (OBR-2 must repeat ORC-2, so OBRs under one ORC all carry its
        placer; a RIS that uses the accession as filler number gives every
        procedure of the exam the same OBR-3). Filing them one by one would let
        the second find the order the first just made and rewrite it, so the
        caller passes the ids each group filed as ``skip`` to the next one: see
        :meth:`OrderStore.apply`."""
        head: list[list[str]] = []
        groups: list[list[list[str]]] = []
        last_orc: list[str] | None = None
        for s in self.segments:
            name = s[0] if s else ""
            if name == "ORC":
                last_orc = s
                groups.append([s])
            elif name == "OBR" and (
                    not groups or any(x and x[0] == "OBR" for x in groups[-1])):
                if last_orc is not None and groups:
                    orc = list(last_orc)
                    for i in (2, 3):
                        if i < len(orc):
                            orc[i] = ""
                    groups.append([orc, s])
                else:
                    groups.append([s])
            elif groups:
                groups[-1].append(s)
            else:
                head.append(s)
        if len(groups) <= 1:
            return [self]
        out = []
        for g in groups:
            m = HL7Message.__new__(HL7Message)
            m.__dict__.update(self.__dict__)
            m.segments = head + g
            out.append(m)
        return out

    @property
    def message_type(self) -> str:
        """MSH-9 message type, e.g. 'ORM^O01' (dropping the message-structure)."""
        return self.field("MSH", 9)

    @property
    def control_id(self) -> str:
        return self.field("MSH", 10)


def _fmt_hl7_name(raw_name: str, comp_sep: str = "^") -> str:
    """XPN 'Last^First^Middle' → 'First Middle Last' for display."""
    if not raw_name:
        return ""
    parts = [p.strip() for p in raw_name.split(comp_sep)]
    last = parts[0] if parts else ""
    first = parts[1] if len(parts) > 1 else ""
    middle = parts[2] if len(parts) > 2 else ""
    return " ".join(p for p in (first, middle, last) if p)


def parse_order(msg: HL7Message) -> dict:
    """Lift the order fields we care about out of a parsed HL7 message.

    Reads PID (patient), ORC/OBR (order + accession + procedure).  Every field
    is best-effort — a sparse ORM still yields a usable order the operator can
    complete by hand.
    """
    # Names, identifiers and descriptions are read decoded (msg.text/name, not
    # field): what is stored here is what the worklist serves and the modality
    # burns into the exam, so "\T\" must arrive as the "&" it stands for.
    accession = (msg.text("OBR", 3) or msg.text("ORC", 3)
                 or msg.text("OBR", 2) or msg.text("ORC", 2))
    patient_name = msg.name("PID", 5)
    order = {
        "accession": accession,
        "patient_id": msg.text("PID", 3, 1),
        "patient_name": patient_name,
        "patient": _fmt_hl7_name(patient_name),
        "patient_birthdate": msg.field("PID", 7),  # DICOM DA (YYYYMMDD)
        "patient_sex": msg.field("PID", 8),        # M | F | O
        "study_desc": msg.text("OBR", 4, 2) or msg.text("OBR", 4, 1),
        "modality": msg.field("OBR", 24),          # Diagnostic Serv Sect ID (US, CT, MR…)
        "scheduled_dt": msg.field("OBR", 7) or msg.field("ORC", 9),
        "referring": _fmt_hl7_name(msg.name("OBR", 16) or msg.name("ORC", 12)),
        "priority": msg.component("OBR", 27, 6) or msg.field("ORC", 7),
        # Placer/filler order numbers double as procedure/step ids for MWL.
        "procedure_id": msg.field("OBR", 2) or msg.field("ORC", 2),
        "sps_id": msg.field("OBR", 2) or msg.field("ORC", 2),
        # The identity fields, kept as their own values rather than folded into
        # `accession`. First component only: these are EI datatypes and the
        # namespace/universal-id components after the ^ are not part of the id.
        "placer_order_number": msg.text("ORC", 2) or msg.text("OBR", 2),
        "filler_order_number": msg.text("ORC", 3) or msg.text("OBR", 3),
        # station_aet / station_name / study_uid: not carried by ORM — the
        # operator picks the target modality; study_uid is generated on add().
    }
    return order


def _first_component(raw: str, comp_sep: str = "^") -> str:
    return str(raw or "").split(comp_sep)[0].strip()


def order_control(msg: HL7Message) -> str:
    """ORC-1, the order control code, upper-cased. '' when the message has no
    ORC segment — which is not an error: a sparse ORM still yields an order, and
    an absent code is treated as 'new or changed' like any other unknown one."""
    return _first_component(msg.field("ORC", 1), msg.comp_sep).upper()


def build_ack(msg: HL7Message, code: str = "AA", text: str = "") -> str:
    """A minimal HL7 ``ACK`` for a received message.

    AA = Application Accept.  Echoes MSH-10 as the MSA control id.  Sender/
    receiver app+facility are swapped so the ACK routes back sensibly.
    """
    # Built with the SENDER's own separators, so every echoed value stays one
    # field (MSA-2 must equal the original MSH-10, HL7 v2 ch.2), and with the
    # sender's processing ID and version echoed back.
    fs = msg.field_sep or "|"
    enc = msg.field("MSH", 2) or "^~\\&"
    sending_app = msg.field("MSH", 3)
    sending_fac = msg.field("MSH", 4)
    recv_app = msg.field("MSH", 5) or "CARINORIS"
    recv_fac = msg.field("MSH", 6)
    ctrl = msg.control_id or uuid.uuid4().hex[:12]
    proc = msg.field("MSH", 11) or "P"
    version = msg.field("MSH", 12) or "2.3"
    trigger = ""
    parts = (msg.field("MSH", 9) or "").split(msg.comp_sep or "^")
    if len(parts) > 1:
        trigger = parts[1]
    cs = msg.comp_sep or "^"
    mtype = f"ACK{cs}{trigger}{cs}ACK" if trigger else "ACK"
    # Swap sender/receiver: our app answers back to their app.
    msh = fs.join(["MSH", enc, recv_app, recv_fac, sending_app, sending_fac,
                   "", "", mtype, ctrl, proc, version])
    msa = fs.join(["MSA", code, ctrl] + ([_hl7_escape(text, fs, enc)] if text else []))
    return msh + "\r" + msa + "\r"


def _hl7_escape(value: str, fs: str = "|", enc: str = "^~\\&") -> str:
    """HL7 v2 escaping of the delimiter characters in free text."""
    esc = enc[2] if len(enc) > 2 else "\\"
    out = str(value).replace(esc, f"{esc}E{esc}").replace(fs, f"{esc}F{esc}")
    if enc:
        out = out.replace(enc[0], f"{esc}S{esc}")
    if len(enc) > 1:
        out = out.replace(enc[1], f"{esc}R{esc}")
    if len(enc) > 3:
        out = out.replace(enc[3], f"{esc}T{esc}")
    return out


# MSH-18 character set names (HL7 v2 table 0211) and the codec each means.
# Anything not here is read as UTF-8 when it is valid UTF-8 (see _decode_hl7).
_HL7_CHARSETS = {
    "ASCII": "ascii",
    "8859/1": "latin-1", "8859/2": "iso8859-2", "8859/3": "iso8859-3",
    "8859/4": "iso8859-4", "8859/5": "iso8859-5", "8859/6": "iso8859-6",
    "8859/7": "iso8859-7", "8859/8": "iso8859-8", "8859/9": "iso8859-9",
    "8859/15": "iso8859-15",
    "UNICODE UTF-8": "utf-8", "UNICODE": "utf-8", "UTF-8": "utf-8",
    "WINDOWS-1252": "cp1252", "CP1252": "cp1252",
}


def _decode_hl7(payload: bytes) -> str:
    """The text of one HL7 message, read in the character set it declares.

    Reading every message as UTF-8 turned an ISO-8859-1 feed's "MUÑOZ" into
    "MU?OZ" (a replacement character for the Ñ), which the worklist then served and the modality burned into
    the exam, while the sender got an AA. MSH-18 says what the bytes are, and
    the MSH segment itself is ASCII, so it can be read before the rest is
    decoded. When MSH-18 is empty or unknown: strict UTF-8 first, since plain
    ASCII and UTF-8 feeds both pass it, and Windows-1252 (a superset of
    ISO-8859-1 for every printable character) when that fails — a byte that
    is not UTF-8 is far more likely a Latin-1 letter than noise."""
    declared = ""
    first = payload.replace(b"\n", b"\r").split(b"\r", 1)[0]
    if first[:3] == b"MSH" and len(first) > 3:
        fields = first.split(first[3:4])
        if len(fields) > 17:
            # MSH-18 is element 17 (MSH-1 is the separator itself) and may
            # repeat; the first repetition is the message's own character set.
            declared = fields[17].split(b"~", 1)[0].decode("ascii", "replace").strip().upper()
    codec = _HL7_CHARSETS.get(declared)
    if codec:
        return payload.decode(codec, errors="replace")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return payload.decode("cp1252")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


def _parse_error_ack(payload: bytes, text: str) -> str:
    """AR for a message that would not parse, still echoing its MSH-10 when it
    can be extracted, so the sender can correlate the reject."""
    ctrl = ""
    try:
        raw = _decode_hl7(payload)
        first = raw.replace("\n", "\r").split("\r", 1)[0]
        if first.startswith("MSH") and len(first) > 3:
            fs = first[3]
            fields = first.split(fs)
            ctrl = fields[9] if len(fields) > 9 else ""
            if any(c in ctrl for c in "|^~\\&"):
                ctrl = ""
    except Exception:
        ctrl = ""
    # The same field layout as build_ack. This used to be written out by hand
    # with one empty field too few, which put "ACK" in MSH-8 and the control id
    # in MSH-9 (the message type), so a strict engine could not read the reject.
    # MSA-2 echoes the sender's id or stays empty; MSH-10 is this ACK's own id
    # and is never empty.
    msh = "|".join(["MSH", "^~\\&", "CARINORIS", "", "", "", "", "", "ACK",
                    ctrl or uuid.uuid4().hex[:12], "P", "2.3"])
    return msh + "\r" + "|".join(["MSA", "AR", ctrl, _hl7_escape(text)]) + "\r"


# --------------------------------------------------------------- order store
# ---- idempotent creation ----------------------------------------------------
# POST /api/ris/orders creates an order on every call, so a client that never
# saw the answer (a timeout, a dropped link) cannot retry without risking a
# second open order for one exam: two Study Instance UIDs, of which the modality
# burns one and reconciliation orphans the other. A client that sends an
# Idempotency-Key gets the first call's order back on every repeat instead.
#
# The key is remembered apart from the order, so deleting or purging the order
# does not free the key: a late retry is then told the order is gone, where
# forgetting the key would quietly bring a deleted order back.
IDEMPOTENCY_KEY_MAX = 255
IDEMPOTENCY_KEEP_SECONDS = 7 * 24 * 3600   # how long a key is remembered
IDEMPOTENCY_KEEP_MAX = 5000                # and how many, oldest dropped first

ONCE_CREATED = "created"      # first use of the key: the order was created
ONCE_REPLAYED = "replayed"    # same key, same order: nothing created
ONCE_CONFLICT = "conflict"    # same key, a different order: nothing created
ONCE_GONE = "gone"            # same key, but its order was deleted since


def idempotency_key_ok(key) -> bool:
    """1 to 255 printable ASCII characters with no space: what an HTTP header
    carries unchanged through any proxy, and nothing that needs normalising
    before two keys can be compared."""
    return (isinstance(key, str) and 0 < len(key) <= IDEMPOTENCY_KEY_MAX
            and all(0x21 <= ord(c) <= 0x7E for c in key))


def order_fingerprint(fields: dict) -> str:
    """What a create request asked for, as one comparable value.

    Only the order fields and the test flag count, each as it would be stored
    (text, trimmed), and an empty value is the same as an absent one. So a
    retry that differs in key order, whitespace or unknown extra keys is still
    the same request, and one that names another patient is not."""
    import hashlib
    said = {k: str(fields.get(k, "") or "").strip() for k in ORDER_FIELDS}
    said = {k: v for k, v in said.items() if v}
    if fields.get("test"):
        said["test"] = "1"
    return hashlib.sha256(json.dumps(said, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


class OrderStore:
    """Thread-safe, JSON-file-backed list of RIS orders.

    Persisted to ``<store_dir>/orders.json`` so orders survive a restart (an
    emergency RIS that forgets its orders on a crash is worse than useless).
    Orders are dicts with the :data:`ORDER_FIELDS` plus ``id``/``status``/
    ``source``/``created``/``closed``/``matched_study``.

    ``status`` is ``open`` (awaiting a study) or ``closed`` (matched/cancelled).
    Closed orders are **kept** for the audit trail; :meth:`purge_closed` prunes
    them on demand.
    """

    def __init__(self, store_dir: str, log: Optional[LogBuffer] = None,
                 match_on: str = "accession", now: Callable[[], str] | None = None,
                 site_modalities: Callable[[], list] | None = None,
                 clock: Callable[[], float] | None = None):
        self.store_dir = store_dir
        self.log = log
        # ris.modalities, read live: the codes this site has. An order for any
        # other code is still queued — refusing it would lose an order the RIS
        # believes was delivered — but it is logged as a warning.
        self._site_modalities = site_modalities or (lambda: [])
        # "accession" (exact accession only) | "accession_or_patient" (fall back
        # to Patient ID when the study carries no accession the tech typed in).
        self.match_on = match_on if match_on in ("accession", "accession_or_patient") else "accession"
        self._now = now or _utc_stamp
        self._lock = threading.Lock()
        self._orders: dict[str, dict] = {}
        # Orders created for a real patient over the life of the STORE, not of
        # this process: seeded from orders.json at load and written back on
        # every save. It is still only ever incremented, and it is still an edge
        # to diff rather than a number to display.
        #
        # This counter used to be deliberately process-lifetime — "an edge
        # counter, not a state", a restart resetting it to 0 being read by every
        # dashboard as "re-baseline, announce nothing". That reasoning was wrong
        # in the one direction that matters. A restart is not an empty moment:
        # the HL7 listener is accepting before the web server answers its first
        # poll, and reception keeps typing throughout, so by the time a
        # dashboard that was up all shift sees the smaller value, the new
        # process has ALREADY created orders — and they are inside the value
        # being adopted in silence. A nightly restart followed by the upstream
        # RIS flushing three STAT orders produced no beep, no flash and no
        # announcement, which is the exact failure this whole feature exists to
        # prevent. Persisting keeps the tick monotonic across the restart, so
        # those orders read as the arrivals they are; a restart on its own still
        # moves the tick by nothing and therefore still announces nothing, which
        # is the property the old design was actually protecting.
        self._created_seq = 0
        # Idempotency keys seen on create: key -> {"order", "print", "at"}.
        # Persisted with the orders, because the retry this exists for is the
        # one that arrives after a restart as readily as before it.
        self._once: dict[str, dict] = {}
        import time as _time
        self._clock = clock or _time.time
        self.load_problem = ""
        self._load()

    # ---- persistence -------------------------------------------------------
    @property
    def _path(self) -> str:
        return os.path.join(self.store_dir, "orders.json")

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self._quarantine(f"not readable as JSON: {exc}")
            return
        if not isinstance(data, dict):
            self._quarantine(f"a JSON {type(data).__name__}, not an object")
            return
        try:
            for o in data.get("orders", []) or []:
                if not isinstance(o, dict):
                    continue
                if o.get("id"):
                    # Orders written before `origin` existed carry their
                    # provenance only in the `source` display string. Stamp it
                    # now so the cancel rule has something exact to read, and so
                    # this only ever has to be inferred once.
                    o["origin"] = origin_of(o)
                    self._orders[o["id"]] = o
            # Seed the arrival tick so it survives a restart (see __init__).
            # Read defensively rather than trusted: a hand-edited or truncated
            # value must not raise here, because failing to load would cost the
            # appliance the orders themselves. A file written before this key
            # existed — the one upgrade restart — or one restored from a backup
            # carries none, so the tick genuinely starts over there; the
            # dashboards' "the value went backwards" arm adopts that in silence
            # instead of announcing a number that would mean nothing. That
            # window cannot be closed from a file that does not carry a count,
            # and it now costs one restart rather than every restart.
            try:
                self._created_seq = max(0, int(data.get("created_seq") or 0))
            except (TypeError, ValueError):
                self._created_seq = 0
            # Read as defensively as the tick, and for the same reason: a
            # damaged entry costs one key its memory, never the orders.
            seen = data.get("idempotency")
            for key, rec in (seen.items() if isinstance(seen, dict) else ()):
                if not (idempotency_key_ok(key) and isinstance(rec, dict)):
                    continue
                try:
                    self._once[key] = {"order": str(rec.get("order") or ""),
                                       "print": str(rec.get("print") or ""),
                                       "at": float(rec.get("at") or 0)}
                except (TypeError, ValueError):
                    continue
        except (TypeError, AttributeError, ValueError) as exc:
            self._quarantine(f"malformed contents: {exc}")
            self._orders.clear()
            self._once.clear()

    def _quarantine(self, why: str) -> None:
        """Set an unusable orders.json aside instead of overwriting it with the
        next save, and say so: it may hold the only copy of open emergency
        orders and the closed-order audit trail."""
        import time as _t
        aside = f"{self._path}.corrupt-{_t.strftime('%Y%m%dT%H%M%S')}"
        try:
            os.replace(self._path, aside)
        except OSError:
            aside = "(could not be moved aside)"
        self.load_problem = (f"{self._path} could not be loaded ({why}); it was set aside as "
                             f"{aside} and the order list starts empty — restore it from there.")
        if self.log:
            self.log.error(self.load_problem, kind="ris")

    def _save_locked(self) -> None:
        os.makedirs(self.store_dir, exist_ok=True)
        from .atomicio import atomic_write_text
        # The tick rides along with the orders because this rewrites the whole
        # file on every change anyway, so keeping it monotonic across a restart
        # costs one integer and no extra write. Crash-safe (fsync + rename +
        # directory fsync) and 0600: it is a list of patients.
        atomic_write_text(self._path, json.dumps({"orders": list(self._orders.values()),
                                                  "created_seq": self._created_seq,
                                                  "idempotency": self._once}, indent=2),
                          mode=0o600)

    # ---- CRUD --------------------------------------------------------------
    def add(self, fields: dict, source: str = "manual",
            origin: str = ORIGIN_MANUAL, outage: bool = False) -> dict:
        """Create an order from a partial field dict; returns the stored order.

        *outage*: typed while the emergency was on, so the RIS has never heard
        of it (see :meth:`hand_over`)."""
        with self._lock:
            order = self._add_locked(fields, source, origin, outage)
            self._save_locked()
        self._log_created(order, source)
        return order

    def add_once(self, key: str, fields: dict, source: str = "manual",
                 origin: str = ORIGIN_MANUAL, outage: bool = False) -> tuple[Optional[dict], str]:
        """Create an order unless this idempotency key already created one.

        Returns ``(order, outcome)``. ``ONCE_CREATED``: the new order.
        ``ONCE_REPLAYED``: the order the key made the first time, as it stands
        now (it may have been edited or closed since), and nothing is created.
        ``ONCE_CONFLICT``: the key was first used for a different request; the
        order it belongs to is returned and nothing is created or changed.
        ``ONCE_GONE``: the key's order was deleted or purged; ``None``.

        The lookup and the insert happen under one lock, so two identical
        calls arriving together make one order. The caller validates the key
        (:func:`idempotency_key_ok`) and the fields first: a refused request
        never reaches this, so it uses up no key."""
        said = order_fingerprint(fields)
        with self._lock:
            rec = self._once.get(key)
            if rec is not None and self._clock() - rec["at"] >= IDEMPOTENCY_KEEP_SECONDS:
                del self._once[key]
                rec = None
            if rec is not None:
                held = self._orders.get(rec["order"])
                if rec["print"] != said:
                    return (dict(held) if held else None), ONCE_CONFLICT
                if held is None:
                    return None, ONCE_GONE
                return dict(held), ONCE_REPLAYED
            order = self._add_locked(fields, source, origin, outage)
            self._once[key] = {"order": order["id"], "print": said, "at": self._clock()}
            self._forget_old_keys_locked()
            self._save_locked()
        self._log_created(order, source)
        return order, ONCE_CREATED

    def _forget_old_keys_locked(self) -> None:
        cutoff = self._clock() - IDEMPOTENCY_KEEP_SECONDS
        for key in [k for k, r in self._once.items() if r["at"] <= cutoff]:
            del self._once[key]
        extra = len(self._once) - IDEMPOTENCY_KEEP_MAX
        if extra > 0:
            for key in sorted(self._once, key=lambda k: self._once[k]["at"])[:extra]:
                del self._once[key]

    def _add_locked(self, fields: dict, source: str, origin: str = ORIGIN_MANUAL,
                    outage: bool = False) -> dict:
        oid = uuid.uuid4().hex[:12]
        order = {k: str(fields.get(k, "") or "").strip() for k in ORDER_FIELDS}
        if not order.get("patient") and order.get("patient_name"):
            order["patient"] = _fmt_hl7_name(order["patient_name"])
        # An order typed here with no accession gets one. Matching does not need
        # it (the Study UID below decides), but the study it brings back goes on
        # to the primary archive and, after the outage, to the RIS: with no
        # accession there is nothing to link the images to the exam by. An order
        # from the RIS keeps whatever the RIS sent.
        if not order.get("accession") and origin in (ORIGIN_MANUAL, ORIGIN_TEST):
            order["accession"] = self._next_accession_locked()
        # Generate the Study Instance UID up front: the modality burns THIS UID
        # into the exam (via MWL) and a wrapped capture inherits it, so study↔
        # order matching later is exact instead of fuzzy.
        if not order.get("study_uid"):
            order["study_uid"] = _gen_uid()
        order.update({
            "id": oid,
            "status": "open",
            "source": source,
            "origin": origin if origin in ORIGINS else ORIGIN_MANUAL,
            "created": self._now(),
            "updated": "",
            "revision": 1,
            "closed": "",
            "matched_study": "",
        })
        if outage:
            order["outage"] = True
        # This is the one place an order comes into existence — add() serves the
        # receptionist's panel and apply() serves HL7 — so the arrival tick is
        # stamped here and nowhere else. Read from the stored order rather than
        # from the `origin` argument: an out-of-range origin has just been
        # rewritten to carino-manual above, and it must count as the manual
        # order it has become. Test orders are excluded because exercising the
        # chain must not page anybody. The caller already holds self._lock.
        if order["origin"] != ORIGIN_TEST:
            self._created_seq += 1
        self._orders[oid] = order
        return dict(order)

    def _next_accession_locked(self) -> str:
        """EM-YYYYMMDD-NNN: the day (UTC, as every stamp here) and the next free
        number that day. 15 characters, within the worklist's 16 (SH), so the
        modality, the archive and the RIS can all carry it unchanged."""
        day = time.strftime("%Y%m%d", time.gmtime())
        stem = f"{ACCESSION_PREFIX}-{day}-"
        taken = {o.get("accession", "") for o in self._orders.values()}
        n = 1
        while f"{stem}{n:03d}" in taken:
            n += 1
        return f"{stem}{n:03d}"

    def hand_over(self, ids: list) -> int:
        """Record that orders typed during an outage have been entered in the
        RIS: their outage mark becomes ``handed_over`` (a stamp), so they stop
        being listed as unknown to the RIS. Returns how many changed."""
        n = 0
        with self._lock:
            for oid in ids or []:
                o = self._orders.get(str(oid))
                if o and o.get("outage") and not o.get("handed_over"):
                    o["handed_over"] = self._now()
                    n += 1
            if n:
                self._save_locked()
        return n

    def _log_created(self, order: dict, source: str) -> None:
        if not self.log:
            return
        # Order id + accession only: the activity log is readable by profiles
        # that may not see patient names or study descriptions, and a free-text
        # message is out of the key-based redactor's reach.
        self.log.info(
            f"RIS order queued: {order.get('id') or '?'} "
            f"[acc {order.get('accession') or '—'}] (via {source})",
            kind="ris", accession=order.get("accession") or "",
        )
        mod = str(order.get("modality") or "").strip().upper()
        allowed = [str(m).upper() for m in (self._site_modalities() or [])]
        if mod and allowed and mod not in allowed:
            # By id and code only: a warn line becomes the RIS card's "last
            # problem", which per-field redaction does not reach.
            self.log.warn(
                f"RIS order {order.get('id') or '?'} is for {mod}, which is not one of this "
                f"site's modalities ({', '.join(allowed)}). It is queued anyway, but no room "
                f"here should be asking for it — check the order or Settings → This host → Worklist and orders",
                kind="ris",
            )

    # ---- identity ----------------------------------------------------------
    def _find_identity_locked(self, fields: dict, origin: str = "",
                              skip=()) -> Optional[dict]:
        """The stored order these fields are about, or None. See
        :meth:`_named_locked`, whose first order this is."""
        named = self._named_locked(fields, origin=origin, skip=skip)[1]
        return named[0] if named else None

    def _named_locked(self, fields: dict, origin: str = "",
                      skip=()) -> tuple[str, list]:
        """``(key, orders)``: the identifier that matched and every stored order
        it names, best match first; ``("", [])`` when none does.

        Tries each identifier in turn rather than building one composite key:
        the filler order number is routinely absent from the first message and
        present in the second, so a composite would make the same order look
        like two.

        Two guards keep an identifier collision from merging two patients: an
        order whose Patient ID differs (both non-empty) is never the same
        order, and an HL7 message is never matched to a manual or test order
        by accession alone — the RIS's placer number and a hand-typed accession
        live in different namespaces.

        Nor is a placer number or an accession enough when both sides have a
        filler number and the two differ: the filler numbers each procedure, the
        placer may number several (every OBR under one ORC repeats ORC-2), and
        taking that order would rewrite another procedure's exam. When several
        orders share the number, the ones whose placer number agrees come first.

        ``skip`` holds the ids already filed by earlier groups of the same
        message, which are other procedures by definition (see
        :meth:`HL7Message.order_groups`)."""
        pid = _norm(fields.get("patient_id"))
        filler = _norm(fields.get("filler_order_number"))
        placer = _norm(fields.get("placer_order_number"))
        for key in IDENTITY_FIELDS:
            want = _norm(fields.get(key))
            if not want:
                continue
            found = []
            for o in self._orders.values():
                if _norm(o.get(key)) != want or o.get("id") in skip:
                    continue
                other = _norm(o.get("patient_id"))
                if pid and other and pid != other:
                    continue
                if (origin and key == "accession" and origin_of(o) != origin
                        and ORIGIN_RIS in (origin, origin_of(o))):
                    continue
                theirs = _norm(o.get("filler_order_number"))
                if filler and theirs and filler != theirs:
                    continue
                found.append(o)
            if found:
                agree = [o for o in found
                         if not placer or not _norm(o.get("placer_order_number"))
                         or placer == _norm(o.get("placer_order_number"))]
                return key, agree + [o for o in found if o not in agree]
        return "", []

    def find_identity(self, fields: dict) -> Optional[dict]:
        with self._lock:
            found = self._find_identity_locked(fields)
            return dict(found) if found else None

    def apply_hl7(self, msg: HL7Message, source: str, skip=(),
                  touched: Optional[list] = None) -> tuple[Optional[dict], str]:
        """File one HL7 order message. Returns ``(order, action)``."""
        return self.apply(parse_order(msg), order_control(msg), source=source,
                          origin=ORIGIN_RIS, skip=skip, touched=touched)

    def apply(self, fields: dict, control: str = "", source: str = "hl7",
              origin: str = ORIGIN_RIS, skip=(),
              touched: Optional[list] = None) -> tuple[Optional[dict], str]:
        """Upsert one order message, honouring its ORC-1 order control code.

        This is the difference between an emergency trickle and a live feed. A
        real RIS re-sends: it amends an order, it cancels one, it emits status
        changes. Treating every message as a new order — which is what this did
        before — turns each of those into a duplicate, and two open orders for
        one accession is worse than none: they carry two different Study
        Instance UIDs, so the modality can burn the wrong one into the exam and
        reconciliation then closes one order and orphans the other for good.

        Actions returned: ``created``, ``updated``, ``cancelled``,
        ``already-closed`` (a cancel for an order that is already shut),
        ``ignored-closed`` (an amendment for one that is), ``cancel-unknown``.

        ``skip`` names orders this call must not match: the ones the earlier
        order groups of the same message filed, so a second procedure is filed
        as its own order and not as an amendment of the first.

        A cancel that names its order only by placer number or accession, with
        no filler number, cancels every open order carrying that number: the
        placer names the whole request, and each procedure filed under it is
        an order of its own (closing just the first would leave the rest on
        the worklist while the sender gets AA). ``touched``, when given,
        collects the id of every order this call filed, amended or closed.
        """
        cancelling = (control or "").strip().upper() in CANCEL_CONTROLS
        also: list = []
        with self._lock:
            # Skip guards a new procedure against an earlier one of its own
            # message; a cancel may name orders an earlier group already
            # closed, which is "already closed", not "never received".
            key, named = self._named_locked(fields, origin=origin,
                                            skip=() if cancelling else skip)
            existing = named[0] if named else None
            if (cancelling and named and key != "filler_order_number"
                    and not _norm(fields.get("filler_order_number"))):
                placer = _norm(fields.get("placer_order_number"))
                same = [o for o in named
                        if not placer or not _norm(o.get("placer_order_number"))
                        or placer == _norm(o.get("placer_order_number"))] or named
                shut = [o for o in same if o.get("status") != "closed"]
                if shut:
                    existing, also = shut[0], shut[1:]

            if existing is None:
                if cancelling:
                    # Nothing to cancel. Deliberately does NOT invent a closed
                    # order to hang the message on: a phantom row in the Orders
                    # panel is a fact about the feed, not about this department.
                    return None, "cancel-unknown"
                snapshot = self._add_locked(fields, source, origin)
                action = "created"
            elif existing.get("status") == "closed":
                # Never reopened, never silently rewritten. A status message
                # after the study already landed is the common case, and
                # resurrecting a completed exam — or mutating its record behind
                # the operator — are both worse than leaving it alone and
                # saying so.
                snapshot = dict(existing)
                action = "already-closed" if cancelling else "ignored-closed"
            elif cancelling:
                self._close_locked(existing, reason=CLOSE_BY_RIS)
                for o in also:
                    self._close_locked(o, reason=CLOSE_BY_RIS)
                snapshot = dict(existing)
                also = [dict(o) for o in also]
                action = "cancelled"
            else:
                # An amendment. Only non-empty values are written: a sparse
                # status message must not blank the demographics an earlier full
                # order carried, and the target modality is the operator's to
                # set — no ORM carries station_aet, so an amendment must not
                # wipe it.
                self._update_locked(existing, fields, only_nonempty=True)
                snapshot = dict(existing)
                action = "updated"
            if action in ("created", "cancelled", "updated"):
                self._save_locked()
            if touched is not None:
                touched.extend(o.get("id") for o in [snapshot] + also)

        # Logging is file I/O and belongs outside the lock. A live feed arrives
        # in bursts, and this is the one path every message in a burst takes.
        for o in [snapshot] + also:
            self._log_action(o, action, source)
        return snapshot, action

    def _log_action(self, order: dict, action: str, source: str) -> None:
        if not self.log:
            return
        acc = order.get("accession") or "—"
        if action == "created":
            self._log_created(order, source)
        elif action == "updated":
            self.log.info(
                f"RIS order amended (rev {order.get('revision')}): "
                f"{order.get('id') or '?'} [acc {acc}]",
                kind="ris", accession=order.get("accession") or "",
            )
        elif action == "cancelled":
            # Warn-level lines also become the RIS card's "last problem" in
            # /api/status, which no per-field redaction reaches inside a
            # message — so these two name the order by its id, not the patient
            # or the accession.
            self.log.warn(
                f"RIS cancelled order {order.get('id') or '?'} — "
                f"it is closed and will not appear on any worklist",
                kind="ris",
            )
        elif action == "already-closed":
            self.log.info(
                f"RIS cancelled an order that was already closed [acc {acc}] — nothing to do",
                kind="ris",
            )
        elif action == "ignored-closed":
            self.log.warn(
                f"RIS sent an update for a CLOSED order {order.get('id') or '?'} — left as it is. "
                f"If this is a new exam reusing the accession, key it in by hand",
                kind="ris",
            )

    def add_from_hl7(self, msg: HL7Message, source: str) -> dict:
        """Back-compatible single-order create. Prefer :meth:`apply_hl7`, which
        honours ORC-1 and de-duplicates."""
        return self.add(parse_order(msg), source=source)

    def list(self, status: Optional[str] = None) -> list[dict]:
        with self._lock:
            out = list(self._orders.values())
        if status:
            out = [o for o in out if o.get("status") == status]
        # Newest first.
        return sorted(out, key=lambda o: o.get("created", ""), reverse=True)

    def latest(self, status: Optional[str] = None, by: str = "created") -> Optional[dict]:
        """Newest order (optionally of one status) — one max() pass over the live
        dict, because /api/status reads this every two seconds and list() copies
        and sorts every order under the lock."""
        with self._lock:
            vals = [o for o in self._orders.values() if not status or o.get("status") == status]
            if not vals:
                return None
            return dict(max(vals, key=lambda o: o.get(by, "") or ""))

    def get(self, oid: str) -> Optional[dict]:
        with self._lock:
            return self._orders.get(oid)

    def update(self, oid: str, fields: dict) -> Optional[dict]:
        """Edit an order. Full overwrite: an empty value CLEARS the field, which
        is what an operator editing the form means. The HL7 path uses
        ``only_nonempty`` instead — see :meth:`apply`."""
        with self._lock:
            o = self._orders.get(oid)
            if not o:
                return None
            if o.get("status") == "closed":
                # A closed order is the audit record of what was done; an edit
                # would rewrite history. Reopening is a new order.
                raise ValueError("order is closed — it can no longer be edited")
            self._update_locked(o, fields)
            self._save_locked()
            return dict(o)

    def _update_locked(self, o: dict, fields: dict, only_nonempty: bool = False) -> None:
        for k in ORDER_FIELDS:
            if k not in fields:
                continue
            v = str(fields.get(k, "") or "").strip()
            if only_nonempty and not v:
                continue
            if k == "study_uid" and o.get("study_uid"):
                continue        # never rewritten once minted (see below)
            o[k] = v
        # study_uid is never rewritten here — it is not in the HL7 field set and
        # an operator edit that cleared it would strand the exam the modality
        # already stamped with it. _add_locked is the only place it is minted.
        if not o.get("patient") and o.get("patient_name"):
            o["patient"] = _fmt_hl7_name(o["patient_name"])
        o["updated"] = self._now()
        o["revision"] = int(o.get("revision") or 1) + 1

    def close(self, oid: str, reason: str = "cancelled", matched_study: str = "") -> Optional[dict]:
        """Mark an order closed (matched or cancelled). Keeps it for the audit
        trail — use :meth:`delete`/`purge_closed` to actually remove it."""
        with self._lock:
            o = self._orders.get(oid)
            if not o:
                return None
            if o.get("status") == "closed":
                # Already closed: the first close reason (matched, cancelled by
                # the RIS) is the record, and a second close must not rewrite it.
                return dict(o)
            self._close_locked(o, reason, matched_study)
            self._save_locked()
            return dict(o)

    def _close_locked(self, o: dict, reason: str = "cancelled", matched_study: str = "") -> None:
        o["status"] = "closed"
        o["closed"] = self._now()
        o["close_reason"] = reason
        if matched_study:
            o["matched_study"] = matched_study

    def delete(self, oid: str) -> bool:
        with self._lock:
            existed = self._orders.pop(oid, None) is not None
            if existed:
                self._save_locked()
            return existed

    def purge_closed(self) -> int:
        with self._lock:
            closed = [oid for oid, o in self._orders.items() if o.get("status") == "closed"]
            for oid in closed:
                del self._orders[oid]
            if closed:
                self._save_locked()
        return len(closed)

    # ---- matching ----------------------------------------------------------
    def match(self, accession: str = "", patient_id: str = "", study_uid: str = "") -> Optional[dict]:
        """Find an OPEN order for an incoming study, strongest key first:

          1. **Study Instance UID** — exact, since we generate it on the order
             and the exam (via MWL) or a wrapped capture carries it. Always used.
          2. **Accession Number** — the value the tech typed into the modality.
          3. **Patient ID** — opt-in fallback (``match_on='accession_or_patient'``).

        Returns a copy of the matched order or None. Does not close it — the
        caller decides (so a dry 'would this match?' check is possible)."""
        su = _norm(study_uid)
        acc = _norm(accession)
        pid = _norm(patient_id)
        with self._lock:
            everything = list(self._orders.values())
        opens = [o for o in everything if o.get("status") == "open"]
        if su:
            for o in opens:
                if _norm(o.get("study_uid")) == su:
                    return dict(o)
            # A Study UID some order already owns or already reconciled to is
            # that order's exam, and the fallbacks below are not for it. Every
            # instance of a study is matched, so instance 2 arrives after
            # instance 1 closed its order; without this the accession step then
            # found ANOTHER open order sharing the accession (two exams under
            # one accession, or a hand-keyed order beside the RIS's) and closed
            # it as "matched" before its exam was done. The Patient-ID step had
            # the same hole and this check used to live there alone.
            if any(_norm(o.get("study_uid")) == su or _norm(o.get("matched_study")) == su
                   for o in everything):
                return None
        if acc:
            for o in opens:
                if _norm(o.get("accession")) == acc:
                    return dict(o)
        # The Patient-ID fallback is for a study that carries NO accession and
        # no Study UID any order knows. A study with an accession that matches
        # nothing is a different exam, and later instances of a study whose
        # order already matched (and closed) must not close the patient's NEXT
        # order (see above). With more than one open order for the patient the
        # pick would be arbitrary, so nothing is auto-matched.
        if pid and self.match_on == "accession_or_patient" and not acc:
            cands = [o for o in opens if _norm(o.get("patient_id")) == pid]
            if len(cands) == 1:
                return dict(cands[0])
        return None

    def counts(self) -> dict:
        with self._lock:
            vals = list(self._orders.values())
        return {
            "open": sum(1 for o in vals if o.get("status") == "open"),
            "closed": sum(1 for o in vals if o.get("status") == "closed"),
            "total": len(vals),
        }

    @property
    def created_seq(self) -> int:
        """A tick to diff, never a number to display.

        It counts orders created for a real patient — manual panel and HL7 both
        — and nothing else. Closing, cancelling, amending, matching, deleting
        and purging all leave it alone, which is exactly why ``counts()`` could
        not do this job: purge_closed drops ``total``, and a client that saw a
        count fall would go quiet for the next order that actually arrived.

        It belongs to the store, not to the process: it is seeded from
        orders.json and written back, so a restart carries it forward and the
        orders created either side of one read as the arrivals they are."""
        with self._lock:
            return self._created_seq


def _gen_uid() -> str:
    """A valid DICOM Study Instance UID. Lazy pydicom import keeps this module's
    top level dependency-free (HL7/MLLP needs no DICOM stack)."""
    from pydicom.uid import generate_uid
    return str(generate_uid())


def _norm(v) -> str:
    """Case/whitespace-insensitive key for matching accession / patient id."""
    return str(v or "").strip().upper()


def _utc_stamp() -> str:
    """ISO-ish UTC timestamp. Isolated so it's trivial to stub in tests."""
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _host_key(host) -> str:
    """One spelling per address: IPv4-mapped IPv6 unwrapped, zone dropped,
    IPv6 compressed. Text that is not an address comes back as it was."""
    s = str(host or "").strip()
    try:
        ip = ipaddress.ip_address(s.split("%", 1)[0])
    except ValueError:
        return s
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


# ----------------------------------------------------------- MLLP listener
class RisListener:
    """A non-blocking MLLP server that receives HL7 order messages and files
    them into an :class:`OrderStore`.

    Shape mirrors :class:`~pacs.print_scp.PrintSCP` / ``StorageSCP``: a
    background-threaded socket server with the same start/stop, counter and
    ``allowed_hosts`` surface.  Each accepted message is ACK'd on the same
    connection (MLLP is request/response over a persistent stream).
    """

    # One MLLP frame may not grow past this, and a connection that completes
    # no message for this long is closed (see _handle_conn).
    MAX_FRAME_BYTES = 4 * 1024 * 1024
    IDLE_LIMIT_SEC = 120.0

    def __init__(
        self,
        bind: str,
        port: int,
        store: OrderStore,
        log: LogBuffer,
        allowed_hosts: Optional[list[str]] = None,
        accept_types: Optional[list[str]] = None,
        max_connections: int = 32,
    ):
        self.bind = bind
        self.port = port
        self.store = store
        self.log = log
        self.allowed_hosts = [h for h in (allowed_hosts or []) if str(h).strip()]
        # Message types we file as orders; others are ACK'd but ignored.
        self.accept_types = [t.upper() for t in (accept_types or ["ORM", "OMG", "OMI"])]
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.max_connections = max(1, int(max_connections or 32))
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self.received_count = 0
        self.order_count = 0        # orders CREATED — a live feed also amends and cancels
        self.updated_count = 0
        self.cancelled_count = 0
        self.noop_count = 0         # messages about orders this PACS has closed or never had
        self.error_count = 0

    @property
    def running(self) -> bool:
        return self._sock is not None

    def host_allowed(self, peer: str) -> bool:
        """Whether a connecting address is on ``allowed_hosts`` (or there is
        no list).

        Compared as addresses, not strings. Bound to "::" the socket is dual
        stack, and an IPv4 sender then arrives as "::ffff:10.0.0.5", so the RIS
        listed as "10.0.0.5" was refused on every connection. IPv6 spellings
        ("::1" and "0:0:0:0:0:0:0:1") and a zone suffix are settled the same
        way. An entry that is not an address is still compared as text."""
        if not self.allowed_hosts:
            return True
        want = _host_key(peer)
        return any(_host_key(h) == want for h in self.allowed_hosts)

    def start(self) -> None:
        if self.running:
            return
        # The port is not free until the previous accept loop has let go of the
        # socket. stop() normally joins it, so this only bites when that join
        # timed out — wait rather than bind straight into EADDRINUSE.
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2)
        # Nothing else may already hold this port. SO_REUSEADDR below buys the
        # rebind this comment is about on POSIX; on Windows the same constant
        # means "sharing permitted" and would let this listener come up beside
        # another one. netclaim explains why that costs images.
        claim(self.bind, self.port)
        # Resolved, not assumed IPv4: an IPv6 bind ('::1', '::') used to crash
        # start() with "Address family for hostname not supported".
        infos = socket.getaddrinfo(self.bind or None, self.port, type=socket.SOCK_STREAM,
                                   flags=socket.AI_PASSIVE)
        info = next((i for i in infos if i[0] == socket.AF_INET), infos[0])
        srv = socket.socket(info[0], socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if info[0] == socket.AF_INET6 and (self.bind or "") in ("", "::"):
            try:
                srv.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except (OSError, AttributeError):
                pass
        srv.bind(info[4])
        srv.listen(8)
        srv.settimeout(0.5)
        # Each run owns its stop event and its socket, so a straggler accept loop
        # can never be un-stopped by this start() nor end up accepting on the new
        # listener alongside its replacement.
        stop = threading.Event()
        self._stop = stop
        self._sock = srv
        self._thread = threading.Thread(target=self._serve, args=(srv, stop),
                                        name="pacs-ris", daemon=True)
        self._thread.start()
        allow = ", ".join(self.allowed_hosts) if self.allowed_hosts else "any host"
        self.log.info(
            f"RIS listener on {self.bind}:{self.port} [HL7/MLLP] "
            f"(accept {', '.join(self.accept_types)} from {allow})",
            kind="ris",
        )

    def _serve(self, srv: socket.socket, stop: threading.Event) -> None:
        # Serves the socket it was handed, not self._sock: a restart swaps that
        # attribute out from under a straggler, which would otherwise start
        # accepting on the new listener.
        try:
            while not stop.is_set():
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                peer = addr[0] if addr else "?"
                if not self.host_allowed(peer):
                    self.log.warn(f"RIS: refused connection from {peer} (not allowed)", kind="ris")
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue
                if not self._slots.acquire(blocking=False):
                    self.log.warn(f"RIS: refused a connection from {peer} — "
                                  f"{self.max_connections} already open", kind="ris")
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue
                threading.Thread(target=self._handle_conn_slot, args=(conn, peer, stop),
                                 name="pacs-ris-conn", daemon=True).start()
        finally:
            # Drop the last reference to the listening fd here — whoever joins us
            # is about to re-bind this port.
            try:
                srv.close()
            except OSError:
                pass

    def _handle_conn_slot(self, conn, peer, stop) -> None:
        try:
            self._handle_conn(conn, peer, stop)
        finally:
            self._slots.release()

    def _handle_conn(self, conn: socket.socket, peer: str, stop: threading.Event) -> None:
        """Read MLLP-framed messages off one connection, ACK each. A sender may
        pipeline several messages on the same stream, so we loop until close.

        Bounded: one frame may not grow past MAX_FRAME_BYTES (an endless frame
        with no FS/CR used to buffer until memory ran out), and a connection
        that delivers no complete message for IDLE_LIMIT_SEC is closed even if
        it trickles a byte at a time."""
        conn.settimeout(30)
        buf = bytearray()
        last_msg = time.monotonic()
        try:
            while not stop.is_set():
                if time.monotonic() - last_msg > self.IDLE_LIMIT_SEC:
                    break
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                start0 = buf.find(VT)
                if start0 != -1 and len(buf) - start0 > self.MAX_FRAME_BYTES \
                        and buf.find(bytes([FS, CR]), start0 + 1) == -1:
                    with self._lock:
                        self.error_count += 1
                    self.log.warn(f"RIS: {peer} sent a message over the "
                                  f"{self.MAX_FRAME_BYTES // (1024 * 1024)} MB limit — "
                                  f"connection closed", kind="ris")
                    conn.sendall(bytes([VT]) + _parse_error_ack(bytes(buf[start0 + 1:start0 + 4096]),
                                                                "message too large").encode("utf-8")
                                 + bytes([FS, CR]))
                    break
                # Drain every complete <VT>…<FS><CR> frame currently in buffer.
                while True:
                    start = buf.find(VT)
                    if start == -1:
                        buf.clear()
                        break
                    end = buf.find(bytes([FS, CR]), start + 1)
                    if end == -1:
                        # Incomplete frame — keep the tail, wait for more bytes.
                        if start > 0:
                            del buf[:start]
                        break
                    payload = bytes(buf[start + 1:end])
                    del buf[:end + 2]
                    last_msg = time.monotonic()
                    ack = self._process(payload, peer)
                    conn.sendall(bytes([VT]) + ack.encode("utf-8") + bytes([FS, CR]))
        except OSError as exc:
            self.log.warn(f"RIS: connection from {peer} dropped: {exc}", kind="ris")
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _process(self, payload: bytes, peer: str) -> str:
        """Parse one HL7 message, file it if it's an order, return an ACK string."""
        with self._lock:
            self.received_count += 1
        try:
            msg = HL7Message(_decode_hl7(payload))
        except Exception as exc:
            with self._lock:
                self.error_count += 1
            self.log.error(f"RIS: could not parse HL7 from {peer}: {exc}", kind="ris")
            # Best-effort AR (Application Reject), echoing MSH-10 when it can.
            return _parse_error_ack(payload, "parse error")

        mtype = (msg.message_type.split("^")[0] or "").upper()
        if mtype in self.accept_types:
            try:
                # Every order group in the message, not just the first: an
                # ORM may carry several procedures, and the AA below tells the
                # sender all of them were filed. Each group is its own
                # procedure, so none may match an order an earlier group of
                # this message filed.
                filed: set = set()
                for group in msg.order_groups():
                    self._file(group, peer, filed)
                return build_ack(msg, "AA")
            except Exception as exc:
                with self._lock:
                    self.error_count += 1
                self.log.error(f"RIS: failed to store order from {peer}: {exc}", kind="ris")
                return build_ack(msg, "AE", "could not store order")
        # Not an order we handle — acknowledge so the sender isn't left hanging.
        self.log.info(f"RIS: received {mtype or 'unknown'} from {peer} (not an order — ignored)", kind="ris")
        return build_ack(msg, "AA")

    def _file(self, msg: HL7Message, peer: str, filed: set | None = None) -> None:
        """File one order group and count what it did. ``filed`` collects the
        ids of the orders this message has touched so far."""
        touched: list = []
        order, action = self.store.apply_hl7(msg, source=f"HL7 {peer}",
                                             skip=filed if filed is not None else (),
                                             touched=touched)
        if filed is not None:
            filed.update(touched)
        with self._lock:
            if action == "created":
                self.order_count += 1
            elif action == "updated":
                self.updated_count += 1
            elif action == "cancelled":
                # A placer-only cancel closes every procedure under it.
                self.cancelled_count += len(touched) or 1
            else:
                # cancel-unknown / already-closed / ignored-closed. Not
                # errors — the feed is entitled to talk about orders this
                # machine never saw — but counted so a feed that is all
                # no-ops does not read as silence.
                self.noop_count += 1
        if action == "cancel-unknown":
            self.log.warn(
                f"RIS: {peer} cancelled an order this PACS never received "
                f"(ORC-1 {order_control(msg) or '—'}) — nothing to cancel",
                kind="ris",
            )

    def stop(self) -> None:
        if not self.running:
            return
        self._stop.set()
        try:
            self._sock.close()
        finally:
            self._sock = None
        # Wait for the accept loop to release the port. apply_config() re-binds it
        # immediately after this returns, and a loop still winding down loses that
        # race with EADDRINUSE — which surfaces as HTTP 200 plus a silently dead
        # HL7 order intake. Never under ``_lock``: the connection threads take it
        # to bump the counters.
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2)
        self._thread = None
        self.log.info("RIS listener stopped", kind="ris")
