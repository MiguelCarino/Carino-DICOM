"""Storage SCP — the "receive" half of the PACS.

Listens for associations and handles C-STORE (store the incoming instance to
disk) and C-ECHO (verification ping).  Every storage SOP class is accepted
with every transfer syntax pynetdicom knows, so compressed objects (JPEG,
JPEG-LS, JPEG2000, RLE) are stored as-received without transcoding.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import threading
import time
from typing import Callable, Optional

from pynetdicom import AE, evt, AllStoragePresentationContexts, ALL_TRANSFER_SYNTAXES
from pynetdicom.sop_class import Verification

from .assocwords import caller_of, listener_refusal
from .atomicio import path_lock
from .connections import listener_handlers
from .logbuf import LogBuffer
from .netclaim import cap_per_host, claim, limit_listener

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")

# PS3.5 9.1: a UID is digits and dots only, at most 64 characters. Lenient
# about leading zeros in a component (common in the field, harmless here).
_UID_RE = re.compile(r"^[0-9]+(\.[0-9]+)*$")

# Win32 device names, refused as a path component on Windows with or without an
# extension. Prefixed on every platform so a storage tree copied between a
# Linux box and a Windows desktop install stays usable on both.
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(10)} \
    | {f"LPT{i}" for i in range(10)} | {"COM\u00b9", "COM\u00b2", "COM\u00b3",
                                       "LPT\u00b9", "LPT\u00b2", "LPT\u00b3"}


def valid_uid(value) -> bool:
    """True when *value* is a syntactically valid DICOM UID (PS3.5 9.1)."""
    s = str(value or "").strip().rstrip("\x00")
    return bool(s) and len(s) <= 64 and bool(_UID_RE.match(s))


def _safe(component: str, fallback: str) -> str:
    """Turn a DICOM UID/ID into a safe single path component.

    Truncated BEFORE the edge strip, so a long value cannot end in a dot or a
    space (which Win32 silently drops), and a Windows device name (CON, NUL,
    COM1, LPT1 ... with or without an extension) is prefixed with '_'.
    """
    s = _UNSAFE.sub("_", str(component or "").strip())[:120]
    s = s.strip("._ ") or fallback
    stem = s.split(".", 1)[0].upper()
    if stem in _RESERVED:
        s = "_" + s
    return s


def _uid_component(value, fallback: str) -> str:
    """A path component for a Study/Series UID. A valid UID is used as-is; an
    invalid one is never sanitised into a name another value could share — it
    becomes a hash of the raw value, so two different malformed UIDs cannot
    collapse into one folder."""
    raw = str(value or "").strip().rstrip("\x00")
    if not raw:
        return fallback
    if valid_uid(raw):
        return raw
    import hashlib
    return "x" + hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def _peer_addr(event) -> str:
    """Remote peer's IP address for an association event, or '?' if unavailable."""
    try:
        addr = event.assoc.requestor.address
        return str(addr) if addr else "?"
    except Exception:
        return "?"


def _store_snapshot(ds, path: str, event) -> dict:
    """A small, immutable record of the instance just stored, for the dashboard's
    "last received".  Every read is best-effort: telemetry must never be the
    reason a C-STORE fails, so a tag we cannot decode becomes an empty string."""
    from .history import _fmt_name          # lazy: this is the C-STORE path, not the poll path
    snap = {
        "epoch": int(time.time()),
        "modality": "", "patient": "", "patient_id": "", "study_uid": "",
        "file": os.path.basename(path),
        "from_aet": "", "peer": _peer_addr(event),
    }
    try:
        snap["modality"] = str(getattr(ds, "Modality", "") or "")
        snap["patient"] = _fmt_name(getattr(ds, "PatientName", ""))
        snap["patient_id"] = str(getattr(ds, "PatientID", "") or "")
        snap["study_uid"] = str(getattr(ds, "StudyInstanceUID", "") or "")
    except Exception:
        pass
    try:
        snap["from_aet"] = str(event.assoc.requestor.ae_title or "")
    except Exception:
        pass
    return snap


class InvalidInstanceUID(ValueError):
    """The dataset has no usable SOP Instance UID, so it cannot be filed under
    a name that is its own. Storing it anyway would let it overwrite another
    instance (every such object used to become unknown.dcm)."""


def dest_path(base: str, ds, organize: bool, sop_uid: str = "") -> str:
    """Where an instance is filed. Raises InvalidInstanceUID when neither the
    dataset's SOPInstanceUID nor *sop_uid* (the C-STORE request's Affected SOP
    Instance UID) is a valid UID — never a shared fallback filename."""
    sop = str(getattr(ds, "SOPInstanceUID", "") or "").strip().rstrip("\x00")
    if not sop:
        sop = str(sop_uid or "").strip().rstrip("\x00")
    if not valid_uid(sop):
        raise InvalidInstanceUID(f"invalid or missing SOP Instance UID {sop!r}")
    if not organize:
        return os.path.join(base, sop + ".dcm")
    patient = _safe(getattr(ds, "PatientID", ""), "NOID")
    study = _uid_component(getattr(ds, "StudyInstanceUID", ""), "NOSTUDY")
    series = _uid_component(getattr(ds, "SeriesInstanceUID", ""), "NOSERIES")
    return os.path.join(base, patient, study, series, sop + ".dcm")


def _existing_patient(path: str) -> Optional[str]:
    """PatientID of the instance already filed at *path*, or None."""
    if not os.path.exists(path):
        return None
    try:
        from pydicom import dcmread
        old = dcmread(path, stop_before_pixels=True, force=True,
                      specific_tags=["PatientID"])
        return str(getattr(old, "PatientID", "") or "")
    except Exception:
        return None


# What to do when an object arrives under the SOP Instance UID of one already
# stored and the two differ. Both keep both copies; they disagree on which one
# stays in the archive.
CONFLICT_POLICIES = ("keep", "replace")

# file_instance() outcomes.
STORED = "stored"          # nothing was there; written
IDENTICAL = "identical"    # a resend of the same object; the stored file is untouched
KEPT = "kept"              # differed: the stored copy stays, the incoming one is quarantined
REPLACED = "replaced"      # differed: the incoming copy is stored, the old one is quarantined

INSTANCE_CONFLICT = "instance.conflict"     # the audit action


def default_quarantine_dir(storage_dir: str) -> str:
    """Beside the storage folder, never inside it: anything inside is indexed
    and can be retrieved, which is what quarantine is for keeping it out of."""
    return os.path.join(os.path.dirname(os.path.abspath(storage_dir)), "quarantine")


def file_instance(ds, path: str, *, quarantine_dir: str, policy: str = "keep",
                  log=None, audit=None, source: str = "C-STORE", sender: str = "") -> str:
    """Write *ds* at *path*, never silently replacing a different object.

    A sender may resend an instance it already sent, and that is normal: when
    the data set is byte-for-byte the one on disk, the stored file is left alone
    and IDENTICAL comes back. A data set that differs under the same SOP
    Instance UID is something else. A modality does not edit an image it has
    already sent; the published attack is to retrieve a study, plant a payload
    in it and store it back under the same UIDs, so it waits for whoever opens
    it next. The two copies are therefore both kept: *policy* ``keep`` leaves
    the stored copy in the archive and puts the incoming one in
    *quarantine_dir*, ``replace`` does the opposite. Either way an error is
    logged and an audit record names both digests.

    Comparison is on the encoded data set (the File Meta group names the sender,
    so it is left out). A resend in another transfer syntax therefore counts as
    different: the pixels may be equal, but proving that would mean decoding
    both, and the conservative answer still loses nothing.

    Nothing is encoded into memory: a first store streams to disk exactly as
    before, and a resend is written to a scratch file beside *path* (the
    atomicio prefix, so nothing indexes it) and compared from there.

    Raises what the write raises; on any failure the stored copy is unchanged.
    """
    from .atomicio import TMP_PREFIX, atomic_copy, atomic_write, fsync_dir, path_lock
    from .dicomfs import SAVE_KWARGS, clear_preamble, file_body_digest
    import uuid

    clear_preamble(ds)

    def write(fh):
        ds.save_as(fh, **SAVE_KWARGS)

    with path_lock(path):
        if not os.path.lexists(path):
            atomic_write(path, write)
            return STORED
        folder = os.path.dirname(os.path.abspath(path))
        scratch = os.path.join(folder, f"{TMP_PREFIX}{uuid.uuid4().hex}.resend")
        try:
            atomic_write(scratch, write)
            new_digest = file_body_digest(scratch)
            old_digest = file_body_digest(path)
            if new_digest is not None and new_digest == old_digest:
                return IDENTICAL
            os.makedirs(quarantine_dir, exist_ok=True)
            sop = os.path.basename(path)[:-4] if path.endswith(".dcm") else os.path.basename(path)
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            tag = "replaced" if policy == "replace" else "incoming"
            qpath = os.path.join(quarantine_dir, f"{stamp}_{uuid.uuid4().hex[:8]}_{sop}_{tag}.dcm")
            if policy == "replace":
                atomic_copy(path, qpath)
                os.replace(scratch, path)
                fsync_dir(folder)
                outcome = REPLACED
            else:
                atomic_copy(scratch, qpath)
                outcome = KEPT
        finally:
            try:
                os.remove(scratch)
            except OSError:
                pass
    who = sender or "?"
    qname = os.path.basename(qpath)
    if log is not None:
        if outcome == KEPT:
            log.error(f"{source} from {who}: a different object arrived for {sop}. The stored copy "
                      f"was kept; the incoming one is in quarantine as {qname}", kind="store", path=path)
        else:
            log.warn(f"{source} from {who}: a different object arrived for {sop} and replaced the "
                     f"stored copy (scp.on_conflict is 'replace'); the previous one is in "
                     f"quarantine as {qname}", kind="store", path=path)
    if audit is not None:
        audit.record(INSTANCE_CONFLICT, actor=None, target=sop, outcome=outcome, source=source,
                     detail={"sender": who, "quarantined": qname,
                             "stored_sha256": old_digest or "", "incoming_sha256": new_digest or ""})
    return outcome


# ---- where a SOP Instance UID is already filed ------------------------------
# Shared by both ways an object reaches the archive: C-STORE (StorageSCP) and
# STOW-RS (dicomweb.store_instance). They file into the same storage root, so
# a different object under a stored UID has to be caught whichever one carried
# either copy.
def stored_elsewhere(sop: str, path: str, *, index=None, log=None,
                     receiver: "Optional[StorageSCP]" = None) -> Optional[str]:
    """The file already stored under *sop* at a path other than *path*, or
    None. Asks the receiver's own memory first, then the index (received
    group). With the index off, only what the receiver stored since it started
    can be found: walking the whole archive on every store would cost more than
    the check is worth."""
    want = os.path.abspath(path)
    if receiver is not None:
        with receiver._lock:
            known = receiver._sop_paths.get(sop)
        if known and os.path.abspath(known) != want and os.path.lexists(known):
            return known
    if index is not None:
        try:
            found = index.get_instance_path(sop, group="received")
        except Exception as exc:
            if log is not None:
                log.warn(f"Could not look up {sop} in the index: {exc}", kind="index")
            found = None
        if found and os.path.abspath(found) != want:
            return found
    return None


def move_into_place(old: str, new: str, *, index=None, log=None) -> str:
    """Move a file that replaced the stored copy at *old* to *new*, the path
    its own header gives. Returns where it ends up: *old* if the move fails,
    which keeps the object stored, only filed under the previous folders."""
    from .atomicio import fsync_dir
    try:
        os.makedirs(os.path.dirname(new) or ".", exist_ok=True)
        os.replace(old, new)
        fsync_dir(os.path.dirname(os.path.abspath(new)))
        fsync_dir(os.path.dirname(os.path.abspath(old)))
    except OSError as exc:
        if log is not None:
            log.warn(f"Could not move {os.path.basename(new)} to its new folder; it stays "
                     f"at {old}: {exc}", kind="store", path=old)
        return old
    if index is not None:
        try:
            index.enqueue_remove(old)
        except Exception as exc:
            if log is not None:
                log.warn(f"Could not unindex {old}: {exc}", kind="index")
    return new


def store_once(ds, path: str, *, storage_dir: str, organize: bool, quarantine_dir: str,
               policy: str = "keep", log=None, audit=None, index=None,
               receiver: "Optional[StorageSCP]" = None, source: str = "C-STORE",
               sender: str = "") -> tuple[str, str]:
    """File *ds*, whose own header gives *path*, so that the archive holds one
    object per SOP Instance UID. Returns (outcome, path), the path being where
    the stored copy is now (file_instance's outcomes).

    With organize on, the path carries PatientID, Study and Series, so a
    different object under a stored UID with any of those changed lands on a
    fresh path. It is compared with the stored copy all the same, or the archive
    ends up holding two objects under one UID and conflict detection never runs.

    *receiver* is the StorageSCP filing into this same *storage_dir*, or None:
    its memory of where it filed each UID is consulted and updated, and its
    conflict_count counts a conflict whichever protocol brought it."""
    sop = os.path.basename(path)[:-4]
    # One store per SOP Instance UID at a time: the lookup of where that UID is
    # already filed and the write below must not interleave with another store
    # of the same UID under another patient, by either protocol.
    with path_lock(os.path.join(storage_dir, f".sop-lock-{sop}")):
        target = path
        if organize and not os.path.lexists(path):
            target = stored_elsewhere(sop, path, index=index, log=log, receiver=receiver) or path
        before = _existing_patient(target)
        outcome = file_instance(ds, target, quarantine_dir=quarantine_dir, policy=policy,
                                log=log, audit=audit, source=source, sender=sender)
        if target != path:
            if outcome == REPLACED:
                # The new object now holds the UID; file it where its own
                # PatientID / Study / Series say it belongs.
                target = move_into_place(target, path, index=index, log=log)
            path = target
        if receiver is not None and organize and outcome != KEPT:
            receiver._remember(sop, path)
    if receiver is not None and outcome in (KEPT, REPLACED):
        with receiver._lock:
            receiver.conflict_count += 1
    new_pid = str(getattr(ds, "PatientID", "") or "")
    if log is not None and before is not None and before != new_pid \
            and outcome in (KEPT, REPLACED):
        # Said after the fact, so it names what really happened: under the
        # default 'keep' the stored patient is still the one on file.
        what = ("the stored copy was kept" if outcome == KEPT
                else "it replaced the stored copy")
        log.warn(f"{source} from {sender or '?'}: {sop}.dcm arrived with a different "
                 f"PatientID than the stored copy (same SOP Instance UID); {what} "
                 f"— check the sender", kind="store", path=path)
    return outcome, path


# errno values that genuinely mean "out of resources": the only failures a
# sender should treat as temporary and retry (PS3.4 Table B.2-1, A7xx).
_RESOURCE_ERRNOS = {getattr(errno, n) for n in ("ENOSPC", "EDQUOT", "EFBIG")
                    if hasattr(errno, n)}

# How many SOP Instance UIDs a receiver remembers the path of (see
# StorageSCP._remember). Enough to bridge the index writer's lag many times
# over, small enough to stay a few megabytes.
_SOP_PATHS_MAX = 50_000


class StorageSCP:
    def __init__(
        self,
        aet: str,
        bind: str,
        port: int,
        storage_dir: str,
        organize: bool,
        log: LogBuffer,
        allowed_aets: Optional[list[str]] = None,
        on_received: Optional[Callable[[object, str], None]] = None,
        index=None,
        tls: bool = False,
        tls_cert: str = "",
        tls_key: str = "",
        tls_ca: str = "",
        min_free_mb: int = 2048,
        journal=None,
        max_associations: Optional[int] = None,
        max_per_host: Optional[int] = None,
        quarantine_dir: str = "",
        on_conflict: str = "keep",
        audit=None,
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
        self.storage_dir = storage_dir
        self.organize = organize
        if on_conflict not in CONFLICT_POLICIES:
            raise ValueError(f"on_conflict must be one of {', '.join(CONFLICT_POLICIES)}")
        self.on_conflict = on_conflict
        self.quarantine_dir = quarantine_dir or default_quarantine_dir(storage_dir)
        # pacs.audit.AuditLog, or None outside PacsServer.
        self.audit = audit
        self.min_free_mb = max(0, int(min_free_mb or 0))
        self.log = log
        self.allowed_aets = [a for a in (allowed_aets or []) if str(a).strip()]
        self.on_received = on_received
        # Optional InstanceIndex. It is a cache in front of the files, never the
        # record itself, so it is handed the instance AFTER the write and can
        # never be a reason a C-STORE fails.
        self.index = index
        self.tls = tls
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.tls_ca = tls_ca
        self._server = None
        self._lock = threading.Lock()
        # When the counters below were zeroed. The server builds a NEW receiver
        # on every config save and every Start, so they restart at a moment
        # LATER than the process did; anchoring them to the server's start time
        # would claim a window they never covered ("0 received since 09:00" on a
        # receiver rebuilt at 09:05). The dashboard reads this as their origin.
        self.started_at = time.time()
        self.received_count = 0
        self.error_count = 0
        self.refused_count = 0
        # Objects that arrived under a stored SOP Instance UID with different
        # content (see file_instance). Counted apart from received_count.
        self.conflict_count = 0
        # Last instance stored by THIS object — None until one arrives, and gone
        # again when the receiver is rebuilt (a config save replaces it), which is
        # why the dashboard shows it against started_at above.
        self.last_stored: Optional[dict] = None
        self._warned_low = False
        # SOP Instance UID -> path, oldest first (see _remember).
        self._sop_paths: dict[str, str] = {}

    # ---- where a SOP Instance UID is already filed -------------------------
    def _remember(self, sop: str, path: str) -> None:
        """Note where this receiver filed *sop*. The index takes its rows on a
        background writer, so a resend seconds later may not find the first
        copy there yet; this covers that gap, and is the only record there is
        when the index is turned off. Bounded: old entries fall off."""
        with self._lock:
            self._sop_paths.pop(sop, None)
            self._sop_paths[sop] = path
            while len(self._sop_paths) > _SOP_PATHS_MAX:
                self._sop_paths.pop(next(iter(self._sop_paths)))

    def _stored_elsewhere(self, sop: str, path: str) -> Optional[str]:
        """The file already stored under *sop* at a path other than *path*, or
        None (see stored_elsewhere)."""
        return stored_elsewhere(sop, path, index=self.index, log=self.log, receiver=self)

    def _move_into_place(self, old: str, new: str) -> str:
        return move_into_place(old, new, index=self.index, log=self.log)

    # ---- disk guard --------------------------------------------------------
    def _free_mb(self) -> Optional[int]:
        """Free megabytes on the storage volume, or None if it can't be read."""
        try:
            probe = self.storage_dir if os.path.isdir(self.storage_dir) else \
                (os.path.dirname(self.storage_dir) or ".")
            return int(shutil.disk_usage(probe).free // (1024 * 1024))
        except OSError:
            return None

    def _space_ok(self) -> bool:
        """True if there's room to accept another instance. Fail-open when the
        free space can't be read (don't reject on a probe error)."""
        if self.min_free_mb <= 0:
            return True
        free = self._free_mb()
        return free is None or free >= self.min_free_mb

    # ---- DIMSE handlers ----------------------------------------------------
    def _handle_echo(self, event) -> int:
        who = event.assoc.requestor.ae_title
        self.log.info(f"C-ECHO from {who} @ {_peer_addr(event)}", kind="echo")
        return 0x0000

    def _handle_store(self, event) -> int:
        # Refuse before writing if the disk is below the safety floor — a
        # half-written object is worse than a clean "out of resources" reject
        # the sender can retry once space is freed.
        if not self._space_ok():
            with self._lock:
                self.refused_count += 1
            free = self._free_mb()
            self.log.error(
                f"Refused C-STORE — low disk space ({free} MB free < {self.min_free_mb} MB floor) "
                f"on {self.storage_dir}",
                kind="store",
            )
            return 0xA700          # Refused: Out of Resources
        try:
            ds = event.dataset
        except Exception as exc:
            # The data set itself could not be decoded: "cannot understand".
            with self._lock:
                self.error_count += 1
            self.log.error(f"Failed to decode an incoming instance: {exc}", kind="store")
            return 0xC210
        path = ""
        try:
            ds.file_meta = event.file_meta
            req = getattr(event, "request", None)
            affected = str(getattr(req, "AffectedSOPInstanceUID", "") or "")
            # Data Set does not match SOP Class (A900): the dataset names a SOP
            # class other than the one the presentation context was negotiated for.
            try:
                ctx_cls = str(event.context.abstract_syntax or "")
            except Exception:
                ctx_cls = ""
            ds_cls = str(getattr(ds, "SOPClassUID", "") or "")
            if ctx_cls and ds_cls and ds_cls != ctx_cls:
                with self._lock:
                    self.error_count += 1
                self.log.error(f"Refused C-STORE: SOP Class {ds_cls} does not match the "
                               f"negotiated {ctx_cls}", kind="store")
                return 0xA900
            # Who sent it, kept in the file itself (0002,0016) the way storescp
            # does: History reads the source AE from here, and it is the one
            # record of the sender that survives the file being copied around.
            caller = str(event.assoc.requestor.ae_title or "").strip()
            if caller:
                ds.file_meta.SourceApplicationEntityTitle = caller
            try:
                path = dest_path(self.storage_dir, ds, self.organize, sop_uid=affected)
            except InvalidInstanceUID as exc:
                with self._lock:
                    self.error_count += 1
                self.log.error(f"Refused C-STORE from {caller or '?'}: {exc}", kind="store")
                return 0xC000          # Error: cannot understand
            if not str(getattr(ds, "SOPInstanceUID", "") or "").strip():
                ds.SOPInstanceUID = affected.strip()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            sender = f"{caller or '?'} @ {_peer_addr(event)}"
            outcome, path = store_once(ds, path, storage_dir=self.storage_dir,
                                       organize=self.organize,
                                       quarantine_dir=self.quarantine_dir,
                                       policy=self.on_conflict, log=self.log, audit=self.audit,
                                       index=self.index, receiver=self,
                                       source="C-STORE", sender=sender)
        except OSError as exc:
            with self._lock:
                self.error_count += 1
            if exc.errno in _RESOURCE_ERRNOS:
                self.log.error(f"Failed to store instance (out of space): {exc}", kind="store")
                return 0xA700
            self.log.error(f"Failed to store instance (I/O error, not out of space): {exc}",
                           kind="store")
            return 0xC211
        except Exception as exc:  # an unencodable or otherwise invalid dataset
            with self._lock:
                self.error_count += 1
            self.log.error(f"Failed to store instance: {exc}", kind="store")
            return 0xC211
        if outcome == KEPT:
            # The archive still holds what it held. Success to the sender all the
            # same: the object is safe on disk, and a failure status would only
            # make a modality resend it forever. Nothing downstream runs, since
            # indexing or order matching would act on a copy that is not stored.
            # store_once has counted the conflict.
            return 0x0000
        # Read the tags OUTSIDE the lock and assign the finished dict inside
        # it: the critical section stays two attribute writes, and a reader
        # only ever sees a complete snapshot (we never mutate one in place).
        snap = _store_snapshot(ds, path, event)
        with self._lock:
            self.received_count += 1
            self.last_stored = snap
        who = event.assoc.requestor.ae_title
        self.log.info(
            f"Stored {getattr(ds, 'Modality', '?')} {os.path.basename(path)} "
            f"from {who} @ {_peer_addr(event)}",
            kind="store",
            path=path,
        )
        if self.index is not None:
            # Hand the already-parsed dataset over rather than the path: the
            # index flattens the header on this thread (microseconds) and
            # queues the row for its own writer, so the association is never
            # waiting on sqlite. A failure here costs a query result, not an
            # image — the file is on disk and a rescan will find it.
            try:
                self.index.enqueue_dataset(ds, path, "received")
            except Exception as exc:
                self.log.warn(f"Could not index {os.path.basename(path)}: {exc}", kind="index")
        if self.on_received:
            try:
                self.on_received(ds, path)
            except Exception as exc:  # never let a callback kill the association
                self.log.error(f"Post-store processing failed for {os.path.basename(path)} "
                               f"(stored; RIS match / hold-and-forward may be missing): {exc}",
                               kind="store", path=path)
        return 0x0000

    def _handle_rejected(self, event) -> None:
        """Say why a modality was turned away, which pynetdicom does not. It
        counts as an error: from the modality's side its images did not go."""
        who, addr = caller_of(event)
        with self._lock:
            self.error_count += 1
        self.log.warn(f"Receiver: refused {who or 'a modality'} @ {addr} — "
                      f"{listener_refusal(event, self.allowed_aets)}", kind="scp")

    # ---- lifecycle ---------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self) -> None:
        if self.running:
            return
        os.makedirs(self.storage_dir, exist_ok=True)
        ae = AE(ae_title=self.aet)
        limit_listener(ae, self.max_associations)
        for ctx in AllStoragePresentationContexts:
            ae.add_supported_context(ctx.abstract_syntax, ALL_TRANSFER_SYNTAXES)
        ae.add_supported_context(Verification)
        if self.allowed_aets:
            ae.require_calling_aet = list(self.allowed_aets)
        handlers = [
            (evt.EVT_C_STORE, self._handle_store),
            (evt.EVT_C_ECHO, self._handle_echo),
            (evt.EVT_REJECTED, self._handle_rejected),
        ]
        handlers += listener_handlers(self.journal, "receiver", self.aet, self.port, bool(self.tls))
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
        cap_per_host(self._server, self.max_per_host, log=self.log, label="Receiver")
        allow = ", ".join(self.allowed_aets) if self.allowed_aets else "any"
        proto = "DICOM-TLS" + (" (mutual)" if self.tls and self.tls_ca else "") if self.tls else "plain DICOM"
        self.log.info(
            f"Receiver listening on {self.bind}:{self.port} as {self.aet} "
            f"[{proto}] (accept: {allow}) -> {self.storage_dir}",
            kind="scp",
        )

    def stop(self) -> None:
        if not self.running:
            return
        try:
            self._server.shutdown()
        finally:
            self._server = None
            self.log.info("Receiver stopped", kind="scp")
