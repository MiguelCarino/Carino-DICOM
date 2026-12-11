# Carino DICOM

A **DICOM gateway and continuity appliance**: one box, in one department, that
keeps imaging moving when something upstream breaks, and that talks to the
equipment nothing else will.

It receives and forwards studies, captures modalities that can only *print*,
serves a worklist, takes HL7 orders and matches them to the studies that come
back, answers Query/Retrieve and DICOMweb, and takes over when the primary PACS
goes down. You configure it with one JSON file and a local dashboard. It is meant
for a technologist or an IT generalist, not a PACS engineer.

**[dicom.carino.systems](https://dicom.carino.systems)** · [Manual](https://dicom.carino.systems/manual/)

![The dashboard's Home: counters, This machine and Destinations, then a small card per service with Start and Stop](docs/manual/img/en/services.webp)

> **Not a medical device, and not for primary diagnosis.** Read
> [Regulatory and safety](#regulatory-and-safety) before deploying it anywhere
> near patients.

## Who this is for

- **A modality that can only print.** Carino pretends to be the laser imager,
  captures the film, and turns it into a PDF or a Secondary Capture object that
  you identify and forward like any other study.
- **A department typing accessions by hand.** Carino takes HL7 orders, or lets
  you key them in by hand, serves them to the modality as a worklist, and
  matches the study back to its order when it arrives.
- **The primary PACS just went down.** Carino notices, offers to take over the
  worklist so scanning can continue, holds every study received during the
  outage, and sends them on once the primary is back.

**When to use something else:** [Orthanc](https://www.orthanc-server.com/) and
[dcm4chee](https://www.dcm4che.org/) are mature, free and better supported. Use
one of them if you need a long-term archive, LDAP/SSO, a plugin ecosystem, a
viewer, certification or a support contract. The two approaches work together:
Carino usually sits in front of Orthanc or dcm4chee as the gateway, and the
archive stays the archive.

## Quick start

### Docker

```bash
git clone https://github.com/MiguelCarino/Carino-DICOM.git
cd Carino-DICOM
mkdir -p data
echo "PACS_UID=$(id -u)" >> .env
echo "PACS_GID=$(id -g)" >> .env
docker compose up -d --build
docker compose logs -f pacs        # the dashboard token is printed once, on first boot
```

Open <http://127.0.0.1:8042/> and paste the token. By default everything is on
loopback, so nothing is published to your network. Set `PACS_BIND` so modalities
can reach the DICOM port, and `PACS_SERVICES` to choose which listeners start.
The comments in `docker-compose.yml` explain each setting.

### Podman (Fedora, RHEL, Rocky)

```bash
mkdir -p ~/CarinoDICOM
podman build --format docker -t carino-dicom:local .
install -Dm644 packaging/podman/carino-dicom.container \
        ~/.config/containers/systemd/carino-dicom.container
systemctl --user daemon-reload
systemctl --user start carino-dicom
journalctl --user -u carino-dicom -f     # the token prints on first boot
```

This sets it up as a rootless Quadlet unit, managed by systemd like any other
service. See [`packaging/README.md`](packaging/README.md#linux-podman-rootless).

### From source

```bash
./setup.sh          # creates .venv and installs dependencies (Windows: .\setup.ps1)
./run.sh init       # writes ~/CarinoDICOM/config.json
./run.sh serve      # dashboard at http://127.0.0.1:8042
```

Requires **Python 3.10+** (see [Dependencies per platform](#dependencies-per-platform)). A fresh
install starts with no listeners on. The dashboard asks which services this
machine should run, and no DICOM port opens until you choose.

### Prove it works

You don't need a modality to test it. `pynetdicom` comes with the client tools,
and `pydicom` comes with a sample CT image:

```bash
./run.sh receive --port 11112                                  # or tick Receiver in the dashboard
python3 -m pynetdicom echoscu 127.0.0.1 11112 -v               # is it alive?
DCM=$(python3 -c "from pydicom.data import get_testdata_file; print(get_testdata_file('CT_small.dcm'))")
python3 -m pynetdicom storescu 127.0.0.1 11112 "$DCM" -v       # Status: 0x0000 - Success
```

The study appears in the dashboard right away, and on disk under
`~/CarinoDICOM/received/<patient>/<study>/<series>/`.

To check that a modality would catch an order, turn on the Modality Worklist, add
the modality under **Settings → Equipment** (e.g. AE `US_ROOM1`, modality
`US`), key in an order for it under **Orders**, then ask as that modality would:

```bash
python3 -m pynetdicom findscu 127.0.0.1 11114 -W -aet US_ROOM1 -aec CARINOMWL -v \
  -k PatientName -k PatientID -k AccessionNumber -k StudyInstanceUID \
  -k "ScheduledProcedureStepSequence[0].Modality=US" \
  -k "ScheduledProcedureStepSequence[0].ScheduledStationAETitle=US_ROOM1"
```

Each `Pending` response is one order the modality would see. Change `Modality` to
`CT`, or the station to another AE, and the order should drop out; a blank value
matches everything. An order with no station shows on every modality. If the order
is missing, check the station AE spelling, the worklist's allowed AE titles, and
that the modality uses port 11114 (11112 only takes images).

## Dependencies per platform

The server is pure Python: every package in [requirements.txt](requirements.txt) has
binary wheels, so nothing is compiled. The desktop app is Electron 31 around a
PyInstaller-frozen copy of the engine, built one OS and one architecture per machine
(a frozen Python cannot be cross-built); steps in [BUILDING.md](BUILDING.md).

| | Run the server | Build the desktop installers | Run the desktop app |
|---|---|---|---|
| **Linux** | Python 3.10–3.15 with venv (`./setup.sh`); or podman (or Docker) and nothing else | Python 3.10–3.13 (pyjpegls has no 3.14 wheels; releases freeze with 3.12), PyInstaller, Node 20+, `rpmbuild` for the `.rpm`. x64 is built on Forgejo (Debian bookworm, glibc 2.36); arm64 natively on GitHub's `ubuntu-24.04-arm` | nothing (Python is inside); the AppImage needs FUSE 2, or `--appimage-extract-and-run` |
| **macOS** | Python 3.10+ (`./setup.sh`) | Apple's command line tools, Python 3.10–3.13, Node 20+. Apple silicon is built on Forgejo's Mac runner; Intel natively on GitHub's `macos-15-intel` (PyInstaller needs an Intel Python) | nothing |
| **Windows** | Python 3.10+ (`.\setup.ps1`) | built natively on GitHub's `windows-2025`, not cross-built: Python 3.12, Node 20+ | nothing |

```bash
# Fedora (on an Atomic desktop, inside a toolbox). Its python3 is 3.14: freeze with 3.12
sudo dnf install python3 python3-pip python3.12 nodejs nodejs-npm rpm-build libxcrypt-compat dpkg fakeroot fuse-libs
PYTHON=python3.12 ./setup.sh
# Debian / Ubuntu (libfuse2t64 in place of libfuse2 on Debian 13 and Ubuntu 24.04+)
sudo apt install python3 python3-venv python3-pip nodejs npm rpm fakeroot libfuse2
# the container instead of Python: podman (or Docker)
sudo dnf install podman        # Debian / Ubuntu: sudo apt install podman
```

`rpm-build` and `libxcrypt-compat` make the `.rpm`, `dpkg` and `fakeroot` the `.deb`;
the server alone needs only Python.

On a Mac, with Homebrew only:

```bash
xcode-select --install          # Apple's compiler and linker
brew install python@3.12 node
PYTHON=python3.12 ./setup.sh
```

On Windows:

```powershell
winget install --id Python.Python.3.12 -e
winget install --id OpenJS.NodeJS.22 -e     # only to build the desktop app
.\setup.ps1
```

## What it does

Every service that opens a port is **off by default**. Each one can run from the
dashboard or from the command line without the dashboard.

| Service | Default port | Default AE | Config section |
|---|---|---|---|
| Dashboard + DICOMweb | 8042 (loopback) | — | `web`, `dicomweb` |
| Storage SCP (C-STORE / C-ECHO) | 11112 | `CARINODICOM` | `scp` |
| Virtual print receiver | 11113 | `CARINOPRINT` | `print` |
| Modality Worklist SCP | 11114 | `CARINOMWL` | `mwl` |
| Query/Retrieve SCP | 11115 | `CARINOQR` | `qr` |
| Emergency RIS (HL7 over MLLP) | 2575 | — | `ris` |
| Auto-send (outbound, no listener) | — | `CARINOSCU` | `scu` |

- **Receive and store:** accepts every storage class and transfer syntax and
  stores objects **as received**; the stored file is never transcoded. It filters by
  calling AE, and stops accepting new images when free disk space drops below
  `scp.min_free_gb`.
- **Forward, with rules:** watches a folder and sends each stable file to its
  destinations. Delivery is tracked per destination, failures retry with
  backoff, and progress survives a restart. A destination can opt in to
  `compress_lossless`, which sends uncompressed instances as JPEG-LS (or JPEG
  2000) Lossless when the node accepts it, for branches on a slow uplink.
  Routing rules match on modality, AE, station, patient ID or description. If
  no rule applies, the study goes to **every** destination, because a study
  must never end up going nowhere. *Explain route* shows which rule a study
  would hit.
- **De-identify on forward:** `basic` (PS3.15 Annex E) or `strict`. Only the copy
  that leaves is changed; the stored original is never rewritten. Pseudonyms are
  HMAC-derived, so set `deid.secret`. **Text burned into the pixels is not
  removed**, so someone still has to look at the images.
- **Query/Retrieve and DICOMweb:** C-FIND/C-MOVE/C-GET and QIDO/WADO/STOW, both
  answered from one SQLite index. A retrieve reports missing files as failed
  sub-operations rather than under-counting. Rendering requests get a `406`
  instead of an approximation.
- **Lossless-only transcoding on the way out:** a destination, C-MOVE target or
  C-GET requestor that takes only uncompressed gets an in-memory decompressed
  copy (same SOP Instance UID, logged as sent decompressed), and WADO-RS honours
  `transfer-syntax=` by decompressing or by re-encoding as RLE, JPEG-LS or JPEG
  2000 Lossless. Nothing is ever encoded lossy; a decompressed lossy image keeps
  its Lossy Image Compression flag. `pacs transcode --list` shows which codecs
  this install has.
- **Virtual print receiver:** captures films from print-only modalities as a PDF
  or Secondary Capture. A film carries no structured identity, so it waits in
  **Pending** for an operator to identify it and is never forwarded
  automatically. *Send a test print* checks the whole path.
- **Emergency RIS and worklist:** receives HL7 `ORM^O01` orders or lets you key
  them in, serves them as a Modality Worklist, and closes each order when its
  study arrives. Images are sent whether or not a matching order exists. The
  **worklist probe** asks the real RIS what a modality would ask, which helps
  find why a scanner sees an empty list.
- **Eye photos for an order:** an order for OP (Ophthalmic Photography) offers
  *Add eye photos*. The bundled editor opens on that order, makes OP images from
  the camera's JPEGs or PNGs with the eye marked on each, and sends them back.
  They are filed as the order's study and the order closes. A photo for another
  patient, study or accession is refused, and then none of them is filed.
- **Connection doctor:** *Log → Troubleshooting* lists recent DICOM connections
  in both directions and says in one sentence why one failed and what to change,
  on which machine — a closed port, swapped AE titles, an AE missing from an
  allowed list, images sent to the worklist port, a transfer syntax the other
  side refuses. *What it accepts* on a destination asks it about every kind of
  image stored here before a real study fails on one.
- **Emergency failover:** checks the primary PACS with C-ECHO. If it stays down,
  Carino offers to start the local worklist, holds incoming studies, and
  back-fills the primary once it answers. You choose who may activate failover
  and who gets told about it, with optional webhook and e-mail alerts.
- **People, permissions and audit:** profiles are optional. Each profile has its
  own permissions, checked by the server, and you choose per field which patient
  details it may see. The audit trail is append-only and hash-chained.
- **Non-DICOM ingest:** PDFs and images found next to a study become real
  Encapsulated PDF or Secondary Capture objects. Their identity is copied from
  the study, never guessed.
- **Bundled tag editor:** the offline [Carino DICOM Editor](https://dcm.carino.systems)
  is served at `/editor/`. It edits tags only and is not a diagnostic viewer.

![Studies → Stuck: one destination held for de-identification, another retrying with backoff](docs/manual/img/en/stuck.webp)

### Held, not sent

This is the one exception to "never goes nowhere". A rule may require
de-identification for a destination when the scrub can't be done. When that
happens, Carino does not send that destination an identified copy. The
destination is **held** instead:

| `hold_cause` | What is wrong | What to do |
| --- | --- | --- |
| `profile-off` | A rule asks for de-identification but `deid.profile` is `off`. | Turn the profile on, **or** remove `deidentify` from the rule. |
| `no-deidentifier` | The profile is on, but no de-identifier could be built from the settings. | Fix the de-identification settings. The send channel in the log names the error. |

The study stays in the outgoing folder and every other destination still gets
it. The hold appears in the log, under ⚠ **Stuck**, and in *Explain route*.
Nothing releases a hold automatically. Turning the profile *off* does not
release a `no-deidentifier` hold.

![Settings → Rules: rules read top to bottom, each with its destinations](docs/manual/img/en/routing.webp)

## Maturity

| Area | Status |
|---|---|
| Storage SCP, auto-send | Original core, the most exercised code |
| Virtual print receiver | End-to-end tests against real print SCUs |
| De-identification | Well covered; pixel data out of scope |
| Index, routing, auth, DICOMweb, Query/Retrieve | Newer, each with its own suite |
| Failover monitor | Two suites: who may answer a failover, and the worklist hand-over |
| HL7 listener, Modality Worklist | Automated suites for order handling (through the listener's message handler, not yet over a live MLLP socket) and for the worklist (real C-FIND against the real SCP). Still the thinnest coverage, and not tried against a real RIS |
| Desktop tray app | Runs; installers unsigned unless you add signing secrets |

**Nothing here has been validated against clinical equipment.** It is developed
against `pynetdicom` tools and synthetic studies. If it works with your modality,
or fails with it, please open an issue.

## Regulatory and safety

- **Not a medical device** (no CE mark or FDA clearance), and **not for primary
  diagnosis**. Whoever deploys it is responsible for validating it.
- **No encryption at rest in the application.** Studies, the index, orders,
  captured prints and `config.json` (tokens, `deid.secret`, password hashes) are
  plain files. Put the data directory on an encrypted volume and restrict access
  to it: [docs/ENCRYPTION-AT-REST.md](docs/ENCRYPTION-AT-REST.md) is the
  step-by-step for LUKS, BitLocker and FileVault, including who holds the
  recovery keys. [SECURITY.md](SECURITY.md#why-encryption-at-rest-is-deferred)
  explains why it is done there and not in the application.
- **Profiles are off until you turn them on.** Until then, one shared token can
  do everything.
- **The audit trail can be truncated** from the end, and someone with write
  access can rewrite it. Anchor the chain head somewhere else if that matters.
- **No LDAP/AD/SSO.** Accounts live on the appliance.
- **Burned-in patient data is not removed** by de-identification.
- **The HL7 listener has no authentication or encryption.** Bind it to a trusted
  network segment and set `ris.allowed_hosts`.
- **The dashboard is plain HTTP until you turn on HTTPS.** Anything reachable
  from other machines should use one of the two options under
  [Security](#security): built-in HTTPS, or the shipped reverse-proxy configs.

Throughout the design, **a visible failure is better than an image that silently
never arrives.** The AGPL warranty disclaimer is meant literally.

## Security

Full details and private disclosure: **[SECURITY.md](SECURITY.md)**.

> **The dashboard is loopback-only unless you set a token. It refuses to start
> otherwise.**

When `web.host` is not `127.0.0.1` and `web.auth_token` is empty, the server
stops at startup with an error, and the dashboard won't save that combination
either. The container generates a token on first boot. Failed sign-ins are
rate-limited, state-changing calls need an `X-Carino` header, the config file is
written `0600`, and every DICOM listener supports TLS (including mutual TLS)
and AE/host allow-lists.

**HTTPS for the dashboard and DICOMweb.** Two ways, pick one:

- **Built in.** `web.tls`, `web.tls_cert` and `web.tls_key`. TLS 1.2 or newer,
  forward-secret ciphers only. Without a certificate from your own CA, make a
  self-signed one:

  ```bash
  ./run.sh tls-cert --lan --name pacs.radiology.local --enable
  ```

  It writes `tls/web-cert.pem` and `tls/web-key.pem` (the key mode `0600`)
  beside the config, covers `localhost`, `127.0.0.1` and the names you give, and prints the
  SHA-256 fingerprint. Compare that with the browser before you trust it. A
  certificate or key that is missing, unreadable or mismatched stops the
  dashboard with a message naming the file; it never falls back to plain HTTP.
- **Behind a reverse proxy.** [deploy/caddy/Caddyfile](deploy/caddy/Caddyfile)
  and [deploy/nginx/carino-dicom.conf](deploy/nginx/carino-dicom.conf) terminate
  TLS, send HSTS, allow 1 GiB STOW-RS uploads and long timeouts. Keep
  `web.host` at `127.0.0.1`, set `web.behind_proxy` to `true`, and **set
  `web.auth_token`**: behind a proxy the engine is on loopback and cannot tell
  that it is reachable from the network. Both files were run against a live
  engine (QIDO-RS, STOW-RS of a 30 MB instance, TLS 1.1 refused).

Plain HTTP on `127.0.0.1` keeps working as before. A dashboard with a token,
served over plain HTTP on a non-loopback address, logs a warning at every start.
While getting in needs no secret, the dashboard answers only to a loopback `Host`
(or a name in `web.allowed_hosts`), which is what stops a DNS-rebinding web page
from driving it. "No secret" is no token and no profiles, or, on a loopback bind,
any enabled profile without a password, token or not. A proxied install
(`web.behind_proxy`) is treated as reachable from the network instead: the check
steps aside once a token or profiles are in force, and an open profile there may
only read, as on a LAN bind.

## No telemetry

**The engine collects and sends nothing.** It has no analytics, no crash
reporting and no runtime CDN, and every font and script is vendored. The only
outbound connections are the DICOM and HL7 peers you configure.

The one exception is an **opt-in version check**, off until you turn it on. An
administrator can enable it from the button beside the version on Home, or
in Settings → This host → Integrations (`web.update_check`); the desktop app asks once on
first run. When it is on, the server asks GitHub once a day for the latest
release number: one plain HTTPS GET with a User-Agent and nothing else. Home
then shows whether this version is current, with an **Update** button that opens
[dicom.carino.systems](https://dicom.carino.systems). Nothing is downloaded or
installed. Any other outbound call would be treated as a vulnerability.

## Licence

**AGPL-3.0-or-later**: see [LICENSE](LICENSE). Copyright © 2026 Miguel Carino.
Because it is a network server, AGPL §13 applies: if you run a modified version
as a service, you must offer its users the source.

Third-party files keep their own terms:

| Path | What it is | Licence | Notice |
| --- | --- | --- | --- |
| [`pacs/web/editor/fonts/`](pacs/web/editor/fonts/) | IBM Plex Sans/Mono, Red Hat Display/Text | SIL OFL 1.1 | [`OFL.txt`](pacs/web/editor/fonts/OFL.txt) + per-family texts |
| [`pacs/web/editor/vendor/`](pacs/web/editor/vendor/) | `dcmjs`, `lossless-min.js`, OpenJPEG and CharLS WASM decoders | MIT / BSD, per package | `LICENSE-*.txt` in that directory |
| [`pacs/web/editor/carino-html2canvas.js`](pacs/web/editor/carino-html2canvas.js) | html2canvas 1.4.1, which draws the editor's PDF reports | MIT | [`LICENSE-html2canvas.txt`](pacs/web/editor/vendor/LICENSE-html2canvas.txt) |
| [`pacs/web/editor/vendor/tesseract/`](pacs/web/editor/vendor/tesseract/) | Tesseract.js 7.0.0 OCR engine and the tessdata_fast English model, for Find burned-in text | Apache-2.0, with BSD / MIT / zlib / IJG / libpng libraries compiled in | `LICENSE-*.txt` in that directory; [`vendor/README.md`](pacs/web/editor/vendor/README.md) lists each |

The Python dependencies are installed from PyPI (`requirements.txt`) and are not
included in this repository. A frozen bundle that includes them must also include
their licence notices:

| Package | Used for | Licence |
| --- | --- | --- |
| `pydicom`, `pynetdicom` | DICOM files and networking | MIT |
| `flask` (with `werkzeug`, `jinja2`, `click`, `itsdangerous`, `markupsafe`) | the dashboard | BSD-3-Clause |
| `blinker` (Flask's signals) | the dashboard | MIT |
| `pillow` | rendering, print films, 8-bit JPEG decode | MIT-CMU |
| `psutil` | disk and network readings | BSD-3-Clause |
| `cryptography` | `pacs tls-cert` | Apache-2.0 OR BSD-3-Clause |
| `cffi`, `pycparser` (cryptography's) | `pacs tls-cert` | MIT-0, BSD-3-Clause |
| `numpy` | pixel arrays for transcoding | BSD-3-Clause (with 0BSD, MIT, Zlib, CC0-1.0 parts) |
| `pylibjpeg` | codec plugin layer | MIT |
| `pylibjpeg-openjpeg` | JPEG 2000 / HTJ2K decode, JPEG 2000 Lossless encode | MIT; bundles OpenJPEG, BSD-2-Clause |
| `pylibjpeg-rle` | RLE Lossless | MIT |
| `pyjpegls` | JPEG-LS Lossless encode and decode | MIT; bundles CharLS, BSD-3-Clause |
| `pylibjpeg-libjpeg` | JPEG Lossless, 12-bit JPEG Extended and JPEG-LS decode | GPL-3.0; bundles libjpeg (Thomas Richter), GPL-3.0 |

`pylibjpeg-libjpeg` is the one copyleft dependency. GPL-3.0 code may be combined
with this AGPL-3.0 work (AGPL-3.0 §13), and the combination is distributed under
the AGPL. A relicensed build (see below) has to leave it out; the engine then
reports JPEG Lossless as not decodable and sends it as stored.

> A future **2.0.0** may relicense to MPL-2.0. Contributions are accepted on that
> understanding.

## Configuration

One JSON file drives everything. `pacs init` creates it from
[config.example.json](config.example.json), and
[CONFIGURATION.md](CONFIGURATION.md) documents every key. Data lives in
**`~/CarinoDICOM/`** (`/data` under Docker). Installs made before the rename keep
using `~/CarinoPACS/`. Changes made in the dashboard are written back to the
file, and invalid combinations are refused at save time with an explanation.

## CLI

```bash
./run.sh serve [--receive] [--watch] [--print] [--ris] [--mwl] [--qr] [--host H] [--port P]
./run.sh receive [--port 11112] [--aet CARINODICOM] [--out ./received]
./run.sh send [--watch-dir ./outgoing]
./run.sh print | ris | mwl | qr     # each listener on its own
./run.sh echo --host 10.0.0.5 --port 104 --aet REMOTEPACS [--tls]
./run.sh init [--token]             # create the config and folders; --token generates the API token
./run.sh tls-cert [--name H] [--lan] [--enable]   # self-signed HTTPS certificate for the dashboard
```

`-c / --config <path>` is a global option and goes **before** the subcommand.
All commands shut down cleanly on Ctrl+C and SIGTERM. `serve --dev-peer` adds a
temporary loopback test archive for bench testing.

## Notes

- **Ports:** DICOM's port 104 needs root on Linux and macOS, so all defaults are
  above 1024. Under Docker, publish `104:11112` instead.
- **Firewall:** DICOM listeners bind `0.0.0.0`. Open only the ports you enabled,
  and only to the modality subnet. An empty `allowed_aets` accepts any AE title.
- **TLS** uses the same port as plain DICOM. Generate a certificate with
  `openssl req -x509 …` and configure it in the dashboard.
- **Back up the storage folders.** The index can be rebuilt; the images cannot.
- **Invalid UIDs are refused.** A C-STORE (or STOW-RS part) whose SOP Instance UID
  is missing or not a valid UID is refused (`0xC000`) instead of being filed under
  a shared name. Every instance is written to a temporary name, fsynced and
  renamed, so a failed re-send never damages the copy already stored.

## Documentation

| Document | What is in it |
|---|---|
| [The manual](https://dicom.carino.systems/manual/) | Deployment, recipes, troubleshooting, every service, in five languages. The appliance also serves it at `/manual/` |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Threads, ownership and failure paths |
| [CONFIGURATION.md](CONFIGURATION.md) | Every `config.json` key |
| [SECURITY.md](SECURITY.md) | Threat model and disclosure |
| [docs/ENCRYPTION-AT-REST.md](docs/ENCRYPTION-AT-REST.md) | Encrypting the volume that holds the studies, and who keeps the keys |
| [deploy/](deploy/) | Reverse-proxy configs (Caddy, nginx) for HTTPS in front of the dashboard |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, conventions, tests |
| [packaging/README.md](packaging/README.md) | systemd / Podman on a headless box |
| [BUILDING.md](BUILDING.md) | Desktop app, installers, signing |
| [CHANGELOG.md](CHANGELOG.md) | What changed, and when |

Part of the [carino.systems](https://carino.systems/) workshop.
