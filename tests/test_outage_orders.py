"""Orders typed during an outage: their accession, their mark, and their hand-over.

What a simulated outage showed (2026-12-20), and what these tests hold to:

  * An order typed with no accession went to the modality, and its study went on
    to the primary archive, with no accession at all: once the RIS was back there
    was nothing to link those images to the exam by. Such an order now gets one,
    EM-<date>-<number>, unique, within the worklist's 16 characters. An order from
    the RIS keeps whatever the RIS sent.
  * An order typed while the emergency is on is marked ``outage``: the RIS never
    heard of it. Marking it handed over (entered in the RIS) is recorded, once.
  * The health monitor reads a ``null`` setting as its default instead of dying.

Synthetic patients only. Runs under pytest or standalone.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pacs import ris                                       # noqa: E402
from pacs.config import Config                             # noqa: E402
from pacs.emergency import ACTIVE, IDLE, EmergencyController  # noqa: E402
from pacs.logbuf import LogBuffer                          # noqa: E402
from pacs.ris import OrderStore                            # noqa: E402

WRITE = {"X-Carino": "1"}
_MADE: list = []
EM = re.compile(r"^EM-\d{8}-\d{3}$")


def _tmp():
    d = tempfile.mkdtemp(prefix="carino-outage-")
    _MADE.append(d)
    return d


def teardown_module(_module=None):
    for d in _MADE:
        shutil.rmtree(d, ignore_errors=True)


class Scp:
    running = True

    def stop(self):
        self.running = False


def _server():
    from pacs.server import PacsServer
    d = _tmp()
    cfg = Config(os.path.join(d, "config.json")).load()
    cfg.save()
    srv = PacsServer(cfg)
    srv.mwl_scp = Scp()
    return srv


def _client(srv):
    from pacs.web import create_app
    return create_app(srv).test_client()


# ---- the accession -----------------------------------------------------------
def test_an_order_typed_without_an_accession_gets_one_that_a_worklist_can_carry():
    store = OrderStore(_tmp())
    a = store.add({"patient": "EJEMPLO^ANA"})
    b = store.add({"patient": "EJEMPLO^EVA"})
    assert EM.match(a["accession"]), a["accession"]
    assert EM.match(b["accession"]), b["accession"]
    assert a["accession"] != b["accession"]
    assert len(a["accession"]) <= 16
    assert a["accession"].endswith("-001") and b["accession"].endswith("-002")


def test_a_typed_accession_is_kept_and_a_ris_order_is_never_given_one():
    store = OrderStore(_tmp())
    typed = store.add({"accession": "ACC-7", "patient": "EJEMPLO^ANA"})
    assert typed["accession"] == "ACC-7"
    from_ris = store.add({"patient": "EJEMPLO^EVA"}, source="HL7", origin=ris.ORIGIN_RIS)
    assert from_ris["accession"] == ""


def test_a_number_already_taken_that_day_is_skipped():
    store = OrderStore(_tmp())
    first = store.add({"patient": "EJEMPLO^ANA"})
    # Somebody typed the next number by hand.
    nxt = first["accession"][:-3] + "002"
    store.add({"accession": nxt, "patient": "EJEMPLO^EVA"})
    third = store.add({"patient": "EJEMPLO^LUZ"})
    assert third["accession"].endswith("-003"), third["accession"]


# ---- the outage mark ---------------------------------------------------------
def test_an_order_typed_during_the_emergency_is_marked_and_one_typed_after_is_not():
    srv = _server()
    srv.emergency.state = ACTIVE
    during = srv.add_order({"patient": "EJEMPLO^ANA", "modality": "CT"})["order"]
    assert during.get("outage") is True
    test = srv.add_order({"patient": "Carino Test", "test": True})["order"]
    assert not test.get("outage"), "a test order is nobody's exam: the RIS needs no copy"
    srv.emergency.state = IDLE
    after = srv.add_order({"patient": "EJEMPLO^EVA"})["order"]
    assert not after.get("outage")


def test_handing_over_is_recorded_once_and_only_for_outage_orders():
    srv = _server()
    srv.emergency.state = ACTIVE
    o = srv.add_order({"patient": "EJEMPLO^ANA"})["order"]
    srv.emergency.state = IDLE
    plain = srv.add_order({"patient": "EJEMPLO^EVA"})["order"]
    c = _client(srv)
    r = c.post("/api/ris/orders/handed-over", json={"ids": [o["id"], plain["id"], "nope"]}, headers=WRITE)
    assert r.status_code == 200 and r.get_json()["handed_over"] == 1
    stamped = srv.orders.get(o["id"])["handed_over"]
    assert stamped
    again = c.post("/api/ris/orders/handed-over", json={"ids": [o["id"]]}, headers=WRITE)
    assert again.get_json()["handed_over"] == 0
    assert srv.orders.get(o["id"])["handed_over"] == stamped
    assert not srv.orders.get(plain["id"]).get("handed_over")
    bad = c.post("/api/ris/orders/handed-over", json={"ids": "all"}, headers=WRITE)
    assert bad.status_code == 400


def test_the_mark_survives_a_restart():
    d = _tmp()
    store = OrderStore(d)
    o = store.add({"patient": "EJEMPLO^ANA"}, outage=True)
    again = OrderStore(d)
    assert again.get(o["id"]).get("outage") is True


# ---- the monitor survives a null setting ---------------------------------------
class _Srv:
    def __init__(self, cfg):
        self.cfg = cfg
        self.notifier = None
        self.orders = OrderStore(_tmp())

    def stuck_sends(self):
        return {"destinations": []}


def test_a_null_interval_or_threshold_reads_as_the_default():
    d = _tmp()
    cfg = Config(os.path.join(d, "config.json")).load()
    with cfg.mutate():
        cfg.emergency["probe_interval_sec"] = None
        cfg.emergency["offline_threshold_sec"] = None
        cfg.emergency["recovery_successes"] = None
    ctl = EmergencyController(_Srv(cfg), LogBuffer())
    assert ctl._setting("probe_interval_sec", 30) == 30
    assert ctl._setting("offline_threshold_sec", 120) == 120
    assert ctl._setting("recovery_successes", 2) == 2
    ctl._tick()          # used to raise on float(None); no destinations, so nothing else happens


if __name__ == "__main__":
    import inspect
    for name, fn in list(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            fn()
            print("  ok    " + name)
    teardown_module()
