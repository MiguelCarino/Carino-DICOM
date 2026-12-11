"""HL7 intake and study matching: the cases a real feed and a real site hit.

Each test here is a defect that was found and fixed:

  * later instances of a reconciled study closed a different order that
    shared its accession;
  * an ORM with several order groups filed only the first one, and ACKed AA;
  * HL7 escape sequences and field repetitions reached the worklist raw;
  * an ISO-8859-1 feed was read as UTF-8, so accented names were lost;
  * the reject ACK had its MSH fields shifted by one;
  * allowed_hosts refused every IPv4 sender on a dual-stack ("::") bind.

    ./.venv/bin/python -m pytest -q tests/test_ris_intake.py
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pacs.logbuf import LogBuffer  # noqa: E402
from pacs.ris import (  # noqa: E402
    VT, FS, CR,
    HL7Message,
    OrderStore,
    RisListener,
    _decode_hl7,
    _parse_error_ack,
    order_control,
    parse_order,
)

MSH = "MSH|^~\\&|RIS|HOSP|CARINOPACS|HOSP|20260809090000||ORM^O01|CTRL9|P|2.3"


def store(**kw) -> OrderStore:
    return OrderStore(tempfile.mkdtemp(prefix="carino-ris-"), log=LogBuffer(), **kw)


def listener(s: OrderStore, **kw) -> RisListener:
    return RisListener(bind="127.0.0.1", port=0, store=s, log=LogBuffer(), **kw)


# ---- matching ------------------------------------------------------------
def test_later_instances_of_a_reconciled_study_leave_the_other_order_open():
    """Two exams under one accession (or a hand-keyed order beside the RIS's
    one). Instance 1 of A's study closes A; instance 2 of the same study must
    not then find B by the accession and close it too."""
    s = store()
    a = s.add({"accession": "A100", "patient_id": "P1", "study_desc": "CT HEAD"})
    b = s.add({"accession": "A100", "patient_id": "P1", "study_desc": "CT CHEST"})
    first = s.match("A100", "P1", a["study_uid"])
    assert first["id"] == a["id"]
    s.close(a["id"], reason="matched", matched_study=a["study_uid"])
    assert s.match("A100", "P1", a["study_uid"]) is None
    assert s.get(b["id"])["status"] == "open"
    # B's own exam still matches B.
    assert s.match("A100", "P1", b["study_uid"])["id"] == b["id"]


def test_without_a_worklist_the_second_instance_does_not_close_the_second_order():
    """The modality made its own Study UID; the tech typed the accession."""
    s = store()
    a = s.add({"accession": "A100", "patient_id": "P1"})
    b = s.add({"accession": "A100", "patient_id": "P1"})
    hit = s.match("A100", "P1", "1.2.999.1")
    assert hit is not None
    s.close(hit["id"], reason="matched", matched_study="1.2.999.1")
    assert s.match("A100", "P1", "1.2.999.1") is None
    assert sum(1 for o in (s.get(a["id"]), s.get(b["id"])) if o["status"] == "open") == 1


def test_an_accession_without_a_known_study_uid_still_matches():
    s = store()
    a = s.add({"accession": "A100", "patient_id": "P1"})
    assert s.match("A100", "P1", "1.2.999.2")["id"] == a["id"]
    assert s.match("A100", "P1", "")["id"] == a["id"]


# ---- several order groups in one ORM ---------------------------------------
TWO_GROUPS = "\r".join([
    MSH,
    "PID|||P-1||DOE^JANE||19800101|F",
    "ORC|NW|PL1|F1",
    "OBR|1|PL1|F1|CT1^CT HEAD|||20260809093000|||||||||REF^DOC||||||||CT",
    "ORC|NW|PL2|F2",
    "OBR|2|PL2|F2|CT2^CT CHEST|||20260809100000|||||||||REF^DOC||||||||CT",
]) + "\r"


def test_every_order_group_of_one_message_is_filed():
    s = store()
    lis = listener(s)
    ack = lis._process(TWO_GROUPS.encode(), "test")
    assert "MSA|AA|CTRL9" in ack
    orders = {o["accession"]: o for o in s.list("open")}
    assert set(orders) == {"F1", "F2"}
    assert orders["F2"]["study_desc"] == "CT CHEST"
    assert orders["F2"]["patient_name"] == "DOE^JANE"   # the shared PID
    assert lis.order_count == 2


def test_a_batched_cancel_cancels_every_order_in_it():
    s = store()
    lis = listener(s)
    lis._process(TWO_GROUPS.encode(), "test")
    lis._process(TWO_GROUPS.replace("ORC|NW", "ORC|CA").encode(), "test")
    assert s.counts()["open"] == 0
    assert lis.cancelled_count == 2


def test_obr_without_orc_still_splits():
    m = HL7Message("\r".join([MSH, "PID|||P-1||DOE^JANE",
                              "OBR|1|PL1|F1|A^ONE", "OBR|2|PL2|F2|B^TWO"]) + "\r")
    got = [parse_order(g)["accession"] for g in m.order_groups()]
    assert got == ["F1", "F2"]


ONE_ORC_TWO_OBRS = "\r".join([
    MSH,
    "PID|||P-1||DOE^JANE||19800101|F",
    "ORC|NW|PL1|F1",
    "OBR|1|PL1|F1|CT1^CT HEAD|||20260809093000|||||||||REF^DOC||||||||CT",
    "OBR|2|PL2|F2|CT2^CT CHEST|||20260809100000|||||||||REF^DOC||||||||CT",
]) + "\r"


def test_obrs_under_one_orc_keep_its_order_control():
    """One ORC carrying several OBRs: every OBR is under that ORC's control
    code, so a cancel cancels them all and never files a new order."""
    m = HL7Message(ONE_ORC_TWO_OBRS.replace("ORC|NW", "ORC|CA"))
    groups = m.order_groups()
    assert [order_control(g) for g in groups] == ["CA", "CA"]
    # The ORC's own numbers belong to the first order, not the copied one.
    assert [parse_order(g)["placer_order_number"] for g in groups] == ["PL1", "PL2"]
    assert [parse_order(g)["accession"] for g in groups] == ["F1", "F2"]


def test_a_cancel_with_one_orc_and_two_obrs_files_no_new_order():
    s = store()
    lis = listener(s)
    lis._process(ONE_ORC_TWO_OBRS.encode(), "test")
    assert s.counts()["open"] == 2
    for code in ("CA", "DC", "OC"):
        lis._process(ONE_ORC_TWO_OBRS.replace("ORC|NW", f"ORC|{code}").encode(), "test")
        assert s.counts()["open"] == 0
    assert lis.order_count == 2
    assert lis.cancelled_count == 2


def test_a_cancel_of_unknown_orders_puts_nothing_on_the_worklist():
    s = store()
    lis = listener(s)
    lis._process(ONE_ORC_TWO_OBRS.replace("ORC|NW", "ORC|CA").encode(), "test")
    assert s.counts()["open"] == 0
    assert lis.order_count == 0


# One ORC with several OBRs: HL7 v2 has OBR-2 repeat ORC-2, so every procedure
# carries the same placer number and only the filler number tells them apart.
SHARED_PLACER = "\r".join([
    MSH,
    "PID|||P-1||DOE^JANE||19800101|F",
    "ORC|NW|P1",
    "OBR|1|P1|F1|CT1^CT ABD|||20260809093000|||||||||REF^DOC||||||||CT",
    "OBR|2|P1|F2|CT2^CT CHEST|||20260809100000|||||||||REF^DOC||||||||CT",
]) + "\r"

# Two groups with the accession as their filler number: one exam, two procedures.
SHARED_ACCESSION = "\r".join([
    MSH,
    "PID|||P-1||DOE^JANE||19800101|F",
    "ORC|NW|P1|ACC9",
    "OBR|1|P1|ACC9|CT1^CT ABD|||20260809093000|||||||||REF^DOC||||||||CT",
    "ORC|NW|P2|ACC9",
    "OBR|2|P2|ACC9|CT2^CT CHEST|||20260809100000|||||||||REF^DOC||||||||CT",
]) + "\r"


def _descs(s: OrderStore, status: str = "open") -> dict:
    return {o["placer_order_number"] + "/" + o["filler_order_number"]: o["study_desc"]
            for o in s.list(status)}


def test_obrs_sharing_the_orc_placer_are_each_their_own_order():
    s = store()
    lis = listener(s)
    assert "MSA|AA|CTRL9" in lis._process(SHARED_PLACER.encode(), "test")
    assert _descs(s) == {"P1/F1": "CT ABD", "P1/F2": "CT CHEST"}
    assert {o["accession"] for o in s.list("open")} == {"F1", "F2"}
    assert lis.order_count == 2 and lis.updated_count == 0


def test_groups_sharing_an_accession_are_each_their_own_order():
    s = store()
    lis = listener(s)
    lis._process(SHARED_ACCESSION.encode(), "test")
    assert _descs(s) == {"P1/ACC9": "CT ABD", "P2/ACC9": "CT CHEST"}
    assert lis.order_count == 2 and lis.updated_count == 0


def test_a_resent_shared_number_message_amends_each_order_in_place():
    for text in (SHARED_PLACER, SHARED_ACCESSION):
        s = store()
        lis = listener(s)
        lis._process(text.encode(), "test")
        lis._process(text.replace("ORC|NW", "ORC|XO")
                     .replace("CT CHEST", "CT CHEST WITH CONTRAST").encode(), "test")
        assert sorted(_descs(s).values()) == ["CT ABD", "CT CHEST WITH CONTRAST"]
        assert lis.order_count == 2 and lis.updated_count == 2


def test_a_cancel_of_shared_number_groups_cancels_every_order_named():
    for text in (SHARED_PLACER, SHARED_ACCESSION):
        s = store()
        lis = listener(s)
        lis._process(text.encode(), "test")
        lis._process(text.replace("ORC|NW", "ORC|CA").encode(), "test")
        assert s.counts() == {"open": 0, "closed": 2, "total": 2}
        assert lis.cancelled_count == 2 and lis.order_count == 2


def test_the_copied_orc_does_not_make_a_later_obr_match_the_first_order():
    """The second OBR repeats the placer and carries no filler of its own: it is
    still another procedure, not an amendment of the first."""
    s = store()
    lis = listener(s)
    lis._process(("\r".join([
        MSH, "PID|||P-1||DOE^JANE",
        "ORC|NW|P1|F1", "OBR|1|P1|F1|CT1^CT ABD", "OBR|2|P1||CT2^CT CHEST",
    ]) + "\r").encode(), "test")
    assert sorted(o["study_desc"] for o in s.list("open")) == ["CT ABD", "CT CHEST"]
    assert lis.order_count == 2


def test_a_later_procedure_under_a_known_placer_is_a_new_order():
    """A placer number that matches, with a filler number that does not, is
    another procedure of the same request: filed, not written over the first."""
    s = store()
    lis = listener(s)
    lis._process(SHARED_PLACER.encode(), "test")
    lis._process(("\r".join([
        MSH, "PID|||P-1||DOE^JANE", "ORC|NW|P1|F3", "OBR|1|P1|F3|MR1^MR KNEE",
    ]) + "\r").encode(), "test")
    assert _descs(s) == {"P1/F1": "CT ABD", "P1/F2": "CT CHEST", "P1/F3": "MR KNEE"}


def test_a_single_group_message_is_itself():
    m = HL7Message("\r".join([MSH, "PID|||P-1", "ORC|NW|PL1|F1", "OBR|1|PL1|F1|X",
                              "NTE|1||note"]) + "\r")
    assert m.order_groups() == [m]


# ---- escapes and repetitions ----------------------------------------------
def test_escape_sequences_are_decoded():
    m = HL7Message("\r".join([
        MSH,
        "PID|||P-1||O\\T\\BRIEN^JAMES\\S\\X||19800101|M",
        "ORC|NW|PL1|F1",
        "OBR|1|PL1|F1|CT1^CT ABDOMEN \\T\\ PELVIS \\F\\ \\E\\ \\H\\BOLD\\N\\ \\X41\\",
    ]) + "\r")
    f = parse_order(m)
    assert f["study_desc"] == "CT ABDOMEN & PELVIS | \\ BOLD A"
    # An escaped "^" is text, never a component break: it becomes a space.
    assert f["patient_name"] == "O&BRIEN^JAMES X"
    assert f["patient"] == "JAMES X O&BRIEN"


def test_only_the_first_repetition_of_a_name_is_kept():
    m = HL7Message("\r".join([MSH, "PID|||P-1~P-2||DOE^JOHN~DOE^J", "ORC|NW|PL1|F1",
                              "OBR|1|PL1|F1|X"]) + "\r")
    f = parse_order(m)
    assert f["patient_name"] == "DOE^JOHN"
    assert f["patient"] == "JOHN DOE"
    assert f["patient_id"] == "P-1"


def test_an_unclosed_escape_is_kept_as_it_is():
    m = HL7Message(MSH + "\r")
    assert m.unescape("A\\B") == "A\\B"


# ---- character sets --------------------------------------------------------
def _latin1_orm(charset: str) -> bytes:
    msh = MSH + "||||||" + charset if charset else MSH
    return ("\r".join([msh, "PID|||P-1||MUÑOZ^JOSÉ", "ORC|NW|PL1|F1",
                       "OBR|1|PL1|F1|X"]) + "\r").encode("latin-1")


def test_a_declared_8859_1_feed_keeps_its_accents():
    raw = _latin1_orm("8859/1")
    assert "MUÑOZ^JOSÉ" in _decode_hl7(raw)
    s = store()
    listener(s)._process(raw, "test")
    assert s.list("open")[0]["patient_name"] == "MUÑOZ^JOSÉ"


def test_an_undeclared_latin_1_feed_keeps_its_accents():
    assert "MUÑOZ^JOSÉ" in _decode_hl7(_latin1_orm(""))


def test_utf_8_is_still_read_as_utf_8():
    raw = ("\r".join([MSH + "||||||UNICODE UTF-8", "PID|||P-1||MUÑOZ^JOSÉ"]) + "\r").encode()
    assert "MUÑOZ^JOSÉ" in _decode_hl7(raw)
    raw = ("\r".join([MSH, "PID|||P-1||MUÑOZ^JOSÉ"]) + "\r").encode()
    assert "MUÑOZ^JOSÉ" in _decode_hl7(raw)


# ---- the reject ACK -------------------------------------------------------
def test_the_reject_ack_has_the_message_type_in_msh_9():
    ack = HL7Message(_parse_error_ack((MSH + "\rPID").encode(), "bad"))
    assert ack.message_type == "ACK"
    assert ack.control_id == "CTRL9"
    assert ack.field("MSH", 12) == "2.3"
    assert ack.field("MSA", 1) == "AR" and ack.field("MSA", 2) == "CTRL9"


def test_a_reject_without_a_control_id_still_has_its_own():
    ack = HL7Message(_parse_error_ack(b"garbage", "bad"))
    assert ack.message_type == "ACK"
    assert ack.control_id
    assert ack.field("MSA", 2) == ""


# ---- allowed hosts ----------------------------------------------------------
def test_an_ipv4_mapped_peer_matches_its_ipv4_entry():
    lis = listener(store(), allowed_hosts=["10.0.0.5", "::1"])
    assert lis.host_allowed("::ffff:10.0.0.5")
    assert lis.host_allowed("10.0.0.5")
    assert lis.host_allowed("0:0:0:0:0:0:0:1")
    assert not lis.host_allowed("::ffff:10.0.0.6")
    assert not lis.host_allowed("10.0.0.6")
    assert listener(store()).host_allowed("anything")


def test_a_dual_stack_listener_accepts_an_allowed_ipv4_sender():
    if not socket.has_ipv6:
        return
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe.bind(("::", 0))
        port = probe.getsockname()[1]
        probe.close()
    except OSError:
        return                         # no IPv6 in this sandbox
    s = store()
    lis = RisListener(bind="::", port=port, store=s, log=LogBuffer(),
                      allowed_hosts=["127.0.0.1"])
    lis.start()
    try:
        msg = "\r".join([MSH, "PID|||P-1||DOE^JANE", "ORC|NW|PL1|F1", "OBR|1|PL1|F1|X"]) + "\r"
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(bytes([VT]) + msg.encode() + bytes([FS, CR]))
            got = b""
            deadline = time.monotonic() + 5
            while bytes([FS, CR]) not in got and time.monotonic() < deadline:
                chunk = c.recv(4096)
                if not chunk:
                    break
                got += chunk
        assert b"MSA|AA|CTRL9" in got, got
        assert s.counts()["open"] == 1
    finally:
        lis.stop()
