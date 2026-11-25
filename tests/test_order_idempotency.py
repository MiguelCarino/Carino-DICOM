"""POST /api/ris/orders with an Idempotency-Key: one order however often the call is repeated.

Synthetic patients only. Runs under pytest or standalone (python3 tests/test_order_idempotency.py).
"""
import json
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pacs import ris                                       # noqa: E402
from pacs.config import Config                             # noqa: E402
from pacs.ris import OrderStore                            # noqa: E402

WRITE = {"X-Carino": "1"}
ANA = {"accession": "ACC-1", "patient": "EJEMPLO^ANA", "patient_id": "P-1", "modality": "US"}
EVA = {"accession": "ACC-2", "patient": "EJEMPLO^EVA", "patient_id": "P-2", "modality": "US"}

_MADE: list = []


def _tmp():
    d = tempfile.mkdtemp(prefix="carino-order-once-")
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


def _post(c, body, key=None):
    headers = dict(WRITE)
    if key is not None:
        headers["Idempotency-Key"] = key
    return c.post("/api/ris/orders", json=body, headers=headers)


# ------------------------------------------------------------------ the store
def test_a_repeat_with_the_same_key_returns_the_first_order_and_creates_nothing():
    store = OrderStore(_tmp())
    first, how = store.add_once("k-1", ANA)
    assert how == ris.ONCE_CREATED
    again, how = store.add_once("k-1", dict(ANA))
    assert how == ris.ONCE_REPLAYED
    assert again["id"] == first["id"] and again["study_uid"] == first["study_uid"]
    assert len(store.list()) == 1


def test_the_same_request_is_recognised_whatever_its_spelling():
    store = OrderStore(_tmp())
    store.add_once("k-1", ANA)
    respelt = {"modality": " US ", "patient_id": "P-1", "patient": "EJEMPLO^ANA", "accession": "ACC-1",
               "referring": "", "not_an_order_field": "x", "test": False}
    assert store.add_once("k-1", respelt)[1] == ris.ONCE_REPLAYED
    assert ris.order_fingerprint(ANA) != ris.order_fingerprint(EVA)
    assert ris.order_fingerprint(ANA) != ris.order_fingerprint(dict(ANA, test=True))


def test_a_key_used_for_a_different_order_creates_and_changes_nothing():
    store = OrderStore(_tmp())
    first, _ = store.add_once("k-1", ANA)
    held, how = store.add_once("k-1", EVA)
    assert how == ris.ONCE_CONFLICT and held["id"] == first["id"]
    assert [o["patient_id"] for o in store.list()] == ["P-1"]
    assert store.get(first["id"])["revision"] == 1


def test_a_different_key_is_a_different_order():
    store = OrderStore(_tmp())
    a, _ = store.add_once("k-1", ANA)
    b, how = store.add_once("k-2", ANA)
    assert how == ris.ONCE_CREATED and a["id"] != b["id"]


def test_a_repeat_returns_the_order_as_it_stands_now():
    store = OrderStore(_tmp())
    first, _ = store.add_once("k-1", ANA)
    store.update(first["id"], {"study_desc": "Ultrasonido mamario"})
    again, how = store.add_once("k-1", ANA)
    assert how == ris.ONCE_REPLAYED and again["study_desc"] == "Ultrasonido mamario"
    store.close(first["id"], reason=ris.CLOSE_MATCHED)
    again, how = store.add_once("k-1", ANA)
    assert how == ris.ONCE_REPLAYED and again["status"] == "closed"


def test_a_deleted_order_is_not_brought_back_by_a_late_retry():
    store = OrderStore(_tmp())
    first, _ = store.add_once("k-1", ANA)
    assert store.delete(first["id"])
    assert store.add_once("k-1", ANA) == (None, ris.ONCE_GONE)
    second, _ = store.add_once("k-2", EVA)
    store.close(second["id"])
    store.purge_closed()
    assert store.add_once("k-2", EVA) == (None, ris.ONCE_GONE)
    assert store.list() == []


def test_keys_survive_a_restart():
    d = _tmp()
    first, _ = OrderStore(d).add_once("k-1", ANA)
    reopened = OrderStore(d)
    again, how = reopened.add_once("k-1", ANA)
    assert how == ris.ONCE_REPLAYED and again["id"] == first["id"]
    assert len(reopened.list()) == 1


def test_a_key_is_forgotten_after_the_retention_period():
    now = [1000.0]
    store = OrderStore(_tmp(), clock=lambda: now[0])
    first, _ = store.add_once("k-1", ANA)
    now[0] += ris.IDEMPOTENCY_KEEP_SECONDS - 1
    assert store.add_once("k-1", ANA)[1] == ris.ONCE_REPLAYED
    now[0] += 1
    second, how = store.add_once("k-1", ANA)
    assert how == ris.ONCE_CREATED and second["id"] != first["id"]


def test_the_key_ledger_is_bounded(monkeypatch=None):
    keep = ris.IDEMPOTENCY_KEEP_MAX
    ris.IDEMPOTENCY_KEEP_MAX = 3
    try:
        now = [0.0]
        store = OrderStore(_tmp(), clock=lambda: now[0])
        for n in range(5):
            now[0] += 1
            store.add_once(f"k-{n}", dict(ANA, accession=f"A-{n}"))
        assert sorted(store._once) == ["k-2", "k-3", "k-4"]
    finally:
        ris.IDEMPOTENCY_KEEP_MAX = keep


def test_two_identical_calls_at_once_make_one_order():
    store = OrderStore(_tmp())
    got, gate = [], threading.Barrier(8)

    def go():
        gate.wait()
        got.append(store.add_once("k-1", ANA))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(how for _o, how in got) == [ris.ONCE_CREATED] + [ris.ONCE_REPLAYED] * 7
    assert len({o["id"] for o, _how in got}) == 1 and len(store.list()) == 1


def test_a_damaged_ledger_costs_keys_not_orders():
    d = _tmp()
    store = OrderStore(d)
    first, _ = store.add_once("k-1", ANA)
    path = os.path.join(d, "orders.json")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data["idempotency"] = {"k-1": "nonsense", "bad key": {"order": first["id"]}, "k-3": {"at": "never"}}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    reopened = OrderStore(d)
    assert reopened.load_problem == "" and len(reopened.list()) == 1
    assert reopened._once == {}
    # A file written before the ledger existed loads too.
    del data["idempotency"]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    assert len(OrderStore(d).list()) == 1


def test_which_keys_are_accepted():
    ok = ris.idempotency_key_ok
    assert ok("a") and ok("x" * 255) and ok("0f1e-visit:US") and ok("dash-00ff")
    for bad in ("", "x" * 256, "two words", "tab\there", "ñ", "line\n", None, 7, b"k"):
        assert not ok(bad), bad


# ------------------------------------------------------------------- over HTTP
def test_http_first_call_creates_and_a_repeat_replays():
    srv = _server()
    c = _client(srv)
    r1 = _post(c, ANA, "visit-1:US")
    assert r1.status_code == 200, r1.get_data(as_text=True)
    b1 = r1.get_json()
    assert b1["ok"] and b1["created"] is True and b1["replayed"] is False
    assert "Idempotency-Replayed" not in r1.headers
    r2 = _post(c, ANA, "visit-1:US")
    b2 = r2.get_json()
    assert r2.status_code == 200 and b2["ok"] and b2["created"] is False and b2["replayed"] is True
    assert r2.headers["Idempotency-Replayed"] == "true"
    assert b2["order"]["id"] == b1["order"]["id"] and b2["code"] == b1["code"] == "order_queued_serving"
    assert len(srv.orders.list()) == 1
    assert "status" not in b1 and "status" not in b2      # the hint for the web layer stays inside


def test_http_without_a_key_every_call_still_creates():
    srv = _server()
    c = _client(srv)
    a, b = _post(c, ANA).get_json(), _post(c, ANA).get_json()
    assert a["created"] is True and b["created"] is True and a["order"]["id"] != b["order"]["id"]
    assert len(srv.orders.list()) == 2


def test_http_a_reused_key_is_409_and_names_only_the_order_id():
    srv = _server()
    c = _client(srv)
    first = _post(c, ANA, "k-1").get_json()["order"]
    r = _post(c, EVA, "k-1")
    body = r.get_json()
    assert r.status_code == 409 and body["ok"] is False and body["code"] == "idempotency_key_reused"
    assert body["order_id"] == first["id"] and "order" not in body
    assert "EJEMPLO" not in r.get_data(as_text=True)
    assert len(srv.orders.list()) == 1


def test_http_a_deleted_order_is_410():
    srv = _server()
    c = _client(srv)
    first = _post(c, ANA, "k-1").get_json()["order"]
    assert c.post("/api/ris/orders/delete", json={"id": first["id"]}, headers=WRITE).status_code == 200
    r = _post(c, ANA, "k-1")
    assert r.status_code == 410 and r.get_json()["code"] == "order_gone"
    assert srv.orders.list() == []


def test_http_a_malformed_key_is_400_and_creates_nothing():
    srv = _server()
    c = _client(srv)
    for bad in ("", "two words", "x" * 256):
        r = _post(c, ANA, bad)
        assert r.status_code == 400 and r.get_json()["code"] == "idempotency_key_invalid", bad
    assert srv.orders.list() == []


def test_http_a_refused_order_uses_up_no_key():
    srv = _server()
    c = _client(srv)
    r = _post(c, dict(ANA, accession="X" * 17), "k-1")
    assert r.status_code == 400 and r.get_json()["code"] == "order_refused_accession"
    r = _post(c, {}, "k-1")
    assert r.status_code == 400
    r = _post(c, ANA, "k-1")
    assert r.status_code == 200 and r.get_json()["created"] is True
    assert len(srv.orders.list()) == 1


def test_http_a_repeat_is_answered_from_the_order_as_it_is_now():
    srv = _server()
    c = _client(srv)
    first = _post(c, ANA, "k-1").get_json()
    srv.mwl_scp.running = False
    again = _post(c, ANA, "k-1").get_json()
    assert again["replayed"] and again["code"] != first["code"] and "serving it" not in again["message"]
    srv.mwl_scp.running = True
    srv.orders.close(first["order"]["id"], reason=ris.CLOSE_MATCHED)
    r = _post(c, ANA, "k-1")
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] and body["code"] == "order_exists_closed"
    assert body["replayed"] is True and body["order"]["status"] == "closed"
    assert len(srv.orders.list()) == 1


def test_http_a_test_order_and_a_real_one_are_different_requests():
    srv = _server()
    c = _client(srv)
    assert _post(c, dict(ANA, test=True), "k-1").get_json()["code"].startswith("test_order_queued_")
    assert _post(c, ANA, "k-1").status_code == 409
    again = _post(c, dict(ANA, test=True), "k-1").get_json()
    assert again["replayed"] and again["code"].startswith("test_order_queued_")


def test_the_dashboard_sends_a_key_and_knows_the_two_answers_a_person_can_meet():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "pacs", "web", "js", "10-orders.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert '"Idempotency-Key": orderKeyFor(fields)' in js
    from pacs.server import PacsServer
    for code in ("order_exists_closed", "order_gone"):
        assert f'case "{code}"' in js
        assert PacsServer.ORDER_ONCE_MESSAGES[code] in js, code
    assert set(PacsServer.ORDER_ONCE_STATUS) <= set(PacsServer.ORDER_ONCE_MESSAGES)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   ", name)
            except Exception as exc:        # noqa: BLE001
                failed += 1
                print("FAIL ", name, repr(exc))
    teardown_module()
    sys.exit(1 if failed else 0)
