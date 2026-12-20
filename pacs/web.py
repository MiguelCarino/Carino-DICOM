"""Local web dashboard: a thin REST layer over PacsServer plus the static UI.

Bound to localhost by default, where it runs unauthenticated: only a process on
this machine can reach it, and the X-Carino header stops a page the operator has
open from firing cross-site writes. Binding it anywhere else requires
web.auth_token (enforced by config validation, applied by pacs.auth), because an
open API here hands out patient studies, storage paths and /api/shutdown.

Auth and the X-Carino header are two different controls and both stay on: the
token says *who* may call, the header says *from where*. A stolen token still
cannot be used by a foreign page, and a same-origin XSS still cannot write
without the token.
"""

from __future__ import annotations

import copy
import json
import mimetypes
import os
import re
import sys
import threading
import time
from urllib.parse import urlsplit

from flask import Flask, jsonify, redirect, request, send_file, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge

from . import APP_NAME, __version__, audit, auth, users
from .config import (DEFAULTS, auth_token_of, deid_secret_of, is_loopback_host,
                     notify_secrets_of, web_host_of, web_published)
from .server import PacsServer

# The bundled editor's JPEG 2000 and JPEG-LS decoders are WebAssembly, and a
# .wasm served as anything other than application/wasm cannot be handed to the
# streaming compiler — the loader falls back to a buffered compile and logs it,
# which is a slow decode and a console full of noise on a reading-room machine.
# Python resolves MIME types from /etc/mime.types on Linux and from the registry
# on Windows, where .wasm is frequently absent. Register it rather than hope.
mimetypes.add_type("application/wasm", ".wasm")

# A validation message that starts with a config key ("scp.port must be …",
# "'print' must be an object"); see _config_field in create_app.
_FIELD_AT_START = re.compile(r"^'?([a-z_]+(?:\.[a-z_]+)*)'?(?=[\s\[]|$)")
_CONFIG_SECTIONS = frozenset(DEFAULTS) | {"destinations", "modalities"}


class _CappedStream:
    """A request body that raises RequestEntityTooLarge once more than `limit`
    bytes have come through it, instead of quietly ending there: a body cut at
    the limit would parse into a shorter form than the client sent."""

    def __init__(self, stream, limit: int):
        self._stream = stream
        self._left = limit

    def read(self, size: int = -1) -> bytes:
        # One byte past what is left is asked for, so a body that goes over is
        # seen as over rather than as one that ended exactly at the limit.
        want = self._left + 1 if size is None or size < 0 else min(size, self._left + 1)
        chunk = self._stream.read(want)
        self._left -= len(chunk)
        if self._left < 0:
            raise RequestEntityTooLarge()
        return chunk

    def readline(self, size: int = -1) -> bytes:
        want = self._left + 1 if size is None or size < 0 else min(size, self._left + 1)
        line = self._stream.readline(want)
        self._left -= len(line)
        if self._left < 0:
            raise RequestEntityTooLarge()
        return line

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                return
            yield line


def _cap_request_body(limit: int) -> None:
    """Bound this request's body to `limit` bytes before its form is parsed.

    Flask 3.1 and later let a request raise its own max_content_length, and
    werkzeug then enforces it while reading, which a check after parsing cannot
    (Transfer-Encoding: chunked has no Content-Length to look at first). Before
    3.1 the attribute is a read-only property over the app config, assigning it
    raises AttributeError, and requirements.txt allows those versions: there
    every upload answered 500. So where it cannot be set, the body is wrapped
    here instead, before anything has read request.stream (which caches it)."""
    try:
        request.max_content_length = limit
        return
    except AttributeError:
        pass
    if request.content_length is not None and request.content_length > limit:
        raise RequestEntityTooLarge()
    req = request._get_current_object()
    if "stream" not in req.__dict__:
        req.__dict__["stream"] = _CappedStream(req.stream, limit)

WEB_DIR = os.path.join(os.path.dirname(__file__), "web")
# When frozen by PyInstaller the package modules live in the archive; the web/
# assets are unpacked under _MEIPASS/pacs/web instead.
if not os.path.isdir(WEB_DIR) and hasattr(sys, "_MEIPASS"):
    WEB_DIR = os.path.join(sys._MEIPASS, "pacs", "web")

# The manual, served from this appliance rather than from the internet. It is
# the same docs/manual/ that GitHub Pages publishes — one copy, not a fork —
# which is why the routes below mount it at /manual/ and nothing rewrites its
# markup. Every relative path in those pages then resolves against the
# dashboard: ../carino-clock.js, ../carino-lang.js, ../carino-navbar.js,
# ../favicon.webp, ../carino-ui.css and ../fonts/carino-fonts.css land on this
# server's own copies (that is what the clock, the favicon, carino-ui.css and
# fonts/ in pacs/web/ are for; the last two are docs/'s copies, and
# tests/test_manual.py fails if the manual asks for one that is not here), and
# the "back to Carino DICOM" link lands
# on the dashboard instead of on the marketing page. A page that renders
# identically in both places can only do so if neither copy is edited for the
# other, so nothing here may "fix" a path.
#
# Frozen and containerised builds unpack it beside the package; from a source
# checkout it is read out of the repository. A build that ships without it is
# not an error — the routes report it missing and the dashboard hides the link
# rather than offering a dead one.
_MANUAL_CANDIDATES = (
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "manual"),
    os.path.join(getattr(sys, "_MEIPASS", ""), "manual") if hasattr(sys, "_MEIPASS") else "",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manual"),
)
MANUAL_DIR = next(
    (p for p in _MANUAL_CANDIDATES
     if p and os.path.isfile(os.path.join(p, "index.html"))),
    "",
)


def _host_name(host_header: str) -> str:
    """The host part of a Host header, lower-cased, without port or brackets."""
    h = str(host_header or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end != -1 else ""
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h.rstrip(".") if h.endswith(".") and h != "." else h


def _inline_disposition(name: str) -> str:
    """Content-Disposition: inline for *name*, as send_file's download_name gave
    it: a plain quoted name when it is ASCII, RFC 5987 encoding otherwise."""
    from urllib.parse import quote
    name = "".join(ch for ch in name if ch not in "\r\n")
    try:
        name.encode("ascii")
    except UnicodeEncodeError:
        return "inline; filename*=UTF-8''" + quote(name)
    return 'inline; filename="' + name.replace("\\", "").replace('"', "") + '"'


def create_app(server: PacsServer) -> Flask:
    from . import dicomweb          # pulls pydicom in; keep it off the CLI's import path

    app = Flask(__name__, static_folder=None)

    # ---- Host allow-list (DNS rebinding) ----------------------------------
    # Registered FIRST, before authentication. While the dashboard runs
    # unauthenticated on loopback, "only a process on this machine can reach
    # it" is false for any BROWSER on this machine: a page whose DNS name
    # rebinds to 127.0.0.1 is same-origin to its own name, can set X-Carino,
    # and could read the config, rewrite it and shut the engine down. Such a
    # request carries the attacker's Host, so anything that is not a loopback
    # name, the bind address or an operator-listed web.allowed_hosts entry is
    # refused (421) whenever getting in needs no secret.
    #
    # That is not only "no token and no profiles". An OPEN profile is a
    # credential anybody can mint: the rebinding page reads the public picker
    # and posts /api/login with the Administrator's id, and a token set beside
    # it changes nothing, since picking the profile does not ask for the
    # token. The seeded presets ship open, so "profiles exist" used to switch
    # this guard off at exactly the moment the box started to look protected.
    # On a loopback bind with any enabled open profile the check therefore
    # stays on, token or not, and a same-host proxy or a LAN or hosts-file
    # name has to be listed in web.allowed_hosts. Only when every profile has
    # a password (or there is just the token) does the attacker's origin hold
    # nothing, and the check steps aside. A network bind is left alone: validation
    # already refuses an open profile that can change anything there, and a
    # read-only one (the waiting-room screen) is meant to be reachable by
    # whatever name the LAN uses. A loopback bind behind the proxy in deploy/
    # is the same case, not the loopback one: the proxy forwards the public
    # name as the Host, validation holds its open profiles to the network rule
    # (web_published), and gating it here answered 421 to every request the
    # proxy passed on, the token holder's included.
    def _credential_free() -> bool:
        try:
            required = guard.required
        except NameError:
            return True
        if not required:
            return True
        if web_published(server.cfg.web):
            return False
        try:
            return any(not p.locked for p in users.enabled_profiles(server.cfg.users))
        except (AttributeError, KeyError, TypeError):
            return False

    @app.before_request
    def _require_known_host():
        if not _credential_free():
            return None
        if _host_allowed(request.host):
            return None
        request.environ["carino.gate_refused"] = True
        return jsonify(ok=False, error="unexpected Host header — this dashboard answers only "
                                       "to its own address (add the name to web.allowed_hosts "
                                       "if it is legitimate)"), 421

    def _host_allowed(host_header: str) -> bool:
        name = _host_name(host_header)
        if not name:
            return False
        if name in ("localhost", "::1") or name.startswith("127."):
            return True
        web = server.cfg.web if isinstance(server.cfg.web, dict) else {}
        bind = str(web.get("host", "") or "").strip().lower().strip("[]")
        if bind and bind not in ("0.0.0.0", "::") and name == bind:
            return True
        extra = web.get("allowed_hosts") or []
        if isinstance(extra, list):
            return name in {str(h).strip().lower().strip("[]") for h in extra if str(h).strip()}
        return False

    def _body() -> dict:
        """The posted JSON object, or {} for anything that is not one.

        `get_json(silent=True) or {}` keeps a truthy array or string, and the
        `.get()` after it then answered a malformed request with a 500 instead
        of the 400 every handler gives for bad input.
        """
        d = request.get_json(silent=True)
        return d if isinstance(d, dict) else {}

    # ---- authentication ---------------------------------------------------
    # No-op while web.auth_token is empty — which config validation only permits
    # while web.host is loopback. The moment the dashboard is bound anywhere
    # reachable, a token is mandatory and every /api and /dicom-web route needs
    # it. Registered BEFORE the write guard on purpose: an unauthenticated
    # request must answer 401-with-a-prompt, not 403-missing-header, or the
    # dashboard shows the operator the wrong recovery path. The static UI is
    # left open so the token prompt can actually render — justified in auth.py.
    # The audit sink goes in here rather than being wired up afterwards: login,
    # a failed login and logout are the three records that have to exist before
    # anything else can be attributed to anybody, and they happen inside the
    # endpoints auth.install() owns.
    guard = auth.install(app, server.cfg, log=server.log, audit_log=server.audit)
    # The guard is otherwise trapped in this closure, and it is the only object
    # that knows whether a request arrived authenticated. Parking it on the app
    # is Flask's own idiom for exactly that and costs nothing.
    app.extensions["carino_auth"] = guard

    # ---- cross-site write protection --------------------------------------
    # The API is localhost-only and (by default) unauthenticated, so the one
    # realistic attack is a cross-site request fired from a web page the
    # operator has open: multipart forms and no-cors POSTs never trigger a CORS
    # preflight, which is how /api/shutdown or /api/studies/attach could be hit
    # remotely. Requiring a custom header on every write forces a preflight that
    # no foreign origin passes, with zero auth ceremony for the dashboard.
    #
    # /dicom-web is exempt because a conforming DICOMweb client cannot send the
    # header and STOW-RS would be dead on arrival. That does not reopen the hole:
    # STOW only accepts multipart/related, which is not a CORS-safelisted
    # content type, so a cross-site POST there already has to survive a preflight
    # the blueprint answers only for the origins in dicomweb.cors_origins.
    @app.before_request
    def _require_write_header():
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return None
        if request.path == "/dicom-web" or request.path.startswith("/dicom-web/"):
            # No custom header can be demanded of a DICOMweb client, but a
            # BROWSER write always says where it came from: a present Origin
            # that is neither this server nor a configured viewer is refused.
            origin = request.headers.get("Origin")
            if origin:
                allowed = server.cfg.dicomweb.get("cors_origins") or []
                same = _host_name(urlsplit(origin).netloc) == _host_name(request.host) \
                    and urlsplit(origin).port == urlsplit("//" + request.host).port
                if not same and origin not in allowed and "*" not in allowed:
                    request.environ["carino.gate_refused"] = True
                    return jsonify(ok=False, error="cross-origin write refused"), 403
            return None
        if request.headers.get("X-Carino") != "1":
            request.environ["carino.gate_refused"] = True
            return jsonify(ok=False, message="missing X-Carino header"), 403
        return None

    # ---- DICOMweb (QIDO-RS / WADO-RS / STOW-RS) ---------------------------
    # Registered unconditionally and gated per-request on dicomweb.enabled
    # inside the blueprint (it answers 503 while off). Gating the *registration*
    # would mean an operator ticking the box in Settings has to restart the
    # engine before a viewer can connect, and every other service in this app
    # applies from config with no restart.
    bp = dicomweb.create_blueprint(server)
    app.register_blueprint(bp)          # the blueprint already carries url_prefix="/dicom-web"
    server.dicomweb = bp.stats          # so status() can report the counters

    @app.before_request
    def _guard_dicomweb():
        """Capability gate for /dicom-web, and a hard stop for restricted profiles.

        Registered after auth.install()'s guard, so a request without a
        credential is already a 401 by the time it gets here and this only ever
        sees somebody identified.

        The second half is the uncomfortable one and it is deliberate. QIDO
        answers in DICOM tag keys (00100010, not patient_name) and WADO-RS
        answers raw Part 10 bytes, so the identifier redactor that covers the
        dashboard cannot reach either — de-identification in this appliance is
        something that happens on FORWARD, driven by a routing rule, and there
        is no scrub on the retrieval path at all. A profile that may not see a
        patient's name would therefore be handed it in full by a single QIDO
        query, and the dashboard would be the only place the restriction held.

        Rather than let a per-field policy be true on one surface and false on
        another, a restricted profile does not get DICOMweb. It is refused out
        loud, naming what it would take, because the operator has to be able to
        tell this apart from an outage. The alternative — quietly serving the
        identifiers — is the failure this whole feature exists to prevent.
        """
        path = request.path
        if not (path == "/dicom-web" or path.startswith("/dicom-web/")):
            return None
        if request.method == "OPTIONS":
            return None
        if not guard.profiles_enabled:
            return None
        who = guard.identify(headers=request.headers, cookies=request.cookies)
        write = request.method in ("POST", "PUT", "PATCH", "DELETE")
        denied = guard.deny("studies.send" if write else "studies.read")
        if denied:
            return denied
        if who.phi_visible() < frozenset(users.PHI_FIELDS):
            withheld = sorted(frozenset(users.PHI_FIELDS) - who.phi_visible())
            return jsonify({
                "ok": False,
                "error": "not permitted",
                "forbidden": {
                    "capability": "phi.all",
                    "profile": who.name,
                    "withheld": withheld,
                },
                "detail": "DICOMweb returns DICOM datasets, which carry identifiers in "
                          "the data itself — there is no redaction on the retrieval "
                          "path, only on forwarding. A profile that may not see "
                          f"{', '.join(withheld)} cannot be served here without "
                          "handing them over anyway. Use the dashboard, or ask an "
                          "administrator to widen this profile.",
            }), 403
        return None

    # ---- static UI --------------------------------------------------------
    @app.get("/")
    def index():
        return send_from_directory(WEB_DIR, "index.html")

    # Bundled DICOM-editor (served same-origin so the ✎ Edit deep-link needs no
    # CORS / mixed-content / PNA gymnastics). Sub-assets fall through to the
    # catch-all below; only the trailing-slash index needs its own route so the
    # editor's relative <script> paths resolve under /editor/.
    @app.get("/editor")
    def editor_redirect():
        return redirect("/editor/", code=301)

    @app.get("/editor/")
    def editor_index():
        return send_from_directory(os.path.join(WEB_DIR, "editor"), "index.html")

    # The manual. Public on purpose: it is the document that explains the token
    # rule, so gating it behind the token it explains would be a locked door
    # with the key inside. It carries no patient data and no configuration —
    # only the same pages the project publishes on the web.
    @app.get("/manual")
    def manual_redirect():
        return redirect("/manual/", code=301)

    @app.get("/manual/")
    def manual_index():
        if not MANUAL_DIR:
            return _manual_absent()
        return send_from_directory(MANUAL_DIR, "index.html")

    # Sub-paths need their own rule rather than the catch-all below, which only
    # ever looks inside WEB_DIR: the language directories, manual.css and every
    # figure live outside it. send_from_directory rejects traversal itself, so
    # a crafted filename cannot climb out of MANUAL_DIR.
    @app.get("/manual/<path:filename>")
    def manual_files(filename):
        if not MANUAL_DIR:
            return _manual_absent()
        # The translations are directories — /manual/es/, /manual/ja/ — and
        # send_from_directory serves files, so each needs its index.html named.
        # A static file server does this silently and the published site gets it
        # from GitHub Pages, which is why nothing in the markup asks for it.
        #
        # The redirect matters as much as the rewrite: every translated page
        # reaches its stylesheet as ../manual.css and the fleet scripts as
        # ../../, and those resolve against the DIRECTORY the browser thinks it
        # is in. Answering /manual/es without the trailing slash would put it in
        # /manual/, one level too high, and the page would arrive unstyled with
        # no navbar. Redirecting first costs one round trip and cannot be got
        # wrong later.
        # Containment is checked before the directory question is even asked.
        # send_from_directory refuses traversal on its own and is what actually
        # serves the bytes, but the branch below decides between a redirect and
        # an index.html on the strength of an isdir() — and that must never be
        # asked about a path that resolved outside the manual.
        root = os.path.realpath(MANUAL_DIR)
        target = os.path.realpath(os.path.join(root, filename))
        if target != root and not target.startswith(root + os.sep):
            return _manual_absent()
        if os.path.isdir(target):
            if not filename.endswith("/"):
                return redirect("/manual/" + filename + "/", code=301)
            return send_from_directory(MANUAL_DIR, filename + "index.html")
        return send_from_directory(MANUAL_DIR, filename)

    def _manual_absent():
        # A build that did not bundle docs/manual/. Said plainly, with the
        # address of the published copy, because the reader is looking at this
        # instead of the page they asked for.
        return jsonify(
            ok=False,
            message="This build does not carry the manual. It is published at "
                    "https://dicom.carino.systems/manual/",
        ), 404

    # The catch-all matches slashes, so it is the one rule that can shadow an
    # entire API tree. Werkzeug ranks a blueprint's static rules above a
    # converter rule and routes /dicom-web/studies correctly today, but that is
    # an implementation detail of the router — an unmatched or later-removed
    # endpoint under a reserved prefix would silently fall through to
    # send_from_directory and answer a modality with the dashboard's 404 page.
    # Naming the prefixes here makes the separation the code's, not the router's.
    # "manual" is listed for the same reason: if the rules above were ever
    # removed, a request for /manual/ must 404 rather than be answered from
    # WEB_DIR, where an attacker-supplied path is the only thing that could
    # match.
    _RESERVED = ("api", "dicom-web", "manual")

    @app.get("/<path:filename>")
    def static_files(filename):
        if filename.split("/", 1)[0] in _RESERVED:
            return jsonify(ok=False, message="no such endpoint"), 404
        return send_from_directory(WEB_DIR, filename)

    # ---- API --------------------------------------------------------------
    @app.get("/api/status")
    def api_status():
        """Deliberately NOT in auth.PUBLIC_PATHS. This payload carries the last
        received patient's name and ID, the last order's accession, every
        storage path, every destination's host/port/AE and the config file
        location — it is the single most disclosive endpoint in the app. The
        dashboard shell renders anonymously, but every tile stays empty until
        the operator logs in; the dashboard must call GET /api/auth first and prompt.

        Composed per profile rather than filtered in the browser. That is not a
        preference: this one payload carries the last patient's name and ID, the
        last order's accession, every storage path and every destination's
        host, port and AE title, and it is what fills all ten panels. Hiding a
        nav button in the dashboard would leave all of it sitting in the receptionist's
        browser, one devtools tab away. So the parts a profile has no capability
        for are never assembled into the response at all."""
        body = _status_for(guard.identify(headers=request.headers,
                                          cookies=request.cookies))
        body["auth"] = guard.status(headers=request.headers, cookies=request.cookies)
        return jsonify(app=APP_NAME, version=__version__, **body)

    # Which capability each top-level section of the status payload answers to.
    # A section named here is dropped entirely from the response when the caller
    # lacks it — not blanked, dropped, so nothing downstream can render a stale
    # shape. Anything NOT named is common ground: service up/down, counters,
    # uptime, disk, the setup state. Those carry no identifier and no address,
    # and a profile that cannot see whether the receiver is running cannot do
    # any job this appliance has.
    #
    # New section, new entry. The test that walks a live payload against this
    # table is what stops the next one from defaulting to visible — which is the
    # failure mode that matters here, since nobody notices an extra field going
    # out the way they notice a missing one.
    _STATUS_GATES = {
        "destinations":   "routing.read",   # host, port and AE of every node
        "routing":        "routing.read",
        "deid":           "routing.read",   # which nodes get scrubbed, and held
        "config_path":    "config.read",
        "config_problem": "config.read",
        "logs_dir":       "config.read",
        "host_ip":        "config.read",
        "host_ips":       "config.read",
        "disk":           "config.read",    # storage paths and free space
        "pending":        "studies.read",
        "stuck":          "studies.read",
        "stuck_by_dest":  "routing.read",   # node names, and errors that carry host:port
        "index":          "studies.read",
        "ris":            "orders.read",    # carries the last order's identity
        # This department's own rooms: name, AE title, modality code. No
        # address, no credential, no PHI, and the profile that types orders
        # must have it — an order is aimed at one of these AE titles by exact
        # match, and reception, which holds orders.read and not config.read,
        # was left typing that AE title from memory. So it is published to
        # orders.read rather than to config.read (which would keep it out of
        # the hands of the only people who need it) and rather than to nobody
        # at all (which is what "ungated" amounts to saying, and a profile that
        # may not see an order has no business enumerating the equipment).
        # GET /api/ris/orders/stations serves the same list on its own.
        "modalities":     "orders.read",
        "site_modalities": "orders.read",  # the codes the order form offers
        "editor_url":     "studies.read",
        "audit":          "audit.read",
        # Carries the SMTP host and whether a signing key is set. Not secrets,
        # but infrastructure, and it belongs with the rest of the configuration
        # rather than on a receptionist's screen.
        "notify":         "config.read",
        # The disposable test archive: its AE title, its loopback ports and the
        # temp path it lives in. Only present at all when the process was
        # started with --dev-peer, and only for somebody who may work it.
        "dev_peer":       "devpeer.manage",
    }

    # Sections that survive the gate but still carry an identifier inside them:
    # the receiver's last stored instance, the watcher's last send. Redacted
    # per profile rather than dropped, because "a study arrived 4 seconds ago"
    # is exactly what a receptionist needs to see and the patient's name is not.
    def _status_for(profile) -> dict:
        body = server.status()
        # Recomposed for THIS person. server.status() cannot answer it: whether
        # the failover modal opens depends on who is asking, whether they are
        # someone emergency.notify names, and whether they have already
        # acknowledged this particular outage.
        if "emergency" in body:
            body["emergency"] = {**server.emergency.status(_as_profile(profile)),
                                 "held_remaining": body["emergency"].get("held_remaining")}
        out = {}
        for key, value in body.items():
            need = _STATUS_GATES.get(key)
            if need is None or profile.can(need):
                out[key] = value
        return users.redact(out, profile)

    def _as_profile(profile):
        """A Profile for the policy layer, or None when profiles are not in use.

        The emergency controller treats None as "one operator, everything
        permitted", which is what an appliance without profiles is. Passing the
        SERVICE_PROFILE stand-in instead would make it evaluate activate_by
        against a synthetic identity that matches nothing, and a policy naming a
        real radiologist would silently stop the token from activating anything.
        """
        if not guard.profiles_enabled:
            return None
        return profile

    def _profile_or_none():
        return _as_profile(guard.current())

    # ---- no secret is ever part of a config payload ------------------------
    # web.auth_token is the permanent shared secret for this whole API. It used
    # to be readable from GET /api/config, which meant a 12-hour session cookie
    # could upgrade itself into the secret — inverting the entire reason the
    # cookie exists (the token stays out of the browser, so an XSS or a rogue
    # extension steals at most a session that dies with the process).
    #
    # So the token leaves the server exactly once, in the response to the call
    # that MINTS it, to a caller that proved it already holds the current one.
    # Everywhere else it is a boolean.
    #
    # deid.secret is the other one, and it went out verbatim to the same cookie
    # holder for the same reason nobody looked. It is the HMAC site key behind
    # every pseudonymous UID and every date shift: holding it turns the exported
    # "ANON-..." set back into a lookup table — confirm a PatientID, re-link a
    # study across exports, recover the true dates. That makes it at least as
    # sensitive as the dashboard token (the token gets you this box; the key
    # gets you the archives that already left it), so it is redacted the same
    # way and set through the same proof-of-secret ceremony.
    #
    # Nothing else in the config is secret-shaped. Audited, and left verbatim on
    # purpose: scp/scu/print/mwl/qr tls_cert/tls_key/tls_ca are filesystem PATHS
    # (never contents — the dashboard has to show them so a typo is fixable, and
    # /api/status already reports every storage path); destinations carry only
    # name/host/port/aet/flags, with no credential field anywhere in the sender;
    # qr.move_destinations is host/port/aet; ris.allowed_hosts and *.allowed_aets
    # are access lists, not keys.
    @app.after_request
    def _withhold_identifiers(resp):
        """Strip identifiers this profile may not see from every JSON response.

        A choke point, deliberately, and not a call added to each handler. There
        are forty-odd endpoints and the ones that carry a patient name are not
        the obvious ones — /api/stuck names the study that will not send,
        /api/pending names the file waiting for review, /api/ris/orders is
        nothing but demographics. Redacting at each of them means the next
        endpoint someone adds leaks until a reviewer notices, and the whole
        point of a per-field policy is that it cannot be forgotten in one place.

        Costs nothing on the two paths that matter. An appliance with no
        profiles never enters the body of this function, so an existing install
        pays one boolean per request and behaves exactly as it did. A profile
        that may see every identifier — every administrator, and the radiologist
        and receptionist presets — skips it too, because there is nothing to
        take out.
        """
        if not guard.profiles_enabled:
            return resp
        if not (resp.is_json and 200 <= resp.status_code < 300):
            return resp
        who = guard.identify(headers=request.headers, cookies=request.cookies)
        if who.phi_visible() >= frozenset(users.PHI_FIELDS):
            return resp
        try:
            body = resp.get_json(silent=True)
        except Exception:
            return resp
        if body is None:
            return resp
        body = users.redact(body, who)
        if not who.sees("patient_id") and request.path in _PATH_BEARING:
            # The storage layout puts the PatientID in every path. A profile
            # that may not see it gets an opaque handle instead, which the
            # study and stuck actions resolve back on the server.
            body = _handles_for_paths(body, _PATH_BEARING[request.path])
        resp.set_data(json.dumps(body))
        return resp

    # path-valued keys to swap for handles, per endpoint
    _PATH_BEARING = {"/api/studies": ("path",), "/api/log": ("path",),
                     "/api/stuck": ("rel", "path")}
    import hashlib as _hashlib
    import hmac as _hmac
    import secrets as _secrets
    _handle_key = _secrets.token_bytes(32)
    _handles: dict = {}

    def _handle_for(value: str) -> str:
        h = "h:" + _hmac.new(_handle_key, value.encode("utf-8", "surrogateescape"),
                             _hashlib.sha256).hexdigest()[:24]
        if len(_handles) > 50000:
            _handles.clear()
        _handles[h] = value
        return h

    def _resolve_handle(value):
        """A handle back to the path it stands for; anything else unchanged."""
        if isinstance(value, str) and value.startswith("h:"):
            return _handles.get(value)
        return value

    def _handles_for_paths(node, keys):
        if isinstance(node, dict):
            return {k: (_handle_for(v) if k in keys and isinstance(v, str) and v
                        else _handles_for_paths(v, keys)) for k, v in node.items()}
        if isinstance(node, list):
            return [_handles_for_paths(v, keys) for v in node]
        return node

    def _redacted(data: dict) -> dict:
        out = copy.deepcopy(data)
        web = out.get("web")
        if isinstance(web, dict):
            web.pop("auth_token", None)
            # The dashboard still has to render "a token is set" / "none yet",
            # and this is the whole of what it needs for that.
            web["auth_token_set"] = bool(auth_token_of(server.cfg.web))
        deid = out.get("deid")
        if isinstance(deid, dict):
            deid.pop("secret", None)
            deid["secret_set"] = bool(deid_secret_of(server.cfg.deid))
        # Profiles carry stored password material, and this document goes to
        # anyone holding config.read — which IT holds and which is deliberately
        # NOT auth.manage. A PBKDF2 record handed to someone who may not manage
        # accounts is an offline cracking target against their colleagues'
        # passwords, so the rows are replaced by their describe() form: the
        # administrator's editor gets everything it needs to render, and the
        # salt and hash never leave the file.
        # The list is also read-only through this endpoint (POST refuses to take
        # one), so nothing here is a value a Save has to be able to send back.
        # The notifier's webhook signing key and SMTP password. Same rule as the
        # other two secrets: never in a payload, replaced by a "_set" mirror so
        # the dashboard can render "configured / not configured" without ever
        # holding the value.
        notify = out.get("notify")
        if isinstance(notify, dict):
            live = notify_secrets_of(server.cfg.data.get("notify"))
            for section, field in (("webhook", "secret"), ("smtp", "password")):
                block = notify.get(section)
                if isinstance(block, dict):
                    block.pop(field, None)
                    block[field + "_set"] = bool(live[f"notify.{section}.{field}"])
        cfg_users = out.get("users")
        if isinstance(cfg_users, dict):
            cfg_users["profiles"] = _profiles_view()
        return out

    def _profiles_view() -> list:
        """The profile rows as GET /api/config publishes them.

        One function, because POST has to compare what it was handed against
        exactly this. A caller that GETs the document and posts it straight back
        is doing the documented thing, and refusing that would break every
        client that is not the dashboard — including the two suites in this repo
        that round-trip a config. Refusing a caller who posts something ELSE is
        the actual intent, and that is only expressible if both ends agree on
        what "unchanged" looks like.
        """
        return [p.describe() for p in users.profiles_of(server.cfg.users)]

    def _holds_the_token() -> bool:
        """Is this request carrying the token ITSELF, not just a session?

        A session cookie authenticates a browser; it must not be enough to read
        or replace the secret that issued it. When no token is configured at all
        there is nothing to prove — that is how the first one gets set.
        """
        if not guard.required:
            return True
        if not guard.token:
            # Profiles in force, but no token configured: there is no token to
            # prove possession of, and the caller already passed the
            # capability check (auth.manage) as a signed-in profile.
            return True
        presented = auth.token_from_headers(request.headers)
        return bool(presented) and guard.verify_token(presented)

    # ---- optimistic concurrency -------------------------------------------
    # A Save posts a WHOLE document assembled from a page-load snapshot, so two
    # dashboards open on different sections do not merge: both get ok:true and
    # the later one reverts the earlier, silently. On this API that can mean a
    # destination, a routing rule or scp.enabled quietly going back — a study
    # stops being forwarded and nothing anywhere says why.
    #
    # cfg.version() fingerprints the stored document. GET publishes it as an
    # ETag; a POST carrying it back as If-Match is told (409) when it no longer
    # matches. It is OPTIONAL on purpose: the shipped dashboard does not send it
    # yet, and a Save that started failing on something the client does not send
    # would be a worse bug than the one being fixed. No If-Match = exactly the
    # old behaviour.
    #
    # A HEADER rather than a field in the document, for two reasons that pull
    # the same way. More than one client here posts back the body GET handed it
    # verbatim (pacs/web/tests' stuck-panel and dashboard-auth suites both do),
    # so a version living in that body would have turned those round-trips into
    # conflicts the day it shipped. And the alternative — accepting the field
    # and not checking it, to keep them working — is worse than the bug: a
    # client that believes its Save is guarded while nothing is guarding it.
    # A header is opt-in, explicit, and cannot be sent by accident.
    #
    # For the dashboard (pacs/web/js/) to opt in: keep `res.headers.get("ETag")` from the GET in
    # loadConfig(), send it as `If-Match` on the POST in saveConfig(), and treat
    # 409 as "reload and reapply" — never as a retry, which would re-apply the
    # stale document the check just refused. An ETag does not survive an engine
    # restart (cfg.version() keys the two secrets per process, so covering them
    # cannot leak them — see _VERSION_KEY in config.py), so that 409 has to be a
    # reload path a tab can take at any moment, not an error dialog.
    _VERSION_FIELD = "config_version"
    # Keeps two whole applies from interleaving. It is NOT what makes the
    # check-and-apply atomic any more — the config lock is, because the version
    # check now happens inside the same critical section as the merge and the
    # write (see _merge below), which is the only place it can be safe from a
    # token rotation rather than merely safe from another Save. What this still
    # buys is the bounce: apply_config stops and restarts services outside the
    # config lock, and two of those running through each other is a receiver
    # started from one config and stopped by the other. Only the routes that
    # move services take it (Save, a card's Start/Stop, the setup chooser), and
    # nothing takes it while holding the config lock, so the two cannot
    # deadlock against each other.
    _save_lock = threading.Lock()

    class _Refused(Exception):
        """A refusal decided INSIDE the config lock, carried out to the client.

        The token check, the site-key check and the If-Match check all need the
        stored document, and the whole point of this round is that they must
        read it under the lock that the apply itself holds. They therefore run
        inside _merge, where returning a Flask response is not possible — so
        they raise this and api_set_config turns it into the response. Raised
        before apply_config has touched anything, so nothing is left half-applied.
        """

        def __init__(self, status: int, body: dict):
            super().__init__(body.get("error", ""))
            self.status = status
            self.body = body

    def _tagged(resp):
        """Stamp a config response with the fingerprint of what is now stored."""
        resp.headers["ETag"] = f'"{server.cfg.version()}"'
        return resp

    def _config_field(message: str, doc) -> "str | None":
        """The dotted config key a validation message is about, so the dashboard
        can take the operator to the field; None when it names none.

        Read off the message because validate() states the key first ("scp.port
        must be 1..65535", "'print' must be an object") — the convention every
        message there follows."""
        m = _FIELD_AT_START.match(message)
        if m and m.group(1).split(".")[0] in _CONFIG_SECTIONS:
            field = m.group(1)
            # "<x>.tls is on but tls_cert / tls_key are not set": the field
            # that needs filling is the certificate, not the switch.
            if field.endswith(".tls") and "tls_cert" in message:
                field = field[:-4] + ".tls_cert"
            return field
        if message.startswith(("routing rule", "routing.rules")):
            return "routing.rules"
        if message.startswith(("destination", "destinations")):
            return "destinations"
        if message.startswith(("modality", "modalities")):
            return "modalities"
        if message.startswith("AE titles must be"):
            for key in ("scp", "scu"):
                block = doc.get(key) if isinstance(doc, dict) else None
                if isinstance(block, dict) and len(str(block.get("aet", ""))) > 16:
                    return f"{key}.aet"
        return None

    @app.get("/api/config")
    def api_get_config():
        denied = guard.deny("config.read")
        if denied:
            return denied
        # The body is untouched — every client that posts this document straight
        # back must keep working, and the version rides in the ETag instead.
        # Deliberately not made conditional: a 304 with no body here would leave
        # the dashboard rendering an empty config.
        return _tagged(jsonify(_redacted(server.cfg.data)))

    @app.post("/api/config")
    def api_set_config():
        # config.write is the floor, not the whole answer. This endpoint takes a
        # WHOLE document, so it is the one place where a capability someone does
        # hold reaches sections gated behind two they do not: the profile list
        # (auth.manage) and the de-identification profile (deid.manage). Both
        # are re-checked against what is actually being changed, down in
        # _merge() where the stored document is in hand and a comparison is
        # possible. Without that, config.write silently means "grant yourself
        # admin" and "turn the scrub off", and IT holds config.write.
        denied = guard.deny("config.write")
        if denied:
            return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="expected a JSON config object"), 400
        expected = request.headers.get("If-Match") or None
        # Said out loud rather than ignored, exactly as a token posted here is:
        # a caller that put the version in the document believes its Save is
        # being checked, and silently not checking it is the false assurance
        # this whole endpoint is meant to remove. GET never emits this key, so
        # no existing client can trip it.
        if _VERSION_FIELD in data:
            return jsonify(error=f"'{_VERSION_FIELD}' is not a config field — send the version "
                                 f"from the GET's ETag in an If-Match header instead, so a Save "
                                 f"built on a stale copy is refused rather than applied."), 400
        web = data.get("web")
        if web is None:
            web = {}
            data["web"] = web
        if not isinstance(web, dict):
            return jsonify(error="'web' must be an object"), 400
        web.pop("auth_token_set", None)          # a read-only mirror, not a config field
        deid = data.get("deid")
        if deid is None:
            deid = {}
            data["deid"] = deid
        if not isinstance(deid, dict):
            return jsonify(error="'deid' must be an object"), 400
        deid.pop("secret_set", None)        # a read-only mirror, not a config field

        # Everything that has to see the STORED document — the two secrets and
        # the If-Match check — happens in here, and apply_config runs it inside
        # the same cfg.mutate() that swaps and writes.
        #
        # It used to happen above, out in the open, and that was the bug. The
        # stored token and site key were read outside any lock and re-asserted
        # into a document applied some time later, so a rotation that landed in
        # between was written straight back out of existence — while POST
        # /api/auth/token had already answered 200 and told the operator the old
        # token was dead. Measured by restoring that shape and running the
        # rotation hammer in tests/test_web_auth.py against it: 15 and 16 of 40
        # rotations reverted, over two runs. An operator who rotates because
        # they believe the token is compromised, is told it worked, and is still
        # running the old one is worse off than one who got an error.
        #
        # The If-Match check moved in for the same reason and is not merely
        # tidiness: with the check outside, a rotation could land between the
        # comparison and the write, and the version compared against would be
        # one the config no longer had.
        def _merge(stored: dict) -> dict:
            if expected is not None:
                # An If-Match carries the tag quoted, and may weak-mark it.
                # Nobody is refused over punctuation. "*" is the RFC's "as long
                # as something is there", which a config always is.
                tag = expected.strip()
                if tag.startswith("W/"):
                    tag = tag[2:]
                tag = tag.strip('"')
                if tag != "*" and tag != server.cfg.version():
                    # 409, not the 412 an If-Match usually earns: 412 reads as
                    # "your header was wrong" and invites a blind retry, which
                    # here would apply the very document just refused. This is a
                    # conflict — the edits have to be rebuilt on top of someone
                    # else's change, by someone who has seen it.
                    raise _Refused(409, dict(
                        ok=False, code="stale_config",
                        error="this config changed since you loaded it — reload and reapply. "
                              "Someone else saved in the meantime (another dashboard, the setup "
                              "chooser, the token or site-key endpoint, or an edit to "
                              "config.json), and applying this document would silently revert "
                              "their change."))
            # The stored token wins, always. An absent key is the normal case
            # (the dashboard is posting back what GET gave it, which has no
            # token in it) and it must mean "keep", never "clear" — a Save that
            # silently blanked the token would drop the dashboard's only
            # credential on a LAN-bound install and lock the operator out of
            # their own PACS. Anything else is refused out loud rather than
            # ignored: a caller trying to set a value here has the wrong
            # endpoint, and should be told so.
            token = auth_token_of(stored.get("web"))
            incoming = web.get("auth_token")
            if incoming is not None and not (isinstance(incoming, str)
                                             and incoming.strip() == token):
                raise _Refused(400, dict(
                    error="web.auth_token cannot be set from here — it is redacted from "
                          "GET /api/config so a Save has nothing to send back. "
                          "Use POST /api/auth/token to rotate it."))
            web["auth_token"] = token
            # Same treatment for the de-identification site key, and the "keep"
            # case is the one that bites: deid.secret is not in DEFAULTS, so a
            # dashboard Save posting back a redacted GET would merge over a
            # config with no secret in it and silently drop the key. Everything
            # exported after that gets different pseudonyms and different date
            # shifts — the old exports stop lining up with the new ones and
            # nothing says why.
            #
            # The key goes back exactly as stored. A hand-edited "key\n" is the
            # key every earlier export was made with, so writing back a trimmed
            # copy would itself be the re-pseudonymisation this guards against.
            # An echo is matched modulo that whitespace (a form may trim it).
            secret = deid_secret_of(stored.get("deid"))
            offered = deid.get("secret")
            if offered is not None and not (isinstance(offered, str)
                                            and offered.strip() == secret.strip()):
                raise _Refused(400, dict(
                    error="deid.secret cannot be set from here — it is redacted from "
                          "GET /api/config so a Save has nothing to send back, and "
                          "changing it re-pseudonymises every future export. "
                          "Use POST /api/deid/secret."))
            # Even a blank one ("  "), which is no key but is still what the
            # mapping has been hashed with; dropping it would move that too.
            stored_deid = stored.get("deid")
            kept = stored_deid.get("secret") if isinstance(stored_deid, dict) else None
            if isinstance(kept, str) and kept:
                deid["secret"] = kept
            else:
                deid.pop("secret", None)    # never write an empty key into the file

            # The notifier's two secrets, by the same rule as the site key and
            # with the same failure if it is skipped. Both ARE in DEFAULTS as
            # "", so a Save that posts back a redacted GET does not merely drop
            # them — it merges an empty string over them and silently
            # unconfigures the webhook signature and the SMTP login. The next
            # emergency then either fails to notify or posts unsigned, and the
            # only symptom is that nobody was told.
            stored_notify = stored.get("notify") if isinstance(stored.get("notify"), dict) else {}
            live_secrets = notify_secrets_of(stored_notify)
            incoming_notify = data.get("notify")
            if isinstance(incoming_notify, dict):
                for section, field in (("webhook", "secret"), ("smtp", "password")):
                    block = incoming_notify.get(section)
                    if not isinstance(block, dict):
                        continue
                    block.pop(field + "_set", None)   # a read-only mirror, not a field
                    kept = live_secrets[f"notify.{section}.{field}"]
                    offered = block.get(field)
                    if offered is not None and offered != kept:
                        raise _Refused(400, dict(
                            error=f"notify.{section}.{field} cannot be set from here — it is "
                                  f"redacted from GET /api/config so a Save has nothing to "
                                  f"send back. Use POST /api/notify/secret."))
                    if kept:
                        block[field] = kept
                    else:
                        block.pop(field, None)

            # ---- the two escalation paths out of config.write ----------------
            # Both are checked HERE rather than at the top of the handler,
            # because both are questions about a DIFFERENCE and the stored
            # document only exists inside this lock. Asking earlier would have
            # meant comparing against a copy read outside it — the precise shape
            # that lost 15 of 40 token rotations before this function was moved
            # in here.
            #
            # The profile list is re-asserted, never taken. Two separate reasons,
            # either sufficient: a caller with config.write could otherwise post
            # themselves an admin row and hold every capability a moment later;
            # and cfg.replace() merges over DEFAULTS, where users.profiles is [],
            # so a dashboard Save that simply does not carry the section — which
            # is every Save built from a page-load snapshot of a redacted GET —
            # would delete every profile on the appliance and turn access
            # control off. Editing goes through /api/profiles, which asks for
            # auth.manage.
            stored_users = copy.deepcopy(stored.get("users", {}))
            offered_users = data.get("users")
            if offered_users is not None:
                # Two shapes are accepted and mean the same thing: no `users` at
                # all (the dashboard, which does not carry it), and the exact
                # document GET published (any client that round-trips the
                # config). Only `profiles` is compared loosely — list_profiles
                # is an ordinary setting and stays editable here.
                if not isinstance(offered_users, dict):
                    raise _Refused(400, dict(error="users must be an object"))
                echoed = dict(offered_users)
                echoed_profiles = echoed.pop("profiles", None)
                if echoed_profiles is not None and echoed_profiles != _profiles_view():
                    raise _Refused(400, dict(
                        error="users.profiles cannot be set from here — profiles are "
                              "published in a redacted form by GET /api/config, so a Save "
                              "has nothing to send back, and taking them from this "
                              "endpoint would let config.write grant itself anything. "
                              "Use the profile endpoints under /api/profiles."))
                for key, value in echoed.items():
                    stored_users[key] = value
            data["users"] = stored_users

            # The de-identification PROFILE is not a secret, so it survives the
            # GET and a Save legitimately carries it back unchanged. Only a
            # change needs deid.manage: turning the profile off is how a study a
            # rule promised to scrub reaches a research node identified, and
            # that decision is not part of "edit the config".
            stored_deid = stored.get("deid") if isinstance(stored.get("deid"), dict) else {}
            changed = {k: v for k, v in deid.items()
                       if k not in ("secret", "secret_set") and stored_deid.get(k) != v}
            missing = [k for k in stored_deid
                       if k not in ("secret",) and k not in deid]
            if (changed or missing) and not guard.current().can("deid.manage"):
                raise _Refused(403, dict(
                    ok=False, error="not permitted",
                    forbidden={"capability": "deid.manage",
                               "fields": sorted(set(changed) | set(missing))},
                    detail="this Save changes de-identification, which decides whether a "
                           "study a routing rule promised to scrub is sent identified. "
                           "It needs deid.manage, which this profile does not hold."))

            # Routing rules and destinations each have their own write
            # capability, and config.write does not imply either — the same rule
            # as deid.manage above. This whole document is the only way to edit
            # them, so without this comparison routing.write and
            # destinations.write would be checkboxes that change nothing.
            change = audit.config_changes(stored, data)
            request.environ["carino.audit_detail"] = change
            who = guard.current()
            lacking = [cap for section, cap in (("routing", "routing.write"),
                                                ("destinations", "destinations.write"))
                       if section in change["sections"] and not who.can(cap)]
            if lacking:
                raise _Refused(403, dict(
                    ok=False, error="not permitted",
                    forbidden={"capability": lacking[0], "capabilities": lacking,
                               "fields": [c.split(".")[0] for c in lacking]},
                    detail="this Save changes "
                           + " and ".join(c.split(".")[0] for c in lacking)
                           + ", which needs " + " and ".join(lacking)
                           + " — this profile does not hold it."))
            # Fields OUTSIDE those two sections that reach the same places:
            # where PHI leaves the box, what the forwarder may delete, and
            # whether anything is recorded at all. config.write implies none.
            from .config import _PATH_FIELDS, _deep_merge as _dm
            new_doc = _dm(DEFAULTS, data)
            old_doc = _dm(DEFAULTS, stored)

            def _get(doc, sec, key):
                b = doc.get(sec)
                return b.get(key) if isinstance(b, dict) else None

            def _absolute(url) -> bool:
                u = str(url or "").strip()
                return bool(u) and not (u.startswith("/") and not u.startswith("//"))
            gates = []
            if _get(new_doc, "qr", "move_destinations") != _get(old_doc, "qr", "move_destinations"):
                gates.append(("destinations.write", "qr.move_destinations"))
            new_eu, old_eu = _get(new_doc, "web", "editor_url"), _get(old_doc, "web", "editor_url")
            if new_eu != old_eu and _absolute(new_eu):
                gates.append(("destinations.write", "web.editor_url"))
            if _get(new_doc, "dicomweb", "cors_origins") != _get(old_doc, "dicomweb", "cors_origins"):
                gates.append(("destinations.write", "dicomweb.cors_origins"))
            if _get(new_doc.get("notify") or {}, "webhook", "url") != \
                    _get(old_doc.get("notify") or {}, "webhook", "url"):
                gates.append(("destinations.write", "notify.webhook.url"))
            if (_get(new_doc, "scu", "on_success") != _get(old_doc, "scu", "on_success")
                    and _get(new_doc, "scu", "on_success") in ("move", "delete")):
                gates.append(("studies.delete", "scu.on_success"))
            # 'replace' lets a sender overwrite what the archive holds.
            if (_get(new_doc, "scp", "on_conflict") != _get(old_doc, "scp", "on_conflict")
                    and _get(new_doc, "scp", "on_conflict") == "replace"):
                gates.append(("studies.delete", "scp.on_conflict"))
            for sec, key in _PATH_FIELDS:
                if _get(new_doc, sec, key) != _get(old_doc, sec, key):
                    gates.append(("studies.delete", f"{sec}.{key}"))
            if new_doc.get("logs_dir") != old_doc.get("logs_dir"):
                gates.append(("studies.delete", "logs_dir"))
            if new_doc.get("audit") != old_doc.get("audit"):
                gates.append(("auth.manage", "audit"))
            missing_caps = [(cap, field) for cap, field in gates if not who.can(cap)]
            if missing_caps:
                caps = sorted({c for c, _f in missing_caps})
                raise _Refused(403, dict(
                    ok=False, error="not permitted",
                    forbidden={"capability": missing_caps[0][0], "capabilities": caps,
                               "fields": [f for _c, f in missing_caps]},
                    detail="this Save changes " + ", ".join(f for _c, f in missing_caps)
                           + ", which needs " + " and ".join(caps)
                           + " — config.write alone does not reach where studies are sent, "
                             "what the forwarder deletes, or the audit trail."))

            # Failover. /api/emergency refuses arm, disarm and activate to anyone
            # emergency.activate_by does not name, and this document is the other
            # way to reach the same switches, so a Save has to ask the same
            # questions. Who decides failover (activate_by) and who is told
            # (notify) are the administrator's declarations: changing them is
            # granting authority, which is auth.manage. Arming, disarming and
            # automatic failover are failover decisions themselves: they need
            # emergency.activate AND the designation under the policy as it
            # stands now, before this Save.
            new_em = new_doc.get("emergency") if isinstance(new_doc.get("emergency"), dict) else {}
            old_em = old_doc.get("emergency") if isinstance(old_doc.get("emergency"), dict) else {}
            policy = [k for k in ("activate_by", "notify") if new_em.get(k) != old_em.get(k)]
            switches = [k for k in ("armed", "auto_activate") if new_em.get(k) != old_em.get(k)]
            if policy and not who.can("auth.manage"):
                fields = [f"emergency.{k}" for k in policy]
                raise _Refused(403, dict(
                    ok=False, error="not permitted",
                    forbidden={"capability": "auth.manage", "capabilities": ["auth.manage"],
                               "fields": fields},
                    detail="this Save changes " + ", ".join(fields) + ", which says who "
                           "makes failover decisions and who is told. It needs auth.manage, "
                           "which this profile does not hold."))
            if switches:
                fields = [f"emergency.{k}" for k in switches]
                if not who.can("emergency.activate"):
                    raise _Refused(403, dict(
                        ok=False, error="not permitted",
                        forbidden={"capability": "emergency.activate",
                                   "capabilities": ["emergency.activate"], "fields": fields},
                        detail="this Save changes " + ", ".join(fields) + ", which is a "
                               "failover decision. It needs emergency.activate, which this "
                               "profile does not hold."))
                # The same test EmergencyController.may_activate() applies, read
                # from the stored document this lock is holding still.
                as_policy = _as_profile(who)
                if as_policy is not None and not users.matches_any(
                        as_policy, old_em.get("activate_by") or []):
                    named = ", ".join(
                        users.describe_principal(stored.get("users", {}), s)
                        for s in (old_em.get("activate_by") or [])) or "an administrator"
                    raise _Refused(403, dict(
                        ok=False, error="not permitted",
                        forbidden={"capability": "emergency.activate",
                                   "capabilities": ["emergency.activate"], "fields": fields},
                        detail=f"this Save changes {', '.join(fields)}, and failover "
                               f"decisions on this appliance are for {named}."))
            return data

        # What this Save asked for and what it replaced, as replace() will store
        # them. apply_config() has two ways out with an exception: refused with
        # nothing touched, or saved and applied with one kept failure re-raised
        # at the very end (a worklist serving outage orders that could not take
        # its new port, a re-point that threw). The second is a SAVED config,
        # and answering it like a refused one sent the dashboard back to an old
        # ETag (its retry then got a 409) and wrote "failed" into the audit
        # trail beside a config that had changed.
        asked: dict = {}

        def _edit(stored: dict) -> dict:
            from .config import _deep_merge as _dm
            before = _dm(DEFAULTS, stored)
            doc = _merge(stored)
            asked["before"] = before
            asked["after"] = _dm(DEFAULTS, doc)
            return doc

        def _saved_anyway() -> bool:
            if "after" not in asked or asked["after"] == asked["before"]:
                return False        # nothing that tells it apart from a refusal
            with server.cfg.mutate():
                return server.cfg.data == asked["after"]

        with _save_lock:
            try:
                applied = server.apply_config(edit=_edit) or {}
            except _Refused as refusal:
                # 409 carries the CURRENT fingerprint so the client's reload has
                # something to compare against; the 400s are plain refusals.
                resp = jsonify(**refusal.body)
                return (_tagged(resp) if refusal.status == 409 else resp), refusal.status
            except Exception as exc:
                if _saved_anyway():
                    return _tagged(jsonify(
                        ok=True, config=_redacted(server.cfg.data),
                        restarted=[], started=[], stopped=[],
                        failed=[{"service": "configuration", "error": str(exc)}],
                        warning=f"saved, but applying it did not finish: {exc}"))
                if isinstance(exc, ValueError):     # invalid config
                    return jsonify(error=str(exc), field=_config_field(str(exc), data)), 400
                if isinstance(exc, OSError):        # e.g. TLS cert/key unreadable, port in use
                    return jsonify(error=f"could not apply config: {exc}"), 400
                raise
            # The new fingerprint rides out on the response, so a client that
            # sent one can keep saving without a re-GET between every Save.
            # `restarted` says which listeners the Save bounced (only those whose
            # own settings changed); `started`/`stopped` the ones a flag moved.
            # `failed` lists listeners this Save stopped (or tried to start)
            # that did not come back: the config is saved, but the receiver
            # that was working may now be down, and a bare ok:true hid that.
            return _tagged(jsonify(ok=True, config=_redacted(server.cfg.data),
                                   restarted=applied.get("restarted", []),
                                   started=applied.get("started", []),
                                   stopped=applied.get("stopped", []),
                                   failed=applied.get("failed", [])))

    @app.post("/api/auth/token")
    def api_auth_token():
        """Rotate, set or clear web.auth_token — the only path that touches it.

        Body: {"action": "rotate"}                 mint a fresh 256-bit token
              {"action": "set", "token": "..."}    adopt one the operator chose
              {"action": "clear"}                  remove it (loopback host only)

        Requires the CURRENT token in an Authorization: Bearer / X-Carino-Token
        header, not the session cookie: replacing a secret has to be proof of
        holding it. Rotating changes the fingerprint every session was signed
        with, so every logged-in browser (including the caller's) is signed out
        the moment this returns — that is the point of a rotation, and the
        dashboard should say so before it fires.
        """
        denied = guard.deny("auth.manage")
        if denied:
            return denied
        if not _holds_the_token():
            return jsonify(ok=False, error="send the current token in an Authorization: Bearer "
                                           "or X-Carino-Token header — a session cookie is not "
                                           "enough to change the token it was issued from."), 403
        d = _body()
        action = str(d.get("action") or "").strip().lower()
        minted = ""
        if action == "rotate":
            value = minted = auth.generate_token()
        elif action == "set":
            value = d.get("token")
            if not isinstance(value, str) or not value.strip():
                return jsonify(ok=False, error="'token' must be a non-empty string"), 400
            value = value.strip()
            # A token an operator invents is the weak link; 12 characters is the
            # floor at which a network guess stops being trivial. Generated ones
            # are 43.
            if len(value) < 12:
                return jsonify(ok=False, error="that token is too short to protect a network-"
                                               "reachable API — use at least 12 characters, or "
                                               "{\"action\":\"rotate\"} to get a generated one."), 400
        elif action == "clear":
            host = web_host_of(server.cfg.web)
            if not is_loopback_host(host):
                return jsonify(ok=False, error=f"web.host is '{host}', which is reachable from the "
                                               "network — clearing the token would serve patient "
                                               "data and /api/shutdown to anyone who can route "
                                               "here. Set web.host back to 127.0.0.1 first."), 400
            value = ""
        else:
            return jsonify(ok=False, error="action must be rotate|set|clear"), 400

        # Everything from the read of the current document to the save runs under
        # mutate(). Without it a POST /api/config landing in the gap swaps
        # cfg.data out, our write lands on the document nobody holds any more,
        # and the save that follows writes the OLD token back while this returns
        # ok:true — the operator is told the previous token is dead and it is
        # not. The lock is re-entrant, so save() re-taking it here is free.
        with server.cfg.mutate():
            candidate = copy.deepcopy(server.cfg.data)
            candidate.setdefault("web", {})["auth_token"] = value
            try:
                server.cfg.would_accept(candidate)
            except ValueError as exc:
                return jsonify(ok=False, error=str(exc)), 400
            previous = server.cfg.web.get("auth_token", "")
            server.cfg.web["auth_token"] = value
            try:
                server.cfg.save()
            except OSError as exc:
                # Rolled back on purpose: a token enforced in memory but not on
                # disk survives until the next restart and then reverts, which is
                # the worst of both — the operator holds a token that stops
                # working.
                server.cfg.web["auth_token"] = previous
                return jsonify(ok=False, error=f"could not save the token: {exc}"), 400
        server.log.info("Dashboard token " + ("cleared" if not value else
                                              ("rotated" if minted else "changed")),
                        kind="auth")
        body = {"ok": True, "auth_token_set": bool(value),
                "message": ("Token cleared — the dashboard API is open to this machine again."
                            if not value else
                            "Token saved. Every logged-in browser is signed out; log in again "
                            "with the new token.")}
        if minted:
            # Shown once, to the caller that asked for it. It is not in any other
            # response, not in the log, and not in a URL.
            body["token"] = minted
        return jsonify(body)

    @app.post("/api/deid/secret")
    def api_deid_secret():
        """Set or clear deid.secret — the only path that touches the site key.

        Body: {"action": "set", "secret": "..."}   adopt a site key
              {"action": "clear"}                  remove it

        Requires the token itself, not the session cookie, exactly as the token
        endpoint does: this key is the difference between a pseudonym and a
        lookup table, and a cookie must not be enough to read it, replace it or
        throw it away. There is deliberately no "rotate": a fresh key is not a
        harmless refresh, it re-pseudonymises everything from here on and the
        studies already exported stop lining up with the ones that follow. That
        has to be a value the operator chose and wrote down, not a button.
        """
        denied = guard.deny("deid.manage")
        if denied:
            return denied
        if not _holds_the_token():
            return jsonify(ok=False, error="send the current dashboard token in an Authorization: "
                                           "Bearer or X-Carino-Token header — a session cookie is "
                                           "not enough to change the de-identification site "
                                           "key."), 403
        d = _body()
        action = str(d.get("action") or "").strip().lower()
        if action == "set":
            value = d.get("secret")
            if not isinstance(value, str) or not value.strip():
                return jsonify(ok=False, error="'secret' must be a non-empty string"), 400
            value = value.strip()
            # Nobody guesses this over the network — it is attacked offline, by
            # someone holding an export and a guess at a PatientID, who only has
            # to re-derive the HMAC to confirm the patient is in the set. A short
            # key makes that search trivial, so it gets the same floor as the
            # token.
            if len(value) < 12:
                return jsonify(ok=False, error="that site key is too short — it is attacked offline "
                                               "against a known Patient ID, so use at least 12 "
                                               "characters. Generate one with: python3 -c "
                                               "\"import secrets; print(secrets.token_urlsafe(32))\""), 400
        elif action == "clear":
            value = ""
        else:
            return jsonify(ok=False, error="action must be set|clear"), 400

        # Under mutate() for the same reason the token endpoint is, and the cost
        # of losing this one is higher: a Save landing in the gap discards the
        # key while this answers ok:true, so the operator writes the new site key
        # down, restarts, and every export from then on carries pseudonyms
        # derived from the old one — two sets of exports that will not line up
        # and nothing recording which key made which.
        with server.cfg.mutate():
            candidate = copy.deepcopy(server.cfg.data)
            candidate.setdefault("deid", {})["secret"] = value
            try:
                server.cfg.would_accept(candidate)
            except ValueError as exc:
                return jsonify(ok=False, error=str(exc)), 400
            previous = server.cfg.deid.get("secret", "")
            if value:
                server.cfg.deid["secret"] = value
            else:
                server.cfg.deid.pop("secret", None)
            try:
                server.cfg.save()
            except OSError as exc:
                # Rolled back for the same reason the token is: a key that is
                # live in memory but not on disk pseudonymises today's exports
                # one way and tomorrow's (after a restart) another, with nothing
                # to point at.
                if previous:
                    server.cfg.deid["secret"] = previous
                else:
                    server.cfg.deid.pop("secret", None)
                return jsonify(ok=False, error=f"could not save the site key: {exc}"), 400
        # The key itself never reaches the log — only the fact that it moved.
        server.log.info("De-identification site key " + ("cleared" if not value else
                                                         ("changed" if previous else "set")),
                        kind="deid")
        return jsonify(ok=True, secret_set=bool(value),
                       message=("Site key cleared — pseudonyms are now a pure function of the "
                                "input, so anyone who can guess a Patient ID can confirm it is "
                                "in your exported set."
                                if not value else
                                "Site key saved. Studies exported from now on carry different "
                                "pseudonyms and date shifts than the ones exported before it "
                                "changed; they will not line up."))

    @app.post("/api/notify/secret")
    def api_notify_secret():
        """Set or clear the webhook signing key and the SMTP password.

        Body: {"field": "webhook"|"smtp", "action": "set"|"clear", "value": "..."}

        Its own endpoint for the same reason deid.secret has one: both are
        redacted out of GET /api/config, so a Save has nothing to send back and
        must be refused rather than allowed to blank them. Unlike the site key
        this does NOT demand the raw token — neither secret can be used to read
        patient data or to reach anything on this appliance, and requiring the
        token would mean an administrator cannot configure e-mail from the
        dashboard they are already logged into.
        """
        denied = guard.deny("config.write")
        if denied:
            return denied
        d = _body()
        field = str(d.get("field") or "").strip().lower()
        if field not in ("webhook", "smtp"):
            return jsonify(ok=False, error="field must be webhook|smtp"), 400
        key = "secret" if field == "webhook" else "password"
        action = str(d.get("action") or "").strip().lower()
        if action == "set":
            value = d.get("value")
            if isinstance(value, str) and field == "webhook":
                # Read stripped by everything that reports it; a key of spaces
                # (or with spaces round it) would sign with one value while the
                # dashboard reported another. Passwords keep their spaces.
                value = value.strip()
            if not isinstance(value, str) or not value:
                return jsonify(ok=False, error=f"'value' must be a non-empty string"), 400
        elif action == "clear":
            value = ""
        else:
            return jsonify(ok=False, error="action must be set|clear"), 400

        with server.cfg.mutate():
            notify = server.cfg.data.get("notify")
            if not isinstance(notify, dict):
                notify = server.cfg.data["notify"] = {}
            block = notify.get(field)
            if not isinstance(block, dict):
                block = notify[field] = {}
            previous = block.get(key, "")
            block[key] = value
            try:
                server.cfg.save()
            except OSError as exc:
                block[key] = previous
                return jsonify(ok=False, error=f"could not save: {exc}"), 400
        # The value never reaches the log or the audit trail — only that it moved.
        server.log.info(
            f"notify.{field}.{key} " + ("cleared" if not value else
                                        ("changed" if previous else "set")),
            kind="notify")
        return jsonify(ok=True, configured=bool(value))

    @app.post("/api/setup")
    def api_setup():
        """The service chooser's Apply: enrol the picked services and stamp the
        run, in one save. A service that then fails to bind is a 200 with a
        failed row — enrolled-but-not-running is a state the dashboard shows,
        not a bad request."""
        denied = guard.deny("config.write")
        if denied:
            return denied
        d = _body()
        try:
            # Under the save lock like every other config writer: its
            # sync_services() starts and stops listeners, and a Save or a card's
            # Start/Stop restarting the same ones at the same moment can leave
            # a service down that both meant to have up.
            with _save_lock:
                mods = d.get("modalities")
                if mods is not None and not isinstance(mods, list):
                    raise ValueError("modalities must be a list of modality codes")
                res = server.apply_setup(d.get("services") or {}, mods)
        except ValueError as exc:          # invalid candidate config
            return jsonify(error=str(exc)), 400
        except OSError as exc:             # e.g. config file unwritable
            return jsonify(error=f"could not save setup: {exc}"), 400
        return jsonify(res)

    @app.post("/api/portcheck")
    def api_portcheck():
        """Are these DICOM ports bindable on this machine? POST, not GET, on
        purpose: the write-header guard only covers non-GET, and a GET here
        would hand any page the operator has open a port probe against their
        own loopback."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        items = _body().get("ports")
        if not isinstance(items, list):
            return jsonify(error="expected a 'ports' array"), 400
        return jsonify(server.check_ports(items))

    # Registered unconditionally and answering 404 when the flag was not given,
    # rather than registered conditionally. Two reasons. An unregistered POST
    # falls through to the GET catch-all at the bottom of this file and comes
    # back 405, which reads as "you used the wrong method" rather than "this
    # build has no such thing". And the capability gate has to run FIRST, so a
    # profile that may not do this is never told whether the feature exists.
    #
    # There is no later Settings checkbox for this to grow into either:
    # --dev-peer is process-lifetime by design, and a restart is the only way to
    # change it.
    def _peer_or_404():
        if server.dev_peer is None:
            return jsonify(ok=False,
                           error="this engine was not started with --dev-peer"), 404
        return None

    @app.get("/api/dev-peer")
    def api_dev_peer_get():
        denied = guard.deny("devpeer.manage")
        if denied:
            return denied
        missing = _peer_or_404()
        if missing:
            return missing
        return jsonify(ok=True, dev_peer=server.dev_peer.status())

    @app.post("/api/dev-peer")
    def api_dev_peer():
        """Create or discard the disposable second archive.

        No explicit audit.record() call: the after_request recorder below
        already records every mutating /api/* call with the real outcome, and
        _TARGET_FIELDS includes "action", so the record reads `action=create`
        for free. A second record here would double every line.
        """
        denied = guard.deny("devpeer.manage")
        if denied:
            return denied
        missing = _peer_or_404()
        if missing:
            return missing
        action = _body().get("action")
        if action not in ("create", "discard"):
            return jsonify(ok=False, error="action must be create|discard"), 400
        if action == "discard":
            block = server.dev_peer.discard()
            return jsonify(ok=True, dev_peer=block,
                           message="Dev peer discarded. Any sends still stuck against it now "
                                   "have nowhere to retry — clear them in Studies → Stuck.")
        try:
            block = server.dev_peer.create()
        except ValueError as exc:      # one already running, a duplicate name, bad wiring
            return jsonify(ok=False, error=str(exc)), 400
        except OSError as exc:         # a port lost the race, or the temp folder is unwritable
            return jsonify(ok=False, error=f"could not start the dev peer: {exc}"), 400
        return jsonify(ok=True, dev_peer=block,
                       message=f"Dev peer {block['aet']} listening on "
                               f"127.0.0.1:{block['scp_port']}.")

    def _service_switch(name: str, label: str):
        """A card's Start / Stop. One model (PacsServer.set_service): Start
        enables and starts, Stop disables and stops — only that service's flag
        is written and no other service is touched. Under the save lock, so a
        flag write and a Save's restarts cannot interleave."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        action = _body().get("action")
        if action not in ("start", "stop"):
            return jsonify(error="action must be start|stop"), 400
        try:
            with _save_lock:
                server.set_service(name, action)
        # ValueError as well as OSError: a Start that would clash with another
        # enabled listener's port is refused by validation, and Q/R refuses to
        # run without the instance index. Both are messages, not 500s.
        except (OSError, ValueError) as exc:
            return jsonify(error=f"could not {action} the {label}: {exc}"), 400
        return jsonify(**{"ok": True, name: server.status()[name]})

    @app.post("/api/receiver")
    def api_receiver():
        return _service_switch("receiver", "receiver")

    @app.post("/api/printer")
    def api_printer():
        return _service_switch("printer", "print receiver")

    @app.post("/api/ris")
    def api_ris():
        return _service_switch("ris", "RIS listener")

    @app.post("/api/emergency")
    def api_emergency():
        action = _body().get("action")
        # Dismiss is acknowledging a prompt the caller is being shown, which
        # anyone signed in may do (emergency_action records who); the actions
        # that change what the appliance does need the capability.
        if action != "dismiss":
            denied = guard.deny("emergency.activate")
            if denied:
                return denied
        res = server.emergency_action(action, _profile_or_none())
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/update-check")
    def api_update_check():
        """Turn the opt-in update check on or off, or ask again now."""
        denied = guard.deny("config.write")
        if denied:
            return denied
        action = _body().get("action")
        if action in ("enable", "disable"):
            try:
                return jsonify(ok=True, update=server.set_update_check(action == "enable"))
            except (OSError, ValueError) as exc:
                return jsonify(error=f"could not save the setting: {exc}"), 400
        if action == "check":
            on = server.update_enabled()
            server.update_check.maybe_check(on, force=True)
            return jsonify(ok=True, update=server.update_check.status(on))
        return jsonify(error="action must be enable, disable or check"), 400

    @app.post("/api/mwl")
    def api_mwl():
        return _service_switch("mwl", "worklist SCP")

    @app.post("/api/qr")
    def api_qr():
        return _service_switch("qr", "Query/Retrieve SCP")

    # ---- RIS orders (emergency RIS: intake + reconciliation) --------------
    @app.get("/api/ris/orders")
    def api_ris_orders():
        denied = guard.deny("orders.read")
        if denied:
            return denied
        status = request.args.get("status") or None
        body = server.list_orders(status)
        if guard.profiles_enabled:
            who = guard.current()
            for o in body.get("orders") or []:
                # Which fields this profile gets as the placeholder, so the edit
                # form can lock them instead of posting "***" back.
                o["redacted"] = users.withheld(list(o), who)
        return jsonify(body)

    def _without_withheld(d: dict) -> dict:
        """Drop every value this profile was shown as the placeholder (and any
        literal placeholder): a withheld field keeps its stored value, as
        pending approve does. Otherwise a round-trip writes '***' into the
        order — and onto the worklist."""
        who = guard.current()
        hidden = set(users.withheld(list(d), who)) if guard.profiles_enabled else set()
        return {k: v for k, v in d.items()
                if k not in hidden and not (isinstance(v, str) and v.strip() == users.REDACTED)
                and k != "redacted"}

    @app.get("/api/ris/orders/stations")
    def api_ris_order_stations():
        """The rooms an order can be aimed at, for the station picker.

        orders.read, not config.read, and that is the whole point of the
        endpoint: reception holds orders.read and orders.write and not
        config.read, so GET /api/config 403s for them and the picker that reads
        the station list out of it never appeared — leaving the one profile
        that types orders typing an AE title by hand into a field the worklist
        matches by exact equality. A room's name and AE title are not
        configuration secrets; they are what an order is addressed to, and this
        serves those three fields and nothing else (see PacsServer.station_list).
        Nothing here widens config.read, and a profile without orders.read gets
        the same 403 it gets for the order list itself.
        """
        denied = guard.deny("orders.read")
        if denied:
            return denied
        return jsonify(server.order_stations())

    @app.post("/api/ris/orders")
    def api_ris_add_order():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        """Queue an order. Send an ``Idempotency-Key`` header to make the call
        safe to repeat: the first call creates the order (``created`` true), a
        repeat with the same key and the same order answers 200 with that order
        as it stands now (``replayed`` true, and an ``Idempotency-Replayed:
        true`` header) and creates nothing. The same key with a different order
        is 409, a key whose order was deleted is 410, a malformed key is 400.
        Without the header every accepted call creates an order."""
        d = request.get_json(silent=True)
        d = _without_withheld(d if isinstance(d, dict) else {})
        # None when the header is absent; an empty header is a malformed key,
        # not "no key" — a client that meant to send one must not get a second
        # order because a proxy or a bug emptied it.
        res = server.add_order(d, idempotency_key=request.headers.get("Idempotency-Key"))
        status = res.pop("status", None) or (200 if res.get("ok") else 400)
        resp = jsonify(res)
        if res.get("replayed"):
            resp.headers["Idempotency-Replayed"] = "true"
        return resp, status

    @app.post("/api/ris/orders/update")
    def api_ris_update_order():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        d = request.get_json(silent=True)
        d = d if isinstance(d, dict) else {}
        oid = d.get("id")
        if not oid:
            return jsonify(ok=False, message="missing 'id'"), 400
        res = server.update_order(oid, _without_withheld(d))
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/ris/orders/cancel")
    def api_ris_cancel_order():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        oid = _body().get("id")
        if not oid:
            return jsonify(ok=False, message="missing 'id'"), 400
        res = server.close_order(oid)
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/ris/orders/handed-over")
    def api_ris_hand_over_orders():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        ids = _body().get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return jsonify(ok=False, message="'ids' must be a list of order ids"), 400
        return jsonify(server.hand_over_orders(ids))

    @app.post("/api/ris/orders/delete")
    def api_ris_delete_order():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        oid = _body().get("id")
        if not oid:
            return jsonify(ok=False, message="missing 'id'"), 400
        res = server.delete_order(oid)
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/ris/orders/purge")
    def api_ris_purge_orders():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        return jsonify(server.purge_closed_orders())

    @app.post("/api/ris/orders/capture")
    def api_ris_capture():
        """Multipart: an order 'id' and a 'file' (PDF/JPEG/PNG) exported from a
        legacy tool, wrapped as a DICOM study inheriting the order's identity."""
        denied = guard.deny("orders.write")
        if denied:
            return denied
        oid = request.form.get("id")
        up = request.files.get("file")
        if not oid or up is None or not up.filename:
            return jsonify(ok=False, message="need an order 'id' and a 'file'"), 400
        res = server.create_study_from_order(oid, up.filename, up.read())
        return jsonify(res), (200 if res.get("ok") else 400)

    # ---- eye photos for an order (bundled editor → Create → Eye photo) ----
    # The dashboard opens the editor with the order's worklist identity, and
    # the files Create makes come back to the dashboard over postMessage, which
    # posts them here with its own session. Nothing about the editor's origin
    # is trusted or widened: no CORS, and the same orders.write gate as the
    # capture above for both halves (the prefill is the patient's identity,
    # handed out only to someone who may file images against the order).
    _EYE_PHOTOS_MAX_BYTES = 512 * 1024 * 1024

    @app.get("/api/ris/orders/photos")
    def api_ris_eye_prefill():
        denied = guard.deny("orders.write")
        if denied:
            return denied
        oid = request.args.get("id")
        if not oid:
            return jsonify(ok=False, message="missing 'id'"), 400
        res = server.eye_photo_prefill(oid)
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/ris/orders/photos")
    def api_ris_eye_photos():
        """Multipart: an order 'id' and one or more 'file' parts, each an
        Ophthalmic Photography Part 10 file made for that order."""
        denied = guard.deny("orders.write")
        if denied:
            return denied
        # Bounded before the form is parsed, as STOW-RS does (dicomweb.py):
        # the limit holds while the body is read, which a check afterwards
        # cannot. _cap_request_body raises inside the try on its own path.
        try:
            _cap_request_body(_EYE_PHOTOS_MAX_BYTES)
            oid = request.form.get("id")
            ups = request.files.getlist("file")
        except RequestEntityTooLarge:
            return jsonify(ok=False, message="the photos are larger than "
                           f"{_EYE_PHOTOS_MAX_BYTES // (1024 * 1024)} MB together"), 413
        if not oid or not ups:
            return jsonify(ok=False, message="need an order 'id' and at least one 'file'"), 400
        res = server.add_eye_photos_to_order(oid, [(u.filename, u.read()) for u in ups])
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/watcher")
    def api_watcher():
        return _service_switch("watcher", "watcher")

    def _probe_target_refused(dest) -> str:
        """Why a free-form test target is refused, or "". The Test buttons take
        the row being edited (not only saved destinations, so an unsaved edit
        can be tried), which makes them a TCP probe from this appliance: link-
        local and cloud-metadata addresses are never a DICOM node."""
        import ipaddress
        host = str(dest.get("host", "") or "").strip().strip("[]")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return ""
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            return f"{host} is a link-local, multicast or unspecified address, not a DICOM node"
        return ""

    @app.post("/api/echo")
    def api_echo():
        """C-ECHO a node. Takes a destination ROW — saved or still being edited
        in the form — so it is not limited to configured destinations; the
        services.control gate (a write capability) is what limits who may."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        dest = request.get_json(silent=True)
        dest = dest if isinstance(dest, dict) else {}
        for k in ("host", "port", "aet"):
            if k not in dest:
                return jsonify(error=f"destination missing '{k}'"), 400
        why = _probe_target_refused(dest)
        if why:
            return jsonify(ok=False, error=why, field="host"), 400
        # A row still being edited can hold anything (a blank port is null);
        # the same answer /api/connections/check gives it, not a 500.
        try:
            res = server.echo(dest)
        except (TypeError, ValueError) as exc:
            return jsonify(error=f"bad destination: {exc}"), 400
        return jsonify(ok=res.ok, message=res.message)

    @app.get("/api/connections")
    def api_connections():
        """Recent DICOM associations both ways, each with a diagnosis. Gated
        like the log: it holds the AE titles and addresses every log line
        already carries, and no patient data at all."""
        denied = guard.deny("logs.read")
        if denied:
            return denied
        try:
            limit = max(1, min(200, int(request.args.get("limit", 100) or 100)))
        except (TypeError, ValueError):
            limit = 100
        return jsonify(server.connections(peer=str(request.args.get("peer", ""))[:64], limit=limit))

    @app.post("/api/connections/check")
    def api_connections_check():
        """The destination row's "What it accepts": the same gate as its Test
        (POST /api/echo), because it is the same act — association negotiation
        with the node in the row (saved or being edited), sending nothing."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        dest = request.get_json(silent=True)
        dest = dest if isinstance(dest, dict) else {}
        for k in ("host", "port", "aet"):
            if k not in dest:
                return jsonify(error=f"destination missing '{k}'"), 400
        why = _probe_target_refused(dest)
        if why:
            return jsonify(ok=False, error=why, field="host"), 400
        try:
            return jsonify(server.check_destination(dest))
        except (TypeError, ValueError) as exc:
            return jsonify(error=f"bad destination: {exc}"), 400

    @app.post("/api/selftest")
    def api_selftest():
        """Test one of our own listeners from the inside (see
        PacsServer.selftest). A failed test is a 200 with ok:false — the
        answer to "does it work?" is the result, not an HTTP error."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        d = _body()
        res = server.selftest(str(d.get("service", "")), do_print=bool(d.get("print")))
        return jsonify(res)

    @app.post("/api/worklist/probe")
    def api_worklist_probe():
        """Ask the other RIS what it would give one of our modalities.

        Gated on config.read rather than orders.read on purpose: this is
        infrastructure diagnosis, and the items that come back are another
        system's patients. The people who run this — IT and administrators —
        are not the people who key orders in.

        It needs services.control, not config.read: it reaches OFF the box,
        borrows a live modality's AE title towards another RIS and files that
        system's patients to disk — none of which is a read. config.read is
        held by password-less profiles on a network bind."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        body = _body()
        station = str(body.get("station_aet", ""))
        res = server.probe_worklist(station)
        if res.get("ok") and server.audit:
            # The AE title borrowed and how much came back — never a patient
            # name. The audit trail is exported and read far more widely than
            # the pane the caught items themselves sit behind.
            server.audit.record(audit.WORKLIST_PROBED, actor=guard.current(), target=station,
                                detail=f"{res.get('items', 0)} item(s) from the other worklist")
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.get("/api/worklist/caught")
    def api_worklist_caught():
        denied = guard.deny("config.read")
        if denied:
            return denied
        try:
            limit = max(0, int(request.args.get("limit", 0) or 0))
        except (TypeError, ValueError):
            limit = 0
        return jsonify(rounds=server.caught.rounds(limit=limit),
                       counts=server.caught.counts())

    @app.post("/api/worklist/caught/clear")
    def api_worklist_caught_clear():
        denied = guard.deny("services.control")
        if denied:
            return denied
        n = server.caught.clear()
        return jsonify(ok=True, message=f"Cleared {n} probe round(s)")

    # What each modality's worklist queries ask for, and how we answered — tag
    # names and counts only (pacs/mwlasks.py), so config.read is enough.
    @app.get("/api/worklist/asks")
    def api_worklist_asks():
        denied = guard.deny("config.read")
        if denied:
            return denied
        asks = getattr(server, "mwl_asks", None)
        return jsonify(stations=asks.stations() if asks is not None else [])

    @app.post("/api/worklist/asks/clear")
    def api_worklist_asks_clear():
        denied = guard.deny("services.control")
        if denied:
            return denied
        asks = getattr(server, "mwl_asks", None)
        n = asks.clear() if asks is not None else 0
        return jsonify(ok=True, message=f"Cleared the queries of {n} modality(ies)")

    @app.get("/api/log")
    def api_log():
        denied = guard.deny("logs.read")
        if denied:
            return denied
        try:
            since = int(request.args.get("since", 0))
        except ValueError:
            since = 0
        try:
            limit = max(0, int(request.args.get("limit", 0) or 0))
        except ValueError:
            limit = 0
        kinds = [k.strip() for k in str(request.args.get("kind", "")).split(",") if k.strip()]
        return jsonify(last_seq=server.log.last_seq,
                       entries=server.log.query(since, kinds=kinds,
                                                level=str(request.args.get("level", "")),
                                                text=str(request.args.get("q", "")),
                                                limit=limit))

    @app.get("/api/log/days")
    def api_log_days():
        denied = guard.deny("logs.read")
        if denied:
            return denied
        return jsonify(days=server.log.days())

    @app.get("/api/log/file")
    def api_log_file():
        """One day's log file, as written (UTC days). The same lines the ring
        holds, so the same capability reads them."""
        denied = guard.deny("logs.read")
        if denied:
            return denied
        # A plain-text file goes out as written: nothing on the way can redact
        # it, so it needs every identifier field, like a DICOM file.
        refused = _deny_unredactable()
        if refused:
            return refused
        day = str(request.args.get("day", ""))
        path = server.log.day_file(day)
        if path is None:
            return jsonify(error=f"no log file for {day or 'that day'}"), 404
        return send_file(path, mimetype="text/plain", as_attachment=True,
                         download_name=f"carino-dicom-{day}.log", max_age=0)

    # ---- study history (received / sent) ----------------------------------
    @app.get("/api/studies")
    def api_studies():
        denied = guard.deny("studies.read")
        if denied:
            return denied
        group = request.args.get("group", "received")
        try:
            body = server.list_studies(group)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if not guard.current().can("routing.read"):
            for st in body.get("studies") or []:
                _anonymise_sends(st)
        return jsonify(body)

    # The rank a merged chip takes: the worst of what it merges.
    _SEND_RANK = ("held", "stuck", "retrying", "failed", "partial", "sending", "sent")

    def _anonymise_sends(st: dict) -> None:
        """Destination names and their errors are routing.read, as on the
        Overview: an error carries host:port. A profile without it still sees
        whether a study went out — one nameless chip per kind, the worst state
        of what it merges, counts summed — and never where to."""
        for key in ("dests", "hand"):
            rows = st.get(key) or []
            if not rows:
                continue
            m = {"name": "", "last_error": "",
                 "state": min((r.get("state", "sent") for r in rows),
                              key=lambda x: _SEND_RANK.index(x) if x in _SEND_RANK else 0)}
            for f in ("files", "sent", "ok", "fail", "held"):
                if any(f in r for r in rows):
                    m[f] = sum(int(r.get(f) or 0) for r in rows)
            if any("attempts" in r for r in rows):
                m["attempts"] = max(int(r.get("attempts") or 0) for r in rows)
            if any("epoch" in r for r in rows):
                m["epoch"] = max(int(r.get("epoch") or 0) for r in rows)
            if key == "dests":
                waits = [r["next_in"] for r in rows if r.get("next_in") is not None]
                m["next_in"] = min(waits) if waits else None
            st[key] = [m]

    def _study_action(fn):
        d = request.get_json(silent=True)
        d = d if isinstance(d, dict) else {}
        path = _resolve_handle(d.get("path"))
        if not path or not isinstance(path, str):
            return jsonify(ok=False, message="missing 'path'"), 400
        res = fn(d.get("group", "received"), path)
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/studies/send")
    def api_studies_send():
        denied = guard.deny("studies.send")
        if denied:
            return denied
        return _study_action(server.send_study)

    @app.post("/api/studies/reveal")
    def api_studies_reveal():
        # Opens a window on the console of the machine running the engine — an
        # action, not a read, and only meaningful to someone sitting at it.
        denied = guard.deny("services.control")
        if denied:
            return denied
        return _study_action(server.reveal_study)

    @app.post("/api/studies/delete")
    def api_studies_delete():
        denied = guard.deny("studies.delete")
        if denied:
            return denied
        return _study_action(server.delete_study)

    @app.post("/api/studies/delete-all")
    def api_studies_delete_all():
        denied = guard.deny("studies.delete")
        if denied:
            return denied
        group = _body().get("group", "received")
        res = server.delete_all_studies(group)
        return jsonify(res), (200 if res.get("ok") else 400)

    _ATTACH_MAX_BYTES = 100 * 1024 * 1024

    @app.post("/api/studies/attach")
    def api_studies_attach():
        """Multipart: 'group', 'path', and a 'file' (PDF/JPEG/PNG) to wrap as a
        DICOM instance attached to that study."""
        denied = guard.deny("studies.send")
        if denied:
            return denied
        # Bounded before the form is parsed (werkzeug enforces it while
        # reading), like the eye-photo and STOW routes: up.read() holds the
        # whole upload in memory.
        try:
            _cap_request_body(_ATTACH_MAX_BYTES)
            group = request.form.get("group", "received")
            path = _resolve_handle(request.form.get("path"))
            up = request.files.get("file")
        except RequestEntityTooLarge:
            return jsonify(ok=False, message=f"the attachment is larger than "
                           f"{_ATTACH_MAX_BYTES // (1024 * 1024)} MB"), 413
        if not path or up is None or not up.filename:
            return jsonify(ok=False, message="need a study 'path' and a 'file'"), 400
        res = server.attach_to_study(group, path, up.filename, up.read())
        return jsonify(res), (200 if res.get("ok") else 400)

    # ---- DICOM-editor deep-link (CORS restricted to the editor, GET-only) --
    # The editor may be a separate origin (a public HTTPS site like
    # dcm.carino.systems), so these two GET endpoints allow cross-origin
    # reads — but ONLY from the origin configured as web.editor_url. A
    # wildcard here would let any page the operator visits enumerate and
    # download stored studies from their localhost PACS. The bundled
    # same-origin editor ("/editor/") needs no CORS at all, so a relative or
    # empty editor_url emits no CORS headers. When the editor is a PUBLIC
    # page fetching this (private/localhost) PACS, Chrome's Private Network
    # Access sends a CORS preflight expecting
    # `Access-Control-Allow-Private-Network: true`, so we answer OPTIONS and
    # echo that header.
    #
    # What is deliberately NOT here is Access-Control-Allow-Credentials. Two
    # reasons, and they matter more once web.auth_token is set:
    #   * the session cookie is SameSite=Strict, so a browser will not attach it
    #     to a cross-site subresource request no matter what we allow. Sending
    #     Allow-Credentials would be a promise we cannot keep;
    #   * without it, a cross-origin editor can only read studies if it is
    #     holding the token deliberately. With it, ANY page on the configured
    #     editor origin — including one that has been XSS'd — reads the whole
    #     archive on the operator's ambient session. Requiring an explicit
    #     Authorization header is the weaker capability, so it is the right one.
    # Allow-Headers names Authorization and X-Carino-Token explicitly: under
    # the Fetch standard a "*" there never covers Authorization, so a preflight
    # for a token-holding editor would have been refused. Note that ACAO is an exact origin and
    # never "*" — a wildcard would let any page the operator visits enumerate
    # and download their archive off localhost, token or no token, because a
    # bearer header is not a credential the browser withholds.
    #
    # Consequence to hand the operator: with a token set, a CROSS-ORIGIN editor
    # needs the token, and there is no safe way to give it one (a deep-link
    # query string is exactly the URL-logging leak the design forbids). The
    # answer is web.editor_url = "/editor/" — the bundled same-origin copy,
    # where _editor_origin() returns None and no CORS is emitted at all.
    def _editor_origin():
        """The editor's ORIGIN as a browser serialises it (RFC 6454 6.2): scheme
        and host lower-cased, the default port dropped, no userinfo. The raw
        netloc ('https://Editor.Example:443') never matched what the browser
        sends, so the cross-origin editor failed with an opaque error."""
        url = (server.cfg.web.get("editor_url") or "").strip()
        try:
            p = urlsplit(url)
            port = p.port
        except ValueError:
            return None
        scheme = (p.scheme or "").lower()
        if scheme not in ("http", "https") or not p.hostname:
            return None
        host = p.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        default = 443 if scheme == "https" else 80
        return f"{scheme}://{host}" + (f":{port}" if port and port != default else "")

    def _cors(resp):
        origin = _editor_origin()
        if origin:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Private-Network"] = "true"
            resp.headers["Vary"] = "Origin"
        return resp

    def _preflight():
        resp = app.make_default_options_response()
        origin = _editor_origin()
        if origin:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
            # Listed, not "*": the Fetch standard never lets the wildcard
            # cover Authorization, so a token-holding editor's preflight would
            # be refused.
            resp.headers["Access-Control-Allow-Headers"] = "Authorization, X-Carino-Token"
            resp.headers["Access-Control-Allow-Private-Network"] = "true"
            resp.headers["Access-Control-Max-Age"] = "600"
            resp.headers["Vary"] = "Origin"
        return resp

    _EDITOR_ROUTES = ("/api/studies/files", "/api/studies/file")

    @app.after_request
    def _cors_on_auth_failure(resp):
        # The auth guard short-circuits in before_request, so its 401/429 never
        # passes through _cors() on the way out. Without this a cross-origin
        # editor sees an opaque network failure and cannot tell "log in" from
        # "the PACS is down" — the two recoveries are nothing alike.
        if resp.status_code in (401, 429) and request.path in _EDITOR_ROUTES:
            _cors(resp)
        return resp

    def _deny_unredactable():
        """Refuse a raw Part 10 hand-out to a profile that may not see every
        identifier, or "" when it is allowed.

        studies.read governs what the dashboard SHOWS, and everything it shows
        goes through _withhold_identifiers first. These two routes are the pair
        that leave that world: the payload is the file, the identifiers are
        inside its own header, and nothing on the way out can rewrite them. So a
        profile that is not permitted to read a patient's name on screen must not
        be handed the file that carries the name, the ID and the birth date.

        Same reasoning and the same answer as the audit export, which refuses for
        the same structural reason: what cannot be redacted cannot be narrowed,
        so the only honest gate is the whole of it.
        """
        who = guard.current()
        if who.phi_visible() >= frozenset(users.PHI_FIELDS):
            return ""
        return _cors(jsonify({
            "ok": False, "error": "not permitted",
            "forbidden": {"capability": "phi.all", "profile": who.name},
            "detail": "a DICOM file carries the identifiers in its own header and "
                      "cannot be redacted on the way out, so reading one needs "
                      "every identifier field. Open the study in the dashboard "
                      "instead, or ask an administrator.",
        })), 403

    @app.route("/api/studies/files", methods=["GET", "OPTIONS"])
    def api_studies_files():
        denied = guard.deny("studies.read")
        if denied:
            return denied
        if request.method == "OPTIONS":
            return _preflight()
        # Gated with its sibling below rather than left open: this route exists
        # only to enumerate URLs for it, so letting it answer would buy nothing
        # but a hand-off that fails one file at a time.
        refused = _deny_unredactable()
        if refused:
            return refused
        group = request.args.get("group", "received")
        path = request.args.get("path")
        if not path:
            return _cors(jsonify(ok=False, message="missing 'path'")), 400
        res = server.study_dicom_files(group, path)
        return _cors(jsonify(res)), (200 if res.get("ok") else 400)

    @app.route("/api/studies/file", methods=["GET", "OPTIONS"])
    def api_studies_file():
        denied = guard.deny("studies.read")
        if denied:
            return denied
        if request.method == "OPTIONS":
            return _preflight()
        refused = _deny_unredactable()
        if refused:
            return refused
        group = request.args.get("group", "received")
        path = request.args.get("path", "")
        name = request.args.get("name", "")
        fp = server.study_dicom_file(group, path, name)
        if not fp:
            return _cors(jsonify(error="not found")), 404
        # Streamed rather than send_file'd so the preamble can be zeroed on the
        # way out (dicomfs.servable_chunks): this hands a Part 10 file to a
        # workstation, and the preamble is the part that could make it a program.
        from .dicomfs import servable_chunks
        try:
            size = os.path.getsize(fp)
            body = servable_chunks(fp)
            first = next(body)
        except (OSError, StopIteration):
            return _cors(jsonify(error="not found")), 404

        def _all():
            yield first
            yield from body
        resp = app.response_class(_all(), mimetype="application/dicom")
        resp.headers["Content-Length"] = str(size)
        resp.headers["Content-Disposition"] = _inline_disposition(os.path.basename(fp))
        return _cors(resp)

    # ---- conditional routing ----------------------------------------------
    @app.get("/api/routing")
    def api_routing():
        """The rule list plus the names a rule may name. Destination names are
        the join key for routing, send state and the archive gate, so the editor
        has to pick from the live enabled set rather than free-text them.

        The field list is read off the router rather than restated here: a rule
        naming a field the matcher does not know is skipped entirely, so a UI
        working from a stale copy would build rules that silently never fire."""
        denied = guard.deny("routing.read")
        if denied:
            return denied
        from . import routing
        r = server.cfg.routing
        return jsonify(ok=True,
                       enabled=bool(r.get("enabled")),
                       rules=r.get("rules") or [],
                       destinations=[d.get("name", "") for d in server.cfg.enabled_destinations()],
                       fields=list(routing._MATCH_FIELDS))

    @app.post("/api/routing/test")
    def api_routing_test():
        """Dry-run the rules and return the per-rule trace, so an operator can
        see WHY a study went where it did before a modality proves it at 3am.

        Two ways to describe the file: 'attributes' (or the match fields at the
        top level) for a hypothetical study, or 'group' + 'path' to evaluate a
        study that is actually on disk. Read-only — nothing is sent, and
        explain() logs nothing, so this can be hammered from a form."""
        denied = guard.deny("routing.read")
        if denied:
            return denied
        from . import routing
        d = _body()
        # A draft rule list from the editor, tested without saving it. Checked
        # with the same validator a Save runs, against a copy of the live
        # document, so a rule the Save would refuse is refused here too rather
        # than explained as if it could ever run.
        draft = None
        if "rules" in d:
            rules = d.get("rules")
            candidate = copy.deepcopy(server.cfg.data)
            if not isinstance(candidate.get("routing"), dict):
                candidate["routing"] = {}      # a hand-broken stored section
            candidate["routing"]["rules"] = rules
            if "routing_enabled" in d:
                candidate["routing"]["enabled"] = d.get("routing_enabled") is True
            from .config import validate
            try:
                validate(candidate)
            except ValueError as exc:
                # Only the draft's fault if the saved document passes on its
                # own; a stored config that already fails (load does not
                # validate) must not make every rule look broken.
                try:
                    validate(copy.deepcopy(server.cfg.data))
                except ValueError:
                    # The draft is still checked — on its own, beside the
                    # defaults — or a malformed rule (a number, a string
                    # 'match') reaches the router and comes back as a 500.
                    from .config import DEFAULTS, _deep_merge
                    try:
                        validate(_deep_merge(DEFAULTS, {"routing": candidate["routing"]}))
                    except ValueError as own:
                        return jsonify(ok=False, message=str(own), error=str(own),
                                       field="rules"), 400
                else:
                    return jsonify(ok=False, message=str(exc), error=str(exc),
                                   field="rules"), 400
            draft = candidate["routing"]
            if not isinstance(draft.get("rules"), list):
                return jsonify(ok=False, message="'rules' must be a list",
                               error="'rules' must be a list", field="rules"), 400
        attrs = d.get("attributes")
        if attrs is None:
            attrs = {k: d[k] for k in routing._MATCH_FIELDS if k in d} or None
        if attrs is not None:
            if not isinstance(attrs, dict):
                return jsonify(ok=False, message="'attributes' must be an object"), 400
            # No log: an explain must never be able to flood the activity buffer.
            r = routing.Router.from_config(server.cfg, None)
            if draft is not None:
                r.update(draft, r.enabled)
            described = {str(k): str(v if v is not None else "") for k, v in attrs.items()}
            return jsonify(ok=True, **r.explain(attrs=described))
        path = _resolve_handle(d.get("path"))
        if not path:
            return jsonify(ok=False, message="need 'attributes' or a study 'path'"), 400
        if draft is not None:
            res = server.explain_route(d.get("group", "received"), path, routing_cfg=draft)
        else:
            res = server.explain_route(d.get("group", "received"), path)
        return jsonify(res), (200 if res.get("ok") else 400)

    # ---- instance index (what Q/R and DICOMweb query) ---------------------
    @app.get("/api/index")
    def api_index():
        """The same block /api/status carries, on its own, so a dashboard panel
        can refresh it without pulling the whole disclosive status payload.
        index_status() caches the COUNT(DISTINCT) figures itself — do not
        substitute a raw index.stats() call here, it is not free at a million
        instances and this route is pollable."""
        denied = guard.deny("studies.read")
        if denied:
            return denied
        return jsonify(ok=True, index=server.index_status())

    @app.post("/api/index/rescan")
    def api_index_rescan():
        """Reconcile the index with what is on disk. The walk can take minutes
        on a real archive, so the server runs it on its own thread and this
        returns as soon as it is accepted; the outcome lands in the log."""
        denied = guard.deny("services.control")
        if denied:
            return denied
        res = server.rescan_index()
        return jsonify(res), (200 if res.get("ok") else 400)

    # ---- stuck sends (failed / backing-off forwards) ----------------------
    @app.get("/api/stuck")
    def api_stuck():
        denied = guard.deny("studies.read")
        if denied:
            return denied
        return jsonify(server.stuck_sends(detail=True))

    def _stuck_body():
        """The JSON object a Stuck action posts, or None for anything else (a
        list, a string): refused with 400 rather than reaching the server."""
        d = request.get_json(silent=True)
        if d is None:
            return {}
        return d if isinstance(d, dict) else None

    @app.post("/api/stuck/discard")
    def api_stuck_discard():
        """Delete orphaned/held files the stuck listing reports — accepting the
        loss the orphan row describes. Takes the rows' ``items[].rel`` handles."""
        denied = guard.deny("studies.delete")
        if denied:
            return denied
        d = _stuck_body()
        if d is None:
            return jsonify(ok=False, error="expected a JSON object"), 400
        files = d.get("files")
        if isinstance(files, list):
            files = [_resolve_handle(f) for f in files]
        res = server.discard_stuck(files)
        # A count, not the handles: those are storage paths, and the storage
        # layout puts the PatientID in them.
        request.environ["carino.audit_detail"] = {
            "files": len(files) if isinstance(files, list) else 0}
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/stuck/send")
    def api_stuck_send():
        """Forward orphaned/held files to a destination the operator picks."""
        denied = guard.deny("studies.send")
        if denied:
            return denied
        d = _stuck_body()
        if d is None:
            return jsonify(ok=False, error="expected a JSON object"), 400
        files = d.get("files")
        if isinstance(files, list):
            files = [_resolve_handle(f) for f in files]
        if d.get("destination") is not None and not isinstance(d.get("destination"), str):
            return jsonify(ok=False, error="'destination' must be a name",
                           field="destination"), 400
        res = server.send_stuck(files, d.get("destination"))
        request.environ["carino.audit_detail"] = {
            "files": len(files) if isinstance(files, list) else 0,
            "destination": str(d.get("destination") or "")}
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/stuck/retry")
    def api_stuck_retry():
        denied = guard.deny("studies.send")
        if denied:
            return denied
        d = _stuck_body()
        if d is None:
            return jsonify(ok=False, error="expected a JSON object"), 400
        dest = d.get("dest")
        if dest is not None and not isinstance(dest, str):
            return jsonify(ok=False, error="'dest' must be a destination name", field="dest"), 400
        res = server.retry_stuck((dest or "").strip() or None)
        return jsonify(res), (200 if res.get("ok") else 400)

    # ---- pending imports (non-DICOM awaiting review) ----------------------
    @app.get("/api/pending")
    def api_pending():
        denied = guard.deny("studies.read")
        if denied:
            return denied
        body = server.list_pending()
        # Which fields reach this profile as the redaction placeholder, per
        # item, so the review form can lock them instead of posting "***" back
        # as a patient's name. Computed here because the redaction itself runs
        # after the handler, in _withhold_identifiers.
        who = guard.current()
        for item in body.get("items") or []:
            item["redacted"] = (users.withheld(list(item), who)
                                if guard.profiles_enabled else [])
            if guard.profiles_enabled and not who.sees("patient_name"):
                # Original file names are routinely the patient's name
                # ('Doe_Jane_report.pdf'): replaced by a neutral handle.
                ext = os.path.splitext(str(item.get("filename") or ""))[1][:8]
                item["filename"] = f"{str(item.get('id') or 'item')[:12]}{ext}"
        return jsonify(body)

    @app.post("/api/pending/approve")
    def api_pending_approve():
        denied = guard.deny("studies.send")
        if denied:
            return denied
        d = _body()
        pid = d.get("id")
        if not pid:
            return jsonify(ok=False, message="missing 'id'"), 400
        edits = {k: d.get(k) for k in ("patient", "patient_id", "study_desc", "series_desc", "study_date", "accession") if k in d}
        order_id = d.get("order_id") or ""
        if not isinstance(order_id, str):
            return jsonify(ok=False, error="'order_id' must be a string", field="order_id"), 400
        if order_id:
            # Matching to an order closes it as captured — an order write, the
            # same act the Orders panel gates on orders.write.
            denied = guard.deny("orders.write")
            if denied:
                return denied
        # The redaction placeholder is dropped again in ingest; it is dropped
        # here too so no caller of this route can ever be the one that writes it.
        edits = {k: v for k, v in edits.items()
                 if not (isinstance(v, str) and v.strip() == users.REDACTED)}
        res = server.approve_pending(pid, edits, order_id=order_id,
                                     keep_study=d.get("keep_study") is True)
        if order_id:
            request.environ["carino.audit_detail"] = {"order_id": order_id}
            if (not res.get("ok") and res.get("field") == "order_id"
                    and not guard.current().can("orders.read")):
                # "not found" vs "already closed" tells a caller who may not
                # read orders whether an id exists; one answer for both.
                why = "that order is not available"
                res = {"ok": False, "message": why, "error": why, "field": "order_id"}
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/pending/discard")
    def api_pending_discard():
        denied = guard.deny("studies.delete")
        if denied:
            return denied
        pid = _body().get("id")
        if not pid:
            return jsonify(ok=False, message="missing 'id'"), 400
        res = server.discard_pending(pid)
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.get("/api/pending/preview")
    def api_pending_preview():
        denied = guard.deny("studies.read")
        if denied:
            return denied
        # The bytes are a report or a print film whose content carries the
        # patient's name; they cannot be redacted, so the same whole-PHI rule
        # as the raw DICOM hand-out applies.
        refused = _deny_unredactable()
        if refused:
            return refused
        pid = request.args.get("id", "")
        loc = server.pending_preview(pid)
        if not loc:
            return jsonify(error="not found"), 404
        folder, filename = loc
        from . import ingest
        try:
            with open(os.path.join(folder, filename), "rb") as fh:
                head = fh.read(16)
        except OSError:
            return jsonify(error="not found"), 404
        # The type comes from what the bytes ARE, never from the name the file
        # arrived with: 'x.html' starting with %PDF used to be served as
        # text/html on this origin and run as the operator.
        mime = ingest.media_type(head)
        if not mime:
            return jsonify(error="not a previewable file"), 415
        resp = send_from_directory(folder, filename, mimetype=mime, max_age=0)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; object-src 'self'"
        return resp

    @app.post("/api/shutdown")
    def api_shutdown():
        """Stop the workers and terminate the whole engine process."""
        denied = guard.deny("system.shutdown")
        if denied:
            return denied
        server.log.info("Shutdown requested from dashboard", kind="config")
        server.shutdown()

        def _exit():
            time.sleep(0.3)   # let this HTTP response flush first
            os._exit(0)

        threading.Thread(target=_exit, daemon=True).start()
        return jsonify(ok=True, message="Carino DICOM is shutting down")

    # ---- profiles ----------------------------------------------------------
    # Their own endpoints rather than a section of POST /api/config, for two
    # reasons argued at that handler: config.write would otherwise be a way to
    # grant yourself anything, and a Save built from a page-load snapshot would
    # silently delete every profile on the appliance.
    #
    # Every write here runs inside one cfg.mutate() that reads, edits, validates
    # and saves — the same critical section the token endpoint needed after a
    # concurrent Save was measured reverting 15 of 40 rotations.

    def _capabilities_catalogue() -> dict:
        return {
            "capabilities": [{"name": k, "description": v}
                             for k, v in sorted(users.CAPABILITIES.items())],
            "phi_fields": [{"name": k, "description": v}
                           for k, v in sorted(users.PHI_FIELDS.items())],
            "roles": users.roles_in_use(server.cfg.users),
        }

    @app.get("/api/profiles/manage")
    def api_profiles_manage():
        """The administrator's view: every row in full, plus what can be granted."""
        denied = guard.deny("auth.manage")
        if denied:
            return denied
        return jsonify(ok=True,
                       profiles=[p.describe() for p in users.profiles_of(server.cfg.users)],
                       in_use=users.profiles_in_use(server.cfg.users),
                       list_profiles=guard.lists_profiles(),
                       **_capabilities_catalogue())

    # OWASP ASVS 5.0 V6.2.1 / NIST SP 800-63B: at least 8.
    _MIN_PASSWORD = 8

    @app.post("/api/profiles/seed")
    def api_profiles_seed():
        """Turn profiles on, with the four presets.

        Refuses when any already exist. This is the one-way door from "the token
        is the only credential" into "people log in as themselves", and doing it
        twice would mean an administrator who clicked it again got four fresh
        presets alongside their real staff — including a brand new open
        Administrator.
        """
        denied = guard.deny("auth.manage")
        if denied:
            return denied
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        admin_pw = body.get("admin_password")
        if admin_pw is not None and (not isinstance(admin_pw, str) or len(admin_pw) < _MIN_PASSWORD):
            return jsonify(ok=False, field="admin_password",
                           error=f"the administrator password must be at least "
                                 f"{_MIN_PASSWORD} characters"), 400
        reachable = web_published(server.cfg.web)
        with server.cfg.mutate():
            if users.profiles_of(server.cfg.users):
                return jsonify(ok=False,
                               error="profiles already exist on this appliance"), 400
            presets = users.preset_profiles()
            if admin_pw:
                # Off-box there is no first-run nag to set the first password
                # in, and an open Administrator is refused outright: the seed
                # takes the password, and every other preset that could change
                # something is created DISABLED until it gets one.
                for row in presets:
                    if row.get("admin"):
                        row["password"] = users.hash_password(admin_pw)
                    elif reachable and row.get("password") is None and any(
                            users._is_write(c) for c in (row.get("capabilities") or [])):
                        row["enabled"] = False
            elif reachable:
                return jsonify(ok=False, field="admin_password",
                               error="this dashboard is reachable from the network, so the "
                                     "presets cannot be created open — send "
                                     "{\"admin_password\": \"...\"} to seed with a locked "
                                     "Administrator (the other write-capable presets start "
                                     "disabled until they are given passwords)"), 400
            resp = _write_profiles(presets, audit.PROFILE_CREATED,
                                   "seeded the four preset profiles")
        # Seeding is the moment guard.required flips on, so the request that
        # did it is the last one this caller can make without a session — the
        # very next poll comes back 401 and the dashboard empties. On an
        # appliance with no token set (loopback, which is the common case and
        # the one this feature is aimed at) they would have no credential at
        # all until they noticed the picker.
        #
        # So the act of turning profiles on logs you in as the administrator it
        # just created. Safe by construction: reaching here needed auth.manage,
        # which is strictly more authority than the session being handed back.
        if isinstance(resp, tuple):
            return resp
        admin = next((p for p in users.enabled_profiles(server.cfg.users) if p.admin), None)
        if admin is None:
            return resp
        return auth.set_session_cookie(resp, guard, admin)

    @app.post("/api/profiles/save")
    def api_profiles_save():
        """Create or update one profile.

        Body is a describe()-shaped row plus an optional "password":
          {"action": "set", "value": "..."} | {"action": "clear"} | absent = keep
        """
        denied = guard.deny("auth.manage")
        if denied:
            return denied
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(ok=False, error="expected a profile object"), 400

        with server.cfg.mutate():
            rows = copy.deepcopy(users.profiles_of(server.cfg.users))
            rows = [dict(p.data) for p in rows]
            pid = str(body.get("id") or "")
            existing = next((r for r in rows if r.get("id") == pid), None)
            creating = existing is None
            if creating and pid:
                # An id that names no profile is a stale editor row for one that
                # was deleted — never a request to create it again (password-less,
                # capabilities and all). Creation is an absent or empty id.
                return jsonify(ok=False, error="no such profile — it may have been deleted; "
                                               "reload the profile list"), 404
            if creating:
                row = {"id": users.new_id(), "password": None}
                rows.append(row)
            else:
                row = existing

            for field, default in (("name", ""), ("role", ""), ("email", ""),
                                   ("locale", "")):
                if field in body:
                    row[field] = str(body.get(field) or default).strip()
            for flag in ("enabled", "admin"):
                if flag in body:
                    row[flag] = body.get(flag) is True
            if "capabilities" in body:
                row["capabilities"] = [c for c in (body.get("capabilities") or [])
                                       if isinstance(c, str)]
            if "phi_visible" in body:
                row["phi_visible"] = [f for f in (body.get("phi_visible") or [])
                                      if isinstance(f, str)]

            pw = body.get("password")
            password_changed = False
            if isinstance(pw, dict):
                action = str(pw.get("action") or "").lower()
                if action == "set":
                    value = pw.get("value")
                    if not isinstance(value, str) or len(value) < _MIN_PASSWORD or len(value) > 1024:
                        return jsonify(ok=False,
                                       error=f"a password must be at least {_MIN_PASSWORD} characters. "
                                             "Leave it unset for an open profile instead — "
                                             "a short password is not a weaker lock, it is "
                                             "the same open door with a step in front of it."), 400
                    row["password"] = users.hash_password(value)
                    password_changed = True
                elif action == "clear":
                    row["password"] = None
                    password_changed = True

            action_name = audit.PROFILE_CREATED if creating else audit.PROFILE_CHANGED
            what = ("created" if creating else "changed") + f" profile '{row.get('name', '')}'"
            if password_changed:
                what += " (password " + ("set)" if row.get("password") else "cleared)")
            return _write_profiles(rows, action_name, what, target=row.get("id", ""))

    @app.post("/api/profiles/delete")
    def api_profiles_delete():
        denied = guard.deny("auth.manage")
        if denied:
            return denied
        pid = str(_body().get("id") or "")
        with server.cfg.mutate():
            rows = [dict(p.data) for p in users.profiles_of(server.cfg.users)]
            target = next((r for r in rows if r.get("id") == pid), None)
            if target is None:
                return jsonify(ok=False, error="no such profile"), 404
            # Deleting the profile you are logged in as is allowed — an
            # administrator tidying up two accounts of their own should not have
            # to work out which one they are using. What is refused, below, is
            # deleting the LAST one that can manage profiles, and that check
            # covers this case whenever it actually matters.
            rows = [r for r in rows if r.get("id") != pid]
            return _write_profiles(rows, audit.PROFILE_DELETED,
                                   f"deleted profile '{target.get('name', '')}'",
                                   target=pid)

    @app.post("/api/profiles/listing")
    def api_profiles_listing():
        """Show or hide the picker (users.list_profiles)."""
        denied = guard.deny("auth.manage")
        if denied:
            return denied
        want = _body().get("list_profiles") is True
        with server.cfg.mutate():
            previous = server.cfg.users.get("list_profiles", True)
            server.cfg.users["list_profiles"] = want
            try:
                server.cfg.save()
            except OSError as exc:
                server.cfg.users["list_profiles"] = previous
                return jsonify(ok=False, error=f"could not save: {exc}"), 400
        server.audit.record(audit.CONFIG_CHANGED, actor=guard.current(),
                            target="users.list_profiles",
                            source=request.remote_addr or "",
                            detail=f"profile picker {'shown' if want else 'hidden'}")
        return jsonify(ok=True, list_profiles=want)

    def _write_profiles(rows: list, action: str, what: str, target: str = ""):
        """Validate a proposed profile list, save it, and record the change.

        Called with cfg.mutate() already held. Validation runs against a full
        candidate document rather than the list alone, because two of the rules
        are about the rest of the config — an open profile with write access is
        legal on loopback and refused off-box, and that depends on web.host.
        """
        candidate = copy.deepcopy(server.cfg.data)
        candidate.setdefault("users", {})["profiles"] = rows
        try:
            server.cfg.would_accept(candidate)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        previous = server.cfg.users.get("profiles", [])
        server.cfg.users["profiles"] = rows
        try:
            server.cfg.save()
        except OSError as exc:
            # Rolled back for the reason every other secret-bearing save is: a
            # profile list live in memory but not on disk means the appliance
            # enforces one set of permissions now and a different one after the
            # next restart, with nothing to say which is which.
            server.cfg.users["profiles"] = previous
            return jsonify(ok=False, error=f"could not save profiles: {exc}"), 400
        server.log.info(f"Profiles: {what}", kind="auth")
        server.audit.record(action, actor=guard.current(), target=target or what,
                            source=request.remote_addr or "", detail=what)
        return jsonify(ok=True,
                       profiles=[p.describe() for p in users.profiles_of(server.cfg.users)],
                       in_use=users.profiles_in_use(server.cfg.users),
                       **_capabilities_catalogue())

    # ---- the audit trail ---------------------------------------------------
    @app.get("/api/audit")
    def api_audit():
        """Recent records, newest first. Filterable by action and by actor."""
        denied = guard.deny("audit.read")
        if denied:
            return denied
        try:
            limit = min(2000, max(1, int(request.args.get("limit", 200))))
        except ValueError:
            limit = 200
        rows = server.audit.tail(limit,
                                 action=request.args.get("action", ""),
                                 actor_id=request.args.get("actor", ""))
        return jsonify(ok=True, records=_audit_rows_for(rows),
                       audit=server.audit.stats())

    @app.get("/api/audit/verify")
    def api_audit_verify():
        """Walk the whole chain and report the first place it breaks.

        A real read of every file, not a cached answer: the question is whether
        what is ON DISK still matches itself, and anything this process
        remembers about what it wrote cannot answer that.
        """
        denied = guard.deny("audit.read")
        if denied:
            return denied
        return jsonify(ok=True, verify=server.audit.verify(),
                       audit=server.audit.stats())

    @app.get("/api/audit/export")
    def api_audit_export():
        """The whole trail as JSON Lines, for an inspection or an archive.

        Served with the chain intact and unredacted, which is the point of an
        export — a copy with fields removed cannot be verified, because the
        digests cover what was actually written. That is also why this needs
        audit.read AND every identifier: see the check below.
        """
        denied = guard.deny("audit.read")
        if denied:
            return denied
        who = guard.current()
        if who.phi_visible() < frozenset(users.PHI_FIELDS):
            return jsonify({
                "ok": False, "error": "not permitted",
                "forbidden": {"capability": "phi.all", "profile": who.name},
                "detail": "an export has to carry the records exactly as they were "
                          "written or the hash chain cannot be checked against it, so "
                          "it cannot be redacted. Read the trail in the dashboard "
                          "instead, or ask an administrator.",
            }), 403
        lines = []
        for record in server.audit.read_all():
            if "_unreadable" in record:
                # An export is evidence. A copy that is silently missing whatever
                # this file held — served with a 200, so it reads as the complete
                # trail — is worse than refusing: the reader has no way to tell.
                return jsonify({
                    "ok": False, "error": "audit trail incomplete",
                    "detail": f"{record['_file']} could not be read, so this export "
                              f"would be missing records without saying so: "
                              f"{record['_unreadable']}",
                }), 503
            if "_unparseable" in record:
                # The corrupt line IS the evidence: exported exactly as it sits
                # in the file, never as an empty object.
                lines.append(str(record.get("_raw") or record.get("_unparseable") or ""))
                continue
            lines.append(json.dumps({k: v for k, v in record.items()
                                     if not k.startswith("_")},
                                    sort_keys=True, separators=(",", ":"),
                                    default=str))
        body = "\n".join(lines) + ("\n" if lines else "")
        # A bulk disclosure of the unredacted trail is itself recorded, with
        # the head it ended at — which also anchors this copy inside the trail.
        server.audit.record(audit.EXPORTED, actor=who, target="audit trail",
                            source=request.remote_addr or "",
                            detail={"records": len(lines), "head": server.audit.head()})
        resp = app.response_class(body, mimetype="application/x-ndjson")
        resp.headers["Content-Disposition"] = 'attachment; filename="carino-dicom-audit.jsonl"'
        return resp

    def _audit_rows_for(rows: list) -> list:
        """Audit rows as this profile may see them.

        One field needs care. `target` is often a stored study's path, and the
        storage layout puts the PatientID in it (see dest_path in pacs/scp.py),
        so a profile that may not see patient IDs would read them here — through
        the one endpoint built to prove that access control works. The generic
        redactor cannot catch it, because the key is called "target" and means
        something different on every action.
        """
        who = guard.current()
        if who.sees("patient_id"):
            return rows
        out = []
        for row in rows:
            row = dict(row)
            if row.get("target"):
                row["target"] = users.REDACTED
            out.append(row)
        return out

    # Which audited action each mutating endpoint represents. Anything NOT
    # listed still gets recorded, under an action derived from its path — the
    # default is to record, so a new endpoint is auditable the day it is
    # written rather than the day somebody remembers to add it here. This table
    # only exists to give the common ones a stable, searchable name.
    _AUDIT_ACTIONS = {
        "/api/config":              audit.CONFIG_CHANGED,
        "/api/setup":               audit.CONFIG_CHANGED,
        "/api/auth/token":          audit.TOKEN_ROTATED,
        "/api/deid/secret":         audit.DEID_CHANGED,
        "/api/studies/send":        audit.STUDY_SENT,
        "/api/studies/delete":      audit.STUDY_DELETED,
        "/api/studies/delete-all":  audit.STUDY_DELETED,
        "/api/stuck/retry":         audit.STUDY_SENT,
        "/api/stuck/send":          audit.STUDY_SENT,
        "/api/stuck/discard":       audit.STUDY_DELETED,
        "/api/pending/approve":     audit.STUDY_SENT,
        "/api/pending/discard":     audit.STUDY_DELETED,
        "/api/ris/orders":          audit.ORDER_CHANGED,
        "/api/ris/orders/update":   audit.ORDER_CHANGED,
        "/api/ris/orders/cancel":   audit.ORDER_CHANGED,
        "/api/ris/orders/delete":   audit.ORDER_CHANGED,
        "/api/ris/orders/handed-over": audit.ORDER_CHANGED,
        "/api/ris/orders/purge":    audit.ORDER_CHANGED,
        "/api/receiver":            audit.SERVICE_CHANGED,
        "/api/printer":             audit.SERVICE_CHANGED,
        "/api/ris":                 audit.SERVICE_CHANGED,
        "/api/mwl":                 audit.SERVICE_CHANGED,
        "/api/qr":                  audit.SERVICE_CHANGED,
        "/api/watcher":             audit.SERVICE_CHANGED,
        "/api/emergency":           audit.EMERGENCY_CHANGED,
        "/api/dev-peer":            audit.DEV_PEER_CHANGED,
        "/api/shutdown":            audit.SHUTDOWN,
        "/api/worklist/probe":      audit.WORKLIST_PROBED,
        "/api/profiles/save":       audit.PROFILE_CHANGED,
        "/api/profiles/delete":     audit.PROFILE_DELETED,
        "/api/profiles/seed":       audit.PROFILE_CREATED,
        "/api/profiles/listing":    audit.CONFIG_CHANGED,
        "/api/update-check":        audit.CONFIG_CHANGED,
    }

    # Handlers that write their own, more specific record when they succeed
    # (which profile, how many worklist items). A second generic row for the
    # same act read as two events; the generic one is kept for a refusal or a
    # failure, which those handlers do not record.
    _AUDIT_SELF = frozenset({"/api/worklist/probe", "/api/profiles/save",
                             "/api/profiles/delete", "/api/profiles/seed",
                             "/api/profiles/listing"})

    # Endpoints whose body is genuinely uninteresting and high-volume enough
    # that recording each one would bury the records that matter.
    _AUDIT_SKIP = frozenset({"/api/portcheck", "/api/echo", "/api/connections/check",
                             "/api/login", "/api/logout", "/api/routing/test"})

    # Body fields safe to record as the target of an action. Deliberately a
    # whitelist: an order POST body is nothing but demographics and a login body
    # carries a password, and an audit trail that copies request bodies
    # wholesale becomes the largest unredacted pile of PHI on the appliance.
    _TARGET_FIELDS = ("path", "id", "profile", "group", "action", "name")

    def _audit_target() -> str:
        try:
            body = request.get_json(silent=True)
        except Exception:
            body = None
        if not isinstance(body, dict):
            body = request.form if request.form else {}
        parts = []
        for field in _TARGET_FIELDS:
            try:
                value = body.get(field)
            except Exception:
                value = None
            if isinstance(value, (str, int)) and str(value):
                parts.append(f"{field}={value}")
        return " ".join(parts)[:300]

    def _record_dicomweb(path: str, resp) -> None:
        """DICOMweb is audited like the API: a refusal is recorded, a STOW that
        stored instances is a write by a named caller, and a read is recorded
        when audit.log_reads asks for it (PS3.15 A.5: instances accessed)."""
        method = request.method.upper()
        if method == "OPTIONS":
            return
        actor = guard.current()
        if resp.status_code in (401, 403):
            _audit_write(resp, audit.DENIED, actor=actor, target=path, outcome="denied",
                         source=request.remote_addr or "", method=method,
                         endpoint=path)
            return
        if method == "POST":
            _audit_write(resp, audit.STUDY_STORED, actor=actor, target=path,
                         outcome="ok" if resp.status_code in (200, 202) else "failed",
                         source=request.remote_addr or "", status=resp.status_code,
                         endpoint=path)
        elif method in ("GET", "HEAD") and 200 <= resp.status_code < 300:
            parts = path.split("/")
            target = parts[3] if len(parts) > 3 and parts[2] == "studies" else path
            _audit_write(resp, audit.STUDY_READ, actor=actor, target=target,
                         source=request.remote_addr or "", endpoint=path)

    @app.after_request
    def _security_headers(resp):
        """nosniff and frame protection on everything; never cache an API answer
        (they carry PHI, and the token endpoint hands out a secret)."""
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # GET endpoints that hand out instance bytes (see _record_to_audit).
    _AUDIT_READS = frozenset({"/api/studies/file", "/api/pending/preview"})

    # Refusals of a caller nobody has identified are recorded once per source
    # per window, not once per request. Each record is fsync'd and the trail
    # is never pruned, so recording every one let an anonymous client grow
    # the audit folder (the config folder, by default) until the disk was
    # full, and bury the records that matter under its own noise. The first
    # refusal from an address is still there, which is the trace worth
    # having; the rest repeat it.
    #
    # "Per source" alone is not a bound: one IPv6 host owns a whole /64 and
    # can send every request from a new address. So an IPv6 source counts
    # by its /64, and the whole table is also a budget: at most
    # _ANON_MAX_RECORDS anonymous refusals reach the trail in any window,
    # whatever addresses they come from. Past that they are dropped until
    # the oldest record ages out; the table is never emptied to make room,
    # which would have started every source's window over at once.
    _ANON_WINDOW = 60.0
    _ANON_MAX_RECORDS = 64
    _anon_noted: dict = {}
    _anon_lock = threading.Lock()

    def _anonymous_refusal(resp) -> bool:
        """Refused before anyone was identified: no credential (401), the
        login budget (429), a foreign Host (421), or the write-header and
        cross-origin gates that run ahead of any identity."""
        return resp.status_code in (401, 421, 429) or \
            bool(request.environ.get("carino.gate_refused"))

    def _anon_source(addr: str) -> str:
        """The key a refusal is counted under: an IPv4 address as it is, an
        IPv6 one by its /64 (what a single host or LAN is handed)."""
        import ipaddress
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return addr
        if ip.version == 6:
            if ip.ipv4_mapped is not None:
                return str(ip.ipv4_mapped)
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
        return str(ip)

    def _anon_record_due(source: str) -> bool:
        now = time.monotonic()
        key = _anon_source(source)
        with _anon_lock:
            last = _anon_noted.get(key)
            if last is not None and now - last < _ANON_WINDOW:
                return False
            if len(_anon_noted) >= _ANON_MAX_RECORDS:
                for k in [k for k, t in _anon_noted.items() if now - t >= _ANON_WINDOW]:
                    _anon_noted.pop(k, None)
                if len(_anon_noted) >= _ANON_MAX_RECORDS:
                    return False        # this window's budget is spent
            _anon_noted[key] = now
            return True

    def _audit_write(resp, action, **fields) -> None:
        """server.audit.record, with the anonymous-refusal throttle applied at
        the point a record would actually be written."""
        if _anonymous_refusal(resp) and not _anon_record_due(request.remote_addr or ""):
            return
        server.audit.record(action, **fields)

    # The path is the caller's own text. A route that exists is short; an
    # unknown one is whatever was typed, up to the request line's limit.
    _AUDIT_PATH_MAX = 200

    @app.after_request
    def _record_to_audit(resp):
        """Record every mutating API call, with its outcome.

        In after_request so the record carries what actually HAPPENED. A
        decorator on the way in would have to guess, and an audit trail that
        says a study was deleted when the delete returned 400 is worse than no
        trail — it is a trail that lies in the direction of alarming people.

        Refusals are recorded too, and that is not padding: "who kept trying to
        reach the thing they are not allowed to reach" is one of the few
        questions an audit trail is uniquely able to answer.
        """
        try:
            path = request.path[:_AUDIT_PATH_MAX]
            if path == "/dicom-web" or path.startswith("/dicom-web/"):
                _record_dicomweb(path, resp)
                return resp
            if not path.startswith("/api/"):
                return resp
            method = request.method.upper()
            if method in ("GET", "HEAD") and path in _AUDIT_READS \
                    and 200 <= resp.status_code < 300:
                # The raw hand-outs (DICOM bytes, a pending report): recorded as
                # instance access when audit.log_reads is on (record() drops it
                # otherwise), the dashboard's half of what DICOMweb records.
                _audit_write(
                    resp, audit.STUDY_READ, actor=guard.current(),
                    target=str(request.args.get("id") or "") if path == "/api/pending/preview"
                    else (str(request.args.get("name") or "") or "study file"),
                    source=request.remote_addr or "", endpoint=path)
                return resp
            if path in _AUDIT_SKIP or method in ("GET", "HEAD", "OPTIONS"):
                # A 403 on a read is still worth a record — it is the only
                # trace that somebody went looking.
                if not (resp.status_code == 403 and method in ("GET", "POST")):
                    return resp
                _audit_write(
                    resp, audit.DENIED, actor=guard.current(), target=path,
                    outcome="denied", source=request.remote_addr or "",
                    method=method)
                return resp
            # An unknown route gets a fixed action: the caller's path is the
            # endpoint field, not a new kind of event in the trail.
            action = _AUDIT_ACTIONS.get(path) or (
                "api.unknown" if request.url_rule is None
                else "api" + path[4:].replace("/", "."))
            outcome = ("ok" if 200 <= resp.status_code < 300 else
                       "denied" if resp.status_code in (401, 403) else "failed")
            if outcome == "ok" and path in _AUDIT_SELF:
                return resp
            _audit_write(
                resp,
                action if outcome != "denied" else audit.DENIED,
                actor=guard.current(),
                target=_audit_target() or path,
                outcome=outcome,
                source=request.remote_addr or "",
                # What a config Save changed, set by the handler that worked it
                # out; absent (and not recorded) everywhere else.
                detail=request.environ.get("carino.audit_detail"),
                status=resp.status_code,
                endpoint=path,
            )
        except Exception:
            # Never let recording break the response it is recording. The
            # failure is visible through audit.stats()["broken"] instead.
            pass
        return resp

    return app
