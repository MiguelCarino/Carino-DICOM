"""Regression tests for the 2026-12 review of pacs/auth.py and pacs/web.py:
the Host allow-list with open profiles, logout revocation, the audit trail
under anonymous noise and its actor in token-only mode, the emergency fields
of a config Save, a Save that was persisted before a later step failed, and
malformed bodies answered with 400 rather than 500.

Driven against the real create_app() with the stub server of test_web_auth.

Runs under pytest, or directly:  python3 tests/test_review_auth_server.py
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest                                              # noqa: E402

from pacs import auth, users as U                          # noqa: E402
from pacs.web import create_app                            # noqa: E402
from test_web_auth import FakeServer, TOKEN, WRITE, make   # noqa: E402

REBOUND = "http://rebind.attacker.example:8042"

_MADE: list = []


def _tmp():
    d = tempfile.mkdtemp(prefix="carino-review-auth-")
    _MADE.append(d)
    return d


@pytest.fixture(autouse=True, scope="module")
def _cleanup():
    yield
    import shutil
    for d in _MADE:
        shutil.rmtree(d, ignore_errors=True)


def _row(name, caps, password=None, **extra):
    r = {"id": U.new_id(), "name": name, "role": extra.pop("role", ""), "enabled": True,
         "capabilities": list(caps), "phi_visible": [],
         "password": U.hash_password(password) if password else None}
    r.update(extra)
    return r


def _with_profiles(rows, presets=True, **sections):
    srv = FakeServer(_tmp())
    profiles = (U.preset_profiles() if presets else []) + list(rows)
    with srv.cfg.mutate():
        srv.cfg.users["profiles"] = profiles
        for dotted, value in sections.items():
            section, _, key = dotted.partition("__")
            srv.cfg.data[section][key] = value
        srv.cfg.save()
    app = create_app(srv)
    ids = {p["name"]: p["id"] for p in srv.cfg.users["profiles"]}
    return srv, app, ids


def _login(app, pid, password=None, base_url=None):
    c = app.test_client()
    body = {"profile": pid}
    if password:
        body["password"] = password
    kw = {"base_url": base_url} if base_url else {}
    r = c.post("/api/login", json=body, headers=WRITE, **kw)
    assert r.status_code == 200, r.get_data(as_text=True)
    return c


def _records(srv):
    return list(srv.audit.read_all())


# ------------------------------------------------- Host allow-list, open profiles
def test_a_rebound_name_cannot_log_in_to_an_open_preset_on_loopback():
    """The seeded presets ship open. Profiles existing used to switch the Host
    check off, so a page rebinding to 127.0.0.1 read the picker and logged in
    as Administrator."""
    srv, app, ids = _with_profiles([])
    c = app.test_client()
    assert c.get("/api/profiles", base_url=REBOUND).status_code == 421
    r = c.post("/api/login", json={"profile": ids["Administrator"]}, headers=WRITE,
               base_url=REBOUND)
    assert r.status_code == 421
    assert "carino_session" not in r.headers.get("Set-Cookie", "")
    assert c.get("/api/config", base_url=REBOUND).status_code == 421
    # The operator's own browser on localhost is unaffected.
    me = _login(app, ids["Administrator"])
    assert me.get("/api/config").status_code == 200


def test_a_token_beside_an_open_preset_keeps_the_host_check_on():
    """Picking an open profile does not ask for the token, so a token set
    beside the open presets leaves a rebinding page as able to log in as
    before. Such a setup answers a proxy or LAN name only once it is listed
    in web.allowed_hosts."""
    srv, app, ids = _with_profiles([], web__auth_token=TOKEN)
    c = app.test_client()
    r = c.post("/api/login", json={"profile": ids["Administrator"]}, headers=WRITE,
               base_url=REBOUND)
    assert r.status_code == 421
    assert c.get("/api/status", base_url="http://pacs.lan:8042").status_code == 421
    srv, app, ids = _with_profiles([], web__auth_token=TOKEN,
                                   web__allowed_hosts=["pacs.lan"])
    me = _login(app, ids["Administrator"], base_url="http://pacs.lan:8042")
    assert me.get("/api/config", base_url="http://pacs.lan:8042").status_code == 200


def test_every_profile_locked_leaves_the_host_check_out_of_the_way():
    """With no credential anyone can mint, a foreign origin holds nothing, so
    the check must not get in the way of a proxy or LAN name."""
    rows = [dict(p, password=U.hash_password("long-enough-pass")) for p in U.preset_profiles()]
    srv, app, ids = _with_profiles(rows, presets=False)
    c = app.test_client()
    assert c.get("/api/config", base_url=REBOUND).status_code == 401
    me = _login(app, ids["Administrator"], password="long-enough-pass", base_url=REBOUND)
    assert me.get("/api/config", base_url=REBOUND).status_code == 200


def test_an_open_read_only_profile_on_a_network_bind_answers_any_name():
    """The waiting-room screen: validation allows an open read-only profile off
    loopback, and it is reached by whatever name the LAN uses."""
    admin = _row("Admin", [], password="long-enough-pass", admin=True)
    screen = _row("Screen", ["studies.read"])
    srv, app, ids = _with_profiles([admin, screen], presets=False,
                                   web__host="0.0.0.0", web__auth_token=TOKEN)
    c = _login(app, ids["Screen"], base_url="http://pacs.lan:8042")
    assert c.get("/api/profiles", base_url="http://pacs.lan:8042").status_code == 200


def _proxied(app):
    """The app as `serve` hands it out with web.behind_proxy on."""
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
    return app


PUBLIC = {"X-Forwarded-Host": "pacs.example.org", "X-Forwarded-Proto": "https",
          "X-Forwarded-For": "203.0.113.7"}


def test_the_documented_proxy_setup_answers_its_public_name():
    """deploy/: loopback bind, behind_proxy, a token, and an open read-only
    waiting-room profile beside a locked Administrator. The proxy forwards the
    public name as the Host; answering it 421 locked out the whole site, the
    token holder included. Behind the proxy this is a network bind."""
    admin = _row("Admin", [], password="long-enough-pass", admin=True)
    screen = _row("Screen", ["studies.read"])
    srv, app, ids = _with_profiles([admin, screen], presets=False,
                                   web__auth_token=TOKEN, web__behind_proxy=True)
    _proxied(app)
    c = app.test_client()
    assert c.get("/api/status", headers=PUBLIC).status_code != 421
    assert c.get("/api/auth", headers=PUBLIC).status_code == 200
    r = c.get("/dicom-web/studies", headers={**PUBLIC, "Authorization": "Bearer " + TOKEN})
    assert r.status_code != 421, r.get_data(as_text=True)
    r = c.post("/api/login", json={"profile": ids["Admin"], "password": "long-enough-pass"},
               headers={**WRITE, **PUBLIC})
    assert r.status_code == 200, r.get_data(as_text=True)
    assert c.get("/api/config", headers=PUBLIC).status_code == 200
    s = app.test_client()
    r = s.post("/api/login", json={"profile": ids["Screen"]}, headers={**WRITE, **PUBLIC})
    assert r.status_code == 200, r.get_data(as_text=True)


def test_a_plain_loopback_install_keeps_the_host_check_without_behind_proxy():
    """The same profiles without behind_proxy are the loopback case the check
    exists for: a rebound name is still refused."""
    admin = _row("Admin", [], password="long-enough-pass", admin=True)
    screen = _row("Screen", ["studies.read"])
    srv, app, ids = _with_profiles([admin, screen], presets=False, web__auth_token=TOKEN)
    c = app.test_client()
    assert c.get("/api/status", base_url=REBOUND).status_code == 421


def test_validation_holds_a_proxied_install_to_the_network_rule_for_open_profiles():
    """An open profile that can change anything is an unauthenticated stranger
    with that authority once a proxy publishes the loopback bind."""
    from pacs.config import DEFAULTS, validate
    data = copy.deepcopy(DEFAULTS)
    data["web"].update(host="127.0.0.1", auth_token=TOKEN)
    data["users"] = {"profiles": U.preset_profiles()}
    validate(data)                                  # plain loopback: open presets are fine
    data["web"]["behind_proxy"] = True
    with pytest.raises(ValueError, match="behind_proxy"):
        validate(data)
    admin = _row("Admin", [], password="long-enough-pass", admin=True)
    data["users"] = {"profiles": [admin, _row("Screen", ["studies.read"])]}
    validate(data)                                  # an open read-only screen is allowed


def test_seeding_open_presets_behind_the_proxy_needs_an_admin_password():
    srv, app, _ = _with_profiles([], presets=False, web__auth_token=TOKEN,
                                 web__behind_proxy=True)
    c = app.test_client()
    h = {**WRITE, "Authorization": "Bearer " + TOKEN}
    r = c.post("/api/profiles/seed", json={}, headers=h)
    assert r.status_code == 400 and r.get_json().get("field") == "admin_password"
    r = c.post("/api/profiles/seed", json={"admin_password": "long-enough-pass"}, headers=h)
    assert r.status_code == 200, r.get_data(as_text=True)
    for p in U.profiles_of(srv.cfg.users):
        assert p.locked or not p.enabled or not any(U._is_write(c) for c in p.capabilities())


# ------------------------------------------------------------- logout
def test_logout_does_not_record_a_forged_cookie():
    srv, app, c = make(_tmp(), token=TOKEN)
    guard = app.extensions["carino_auth"]
    for i in range(50):
        c.set_cookie(auth.SESSION_COOKIE, f"1.99999999999.n{i}.x")
        assert c.post("/api/logout", headers=WRITE).status_code == 200
        c.set_cookie(auth.SESSION_COOKIE, f"2.99999999999.m{i}.{U.new_id()}.x")
        assert c.post("/api/logout", headers=WRITE).status_code == 200
    assert guard.sessions._revoked == {}
    # Nor does each anonymous logout write a record to the trail.
    assert not [r for r in _records(srv) if r["action"] == "logout"]
    _real = c.post("/api/login", json={"token": TOKEN}, headers=WRITE)
    assert _real.status_code == 200
    assert c.post("/api/logout", headers=WRITE).status_code == 200
    assert len([r for r in _records(srv) if r["action"] == "logout"]) == 1
    assert len(guard.sessions._revoked) == 1


def test_logout_revokes_a_real_session_even_when_the_table_is_full():
    srv, app, ids = _with_profiles([])
    guard = app.extensions["carino_auth"]
    guard.sessions.REVOKED_MAX = 5
    far = int(time.time() + 3600)
    for i in range(5):
        guard.sessions._revoked[f"filler{i}"] = far
    c = _login(app, ids["IT"])
    stolen = c.get_cookie(auth.SESSION_COOKIE).value
    assert c.post("/api/logout", headers=WRITE).status_code == 200
    thief = app.test_client()
    thief.set_cookie(auth.SESSION_COOKIE, stolen)
    assert thief.get("/api/config").status_code == 401
    assert len(guard.sessions._revoked) <= 5


def test_a_revocation_never_outlives_the_session_ttl():
    s = auth.SessionSigner(ttl=60)
    now = 1_000_000.0
    s.revoke("1.99999999999.nonce.sig", now=now)
    assert s._revoked["nonce"] <= now + 60
    s.revoke("1.5.old.sig", now=now)                 # already expired: nothing to keep
    assert "old" not in s._revoked


# ------------------------------------------------------------- the audit trail
def test_anonymous_refusals_do_not_fill_the_audit_trail():
    srv, app, c = make(_tmp(), token=TOKEN)
    long_path = "/api/" + "A" * 6000
    for _ in range(40):
        assert c.post(long_path).status_code == 401
        assert c.post("/api/shutdown", headers=WRITE).status_code == 401
    recs = _records(srv)
    assert 1 <= len(recs) <= 2, [r["action"] for r in recs]
    for rec in recs:
        assert "A" * 300 not in str(rec)
    size = sum(os.path.getsize(f) for f in srv.audit.files())
    assert size < 20000


def test_rotating_ipv6_addresses_in_one_64_count_as_one_source():
    srv, app, c = make(_tmp(), token=TOKEN)
    for i in range(200):
        r = c.post("/api/shutdown", headers=WRITE,
                   environ_base={"REMOTE_ADDR": f"2001:db8:1:2::{i + 1:x}"})
        assert r.status_code == 401
    assert len(_records(srv)) == 1


def test_anonymous_refusals_from_many_addresses_are_capped_per_window():
    """A source that rotates past the per-address throttle (a /48, a botnet)
    still meets a ceiling on how much it can write, and the flood does not
    reset the throttle for the addresses already counted."""
    srv, app, c = make(_tmp(), token=TOKEN)
    first = {"REMOTE_ADDR": "10.0.0.1"}
    assert c.post("/api/shutdown", headers=WRITE, environ_base=first).status_code == 401
    for i in range(2000):
        c.post("/api/shutdown", headers=WRITE,
               environ_base={"REMOTE_ADDR": f"2001:db8:{i:x}::1"})
    n = len(_records(srv))
    assert n <= 64, n
    c.post("/api/shutdown", headers=WRITE, environ_base=first)
    assert len(_records(srv)) == n


def test_an_unknown_route_is_recorded_under_a_fixed_action():
    srv, app, c = make(_tmp())
    assert c.post("/api/does/not/exist", headers=WRITE).status_code in (404, 405)
    recs = [r for r in _records(srv) if r.get("endpoint", "").startswith("/api/does")]
    assert recs and recs[-1]["action"] == "api.unknown"


def test_a_refused_anonymous_request_is_not_blamed_on_the_token_holder():
    """Token-only mode: identify() answered the service identity without
    looking at the credential, so the trail said the token holder tried."""
    srv, app, c = make(_tmp(), token=TOKEN)
    assert c.post("/api/studies/delete-all", headers=WRITE).status_code == 401
    recs = _records(srv)
    assert recs, "the refusal is still recorded"
    for rec in recs:
        assert rec["actor"]["name"] != "API token", rec
    guard = app.extensions["carino_auth"]
    with app.test_request_context("/api/status", headers={"Authorization": "Bearer nope"}):
        assert guard.current().id == U.ANONYMOUS.id
    with app.test_request_context("/api/status", headers={"Authorization": f"Bearer {TOKEN}"}):
        assert guard.current().id == U.SERVICE_PROFILE.id


def test_a_failed_token_login_is_not_recorded_as_the_token_holder():
    srv, app, c = make(_tmp(), token=TOKEN)
    assert c.post("/api/login", json={"token": "wrong"}, headers=WRITE).status_code == 401
    failed = [r for r in _records(srv) if r["action"] == "login.failed"]
    assert failed and failed[-1]["actor"]["name"] != "API token"


def test_no_token_still_acts_as_the_service_identity():
    srv, app, c = make(_tmp())
    guard = app.extensions["carino_auth"]
    with app.test_request_context("/api/status"):
        assert guard.current().id == U.SERVICE_PROFILE.id


# --------------------------------------------------- emergency fields of a Save
def _save(c, edit):
    r = c.get("/api/config")
    assert r.status_code == 200, r.get_data(as_text=True)
    doc = r.get_json()
    edit(doc)
    return c.post("/api/config", json=doc, headers={**WRITE, "If-Match": r.headers["ETag"]})


def _policy_box(**em):
    it = _row("Tech", ["config.read", "config.write", "emergency.activate"], role="it")
    rad = _row("Rad", ["config.read", "config.write", "emergency.activate"], role="radiologist")
    plain = _row("Clerk", ["config.read", "config.write"], role="it")
    emergency = {"activate_by": ["role:radiologist"], **em}
    srv, app, ids = _with_profiles([it, rad, plain])
    with srv.cfg.mutate():
        srv.cfg.data["emergency"].update(emergency)
        srv.cfg.save()
    return srv, app, ids


def test_config_write_cannot_rewrite_who_decides_failover():
    srv, app, ids = _policy_box()
    c = _login(app, ids["IT"])
    r = _save(c, lambda d: d["emergency"].update(activate_by=["role:it"]))
    assert r.status_code == 403, r.get_data(as_text=True)
    assert r.get_json()["forbidden"]["capability"] == "auth.manage"
    r = _save(c, lambda d: d["emergency"].update(notify=["role:it"]))
    assert r.status_code == 403
    assert srv.cfg.emergency["activate_by"] == ["role:radiologist"]
    admin = _login(app, ids["Administrator"])
    assert _save(admin, lambda d: d["emergency"].update(
        activate_by=["role:it", "role:radiologist"])).status_code == 200


def test_a_save_cannot_arm_or_disarm_for_someone_the_policy_does_not_name():
    srv, app, ids = _policy_box(armed=True)
    tech = _login(app, ids["Tech"])
    for change in ({"armed": False}, {"auto_activate": True}):
        r = _save(tech, lambda d, ch=change: d["emergency"].update(ch))
        assert r.status_code == 403, (change, r.get_data(as_text=True))
    clerk = _login(app, ids["Clerk"])
    r = _save(clerk, lambda d: d["emergency"].update(armed=False))
    assert r.status_code == 403 and r.get_json()["forbidden"]["capability"] == "emergency.activate"
    assert srv.cfg.emergency["armed"] is True and srv.cfg.emergency["auto_activate"] is False
    # Somebody the policy names may, and the rest of a Save is untouched by it.
    rad = _login(app, ids["Rad"])
    assert _save(rad, lambda d: d["emergency"].update(armed=False)).status_code == 200
    assert srv.cfg.emergency["armed"] is False
    assert _save(tech, lambda d: d["emergency"].update(probe_interval_sec=45)).status_code == 200


# ------------------------------------- a Save persisted before a step failed
def _failing_after_persist(srv, exc):
    real = srv.apply_config

    def apply_config(new_data=None, enforce=False, edit=None):
        real(new_data=new_data, enforce=enforce, edit=edit)
        raise exc
    srv.apply_config = apply_config


def test_a_save_that_landed_is_answered_as_saved_even_if_a_later_step_failed():
    srv, app, c = make(_tmp())
    _failing_after_persist(srv, OSError(98, "Address already in use"))
    r0 = c.get("/api/config")
    doc = r0.get_json()
    doc["mwl"]["port"] = 12115
    r = c.post("/api/config", json=doc, headers={**WRITE, "If-Match": r0.headers["ETag"]})
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["ok"] is True and "Address already in use" in body["failed"][0]["error"]
    assert srv.cfg.mwl["port"] == 12115
    # The new ETag came back, so the next Save from the same page is not stale.
    assert r.headers.get("ETag") and r.headers["ETag"] != r0.headers["ETag"]
    doc["mwl"]["ae_title"] = "NEXTMWL"
    again = c.post("/api/config", json=doc, headers={**WRITE, "If-Match": r.headers["ETag"]})
    assert again.status_code == 200, again.get_data(as_text=True)
    changed = [rec for rec in _records(srv) if rec["action"] == "config.changed"]
    assert changed and changed[0]["outcome"] == "ok"


def test_a_save_refused_before_anything_changed_is_still_a_400():
    srv, app, c = make(_tmp())

    def apply_config(new_data=None, enforce=False, edit=None):
        edit(copy.deepcopy(srv.cfg.data))
        raise OSError("read-only file system")
    srv.apply_config = apply_config
    before = copy.deepcopy(srv.cfg.data)
    doc = c.get("/api/config").get_json()
    doc["mwl"]["port"] = 12116
    r = c.post("/api/config", json=doc, headers=WRITE)
    assert r.status_code == 400 and "could not apply config" in r.get_json()["error"]
    assert srv.cfg.data == before


# ----------------------------------------------- malformed bodies are a 400
@pytest.mark.parametrize("path", [
    "/api/emergency", "/api/receiver", "/api/update-check", "/api/portcheck", "/api/setup",
    "/api/notify/secret", "/api/worklist/probe", "/api/pending/approve", "/api/routing/test",
    "/api/pending/discard", "/api/studies/delete-all",
])
def test_a_json_array_body_is_not_a_500(path):
    srv, app, c = make(_tmp())
    # What the stub server lacks of PacsServer, answered the way it answers
    # an empty body. The 500 being tested happened before any of these ran.
    no = {"ok": False, "message": "no"}
    srv.emergency_action = lambda action, profile: no
    srv.apply_setup = lambda picks, mods: {"ok": True}
    srv.probe_worklist = lambda station: no
    srv.delete_all_studies = lambda group: no
    r = c.post(path, json=[1], headers=WRITE)
    assert r.status_code != 500, (path, r.get_data(as_text=True)[:200])


def test_a_json_array_login_is_not_a_500():
    srv, app, c = make(_tmp(), token=TOKEN)
    assert c.post("/api/login", json=[1], headers=WRITE).status_code == 401


def test_echo_with_a_null_port_is_a_400():
    srv, app, c = make(_tmp())
    srv.echo = lambda dest: int(dest["port"])           # what Destination.from_dict does
    r = c.post("/api/echo", json={"host": "127.0.0.1", "port": None, "aet": "X"},
               headers=WRITE)
    assert r.status_code == 400


def test_a_non_numeric_caught_limit_is_not_a_500():
    srv, app, c = make(_tmp())

    class Caught:
        def rounds(self, limit=0):
            return []

        def counts(self):
            return {}
    srv.caught = Caught()
    assert c.get("/api/worklist/caught?limit=abc").status_code == 200


def test_a_users_section_that_is_not_an_object_is_a_400():
    srv, app, c = make(_tmp())
    doc = c.get("/api/config").get_json()
    doc["users"] = 5
    r = c.post("/api/config", json=doc, headers=WRITE)
    assert r.status_code == 400


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
