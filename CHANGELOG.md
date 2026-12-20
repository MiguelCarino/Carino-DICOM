# Changelog

All notable changes to Carino DICOM. Versions follow [Semantic Versioning](https://semver.org/).
Licensed under **AGPL-3.0-or-later** (see [LICENSE](LICENSE)).

## [Unreleased]

### Changed
- **The manual's screenshots are retaken for 1.4.0**, in all five languages: the sidebar
  without outlines and with its pin buttons, Settings → *Language and size*, version 1.4.0.
  The descriptions of the This host figure name the renamed tab.

## [1.4.0] — 2026-12-20

### Security
- **DICOM-TLS takes the same cipher suites as the dashboard.** Every DICOM listener and
  every outbound association now offers and accepts, at TLS 1.2, only ECDHE/DHE suites
  with AES-GCM or ChaCha20-Poly1305, as PS3.15 B.13 (Modified BCP 195) asks. Before this
  change they used OpenSSL's default list, which still included six CBC suites; only the
  dashboard was restricted. TLS 1.3 is unchanged. **A peer that can offer only CBC suites
  now fails the handshake**, and Activity → Connections reports it as a failed TLS
  handshake (`pacs/tlsutil.py` `AEAD_CIPHERS`).
- **pydicom 3.0.2 is the floor.** `requirements.txt` asked for `pydicom>=3.0`, which a
  resolver could satisfy with 3.0.0 or 3.0.1; 3.0.2 carries a path-traversal fix in the
  File-set (DICOMDIR) code, CVE-2026-32711. This engine does not read File-sets, so the
  change is a precaution.
- **A different object under a stored SOP Instance UID no longer replaces the stored one.**
  C-STORE and STOW-RS compare a resend with the stored copy on its data set (not the File
  Meta group). An identical resend leaves the file untouched. A different one is kept
  apart: by default the stored copy stays and the incoming one goes to the new
  `scp.quarantine_dir` (`./quarantine`, never indexed, retrieved or forwarded), with an
  error in the log and an `instance.conflict` audit record holding both SHA-256 digests.
  `scp.on_conflict: replace` keeps the old behaviour of storing the newcomer, but the
  previous copy goes to the quarantine instead of being lost. This closes the "retrieve,
  plant a payload, store back under the same UIDs" attack. Before this change a
  different object with the same PatientID overwrote the stored copy with nothing logged
  (`pacs/scp.py` `file_instance`).
- **Preambles are zeroed.** Every file written gets the 128 zero bytes PS3.10
  recommends, and WADO-RS and the dashboard download zero a non-zero preamble on the way
  out. Before this change a STOW-RS part kept whatever preamble it was posted with, so a
  DICOM/executable polyglot (CVE-2019-11687) was stored and handed back out intact
  (`pacs/dicomfs.py`).

### Added
- **A Size choice in Settings.** The Language tab is now *Language and size*, and under the
  language a row of sizes, 80% to 200%, draws the whole dashboard larger or smaller, for a large
  or far-away screen. Kept in the browser, like the language. Above 100% it never leaves the page
  less than 1000px of layout width (the breakpoints see the real window), so a window too narrow
  for the size chosen gets the largest that fits, and the tab says so.
- **Pin a second panel beside the one in use.** Each sidebar row (all but Dev peer) has a pin
  button at its right end, shown on hover and gold while that panel is pinned; the same button
  sits in each panel's header. The pinned panel stays on the right with its own tabs and lists,
  and refreshes by itself: a technician keeps Orders up while in Studies, IT keeps the Log up
  while in Settings. A divider (drag or arrow keys) sets its width, and Swap trades the two sides.
  Under 1000px it is a bar under the panel in use that opens as a sheet. One pin at a time,
  kept per person in the browser (`localStorage`), and dropped while the person may not open it.
  Browser test: `pacs/web/tests/pin-beside.e2e.mjs`.
- **Orders typed during an outage are handed back to the RIS.** An order typed while the
  emergency is on is marked `outage` (the RIS was down and never heard of it). Once the
  emergency is over, the Orders panel lists them, with *Copy the list* (a table to paste into
  the RIS or a spreadsheet) and *Entered in the RIS*, which records it per order
  (`handed_over`, `POST /api/ris/orders/handed-over`, `orders.write`). Each row carries
  *outage · not in the RIS* until then (`pacs/ris.py` `hand_over`).
- **A browser test of a whole emergency shift** (`pacs/web/tests/emergency-shift.e2e.mjs`): the
  primary goes down, the prompt is answered, orders are typed, a stand-in CT console pulls the
  worklist and sends its study back, the primary returns and gets the held images, Resume
  normal, and the outage orders are handed over. `SHOTS=<dir>` saves screenshots of each step.
- **An order can carry the patient's age and the reason for the exam.** Two optional order
  fields, `patient_age` and `indication`, are accepted by `POST /api/ris/orders` and
  `/api/ris/orders/update` and offered under More details in the order form. The worklist
  serves them as Patient's Age (0010,1010) and Reason for the Requested Procedure
  (0040,1002). Both are Type 3, so an order without them yields the same item, byte for
  byte, as before. The age is for a patient whose date of birth is not known: whole years
  (`65`) or a DICOM age (`018M`) go out as one AS value, and anything else is left out of
  the item rather than guessed (the form refuses it; the API stores it as sent). The
  reason is shortened to the 64 characters LO holds. Neither is a matching key, neither is
  read from HL7, and the capture and eye-photo paths do not copy them into the study. A
  profile is shown the age only if it may see the date of birth, and the reason only if it
  may see the study description (`pacs/ris.py` `ORDER_FIELDS`, `pacs/mwl.py`
  `build_worklist_item`, `pacs/users.py` `_ALIASES`).
- **Creating an order over REST can be made safe to repeat.** `POST /api/ris/orders`
  creates an order on every call, so a client whose answer was lost (a timeout, a dropped
  link) could not retry without risking a second open order for one exam, with a second
  Study Instance UID. It now takes an `Idempotency-Key` header: the first call creates the
  order, and a repeat with the same key and the same order answers 200 with that order as
  it stands now (`created: false`, `replayed: true`, header `Idempotency-Replayed: true`)
  and creates nothing. The same key with a different order is 409
  (`idempotency_key_reused`), a key whose order was since deleted is 410 (`order_gone`,
  so a late retry does not bring a deleted order back), and a malformed key is 400. Keys
  are kept for 7 days in `orders.json` and survive a restart. Without the header nothing
  changes, except that the answer now says `created: true`. The dashboard's order form
  sends a key per order typed, so pressing Queue again after a failed call no longer
  risks a duplicate. The whole order API and its repeat rules are in
  `docs/ris-emergency-design.md` (`pacs/ris.py` `OrderStore.add_once`, `pacs/server.py`
  `add_order`, `tests/test_order_idempotency.py`,
  `pacs/web/tests/order-queue-twice.e2e.mjs`).
- **Lossless compression on forward, per destination.** `destinations[].compress_lossless`
  (default `false`) proposes an instance stored uncompressed as JPEG-LS Lossless, then
  JPEG 2000 Lossless, ahead of its stored syntax, and sends an in-memory encode when the
  node accepts one. Same SOP Instance UID, every encode decoded and compared with the
  source pixels before it leaves, the stored file untouched, never lossy. A node that
  accepts neither, or an image the codec cannot hold, gets the stored syntax as before.
  The Send line says `sent compressed: … → JPEG-LS Lossless`. For branches forwarding to
  a central archive over a slow uplink, where JPEG-LS typically makes CT two to three
  times smaller (`pacs/scu.py` `c_store`, `pacs/transcode.py` `compress_syntaxes`). Set
  in `config.json`; the Destinations card keeps it on Save but has no column for it yet.
- **Change report, and a preview before every report, in the bundled editor** (re-synced to
  upstream `3a78a84`). Export ▸ Change report lists what a session did to each loaded file:
  the source file and the file a download writes (name, size, SHA-256, transfer syntax, SOP
  Instance UID, whether Pixel Data was rewritten), the actions taken in order, and every tag
  that differs, with a switch that hides the before-values that could name the patient.
  Every report (tag dump, Overview, Comparison, Change report) now opens in a preview laid
  out as the file will be, and downloads as PDF or as a self-contained HTML file. The
  reports are drawn by upstream's shared engine, so `editor/carino-pdf.js` and
  `editor/carino-html2canvas.js` arrive and `editor/vendor/html2canvas.min.js` goes; the
  library is the same html2canvas 1.4.1, still fetched only when a report is made and
  making no request of its own. The editor's own source files now carry the MPL-2.0 notice.
- **Lossless-only transfer-syntax transcoding on the way out.** The receiver still stores
  every object exactly as it arrived; what changes is sending and serving. A destination,
  C-MOVE target or C-GET requestor that accepts an instance's SOP class only uncompressed
  now gets an in-memory copy decompressed to Explicit (or Implicit) VR Little Endian, under
  the same SOP Instance UID, instead of a refusal. The sender proposes the stored syntax
  first and uncompressed beside it, and the stored syntax wins wherever it is accepted. The
  send result, the "Sent" log line and the connection journal say "sent decompressed".
  WADO-RS honours `transfer-syntax=` by decompressing or re-encoding as RLE, JPEG-LS or JPEG
  2000 Lossless, and serves frames of compressed instances as `application/octet-stream`.
  Nothing is ever encoded lossy, and a lossy image is never re-encoded into another lossy
  syntax. Every encode is verified pixel for pixel before it leaves. Colour is decoded to
  its stored values (YBR_FULL stays YBR_FULL), so a lossless image is never rounded through
  RGB under its original UID. A decompressed lossy image keeps Lossy Image Compression = `01`
  (PS3.3 C.7.6.1.1.5). Decoding is capped at 1 GiB of pixels, two conversions at a time.
  "What it accepts" now counts a syntax this install can decode as sent decompressed rather
  than refused. `pacs transcode IN OUT --to …` does the same to a file, and
  `pacs transcode --list` shows which codecs are installed (`pacs/transcode.py`).
  New dependencies:
  - numpy, pylibjpeg, pylibjpeg-openjpeg and pylibjpeg-rle.
  - pyjpegls, except on CPython 3.14, which has no wheel; JPEG-LS still decodes there.
  - pylibjpeg-libjpeg, for JPEG Lossless decode. It is GPL-3.0, which AGPL-3.0 §13 allows
    to be combined (see the README's licence table).

  A missing codec is reported, never an import error: those instances are sent and served
  as stored, as before.
- **HTJ2K and lossless Compress in the bundled editor** (re-synced to upstream's
  Unreleased). The editor now opens, displays, redacts and decompresses High-Throughput
  JPEG 2000 (`.201`, `.202`, `.203`) where it refused them, and a `.203` file is no longer
  taken for ordinary JPEG 2000. Its Image edits card gains **Compress**: JPEG-LS Lossless
  or JPEG 2000 Lossless, offered only for uncompressed or lossless sources, with every
  frame decoded back and compared with the original values before the file changes.
  `pacs/web/editor/vendor/` swaps the decode-only codec builds for the full ones
  (`openjpegwasm.*`, `charlswasm.*`, 117 KB and 72 KB more WebAssembly, still loaded only
  on demand) and moves codec-openjpeg to 1.3.6 (OpenJPEG 2.5.0 → 2.5.4). Nothing
  off-origin; `pacs/web.py` already serves `.wasm` as `application/wasm`.
- **A software bill of materials for every build** (`packaging/make_sbom.py`). SPDX 2.3,
  written from the environment being shipped rather than committed, because
  requirements.txt gives ranges. It lists every installed Python distribution reachable
  from requirements.txt with its version, declared licence and purl. It also lists the C
  libraries compiled into those wheels, with versions read from the libraries at run time
  where they report one: OpenJPEG, CharLS, libjpeg, libjpeg-turbo and Pillow's other
  codecs, OpenSSL. The bundled editor's own SBOM (`pacs/web/editor/sbom.spdx.json`,
  upstream's, with a SHA-1/SHA-256 per vendored file) is folded in. `tests/test_sbom.py`
  checks the result, including that every bundled file still matches its checksum.
- **Fleet layout in the bundled editor** (re-synced to upstream's page-type work). Its
  modules move from the header into a slice bar under the shared Carino navbar, and each
  module has its own link (`#overview`, `#edit`, `#extract`, `#create`); the existing
  `#sample=`, `#case=`, `#create=` and bridge links still work. The settings rail sits on
  the left, text uses the fleet type scale, and the editor loads the shared
  `carino-ui.css`/`carino-ui.js`, `carino-navbar.js` and `fonts/carino-fonts.css` (the old
  `fonts.css` is gone), all served from this engine, nothing off-origin. The worklist's
  eye-photo hand-off and PN round-trip are unchanged.
- **One place for files in and files out in the bundled editor** (re-synced to upstream
  `af9856d`). Load Files is the first card of the right column in Overview, Edit, Extract
  and Create; the save action is the yellow button at the right end of each top bar
  (Extract's buttons and Create DICOM move up there), and the repeated Open / Add buttons
  are gone. On a phone the language picker is hidden, the tabs share their row evenly,
  Edit's tag categories become one menu and Extract's buttons share a row with short
  labels. The Overview printout is titled "DICOM Study Report". The worklist's eye-photo
  hand-off is unchanged.
- **Activity → Worklist queries.** Every attribute each modality's worklist query asks
  for, per calling AE title — sequences as paths, filter or fill-in — and how the answer
  carried it: filled, sent empty, or not sent. Missing attributes are listed first, so a
  console showing a blank field points at the attribute to add. Only attribute names and
  counts are kept, never patient values (`pacs/mwlasks.py`, `<ris.store_dir>/mwl_asks.json`,
  0600, bounded, written at most once a minute unless something visible changed). A
  failure to record never costs a modality its worklist. `GET /api/worklist/asks`
  (config.read), `POST /api/worklist/asks/clear` (services.control).
- **Presentation states, compression and study checks in the bundled editor** (re-synced
  to upstream `a70720b`). The Overview viewer can show an image through a loaded grayscale
  or pseudo-colour presentation state (its per-frame window, rescale, `INVERSE` or palette),
  and **Save as colour series** writes what the PR draws as a new RGB Secondary Capture
  series of the same study, for viewers that ignore presentation states. Every transfer
  syntax is named and marked lossless or lossy, with warnings where viewers may show the
  same pixels differently, and a file or a whole study can be decompressed to Explicit VR
  Little Endian under the same SOP Instance UID (undoable). Compare gives a decoded-pixel
  verdict. The Conformance card flags a Series Number shared by two series, converted
  copies and their sources, palettes on grayscale images and PRs whose images are missing,
  and shows every finding in the reader's language; switching language redraws what was
  drawn at render time. The Edit toolbar's occasional tools move under one **Tools** menu.
  The editor page now carries its own Content-Security-Policy: no off-origin script,
  style, font or worker source, and no off-origin connection but upstream's release check
  (which never runs outside dcm.carino.systems) and a localhost PACS; `vendor/README.md`
  spells out what it does allow. `tests/fixtures/worklist-frame.js` is copied for the
  self-test's send-back case. No new third-party files. Upstream commits `4b09cfb`
  (compression, decompress, Compare verdict, Tools menu, CSP), `b284616` and `a70720b`;
  the upstream CHANGELOG covers only the last two.

### Changed
- **Wide and ultrawide screens get a wider dashboard.** It stayed a 1400px strip at any size;
  from a 1600px window it grows to 1800px, and to 2600px while a panel is pinned beside the one
  in use. The pinned panel's width is kept as a share of the space, not in pixels, so a width
  set on a laptop still fits an ultrawide.
- **The sidebar rows have no outline.** The row in use is its gold tint and text, a pinned one
  its gold pin; keyboard focus still draws a gold ring.
- **An order typed without an accession number gets one**, `EM-<date>-<number>`
  (`EM-20261220-001`), 15 characters, unique. Matching never needed it (the order's own Study
  UID decides), but the study goes on to the primary archive and the RIS, where an exam with no
  accession cannot be linked to anything. Orders from the RIS keep what the RIS sent. The form's
  hint and the receptionist's failover guidance said the accession matched the study and was to
  be typed into the modality; both now say what happens.
- **The order form asks for the patient first and the room up front.** Patient name, ID, room,
  exam type, description, time, then the accession; the room was under More details though it
  decides which console sees the order. Choosing a room fills the exam type with the room's
  code. After *Queue order* the form folds and the new row is marked, so the list is on screen.
- **The emergency banner says what to do.** In plain words, with *+ New order* for reception.
  *Resume normal* is the quiet button while the primary is still unreachable, and asks first:
  pressed then, it stopped holding images for the primary and the alarm came straight back.
  The notices after an answer are sentences ("Back to normal.") instead of "Emergency: resume".
- **Images held for the primary are not shown as a fault.** During the emergency the Studies
  count reads "→ n", *n images held for the primary*, instead of the amber "⚠ n stuck sends".
- **Order rows**: *Add PDF/image* is no longer the loudest button on every order (it is for
  rooms whose machines cannot send DICOM), *Delete* stands apart from *Cancel*, and the row's
  pills wrap instead of being cut off on a phone.
- **Sidebar count badges sit inside the button's edge**, so Studies and Orders keep the width of
  the other buttons instead of shrinking beside their counts.
- **More details spans the whole order form**, four fields to a row on a wide screen.
- **The log is fetched every 1.5 s only while someone can see it** (the Log tab, or Home's Recent
  activity), every 15 s otherwise, and not at all from a hidden browser tab. Opening either place,
  or coming back to the tab, fetches at once. The status poll is unchanged: it is what announces a
  new order (`pacs/web/js/06-logs.js`).
- **Home: This machine shows the first address and "+N"** on a PC with many network interfaces,
  instead of a line cut off mid-number; a click lists them all. The Destinations box no longer
  stretches to This machine's height (`pacs/web/js/04-services-overview.js`,
  `pacs/web/styles.css`).
- **On a phone the sidebar is one bar of icon buttons** with small labels (icons only under 420
  px), with count badges on the corners and who is signed in on the line below, instead of two
  columns of full-size rows that filled the first screen. Home's counts sit two to a row
  (`pacs/web/styles.css`).
- **Behind a reverse proxy, a profile without a password may only read,** as on a LAN bind:
  `web.behind_proxy` counts as reachable from the network. A Save with an open profile that can
  change anything is refused, and seeding the presets needs an Administrator password. In exchange
  the DNS-rebinding Host check steps aside once a token or profiles are in force, as on a LAN
  bind; a plain loopback install with an open profile keeps it, and `web.allowed_hosts` lists
  other names to accept (README, CONFIGURATION.md, `deploy/`).
- **The dashboard has five sections instead of six, and one level of tabs instead of three.**
  Overview and Services are now one **Home**: the counting tiles on top, then *This machine*
  (addresses, receiver, version, folders) and *Destinations*, open, then a small card per
  service with its status and Start/Stop, the ones in use first. The boxes that name a patient
  (last received, last transfer, last order) sit folded under *Recent activity*, so Home stays a
  safe landing screen. A card still shows its service's last problem, and opens to its details
  (the arrow or its name): what it does, where to point the other side, its counters, its
  self-test and a link to its settings. The browser remembers which cards are open. **Studies** is one row
  (Received, Outgoing, Sent / Archived, Pending, Stuck) instead of History with its own
  Received/Outgoing/Sent strip. **Configuration** is now **Settings**, with Destinations,
  Equipment (was Modalities), Rules (was Routing), People, This host (was the Settings tab) and
  Language.
  **Activity** is now **Log**, with Log, Audit and Troubleshooting (Connections, Worklist probes
  and Worklist queries, stacked). The log's eleven service chips are one drop-down.
- **One switch per service.** Start/Stop on Home is the on/off control; the "Run this service"
  boxes in This host, which did the same thing a second way, are no longer shown. Start, Stop and
  the card tests are hidden without `services.control`, as Home itself is ungated.
- **No emoji in the interface.** On a machine without an emoji font (a stock Fedora Atomic
  install, for one) every 📎, 📥 or 🗑 was an empty box. The sidebar has drawn line icons.
- Old links keep working: `#overview`, `#services`, `#configuration/...`, `#activity/...`,
  `#studies/history` and the absorbed panel ids open the screen that now holds them. Hints that
  named a place ("Configuration → Settings → Sending") name the new one, in the server's
  messages and in all four translations.
- **The language is chosen under Settings → Language.** The tab is open to every profile, so
  the Settings row is too (a profile with no configuration rights sees only that tab, and does
  not land there). The About window no longer has its own Language tab.
- **The gold C in the top bar switches the theme**: Gold & Black, or Colourful, a light theme
  with a blue accent that turns dark with the system. The choice is kept in the browser
  (Branding's `carino-theme.js` and `carino-theme.css`, as in the bundled editor).
- The desktop icons were rendered again from the current mark.
- **The bundled editor's share card** (re-synced to upstream `cc7abd2`). `index.html`
  names a 1200×630 `og.jpg` as its Open Graph / Twitter preview image, and the image is
  copied beside the page. Metadata only: the URL is upstream's absolute
  `https://dcm.carino.systems/og.jpg`, which link previewers read and no browser requests,
  so the editor served from this engine still makes no off-origin request.
- **"Modalities at this site" is a list with a filter.** Settings → Worklist and orders,
  and the setup chooser, used to show 79 pills, with most behind "Show all codes". Now
  there is a filter box (by code or name), an All / Ticked only switch, and one scrolling
  list: common rooms first, then the other codes, each row with its code in a column and
  its name beside it. The count line says "None ticked — every modality is allowed" when
  nothing is ticked, which is what an empty list means. "Untick all" clears the list.
  The saved value is unchanged (`ris.modalities`, in standard order).
- **The bundled editor's reports download as PDF files** (re-synced to upstream v1.2.0,
  `5cb03f9`). The tag dump, the Overview's report and the Comparison report no longer open the
  print dialog: they are laid out at A4, cut into pages between table rows and saved as
  `<file>_<report>.pdf`, in the editor's own fonts and in every script a patient name may use.
  Pages are pictures, so the PDF's text is not selectable. This adds
  `editor/vendor/html2canvas.min.js` (MIT, `LICENSE-html2canvas.txt`), fetched only when a
  report is made and making no request of its own, so the air-gapped guarantee holds. The
  editor's copy of `carino-lang.js` is level with the fleet's canonical one again (translated
  language-switcher tooltip).
- **De-identification removes (3004,007F) Dose Calculation Model Name**, the PS3.15 2026d
  row the editor's table gained. `pacs/deid.py`'s embedded table is regenerated from it
  and still 656 rows: the hand-added (0002,0013) Implementation Version Name row is gone
  from both, as it never acted on the dataset (the PACS already rewrites the file meta with
  its own identity). The editor now writes its own Implementation Class UID and Version
  Name into the file meta of every file it saves, so `tests/pn-roundtrip.e2e.mjs` compares
  an untouched save's dataset rather than the whole file, and checks that identity.

### Fixed
- **A `null` probe interval no longer stops the failover monitor.** Validation let
  `emergency.probe_interval_sec: null` through, and the monitor's sleep raised on it outside its
  error handling: the thread ended and nothing watched the primary while the dashboard said
  *Armed*. `null` (or any non-number) for the interval, the offline threshold or the recovery
  count now reads as the default (`pacs/emergency.py` `_setting`).
- **The failover docs describe what the monitor does.** CONFIGURATION.md and the design doc said
  stuck sends count toward "offline"; the C-ECHO alone decides, and the stuck sends are only named
  in the error text. The design doc's per-destination `offline_threshold_sec` was never built and
  is gone from it. When the prompt can come (between the threshold and the threshold plus two
  probe intervals, about three minutes with the defaults) is stated in both and in Settings,
  where the probe interval now refuses less than its 5-second floor.
- **A storage folder changed while the index was walking is indexed too.** The walk at start-up
  (or one started from the dashboard) read the old folders, and the rescan a Save asked for was
  refused as "already running", so studies in the new folder stayed out of C-FIND, QIDO and the
  index stats until the next restart. The Save now queues one more walk, which starts when the
  running one ends (`pacs/server.py`).
- **Receiving no longer slows down as the archive grows.** The duplicate-UID check looks each
  incoming image up in the index, and SQLite answered that lookup through the folder-group index,
  which matches nearly every row: about 65 ms per image at 300,000 instances, and growing. It now
  searches by SOP Instance UID (0.01 ms), so do C-MOVE and C-GET, and a rescan refreshes the
  planner's statistics so searches that combine a group with other keys pick the right index too
  (`pacs/index.py`).
- **STOW-RS uploads get the same duplicate check as C-STORE.** A different object posted under a
  stored SOP Instance UID (another PatientID, Study or Series) was filed in a second folder. It is
  now quarantined (or, with `on_conflict: replace`, replaces the stored copy), audited and
  counted, whichever protocol brought either copy (`pacs/scp.py` `store_once`,
  `pacs/dicomweb.py`).
- **WADO-RS metadata keeps a sequence that holds one malformed number.** A decimal comma inside a
  functional group cost the whole Shared or Per-frame Functional Groups Sequence, and with it
  every frame's geometry. Now only that attribute is left out (`pacs/dicomweb.py`).
- **One HL7 procedure no longer overwrites another.** A placer number or accession no longer
  matches an order whose filler number is different, so a new procedure under a known placer
  number is filed as its own order. A cancel that names only the placer number closes every
  procedure under it; one that carries a filler number closes only that procedure (`pacs/ris.py`).
- **Delete all on Outgoing keeps a sent or pending folder that is a link,** or that the configured
  path goes through (an outgoing/sent linked to a bigger disk). Other links in the outgoing folder
  are still removed without being followed (`pacs/history.py`).
- **A Save that was stored but did not fully apply is shown in red,** naming what failed (a
  worklist that could not take its new port, a listener that did not come back), instead of a
  green "Saved." (`pacs/web/js/07-config.js`).
- **Turn on profiles asks for the Administrator's password when the dashboard is reachable from
  the network or behind a proxy,** where the engine refuses to create an open Administrator. The
  button used to fail with a message about the API (`pacs/web/js/14-boot.js`).
- **A DNS-rebinding page could log in to an open profile on a loopback dashboard.** Once profiles
  existed, the Host allow-list was switched off. The seeded presets ship open, so a page whose
  name rebinds to 127.0.0.1 could read the picker and sign in as Administrator. The Host check now
  stays on for a loopback bind while any enabled profile has no password (`pacs/web.py`).
- **Anyone could make logout stop revoking sessions.** `/api/logout` is public, and it recorded
  whatever cookie arrived, signed or not. 100,000 forged far-future values filled the revocation
  table, after which a real logout no longer ended a copied cookie. Now only a session that
  verifies is revoked or recorded. Entries never outlive the session TTL, and a full table drops
  its oldest entry instead of the new revocation (`pacs/auth.py`).
- **Anonymous clients could fill the disk through the audit trail.** Every refused,
  unauthenticated request was written to the fsync'd trail, carrying its full attacker-chosen
  path. A refusal made before anyone is identified is now recorded once per address per minute.
  Paths are cut to 200 characters, and unknown routes are recorded as `api.unknown`. Failed logins
  refused by a standing rate-limit block are not recorded one by one (`pacs/web.py`,
  `pacs/auth.py`).
- **With token-only auth, the audit trail blamed refused requests on the API token.** A request
  without the token was attributed to the token's service identity, so a stranger's refused
  shutdown read as the integration's. It is now recorded as anonymous, and so is a failed token
  login (`pacs/auth.py`).
- **config.write could rewrite the failover policy and arm or disarm through a config Save.**
  Changing `emergency.activate_by` or `emergency.notify` in a Save now needs `auth.manage`.
  Changing `emergency.armed` or `emergency.auto_activate` needs `emergency.activate` and a place
  in the current `activate_by`, the same rule `/api/emergency` applies (`pacs/web.py`).
- **A config Save that had been saved was reported as failed.** When a step after the save failed
  (for example, a worklist serving outage orders could not take its new port), the Save answered
  400 "could not apply config". It also sent no new ETag, so the dashboard's retry got a 409, and
  the audit trail said "failed". It now answers 200 with the new ETag and the failure listed
  (`pacs/web.py`).
- **Malformed requests gave 500 instead of 400.** A JSON array body on `/api/emergency`,
  `/api/receiver`, `/api/setup`, `/api/login` and other write endpoints, a null port on
  `/api/echo`, `?limit=abc` on `/api/worklist/caught` and a non-object `users` in a config Save
  each crashed. They now answer with the usual 400, or with 401 for login (`pacs/web.py`,
  `pacs/auth.py`).
- **A different object under a stored SOP Instance UID is caught in the organized layout too.**
  With `scp.organize` on (the default), the folder path carries PatientID, Study and Series UID. A
  resend with any of those changed got a fresh path and was stored beside the first copy, with no
  conflict, no quarantine and no audit record, so Q/R and WADO could return two objects under one
  UID. The receiver now looks up where the UID is already filed (its recent stores, then the
  index) and compares against that copy. Under `keep` the incoming copy is quarantined. Under
  `replace` the old copy is quarantined and the new one is filed under its own folders
  (`pacs/scp.py`).
- **The different-PatientID warning says what happened.** Under the default `keep` policy it said
  the resend "replaces" the stored file, when the stored copy was kept and the incoming one was
  quarantined. It is now logged after the outcome is known and names it (`pacs/scp.py`).
- **16-bit grayscale images import with their grey levels.** A 16-bit PNG (or a 32-bit grayscale
  image) was converted to 8 bits by clipping, so the Secondary Capture came out almost all white.
  These are now stored as 16-bit MONOCHROME2 with a window over the data range (`pacs/ingest.py`).
- **Imported photos follow their EXIF orientation.** A portrait phone or camera JPEG was stored
  sideways, because DICOM viewers do not read EXIF. Its pixels are now rotated the way the user
  saw the picture before the Secondary Capture is built (`pacs/ingest.py`).
- **Stopping and restarting Auto-send during a slow send no longer runs two forwarders.** `stop()`
  waited only 5 s and then forgot the worker, and `start()` cleared the shared stop flag. A worker
  still in a C-STORE to a dead node therefore came back to life next to its replacement, and every
  file went out twice for the life of the process. Each run now has its own stop flag and waits
  for the run it replaces to finish before scanning (`pacs/watcher.py`).
- **Stopping or quitting mid-pass no longer re-sends what that pass already delivered.** The stop
  exits in the forwarder returned without saving the send ledger, so after a quit every completed
  C-STORE of that pass was sent again. A stopped pass now saves what it delivered, and `stop()`
  writes the ledger before it returns (`pacs/watcher.py`).
- **Deleting an outgoing study now forgets that it was sent.** History's Delete and Delete all
  left the send records behind. The same files put back with their mtime kept (Explorer, `cp -p`,
  `rsync -a`) were then never forwarded and were shown as sent. The records are now dropped on
  delete. A file the check cannot read (an I/O error, a folder it may not open) keeps its record,
  and an outgoing folder that only looks empty (an unmounted share) forgets nothing, so nothing is
  sent twice and no emergency hold-and-forward pin is lost (`pacs/watcher.py`, `pacs/server.py`,
  `pacs/state.py`).
- **Delete all on the Outgoing tab no longer follows symlinks.** A directory link planted in the
  drop folder and pointing at the data folder made Delete all empty that folder around the sent
  and pending trees, received storage and `config.json` included. A link is now removed itself and
  never followed (`pacs/history.py`).
- **A deidentify rule now matches a destination whose name has surrounding spaces.** In a hand-
  edited config, `"Research "` on both the node and the rule never matched, because only the rule
  side was trimmed. The rule then fell through to the all-destinations fallback, and that node
  received identified copies. Both sides are now compared trimmed (`pacs/routing.py`).
- **A second image of an exam no longer closes another order with the same accession.** When two
  open orders shared an accession (two exams under one accession, or an order typed in here
  alongside the RIS's), the first image of a study closed its own order, and every later image
  fell through to the accession and closed the other order as "matched" before its exam was done.
  A Study Instance UID that an order already owns or was matched to now matches nothing else
  (`pacs/ris.py`, `OrderStore.match`).
- **An HL7 order message with several procedures now files all of them.** An ORM^O01 that repeats
  its ORC/OBR order group (a RIS batching one patient's exams) used to create only the first order
  and still answer AA, so the other exams never reached the worklist. Each order group is now
  filed on its own, sharing the message's PID, and a batched cancel cancels every order it names
  (`pacs/ris.py`, `HL7Message.order_groups`).
- **HL7 escape sequences and repetitions no longer reach the worklist raw.** `\T\`, `\S\`, `\F\`
  and the other escapes were stored as written, so "CT ABDOMEN \T\ PELVIS" reached the modality as
  "CT ABDOMEN T PELVIS", and a PID-5 with an alias name (`DOE^JOHN~DOE^J`) went out with
  "JOHN~DOE" as the given name. Names, identifiers and descriptions are now decoded component by
  component, keeping only the first repetition (`pacs/ris.py`, `parse_order`).
- **HL7 feeds in ISO-8859-1 keep their accents.** Every message was read as UTF-8 with replacement
  characters, so MUÑOZ became "MU�OZ" on the order, on the worklist and in the exam, and the
  sender still got AA. The listener now decodes in the character set MSH-18 declares, and when
  MSH-18 is empty it tries strict UTF-8 first and Windows-1252 next (`pacs/ris.py`,
  `_decode_hl7`).
- **The HL7 reject ACK is well formed.** The AR sent for an oversized or unparseable message was
  missing one empty field, so "ACK" landed in MSH-8 and the control id in MSH-9. It now uses the
  same layout as every other ACK, and MSH-10 always carries a control id (`pacs/ris.py`,
  `_parse_error_ack`).
- **`ris.allowed_hosts` works with a dual-stack `ris.bind` of `::`.** On that socket an IPv4
  sender arrives as `::ffff:10.0.0.5`, which never equalled the configured `10.0.0.5`, so the
  allowed RIS was refused on every connection. Peers are now compared as addresses, with
  IPv4-mapped addresses unwrapped (`pacs/ris.py`, `RisListener.host_allowed`).
- **A C-FIND, C-MOVE or C-GET with a list of about 1000 values or more no longer fails.** Each
  value became its own `col = ?` joined by OR, and SQLite refuses an expression nested 1000 deep.
  An IMAGE-level retrieve naming the SOP Instance UIDs of a large CT series was refused as an
  "unreadable identifier" (0xA900), and a long C-FIND UID list failed with 0xC000. Exact values
  now go into one `IN` list, passed as a single JSON parameter, and wildcard or range values are
  ORed as a balanced tree, so a list of any length works. A Modality list such as `mr\ct` now also
  ignores case on older SQLite versions, as a single value always did (`pacs/index.py`).
- **An exact PatientName query now finds names padded inside their component groups.** Some CJK
  equipment writes names like `YAMADA^TAROU^^^=山田^太郎^^^`. The stored name was only trimmed at its
  very end, while the query value was trimmed group by group, so such a name never matched, not
  even when the exact value was sent back. Both sides are now normalised the same way
  (`pacs/index.py`).
- **A study deleted while a rescan is running no longer comes back.** The rescan held up to 500
  parsed files before writing them, and wrote them even if a study was deleted from the dashboard
  (or a file was archived to sent) in the meantime. The study then stayed in C-FIND, QIDO and the
  index stats until the next rescan. The rescan now skips any file that is gone by the time it
  writes (`pacs/index.py`).
- **WADO-RS metadata no longer fails a whole study over one malformed number.** An instance with a
  non-conforming IS/DS value, such as a decimal comma in SliceThickness ("1,5"), made `GET
  .../studies/<uid>/metadata` and the series metadata answer 500, so a viewer could open none of
  the study. That attribute is now left out of the JSON and the instance is still returned. Any
  other failure to render one instance skips and logs that instance only (`pacs/dicomweb.py`).
- **STOW-RS works on every Flask `requirements.txt` allows.** Before Flask 3.1
  `request.max_content_length` is read-only, so on Flask 2.2 to 3.0 every STOW upload answered
  500. The per-request limit is now set only where Flask supports it, and the body is read through
  a bounded loop of dicomweb's own. The 1 GB ceiling, chunked uploads included, holds on every
  version (`pacs/dicomweb.py`).
- **QIDO-RS accepts comma-separated UID lists.** `?StudyInstanceUID=<uid1>,<uid2>` (the PS3.18
  8.3.4.1 form) used to reach the index as one UID and answered 204 for studies the server holds.
  UID matching keys now split on commas as well as backslashes (`pacs/dicomweb.py`).
- **Printed films keep each image in its own cell.** The film render used to place images in the
  order they arrived, so an empty or unreadable image box in the middle of a sheet moved every
  later image one cell earlier, and the captured film no longer matched the print. Each image now
  goes in the cell its ImageBoxPosition (or its image box) names, and empty or failed boxes stay
  blank (`pacs/print_scp.py`).
- **The print receiver can no longer be made to run out of memory with tiny image boxes.** Image
  boxes claiming up to 1 MB were padded freely, so a few bytes of pixel data held about a megabyte
  until the association ended, and 2048 boxes per association could take down the whole process.
  Free padding now stops at 64 KB, and decoded images count against a 512 MB per-association and a
  1 GB printer-wide budget. An N-SET over either budget is refused with C605 and logged
  (`pacs/print_scp.py`).
- **De-identified copies no longer carry staff ID codes and names.** A forwarded object stamped
  PatientIdentityRemoved=YES used to keep the full staff code (an NPI or employee number) and the
  name in CodeMeaning inside OperatorIdentificationSequence,
  RequestingPhysicianIdentificationSequence and other Person Identification items, even under
  `strict`, because code attributes are not in the action table. An X/D sequence is now removed,
  and each PersonIdentificationCodeSequence item is replaced with a dummy code (`pacs/deid.py`).
- **A site key with stray whitespace no longer re-pseudonymises everything on the next Save.** The
  dashboard trimmed `deid.secret` when it saved the configuration, while the de-identifier hashed
  the key as written, so a hand-edited key ending in a newline changed every pseudonym, remapped
  UID and date offset the first time any setting was saved. A Save now writes the key back exactly
  as it was, the de-identifier keeps using it as written (so no install's pseudonyms change on
  upgrade), and the engine logs a warning about a padded key. Only a new key set in Settings is
  trimmed (`pacs/deid.py`, `pacs/config.py`, `pacs/web.py`).
- **Profiles without `logs.read` no longer fill the audit trail.** The dashboard polled `/api/log`
  every 1.5 s for every profile, so a Reception screen left open wrote a `denied` audit record
  each time, about 2400 an hour. It now skips the log poll when the profile cannot read the log
  (`pacs/web/js/06-logs.js`).
- **The log view picks up again after an engine restart.** The engine numbers its lines from 1
  again in a new process, but the page kept asking for lines after its old number, so the new
  process's lines, startup errors included, stayed hidden. When the newest line number is below
  the page's, the page now starts again from the first line. Two polls in flight at once also no
  longer draw every line twice (`pacs/web/js/06-logs.js`).
- **The navbar no longer says a red "offline" to profiles without `config.read`.** Their status
  has no host addresses (gated), and that was read as "no network". It now shows the receiver's
  AE:port (`pacs/web/js/03-status.js`).
- **A folder dropped on the Receiver or Auto-send card reports success only when the Save
  worked.** A refused Save (someone else saved first, an invalid field, no permission) was covered
  by a green "Storage folder → …" note. Now the refusal stays on screen
  (`pacs/web/js/08-actions.js`).
- **A wrong password at the profile picker keeps the profile picked.** The refusal went through
  the session-expiry path, which unpicked the profile and hid the password field, so every retry
  meant picking again. It now stays on the password field (`pacs/web/js/01-core.js`).
- **Signing in again after a session expiry or restart keeps unsaved configuration edits.** The
  sign-in reloaded every form from the stored config and dropped what was being typed in Settings,
  Destinations, Rules or Equipment. The same person now gets their edits back, and a Save built on
  an old copy still gets the stale-config warning. Someone else signing in gets the stored config
  (`pacs/web/js/02-auth.js`, `pacs/web/js/14-boot.js`).
- **A failed background refresh of Studies › Pending no longer wipes the rows being filled in.**
  Before, it replaced them with "Could not load", and an older failed request could overwrite a
  newer list. The rows now stay and the next status poll tries again
  (`pacs/web/js/09-studies.js`).
- **A `#devpeer` link opens the Dev peer panel on a `--dev-peer` build.** A reload or bookmark
  always landed on Home, because the link was resolved before the first status said the panel
  exists (`pacs/web/js/03-status.js`).
- **The worklist probe and query Clear buttons follow `services.control`.** They showed to
  profiles that cannot use them, and a refused or failed Clear said nothing. They are now hidden
  without the permission, and a failure shows a red note (`pacs/web/index.html`,
  `pacs/web/js/14-boot.js`).
- **People › "show profiles on the sign-in screen" goes back to the real setting when its Save is
  refused.** Before, it kept showing the refused value (`pacs/web/js/14-boot.js`).
- **Switching language while editing an order keeps the button saying "Save changes".** The
  language pass put "Queue order" back on a button that updates the order being edited. The
  "Editing the order for …" line is now translated too (`pacs/web/js/10-orders.js`).
- **Creating a dev peer no longer turns off the primary's outgoing connection log.** The peer's
  engine used to install its own sending journal in place of the primary's, and discarding the
  peer cleared it for the rest of the process. After that, Log > Troubleshooting showed no
  outgoing associations and Connection check could not explain a failed send. The primary now
  keeps its journal through create, discard and a failed create (`pacs/devpeer.py`).
- **Quitting the desktop app now shuts the engine down cleanly on Windows.** Tray Quit used
  `kill()`, which on Windows is TerminateProcess: associations in flight were cut, listeners were
  not stopped and the index writer's backlog was dropped. The shell now starts the engine with the
  new `serve --exit-with-stdin` flag, closes its stdin to stop it, and waits for
  `PacsServer.shutdown()` before quitting. It kills the engine only if the engine has not exited
  after 10 seconds. If the shell itself crashes, its engine now stops instead of keeping the ports
  (`desktop/main.js`, `pacs/__main__.py`).
- **Pending > Preview works in the desktop app when sign-in is on.** The link opened in the system
  browser, which has no session, so it came back as "not permitted". The engine's own `/api/`
  links now open in an in-app window that has the session (`desktop/main.js`).
- **Launching the app again during the first-run folder question no longer leaves a stuck
  window.** It used to create a second window that stayed on "Starting the DICOM engine…", and
  closing that window hid the real dashboard. Nothing is created until startup has made the
  window, and each window's close button hides that window (`desktop/main.js`).
- **A saved data folder on an unmounted drive is no longer replaced by an empty archive.** The
  desktop app used to create a fresh folder tree on the wrong disk and start the engine there as a
  never-configured install. It now asks to try again, choose another folder or quit
  (`desktop/main.js`, `desktop/i18n.js`).
- **`pacs transcode` with a missing IN and an existing OUT exits 2 with a message.** It used to
  crash with a FileNotFoundError traceback (`pacs/__main__.py`).
- Times that were left blank now show: *Received and sent counted since*, a card's last problem,
  the index's last write and Home's last received and sent. The shared clock script no longer
  formats times for the page, and the dashboard had no fallback.
- **Installs on Python 3.15 (Homebrew's `python3` on a Mac).** `pylibjpeg-rle` has no
  3.15 wheel and its source build refuses 3.15, so `pip install -r requirements.txt` (and
  `./setup.sh`) failed there. It is now skipped on 3.15+, like `pyjpegls` on 3.14: RLE
  Lossless still decodes and encodes through pydicom's own codec, only slower. CI tests 3.15
  on Linux too, so a branch catches what only the Mac on `main` used to.
- **The New order form fits its panel at every window width.** The form is a grid, and a
  grid column sized `1fr` cannot shrink below the widest thing in it. The exam-type list is
  as wide as its longest option (464px in English, 544px in Russian), so the form stuck out
  of the Orders panel at most widths under about 1100px: by 164px on a 360px phone and by
  323px at 700px, where the sidebar makes the panel as narrow as a phone's. The fields
  could only be read to their end by scrolling the panel sideways. The columns are now
  counted from the form's own width (two while each keeps 14rem, otherwise one; the same
  rule with 11rem inside More details), a closed list narrower than its option ends in an
  ellipsis, and the footer wraps instead of squeezing its hint. At 1280px the form is two
  equal columns in every language, as it already was in Japanese; before, the right-hand
  one was as wide as the longest option. Covered at ten widths and five languages by
  `pacs/web/tests/order-form-layout.e2e.mjs` (`pacs/web/styles.css` `.order-form`).
- **Every button of an order row stays inside the panel, and the patient's name keeps its
  place.** A row in the Orders and Studies lists is the name and details on the left and
  the buttons on the right, and an order row can show five buttons, 500 to 700px of them
  depending on the language. Two rules keyed to the window's width decided when a row
  wraps, and each failed where the other began. From 621 to 1000px the button group could
  neither shrink nor wrap, so it ran up to 374px past the panel: at 700px in Spanish, Edit,
  Cancel and Delete were out of sight unless the list was scrolled sideways. Just over
  1000px nothing wrapped, and the name was squeezed to nothing (0px wide at 1024px in
  Spanish and Portuguese). At 620px and under, the 260px meant as the name's width was read
  as a height, and every row carried about 200px of blank space above its buttons. A row
  now wraps from its own width: the name keeps 260px or the buttons take the next line,
  where they sit at the right and wrap among themselves. On a wide window a five-button row
  in a long-worded language is therefore two lines where it was one with a squeezed name.
  In Studies, a series description longer than the row (it can be 64 characters) wraps
  inside its chip, where it pushed the list sideways on a phone, and a study's row menu no
  longer opens partly outside the panel at about 700px. Covered at thirteen widths and
  five languages by `pacs/web/tests/list-rows-layout.e2e.mjs` (`pacs/web/styles.css`
  `.hist-row`).
- **The dashboard loads its own fonts again.** `index.html` still linked
  `editor/fonts.css`, which the editor re-sync removed, so the dashboard fell back to
  system fonts and logged a stylesheet error. It now links `fonts/carino-fonts.css`.
- **On Windows a link planted at a log, audit or journal path was written through.** The dated
  activity log, the audit trail and the hold-and-forward journal refused a symlink only through
  `O_NOFOLLOW`, which Windows lacks, so there they appended to whatever the link named. They now
  open the path with `FILE_FLAG_OPEN_REPARSE_POINT` on Windows and refuse the write when it is a
  symlink, junction or other reparse point (the log skips the line, the audit trail reports
  itself broken); POSIX behaviour is unchanged.
- **The manual served by the appliance arrived without its fonts and shared styles.** Since the
  manual moved to the fleet fonts it asks for `../fonts/carino-fonts.css` and `../carino-ui.css`,
  which on the appliance resolve to `/fonts/` and `/carino-ui.css` — files only the website had.
  `pacs/web/` now carries its own copies (with the fonts' OFL licence), as it already did for the
  clock and the favicon, so an offline box shows the manual as published.
- **CI is green again on Windows, macOS and Python 3.10–3.12.** The October review's tests assumed
  POSIX file modes, `os.geteuid`, a directory fsync, `ntpath.isreserved` (Python 3.13+) and a file
  system that accepts non-UTF-8 names; each now checks what the platform can do. Index tests close
  their database before Windows deletes the folder, and the same-size replacement test no longer
  depends on two random UIDs having the same length.
- **The Windows build ships the bundled editor byte for byte.** A Windows checkout rewrote the
  editor's text files to CRLF, so the installer carried files that no longer matched the
  editor's own SBOM checksums. `.gitattributes` now marks `pacs/web/editor/` as binary.
- **`make_sbom` works on CPython 3.14.** It treated pyjpegls, which `requirements.txt` skips on
  3.14 and later, as missing and wrote no SBOM; a requirement whose marker excludes the running
  interpreter is no longer counted as missing.

## [1.3.0] — 2026-10-16

### Added
- **HTTPS for the dashboard and DICOMweb.** `web.tls`, `web.tls_cert` and `web.tls_key`
  serve both over TLS 1.2 or newer with forward-secret AEAD suites only. A missing,
  unreadable or mismatched certificate or key stops `serve` (exit 2) with a message
  naming the file; it never falls back to plain HTTP. The handshake runs in the request
  thread, so a client that connects and says nothing no longer holds the accept loop.
  The desktop app opens `https://` when it is on and accepts the configured certificate,
  and only that one. The container healthcheck probes over HTTPS.
- **`pacs tls-cert`** makes a self-signed ECDSA certificate for `localhost`, `127.0.0.1`,
  `::1` and the names given (`--name`, `--lan`), writes the key `0600`, prints the
  SHA-256 fingerprint, and with `--enable` turns `web.tls` on. Needs the `cryptography`
  package, now in requirements.txt; without it, the command prints the equivalent
  `openssl` line.
- **Reverse-proxy configs**, `deploy/caddy/Caddyfile` and `deploy/nginx/carino-dicom.conf`:
  TLS termination, HSTS, 1 GiB STOW-RS bodies, half-hour timeouts, no patient data
  spooled to the proxy's temp files (nginx). Both were run against a live engine.
- **`web.behind_proxy`** trusts one hop of `X-Forwarded-For` / `-Proto` / `-Host`, so
  behind the proxy the login rate limit counts real clients, the session cookie is
  `Secure` and DICOMweb `RetrieveURL`s say `https://` and the public name.
- **docs/ENCRYPTION-AT-REST.md**: LUKS2 (with TPM2 unlock and its trade-offs),
  BitLocker and FileVault, key custody, rotation, leavers, backups, and what to show an
  auditor.
- **The systemd unit says `RequiresMountsFor=/var/lib/carino-pacs`**, so the service
  never starts against an empty mountpoint when the data lives on its own volume.

- **History → Outgoing.** A third view between Received and Sent / Archived lists the
  outgoing folder, with each destination's send state per study (sent, sending,
  retrying, stuck, held) from Auto-send's own record. With `scu.on_success: keep`, a
  forwarded study stays there and used to appear nowhere in History; Sent / Archived
  now points to Outgoing in that case. Delete all on Outgoing spares a sent or pending
  folder that sits inside the outgoing folder.
- **History shows hand sends.** A study sent with the Send button now says where it went
  and when, in every History view (✋ chips, kept in `.carinopacs_handsent.json` beside
  the config, newest 2000 studies). A hand send from Received never enters the outgoing
  folder, so Auto-send's record could not answer for it and History showed nothing.
- **Activity → Connections, a connection doctor.** Recent DICOM associations in both
  directions — our listeners' incoming ones and every outgoing send, Test and worklist
  probe — with who called whom, each proposed SOP class and transfer syntax, and the
  PS3.8 per-context answer (abstract syntax not supported, transfer syntaxes not
  supported, user rejection, no reason). Each row says in one sentence what went wrong
  and what to change, on which machine: a closed port, an unreachable host, a TLS
  mismatch, AE titles swapped on the modality or on a destination row, a calling AE not
  in an allowed list, a busy remote, images sent to the worklist port, a class or a
  transfer syntax the other side refuses. A fix names only settings that exist here;
  when the remedy is on the other system it says so. Translated in all four locales.
  Kept in memory (the newest 200 distinct situations, identical attempts folded into
  one row with a count), UIDs, AE titles and addresses only — no patient data.
  `GET /api/connections` (`logs.read`, `?peer=` filters by AE title, address or
  destination name). The failover monitor's polling and the listeners' own self-test
  calls are left out, on both the calling and the listening side. Verification offered
  beside the real request does not hide a wrong port; a peer Carino PACS left on the
  default AE titles is not mistaken for a swap (a refusal of our calling AE, PS3.8
  diagnostic 3, says so even when the remote is also called CARINODICOM); a refused
  worklist probe names the modality title it borrowed; an A-ABORT after this PACS had
  answered the requests is a quiet "ended abruptly", not a red "dropped".
- **"What it accepts" on each destination row**, next to Test. It offers the node every
  SOP class / transfer syntax pair this archive holds (from the index; the common image
  types when there is none, and it says when that is because the index is off or
  unreadable rather than the archive empty), each in a presentation context of its own and batched at
  128 contexts per association, plus Implicit VR Little Endian per class as a reference,
  and lists what it would refuse — "OLD_PACS accepts CT Image Storage only
  uncompressed; images stored here as JPEG Lossless are refused" — before a real study
  fails. A node that takes only Implicit VR Little Endian is told apart from one that
  wants uncompressed images. Nothing is sent. `POST /api/connections/check`, gated like the Test
  (`services.control`).
- **Eye photos for ordered studies.** An open order for OP (Ophthalmic Photography), or
  one with no modality where a room here is registered as OP, offers **👁 Add eye
  photos**. It opens the bundled editor's Create → Eye photo with the order's identity as
  the worklist serves it to a modality (the `TMP-` patient ID stand-in, Study Instance UID,
  step and procedure IDs) over the Carino Bridge, so nothing reaches the URL. The editor
  sends the images back to the dashboard, which files them with its own session. They go
  into the outgoing folder unchanged, and the order closes as captured. All or nothing:
  every file must be an OP image (PS3.4 B.5) carrying the order's Study Instance UID,
  Patient ID and Accession Number, or none is filed. `GET`/`POST /api/ris/orders/photos`
  both need `orders.write`, as 📎 Add PDF/image does, and the POST is audited. No CORS
  rule and no setting changes. Covered by `tests/test_eye_photos.py` and
  `pacs/web/tests/eye-photos.e2e.mjs`.
- **Eye photos, burned-in text finder and send-back in the bundled editor** (re-synced to
  upstream `5a6059c`). Create → **Eye photo** writes Ophthalmic Photography 8 Bit images
  (Modality OP) from camera JPEGs and PNGs, with a Right / Left / Both picker per photo, the
  camera's JPEG kept byte for byte, and can be opened with an order. The redaction view's
  **Find burned-in text** reads every frame with on-device OCR and proposes boxes over the
  patient's own details. Create can send what it makes back to the page that sent the order
  instead of downloading it. `pacs/web/editor/vendor/` gains `tesseract/` (Tesseract.js
  7.0.0 and the tessdata_fast English model, Apache-2.0, 7.8 MB, loaded only when Find is
  pressed); its licences are listed in `vendor/README.md` and the README. See the upstream
  CHANGELOG.

### Changed
- **A send refused for its transfer syntax says so.** When a remote accepts the kind of
  object but not its encoding (PS3.8 reason 4), the send error now names the syntax and
  says this PACS sends images as received, instead of "no common presentation context
  … if this is a worklist port, fix the destination".
- **A dashboard with a token, served over plain HTTP on a non-loopback address, logs a
  warning at every start.** It still starts.
- **Destination names and errors in History need `routing.read`**, as on the Overview,
  since an error can carry host:port. A profile with only `studies.read` sees one
  nameless chip per study: whether it went out, never where to.

### Fixed
- **AppImage dock icon on GNOME Wayland.** GNOME on Wayland takes the dock icon only
  from a `.desktop` file named after the window's app ID, and an AppImage run from
  Downloads installed none. On each start the AppImage now writes
  `~/.local/share/applications/carino-dicom.desktop` and its icon (marked
  `X-Carino-AppImage=true`; `TryExec` hides it once the AppImage is gone). It never
  touches an entry of your own, and removes its own once the .deb/.rpm is installed.

## [1.2.1] — 2026-10-11

### Added
- **Modalities at this site** (`ris.modalities`). Pick the codes this site has (only
  US, say) in *Settings → Worklist and orders* or in the setup chooser, which now
  asks when Worklist or Order intake is picked. The order form offers only those,
  and preselects a single one. The Modalities tab suggests only those and flags a
  room registered under another code. An HL7 order for another modality is still
  queued, with a warning in the log.
- **Destinations warn about ports that do not store images.** A row aimed at this
  PC's worklist, Q/R, print or HL7 port, at the hospital worklist, at 2575, or at
  Carino DICOM's default worklist/Q/R/print ports is flagged while it is typed.
  The row's **Test** (was *Echo*) now also asks whether the node accepts images: a
  worklist answers C-ECHO, so it used to test green and then fail every send. The
  send error for that case now says to check the port.
- **Opt-in update check on Overview.** Beside the version, an administrator can
  turn on a daily check for a newer release (`web.update_check`, off by default,
  also in Settings → Integrations). The server asks GitHub's releases API — one
  GET with a User-Agent and nothing else, never from the browser, so the
  dashboard's address is not sent — and Overview shows *up to date* or the newer
  version with an **Update** button that opens dicom.carino.systems. Nothing is
  downloaded or installed. `POST /api/update-check` needs `config.write` and is
  audited.
- **Comparison report in the bundled editor** (re-synced to upstream `3233c7d`). While
  two files are compared, **🖨 Comparison report** prints both pictures, a summary and
  every differing, one-sided and matching tag, sequences and unsaved edits included.
  The Edit toolbar is slimmer: buttons are grouped and JSON/CSV/Print sit under one
  **Export** menu.
- **Swap patients in the bundled editor** (re-synced to upstream `bffa4de`). For two
  studies filed under each other's patient: with both loaded, Edit → **⇄ Swap
  patients** gives each study the other's patient data (group 0010), with new UIDs by
  default so the corrected copies do not merge into the old studies on re-upload.
  Study, series and pixels stay put. See the upstream CHANGELOG.

### Changed
- Bundled editor re-synced to upstream `da90b6b`: Create → Modality offers all 79
  Modality defined terms, code first (`US - Ultrasound`), and no longer offers
  `SC`, which is not a Modality value. See the upstream CHANGELOG.
- **Every DICOM modality code is offered.** The order form's Modality list holds all
  79 Defined Terms of Modality (0008,0060) from PS3.3 C.7.3.1.1.1 (it had 16), written
  code first (`US - Ultrasound`) with the description translated. The Modalities tab
  suggests the same codes and still accepts any other.

### Fixed
- **Desktop app icon on Linux docks and the Windows taskbar.** The launcher named a
  window class (`Carino-DICOM`) the window never has, so GNOME/KDE docks showed a
  generic icon. `StartupWMClass` now repeats the window's class (`Carino DICOM`, X11)
  and `desktopName` sets its app ID to `carino-dicom` (Wayland). On Windows the window
  now claims the installer's AppUserModelID, so it groups with its pinned shortcut.
- **macOS: the unsigned desktop app runs on Apple Silicon.** Without a Developer
  ID, electron-builder skipped signing after it had already changed the bundle,
  so the app no longer matched Electron's signature and macOS refused it, even
  with the quarantine attribute cleared. It is now ad-hoc signed
  (`desktop/build/adhoc-sign.js`), engine binaries included, and every macOS CI
  build verifies the signature and starts the app before uploading it. The
  first-launch steps now use *System Settings → Privacy & Security → Open
  Anyway*, since right-click → Open no longer works on macOS 15.

## [1.2.0] — 2026-10-09

### Added
- **Test from the dashboard.** Every listener card has a Test button
  (`POST /api/selftest`): the engine calls its own receiver, print receiver,
  worklist or Q/R with C-ECHO, and the RIS listener with an HL7 message, and
  says what answered. The print card also has *Send a test print*, which drives
  a real one-sheet print through the print SCP; the sheet lands in Pending as
  "TEST PRINT — safe to discard".
- Each listener card names what to type into the modality ("Point the modality
  at: AE · IP · port", with Copy) and shows its last problem, linked to the log
  filtered to that service. Status blocks carry `last_problem`.
- Activity → Logs filters by service, by errors and warnings, and by text;
  copies what is shown; downloads a whole day's log file (`/api/log/days`,
  `/api/log/file`). `/api/log` takes `kind`, `level`, `q` and `limit`; the
  in-memory ring holds 2000 lines.
- Pending review: *Match to order…* fills the identity from an open order and
  closes it as captured on approval (`order_id`); patient name and ID are
  required otherwise; the study date is a date field.
- Stuck: files are grouped by study (patient, ID, accession, description), and
  orphaned or held files can be sent to another destination or removed from the
  queue (`/api/stuck/send`, `/api/stuck/discard`; only files the stuck scan
  itself reports are accepted).
- History: filter box and modality chips, received time and sending AE, and
  "Showing the newest N of TOTAL" when the list is capped. The receiver now
  records the calling AE in File Meta (0002,0016).
- Orders: search, tab counts, a STAT pill, local times for HL7 and UTC stamps,
  and Edit for manual orders.
- Routing → Test a study tests the rules on screen, not only the saved ones.
- Audit records which config sections, destinations and rules a save changed,
  and the Audit tab shows it, with filters and readable action names.
- Overview: services counted against what is enabled, DICOMweb and failover
  rows, and a destination whose forwards keep failing reads "Sends failing"
  (status `stuck_by_dest`).
- A red banner when the dashboard loses contact with the engine.
- Manual: a "How do I…" chapter and a "When something goes wrong" chapter,
  including a print-receiver troubleshooting table, in all five languages.

### Changed
- **Start/Stop is the on/off switch.** A card's Start or Stop writes that
  service's `enabled` flag and nothing else; Stop asks first and says what
  stops working. A Save that clears a service's "Run this service (also at
  startup)" box stops it. Before, Start saved the whole Settings form and
  restarted every listener, and a stopped service came back on the next save.
- **A save restarts only what changed.** `POST /api/config` restarts the
  listeners whose own settings changed and returns `restarted`; a destinations,
  routing or modalities save restarts nothing. The dashboard sends `If-Match`,
  so a save over someone else's newer change is refused with a banner instead of
  silently overwriting it. Validation errors name the field (`field`) and the
  dashboard points at it.
- Configuration → Settings is grouped into collapsible sections (This PACS,
  Sending, Worklist and orders, Printing, Query and web access, Failover,
  Privacy and security, Integrations, Danger zone); TLS paths show only when
  TLS is ticked; Shut down moved into the Danger zone.
- Saving routing needs `routing.write` and saving destinations needs
  `destinations.write`, as their names always promised. Without `config.read`,
  Destinations and Routing load read-only from `/api/routing`.
- Services cards drop rows that only repeated settings; Stop is a plain
  button; hints are always visible; the header chips open their card instead of
  toggling the service.
- "Caught" is now "Worklist probes". The de-identification site key can be set
  from Settings.
- Refused associations on the receiver, worklist and Q/R are logged with the
  reason, and a failed send says whether the remote rejected it (and why),
  aborted, refused the connection or never answered.
- Landing page: plain lede, the three situations it is for, and the clone
  commands now `cd Carino-DICOM`.
- `pacs/web/app.js` is gone: the dashboard is split into fourteen plain classic
  scripts, `pacs/web/js/01-core.js` … `14-boot.js`, loaded by `index.html` in
  the original order with no build step. The code is moved verbatim; the only
  thing removed is the wrapping IIFE, so the top-level names now share the
  page's global scope. Adding code therefore means a unique top-level name and
  respecting load order. `tests/dashboard_js.py` and the node harnesses read
  the scripts in the order `index.html` loads them.
- The bundled editor (`pacs/web/editor/`) is re-synced to the split upstream
  (`index.html` + `app.css` + `js/`). This is **not** only a mechanical move:
  the copy here had drifted behind upstream, and the re-sync also brings in the
  upstream tall-screen hero CSS (the `--tall` token and the top-anchored
  `.ov-empty` front door), so the bundled editor looks different on tall
  screens.
- Comments that named `app.js` now name the dashboard scripts (`js/*.js`).
- Dashboard: repeated colours in `styles.css` are tokens (`--amber`,
  `--on-accent`, `--field`, `--inset`), with identical rendered values, and the
  remaining `document.getElementById(` calls use the `$()` helper.
- Bundled editor re-synced again: tag names now follow the PS3.6 dictionary
  (the old hand-written table mislabelled about 40 tags); see the upstream
  CHANGELOG.
- Dashboard comments trimmed to the why (security, standards, ordering
  constraints); history lives in git.
- Bundled editor re-synced to upstream `988e444`. Operator-visible: the UID
  Pattern no longer rewrites standard `1.2.840.10008.*` UIDs and asks first;
  a drop that holds no DICOM keeps the open study; opening files over unsaved
  edits asks; Extract exports the open study with its edits; the phone layout
  fits the screen; every confirm and toast is translated. The PACS hand-off now
  counts only files that actually parsed. New self-test suite `phone.js`. See
  the upstream CHANGELOG.
- Dashboard cleanup, no visible change: top-level code in `js/*.js` lost the
  two-space indent left by the removed IIFE; unused code is gone (the
  never-applied `.as-modal` pop-out styles, the `<dialog>`/action-button/
  panel-head rules, two always-hidden ✕ buttons, the no-op `reflowActive()`
  and the uncalled `seesPhi()`); static inline `style=""` attributes in
  `index.html` are classes in `styles.css`.
- Dashboard: the long functions are split into named top-level helpers, same
  behaviour: `renderStatus()` (one renderer per service card), `loadConfig()` /
  `collectConfig()` (a `fill*Form` / `collect*Form` pair per section) and
  `personCard()`.
- Bundled editor re-synced to upstream's function split and unused-CSS /
  inline-style cleanup; see the upstream CHANGELOG.

### Fixed
- **Windows: a refused connection is called refused.** The diagnostic connect
  behind a failed send gave up after two seconds, which is about how long
  Windows takes to report a closed port, so every refusal read "no reply — the
  host is off". It now waits four seconds on Windows.
- **Windows: reading the config during a Save no longer fails.** While a save
  renames over `config.json`, Windows refuses to open it; `pacs serve` starting
  at that moment stopped on "cannot be read". The read now waits out the rename
  for up to half a second, as the write already did.
- **Desktop app: no false "engine may have failed to start" once people sign in.**
  The window waited for `/api/status` to answer 200, but that endpoint needs a
  signed-in profile, so on any install with profiles it answered 401 for good and
  the app showed the error after 40 seconds while the engine was running fine. It
  now waits on the public `/api/auth`.
- **Print receiver: a modality that leaves UIDs to the printer can print.**
  Most modalities send N-CREATE for the Film Session and Film Box without an
  Affected SOP Instance UID; the print SCP answered `0x0110 Processing failure`
  to the first one and the reason went only to pynetdicom's own logger, so the
  modality showed an error and the log showed nothing. The UIDs are now minted
  and returned. A Presentation LUT is accepted, Printer Configuration Retrieval
  is answered, an N-SET on the session or film
  box succeeds, and every refusal or failure (AE not allowed, colour not
  offered, an image for a box never handed out, an empty print, a render
  failure, an exception inside pynetdicom) is logged, counted and shown on the
  card. Counters and the last print survive restarts.
- **Approving a pending item can no longer write "***" into the DICOM.** A
  profile that sees identifiers redacted posted the placeholders back as the
  patient name; withheld fields are now locked in the form and dropped by the
  engine.
- **Correcting the patient on a pending item starts a new study.** The item
  kept the StudyInstanceUID of the study it was found beside, so a corrected
  identity was filed inside another patient's study. The UID is replaced unless
  the operator chooses "Attach to the original study".
- Destination Echo honours the row's TLS box.
- Partly filled destination or modality rows are no longer dropped silently on
  save; the save is refused and the row named.
- Two Settings / Worklist probes hints were never translated.
- On narrow screens the header's address readout no longer pushes the page
  sideways, and sidebar badges stay on their row.
- The install docs `cd` into the directory `git clone` actually creates; the
  systemd recipe enables the unit so it survives a reboot.
- Activity → Logs opens on the newest lines and keeps following them; it used
  to sit on the oldest line because the backlog arrived while the tab was
  hidden.
- People: permission and identifier names are translated (they were the
  engine's English in every language), and the access token signs in as
  "Access token" rather than "API token · service". Worklist probe questions
  are written in the operator's language (probe rounds now record the calling
  AE and modality they asked with). Russian "Studies" is nominative.
- The Stuck panel's held rows (why nothing is sent, and the one edit that
  releases it) are translated; the dashboard draws them from the engine's
  `cause`, and a test keeps its copy of the sentences equal to the engine's.
- With both sidebar badges showing, Studies no longer ellipsises in Russian:
  the two badges stack in one column. Copy buttons never break across lines
  (Japanese split "コピー"), and two Russian buttons got labels that fit.
- Audit: a worklist test or a profile change is one record, not two (the
  generic `api.*` row is kept only for a refusal or failure); the remaining
  `api.*` codes, the outcomes, the engine and the access token read in the
  operator's language.
- Stopping the engine now closes the index's own database handle, so the dev
  peer's temporary folder can be deleted on Windows (it failed with the
  folder's `index.db` still open).
- Bundled editor: an edited export of a big-endian file keeps its pixel values.
- Input during page load is held back until every script has run
  (`pacs/web/js/00-gate.js`, and `js/gate.js` in the bundled editor), so a
  click or drop mid-load cannot reach a handler whose helpers load later.

## [1.1.0] — 2026-08-30

Everything added on top of the upstream **1.0.0** store-and-forward baseline.
Existing configs keep working and the defaults are unchanged — every new
listener is off until it is enabled (the instance index is the one exception:
it defaults to on, because it is a local cache and nothing reaches the network),
and a file with no routing rules is still forwarded to every enabled
destination. What is no longer true is the "store only" description: this
release also queries, retrieves, routes and de-identifies.

### Added
- **Modality registry** — `modalities` is a config list (name, AE title,
  modality, optional station name, enabled) with its own Configuration tab
  beside Destinations. An order's target is picked from it rather than typed.
  The typo that removes fails two opposite ways, and which one you get is the
  vendor's choice rather than yours: a modality that queries the worklist with
  its own AE title in `ScheduledStationAETitle` never sees an order aimed at a
  typo, while one that queries with the key empty — equally conformant — sees
  that order on *every* station. The validator refuses a blank name or AE
  title, an AE title over the DICOM limit of 16 or carrying a space or
  backslash, a quoted `"false"` for `enabled`, and two stations sharing an AE
  title case-insensitively, since the worklist compares them that way and
  those are one station to it and two to the operator. Until a modality is
  registered the field stays free text: an order that cannot be keyed in
  during an outage is worse than one aimed at a typo. Registry and
  destinations stay separate lists — a modality *pulls* a worklist from this
  appliance, a destination *receives* studies from it, and one AE title may
  legitimately appear in both. (`pacs/config.py`)
- **Worklist probe** — asks another RIS what it would hand one of your
  modalities, using that modality's own AE title, and reports where a broken
  worklist is broken. Borrowing the AE title is the point: a provider may
  answer differently depending on who asks, and that is usually the fault
  being chased. It is also why the scanner must be off the network first,
  which this code cannot verify and does not pretend to — so it is a button
  somebody presses, never a timer, it says so in the confirmation, and it is
  audited under the actor who pressed it. Five questions are asked with **one
  key relaxed at a time**, because a single answer does not locate a fault and
  a count lies: an order carrying no `ScheduledStationAETitle` reaches every
  modality, so a scanner can look scheduled while only ever seeing the orders
  nobody addressed. Each answer is split into addressed-to-this-station,
  addressed-to-nobody and addressed-elsewhere, and the verdict never reports
  "working" on a count alone. Results are a **record, not a queue**, in a
  store of their own: `pacs/mwl.py` serves every open order in the
  `OrderStore` as a worklist item, so a caught order filed there would be
  handed straight back out to this department's modalities — another
  hospital's orders, on your scanners, with no step in between that anybody
  chose. `pacs/caught.py` therefore has no status, no UID minting, no
  reconciliation and no worklist path; a flag on a shared store would only
  have made that unlikely, and only until the next change to the query reading
  it. Read-only, bounded, and shown under Activity → Caught behind
  `config.read` rather than `orders.read`: these are another system's
  patients, and the people who diagnose infrastructure are not the people who
  key orders in. The operational log carries accessions and counts, never a
  name — it is read by more people than that pane and gets pasted into support
  threads. One worklist address for the whole appliance, in Settings; blank
  means no probing. (`pacs/caught.py`, `pacs/scu.py`)
- **Test orders fill themselves in** — ticking *Test order* completes the form
  and locks what it filled: the same invented patient every time, a fresh
  `TEST-<stamp>` accession so two test orders can never collide on identity,
  and a referring of "Carino DICOM". Modality, scheduled time and target
  modality stay the operator's, being the three things a test actually varies.
  Unticking restores what was there before.
- **Profiles, capabilities and per-field identifier visibility** — optional and
  **off by default**, so an existing install behaves exactly as it did. Turning
  them on gives each person a sign-in, a set of capabilities and their own name
  in the audit trail, seeded with four editable presets (Administrator, IT,
  Radiologist, Reception). Capabilities are enforced at every endpoint, never in
  the browser: `GET /api/status` is *composed* per profile rather than filtered,
  so a receptionist's browser never receives the destination table or the storage
  paths. Identifier visibility is per field — an administrator decides which of
  patient name, ID, date of birth, sex, accession, study description and
  referring physician each profile may see, and withheld values arrive as `***`
  rather than blank. The shared `web.auth_token` keeps working as an
  administrator, so no machine client breaks. (`pacs/users.py`)
- **Audit trail** — append-only, hash-chained records of who did what, to what,
  from where, and whether it worked, with `GET /api/audit/verify` reporting the
  first break in the chain and `GET /api/audit/export` producing a verifiable
  copy. Separate from the operational log by design. Recording reads is opt-in
  (`audit.log_reads`). On by default. (`pacs/audit.py`)
- **Emergency notification** — optional outbound webhook (HMAC-signed over the
  exact bytes sent) and SMTP to per-profile addresses, so an outage reaches
  somebody who does not have the dashboard open. The message is written for its
  reader's role, and detail is gated on what that reader could have seen in the
  dashboard anyway. Off by default; no patient identifiers are ever sent.
  (`pacs/notify.py`)
- **Emergency activation authority** — `emergency.activate_by` names who may
  answer a failover (a role, one person, or nobody because `auto_activate` is
  on), and `emergency.notify` separately names who is told. Config validation
  refuses a policy nobody matching can act on.
- **Emergency RIS** — HL7 `ORM^O01` order intake over MLLP (default port
  `2575`), plus hand-keyed orders in the dashboard. Arriving studies are matched
  to open orders by Accession Number (Patient ID fallback) and archived for
  audit; image delivery is never gated on a match. (`pacs/ris.py`)
- **Modality Worklist (MWL)** — serves open orders to modalities via C-FIND
  (default AE/port `CARINOMWL` / `11114`), burning each order's Study Instance UID into the
  exam so the returned study reconciles exactly. Per-destination *No RIS* mode
  runs the worklist permanently. (`pacs/mwl.py`)
- **Emergency failover** — monitors a primary PACS by periodic C-ECHO and
  forward-failure watch; on sustained outage, prompts (or auto-activates) the
  local worklist, holds studies received during the outage, and auto-forwards
  them once the primary returns. (`pacs/emergency.py`)
- **Virtual print receiver** — answers Basic Grayscale (and Color) Print
  Management for modalities that can only print, and renders each film to a PDF
  or a Secondary Capture image (`print.layout`). Captured film lands in the
  pending review queue for an operator to identify, never auto-forwarded: a film
  carries burned-in pixels, not a PatientID. (`pacs/print_scp.py`)
- **Embedded DICOM editor** — bundled `dcmjs` tag editor / de-identifier served
  from the dashboard. Everything it loads is vendored and resolves on-origin —
  no CDN, so it works on an air-gapped network — with the third-party versions
  and licence texts recorded beside the bundles in
  `pacs/web/editor/vendor/README.md`. (`pacs/web/editor/`)

  Resynced from upstream. What is new to an operator: **burned-in pixel
  redaction**, which draws boxes over the patient banner an ultrasound or
  secondary capture writes into the image, overwrites the stored samples in
  every frame and records the PS3.15 Clean Pixel Data code — the one hole the
  de-identification story admitted to; **the PS3.15 optional profiles** (Retain
  UIDs, Device Identity, Institution Identity, Patient Characteristics, Full
  Dates) as toggles beside Anonymize, each asserting its own CID 7050 code;
  **JPEG 2000 and JPEG-LS decoding** through vendored WebAssembly, loaded only
  when a study of that syntax is opened; **nested sequences** browsable and
  editable in the tag table, where an SQ used to render as one blank row;
  **whole-study folder loading** by drop or picker, including the extensionless
  files a PACS export is made of; and **one archive instead of many downloads**
  — the old per-file loop was silently losing five files in six past ten,
  because browsers stop honouring automatic downloads.

  A later resync adds **image edits written into the stored pixels** — rotate 90°
  either way, rotate 180°, flip, and invert `MONOCHROME1` ⇄ `MONOCHROME2` — so a
  slice a modality stored on its side comes out of Download the right way up for
  every other reader, with Rows, Columns, Pixel Spacing and the patient geometry
  following the samples and a one-step undo. It also **moves redaction to the
  Edit tab**, beside those edits rather than on the Overview: the Overview is
  the tab that rewrites nothing, and redaction is the most destructive thing the
  editor does. Redaction now opens a full-screen workspace instead of working in
  a 280-pixel sidebar preview — the images that carry a burned-in banner are
  usually 256 square, and a box could not be placed over two lines of text
  accurately at that size. The Overview's ⟳ ⇋ ⇅ are unchanged and still move
  only the picture on screen, but they now say so: they sit behind a **View**
  label, because they are the same glyphs as the ones in the Edit tab that move
  the file.

  Three fixes an operator would have hit on a smaller screen: below 1000px the
  editor **dropped a whole sidebar** rather than reflowing it, which on the Edit
  tab took away Load Files, the preview, Window/Level and the image edits with
  nothing left on screen to say they existed, on Create took away every field
  the tab has, and on Extract took away the buttons that write the PNGs. The
  Edit sidebar also clipped anything below the fold with no scrollbar, so on a
  1400×900 laptop the image edits were unreachable at full width too.
  **Window/Level** now folds away and starts folded, with the current window
  kept on its header, since expanded it was taller than the image it adjusts.
  And **Download All** appears only when more than one file is loaded; with a
  single file it was the only download button on screen, named for a batch that
  did not exist.

  Also serves `.wasm` as `application/wasm` explicitly (`pacs/web.py`), because
  Python resolves MIME types from the Windows registry on Windows and `.wasm`
  is frequently absent from it.

  **This sync also restored 38 attributes to the de-identification profile.**
  Upstream had regenerated `deid-profile.js` from a source tracking an older
  edition of PS3.15 Annex E and lost them — the patient pronoun and
  gender-identity block, the alternative-calendar birth dates, the four
  diagnosis code sequences, both SR observer names and the capture-device
  identifiers, thirty-five of them marked *remove*. The copy bundled here was
  the correct one and is what upstream was repaired from, so no Carino PACS
  release ever shipped the short table. (`pacs/web/editor/deid-profile.js`)
- **Podman, natively** — `packaging/podman/carino-dicom.container`, a Quadlet
  unit that runs the same image rootless under systemd, with no compose provider
  involved. `podman compose` is a shim over `podman-compose` or Docker's own
  `docker-compose` and neither ships with Podman, so on a stock Fedora, RHEL or
  Rocky box — the distributions that ship Podman as the default engine — the
  compose path fails before it reads a line of the file. Three things are better
  on this path than on the Docker one, not merely different: `keep-id:uid=1000,
  gid=1000` maps the invoking account onto the image's baked one, so the data
  directory comes out owned by whoever ran it and the `PUID`/`PGID` build
  arguments stop mattering; `Notify=healthy` holds the unit in *activating*
  until the Storage SCP is genuinely accepting associations, so `systemctl
  start` returning means the gateway is up rather than that a process exists;
  and the logs go to the journal beside everything else on the machine. The one
  thing that is worse is that rootless cannot publish below port 1024, so
  classic DICOM port 104 needs `net.ipv4.ip_unprivileged_port_start` lowered
  machine-wide — documented rather than worked around. Verified end to end on
  Podman 5.8.4: dashboard, API, bundled editor and its WebAssembly decoders,
  a real `pynetdicom` C-ECHO on 11112, graceful stop, and data surviving a
  restart. (`packaging/podman/`, `packaging/README.md`)
- **Disk-space guard** — refuses ingest below a free-space threshold
  (`scp.min_free_gb`), on C-STORE and on STOW-RS alike, measured with
  `shutil.disk_usage` so it needs no extra dependency. (`pacs/scp.py`,
  `pacs/dicomweb.py`, and the dashboard's own reading in `pacs/server.py`)
- **Report attachment by accession** — a PDF, JPEG or PNG is wrapped in a
  standard SOP class (Encapsulated PDF / Secondary Capture) and inherits the
  identity of the study carrying that Accession Number, rather than becoming a
  dummy object. The kind is decided by magic bytes, with the extension only as a
  fallback. (`pacs/ingest.py`)
- Interface redesign and shared Carino navbar/clock.
- **Query/Retrieve SCP** — C-FIND, C-MOVE and C-GET over Patient Root and Study
  Root at PATIENT / STUDY / SERIES / IMAGE level (default AE/port
  `CARINOQR` / `11115`), answered out of the instance index so query results and
  the dashboard's study list cannot disagree. A retrieve never invents an
  instance list: anything the index knows about that cannot be read off disk is
  counted as a failed sub-operation and named in the Failed SOP Instance UID
  List. Head-less as `pacs qr`. (`pacs/qr.py`)
- **DICOMweb** — QIDO-RS, WADO-RS and STOW-RS under `/dicom-web` on the
  dashboard port, for viewers that never negotiate an association. STOW stores
  through the same filing path as a C-STORE, disk-space floor included;
  `dicomweb.allow_stow` makes it read-only and `dicomweb.cors_origins` is an
  exact-match allow-list — nothing is reflected by default, and a literal `*`
  is honoured only because the operator typed it there. `/rendered`, `/thumbnail`, bulkdata URIs and transcoding are
  answered `406` rather than approximated. (`pacs/dicomweb.py`)
- **SQLite instance index** — one row per stored file, aggregated into
  patient / study / series answers; it is what makes Q/R and QIDO usable. A
  cache, never the record: losing it costs a rescan, never an image. Fed from
  the C-STORE path and rescanned on start. (`pacs/index.py`)
- **Conditional routing** — per-study rules choosing which destinations a file
  is forwarded to, matched on modality, calling AE, station, patient ID or
  study description (case-insensitive globs, every field optional), with
  `deidentify` and `stop` per rule. Every failure path — routing off, no rule
  matched, unreadable header, a rule naming a destination that no longer exists
  — falls back to every enabled destination, because a study must never end up
  going nowhere. The one exception is the de-identification hold below.
  "Explain route" in the dashboard says which rule a given study
  would hit. (`pacs/routing.py`)
- **The de-identification hold** — a rule's `deidentify` and whether a scrub can
  actually be performed are two halves of one decision, and `routing.Decision`
  is now the only place they are put together: `destinations` is what the rules
  picked, `deid_dests` is what will actually be scrubbed, `held` is what must
  not be dialled, `sendable` is what a sender walks. When a rule asks to
  de-identify for a destination and the scrub cannot happen, that destination is
  **held — not sent to at all, rather than forwarded identified.** It is the
  single deliberate exception to "a study must never end up going nowhere", and
  it is the same safety rule from the other side: a promise to deliver is not a
  permission to disclose, and a disclosure is the one outcome no later edit can
  undo. Nothing is lost — the study stays in the outgoing folder, is never
  archived and never deleted, every other destination on the same study still
  receives it, the log raises an error naming study and destination, the
  de-identification panel says so, and the stuck panel lists held destinations
  in their own section (a held node is never dialled, so it never fails and the
  backoff list could not see it). Before this, the two halves were read in two
  different places — routing reported "de-identified" to the dashboard and to
  `/api/status` while the senders, finding no de-identifier, forwarded the study
  **identified**. Being told the scrub happened is what stopped anyone checking.
  (`pacs/routing.py`, `pacs/watcher.py`, `pacs/server.py`)
- **A hold now says WHICH of its two causes it has** — `Decision.hold_cause`,
  carried through `record_route` into the send state and out through
  `/api/stuck`, the log and "Explain route". `profile-off` is a rule asking for
  de-identification while `deid.profile` is `off`. `no-deidentifier` is a rule
  asking for it while the profile is **on** and no de-identifier could be built
  from the current settings — added with `Decision.honoured_by(deider)`, which is
  now the only supported way to settle a route against the de-identifier a
  sender actually holds. Same outcome, different remedy, and that is the whole
  point of separating them: the previous single message told every held site to
  "turn the de-identification profile on", which at a site whose profile was
  already on is advice that cannot work, and whose obvious substitute — taking
  `deidentify` off the rule — forwards the study identified. Surfaces that
  explain a hold branch on the cause and never assume one; a decision whose
  instances do not agree on a cause says so rather than picking one.
  (`pacs/routing.py`, `pacs/watcher.py`, `pacs/server.py`, `pacs/web/app.js`)
- **De-identify on forward** — PS3.15 Annex E Basic Application Level
  Confidentiality Profile applied to the copy that *leaves*, never to the stored
  original, with the retain options actually applied declared in (0012,0064).
  `basic` and `strict` profiles; HMAC-derived values, so pseudonyms are stable
  with no lookup table to lose. The site key is `deid.secret` — set through
  `POST /api/deid/secret` and redacted from `/api/config` like the dashboard
  token, because holding it turns an exported "ANON-…" set back into a lookup
  table. It does not touch pixels and does not read narrative SR text —
  burned-in demographics survive every profile. Setting the profile to `off`
  while a rule still asks for de-identification does not send those studies
  identified; it holds them (see the de-identification hold above) — as does a
  profile that is on but from which no de-identifier can be built.
  (`pacs/deid.py`)
- **Token authentication** for the dashboard API and DICOMweb — `Authorization:
  Bearer`, `X-Carino-Token`, or a session cookie carrying an HMAC rather than
  the token, with a per-IP failed-attempt limiter that never refuses a *correct*
  token (locking the only operator out of a running PACS is the worse failure).
  `pacs init --token` mints one; the dashboard can rotate it.
  (`pacs/auth.py`)
- **Docker** — two-stage image running as a non-root uid, `docker-compose.yml`
  written to be read (loopback-only publishing, `cap_drop: ALL`, read-only
  root filesystem, healthcheck), an entrypoint that prepares `/data/config.json`
  on first boot and generates the dashboard token, and a healthcheck that asks
  the dashboard for a real answer rather than checking the process is alive.
  (`Dockerfile`, `docker/`)
- **systemd packaging** — unit, sysusers and tmpfiles files plus an installer
  that provisions the service account and `/var/lib/carino-pacs`, and
  deliberately does not start the service. (`packaging/systemd/`,
  [packaging/README.md](packaging/README.md))
- **Emergency hold-and-forward pinning** — studies held during an outage are
  pinned to the primary in the send state. A routing rule may widen that
  delivery but can never revoke it, so a held copy cannot be marked delivered by
  reaching somewhere else. (`pacs/state.py`)
- **Project documentation** — [CONTRIBUTING.md](CONTRIBUTING.md),
  [SECURITY.md](SECURITY.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), issue
  templates and a pull-request template.
- **Test suites** — `tests/` covering auth, de-identification, DICOMweb, the
  index, Q/R, routing and delivery, the web auth layer, HL7 order intake and
  identity, the modality registry's validation rules, and the worklist probe,
  alongside the existing end-to-end print suite at the repo root. Every suite
  runs from its own `__main__` and prints its own totals —
  `python3 tests/test_auth.py`, and
  so on — so no counts are quoted here to go stale. The de-identification suite
  re-parses the bundled editor's `deid-profile.js` and fails if the Python and
  JavaScript profiles drift apart. Node checks live beside what they check: the
  dashboard's login flow, its stuck panel and its translation parity in
  `pacs/web/tests/`, the documentation site's own translations in `docs/tests/`.
- **The dev peer — a disposable second archive** (`pacs serve --dev-peer`,
  `pacs/devpeer.py`). One click stands up a whole second engine inside the same
  process, on `127.0.0.1` only, with its own AE title, receiver and Q/R ports
  and its own storage in a temporary folder, plus two destination rows on the
  primary: one enabled and aimed at the peer, and a disabled black hole for
  making sends fail on purpose. Store-and-forward, routing, de-identify-on-
  forward and C-MOVE can then be proved against somewhere a study actually goes.
  It is a **launch flag and deliberately not a config key**: a key would be
  editable through `POST /api/config`, so an admin token on a deployed appliance
  would be enough to switch on "spawn a second archive that stores patient
  images somewhere new". Without the flag both routes answer 404, the status
  block is absent and the nav row stays hidden; the shipped container CMD and
  the desktop launcher never pass it. Loopback is unconditional and not a
  setting. The capability is `devpeer.manage` — IT and admin, never reception or
  the radiologist. Deletion happens on exactly three occasions — an explicit
  discard, process shutdown (with an `atexit` net), and a startup sweep of stale
  `carino-peer-*` trees that runs on *every* `pacs serve` and skips any peer
  whose owner process is still alive — never on a tab closing and never on a
  timer, and every delete is guarded to a directory one level under the system
  temp folder wearing the prefix. Documented in
  [CONFIGURATION.md](CONFIGURATION.md#--dev-peer) and in the manual.
- **An opt-in version check, in the desktop app only** — the tray build can ask
  GitHub whether a newer release exists, and it asks *you* first: one dialog on
  first run, dismissing it counts as no, and no is the default, so an install
  nobody answers never makes the request. A *Check for updates* tick sits beside
  *Start at login* in the tray menu and reverses the answer at any time. What
  goes out when it is on is one HTTPS GET to the releases API, at most once a
  day, carrying a `User-Agent` because GitHub refuses requests without one — no
  identifier, no counter, no configuration, no patient data, nothing that says a
  study has ever passed through this machine. What GitHub learns is the IP
  address and roughly when the app started, and [SECURITY.md](SECURITY.md) says
  so in those words rather than calling the whole thing "no telemetry" and
  hoping nobody runs a packet capture. A failure is silent: no dialog, no log
  line, no retry, because a version check that interrupts somebody mid-shift is
  worse than one that never runs. A newer version becomes a line in the tray
  menu and a small link beside the version on Overview, both of which open the
  release page in the real browser; **nothing is downloaded and nothing installs
  itself**, which is deliberate and not a stage on the way to an updater — this
  is a medical device's neighbour, and unattended upgrades to one are somebody's
  decision, never a timer's. Tag comparison is strict `major.minor.patch`:
  anything else is not an update, so a `nightly-…` tag or a rewritten release
  cannot produce a notice, and neither can a *lower* number than the one
  running. The engine is untouched — none of this exists outside `desktop/`, so
  no Docker, Podman or systemd deployment has it to enable, and
  [packaging/README.md](packaging/README.md) keeps its original promise word for
  word. (`desktop/main.js`, `desktop/preload.js`, `pacs/web/app.js`)
- Dashboard: Query/Retrieve card, routing panel with "Explain route", DICOMweb
  settings, index status and rescan, and a token login prompt — all translated
  into the five shipped languages.

### Fixed
- **Anonymize no longer scatters a study across four patient names.** The
  bundled editor wrote Patient's Name from a placeholder drawn at random from
  one of seven culture tables — `DOE^JOHN`, `DUPONT^MARIE`, `IVANOV^IVAN` — and
  drew it inside the per-file loop, so one patient's five slices came back named
  four different people. A set of instances sharing a PatientID and naming
  several patients is not a study any reader will reassemble, and Patient's Name
  is the one attribute that has to stay constant across a de-identified study.
  It also meant the anonymized file looked exactly like a randomized one: the
  name is the first place a reader looks, and inventing a plausible patient is
  what the *Randomize* button beside it is for. Anonymize now writes
  `ANONYMOUS`, the same value in every file and every run — a DICOM value, so it
  is not translated and does not vary. PS3.15 Table E.1-1 gives (0010,0010) as
  Z/D and a dummy is what this is. Randomize is unchanged. Patient's Sex and the
  `000Y` age are unchanged too, and still governed by Retain Patient
  Characteristics. (`pacs/web/editor/index.html`)
- **A config save no longer fails because something was reading the file.**
  Windows refuses to move a file onto a destination anything else holds open,
  and CPython's `open()` never asks for `FILE_SHARE_DELETE` — so an ordinary
  reader was enough to fail the operator's Save with "Access is denied": another
  `pacs serve` starting up and reading the config, a backup agent, a virus
  scanner, a text editor. POSIX renames over an open file without noticing, so
  this was invisible on seven of the nine CI cells and intermittent on the other
  two. The move is now waited out for a bounded moment, which is nothing on
  POSIX (there is no transient to wait for) and the difference between a working
  Save and a failed one on Windows. A permission problem that is real rather
  than transient still raises, after the same short delay. (`pacs/config.py`)
- **Downloading a DICOM file no longer answers a profile that may not see the
  identifiers.** `/api/studies/file` and its manifest were gated on
  `studies.read` alone. Everything the dashboard *shows* passes through the
  identifier withholding first, so a narrowed profile reads `***` where a name
  would be — but these two routes hand over the file itself, the identifiers are
  inside its own header, and nothing on the way out can rewrite them. A profile
  configured to see only the accession number could therefore download a file
  carrying the patient's name, ID and birth date. Both routes now need every
  identifier field, refusing with the capability named. Same structural reason
  as the audit export, which already refused on those grounds: what cannot be
  redacted cannot be narrowed, so the only honest gate is the whole of it.
  (`pacs/web.py`)
- **An IPv6 wildcard bind was probed on the IPv4 loopback.** `netclaim` turns a
  wildcard into a loopback address to confirm that something is really listening
  before it refuses a port, and mapped `"::"` to `127.0.0.1` — the wrong stack.
  An IPv6-bound listener was never found, the probe reported the port empty and
  the bind was allowed, which is the silent double-bind the module exists to
  stop, reached through the module itself. A dual-stack listener hid it, because
  the IPv4 loopback reaches one anyway; an IPv6-only listener is what tells them
  apart, and is what the test uses. (`pacs/netclaim.py`)
- **One instance that could not be sent stopped all forwarding, permanently and
  silently.** pynetdicom *raises* rather than answering with a status for an
  instance it cannot put on the wire — no `(0008,0018)`, file meta carrying no
  transfer syntax, an element that will not re-encode — and an over-long UI
  value raises out of `add_requested_context` before that. All of them pass
  `is_dicom()` and `dcmread()`, and the outgoing folder is the one place third
  parties are invited to drop files. `c_store` let the exception out, against
  its own docstring, and it unwound the watcher's entire pass. That is far
  worse than it sounds: `_note_failure` is never reached, so nothing is recorded
  as failed, nothing enters backoff, the stuck panel stays empty and the
  counters stay at zero — while every file queued behind the bad one is never
  dialled again, on a three-second loop, for as long as it sits there. One
  malformed instance now costs one instance. The watcher also guards its own
  send call, so a future raise from that path cannot end a pass either.
  (`pacs/scu.py`, `pacs/watcher.py`)
- **A C-MOVE or C-GET was matched on every key the identifier carried.** PS3.4
  C.4.2.1.4.1 says a retrieve selects on the Unique Keys of its level;
  `_retrieve_rows` used them only as a presence check and then filtered on the
  lot. C-FIND answers once per study with one arbitrary value for a study-level
  attribute, so an SCU that echoes that reply into its C-MOVE sends the
  attribute back — and a study whose series disagree on it (an amended study,
  one assembled from two sources, later instances carrying a corrected name;
  nothing on the receive path normalises them) then matched only some of its own
  instances. The SCU got part of a study with a final status of Success, and the
  only log line named the harmless dropped key. The sibling WADO-RS path already
  selected on UIDs alone. A retrieve now selects on the level's unique keys and
  logs what it ignored. (`pacs/qr.py`)
- **A wildcard in a retrieve Unique Key shipped everything it matched.** The
  index sends a UID holding `*` or `?` to `GLOB`, and nothing checked the value,
  so a single malformed identifier retrieved every study it matched and reported
  Success. Refused now through the same path as an identifier with no usable
  key. Only the level's unique keys are checked — a pattern on a key that is no
  longer a filter cannot widen anything, and refusing those would reject
  retrieves that work today. (`pacs/qr.py`)
- **One non-UTF-8 byte in `audit.jsonl` stopped the engine starting.** The trail
  is read with strict UTF-8 and a bad byte raises `UnicodeDecodeError` — a
  `ValueError`, so the `except OSError` guarding the read missed it. It left
  `open()`, left `PacsServer.__init__` and left `main()`, which catches neither:
  nothing bound and every modality got connection refused, because one byte in a
  log file went bad. That is the exact inverse of the invariant stated at the
  call site — the PACS keeps running and the trail reports that it stopped
  recording. The same class escaped `read_all()`, so the verify endpoint failed
  instead of reporting the corruption it exists to report. (`pacs/audit.py`)
- **The dashboard's audit view read the entire trail to show one screenful.**
  `tail()` built every record that ever happened into a list and sliced the end
  off it. Rotation caps a file, not the trail, so the cost had no ceiling: a
  couple of years of it is hundreds of megabytes, seconds of wall clock and
  gigabytes of peak memory to render a few hundred rows — and on this appliance
  the largest process is the one holding the receiver open. It now walks
  backwards a file at a time and stops when the limit is filled. Output is
  unchanged, asserted against the previous implementation across a rotated trail
  and every filter combination. (`pacs/audit.py`)
- **A rescan that lost its database connection stopped filling the index and
  still reported a clean run.** The set of paths a rescan has walked lives in a
  SQLite temp table, and a temp table belongs to the connection that made it —
  while `_write` retries on a fresh connection after an error, and `_conn()`
  swaps connections when the database file is replaced underneath it. On either
  path the table was gone, so *every remaining batch* of that rescan failed on
  it: one transient error (a filling disk, a busy database, any IO fault) cost
  not one batch but all of them. Nothing said so. `added` is counted during the
  walk rather than by the write that stores it, and the summary line did not
  mention errors at all, so the Activity log read "Index rescan: N new" over an
  index that had quietly stopped filling — and C-FIND then answered with no
  matches, and C-MOVE Success with zero sub-operations, for studies plainly on
  disk. The seen set is now re-made on whichever connection the batch lands on,
  the purge is suppressed when it had to be re-made (it holds only what was
  walked after that point, so pruning against it would delete rows for files
  that are still there), and a run that lost batches says so and warns.
  (`pacs/index.py`)
- **The audit trail reported "intact" about files it could not read.**
  `read_all()` and the chain-head lookup both answered an unreadable file with
  `except OSError: continue`. Three things followed. `verify()` walked the
  records it could reach and returned `ok` — so the dashboard's audit banner
  stayed green while an archive full of records was invisible to it. The export
  endpoint handed an inspector a silently short trail with a 200, which is the
  one reader who cannot tell. And at startup the head could be taken from an
  older archive, or from genesis, while the live file was unreadable, so the
  next record chained to the wrong link and `verify()` afterwards reported
  tampering on a trail nobody had touched. An unreadable file is now a finding
  carried through `read_all()` like an unparseable line: `verify()` stops and
  can never return `ok` past it, the export refuses rather than emitting a hole,
  and a head that cannot be established leaves the trail shut and saying so
  instead of guessing — which heals by itself, since `record()` retries the open
  every time. Rare on Linux; on Windows a scanner or backup agent holding the
  file open is an ordinary Tuesday. (`pacs/audit.py`, `pacs/web.py`)
- **Two instances could hold one DICOM port on Windows, silently.** Winsock's
  `SO_REUSEADDR` does not mean what the POSIX constant of that name means: it
  means *sharing permitted*, and Microsoft documents a second `SO_REUSEADDR`
  bind over a first one as succeeding, across user accounts, after which "the
  behavior for all sockets bound to that port is indeterminate". Every listener
  here sets it — the four DIMSE SCPs through pynetdicom's `server_bind`, the
  HL7 listener by hand, the dashboard through Werkzeug — so on Windows all of
  them opted out of the protection the platform would otherwise have given
  them. Two engines could therefore bind 11112 together, each reporting a
  healthy receiver, with each incoming association going to whichever Winsock
  picked: a study landing in one instance's storage folder, or split across
  two, with nothing anywhere saying why. Every listener now claims its port
  exclusively before binding it, and refuses to start if something already
  holds it (`pacs/netclaim.py`). The service chooser's probe was wrong the same
  way and reported such a port as free. On POSIX none of this changes anything:
  `bind()` already refuses an occupied port, and being strict there would refuse
  a service its own restart through `TIME_WAIT`.
- **Arming emergency failover had no rollback.** The config lock around it stops
  a concurrent Save from splitting memory and file; it does nothing about a save
  that *raises*, which reaches the same split — armed in memory, not armed in
  `config.json`, and `start()` re-reads the file. The operator was then told
  failover was armed while nothing was watching the primary, which is the state
  the function's own docstring names as the thing to prevent. (`pacs/emergency.py`)
- **A failed config save left a plaintext copy of the config on disk.** The
  scratch file `save()` writes before `os.replace` carries the dashboard
  `auth_token`, `deid.secret` and the SMTP password. If the replace failed —
  read-only mount, full disk, a sharing violation — it stayed beside the config
  until the age-gated sweep removed it, unmentioned. It is now removed on the
  way out. (`pacs/config.py`)
- **C-MOVE and C-GET now check that a file is inside a storage folder before
  reading it.** Every retrieval answers from a row in the sqlite index, and the
  index is a cache rather than an authority — a stale or wrong row still names
  a path this process has the rights to open. DICOMweb had re-checked
  containment since it was written; the DIMSE side never had, so `_yield_instances`
  read whatever path the row named while a WADO retrieve of the very same
  instance refused it. Both paths now share one definition of the check
  (`dicomfs.within_roots`) over one definition of the folders
  (`Config.storage_roots`), which is the part that stops the difference coming
  back. A row pointing elsewhere is refused and reported to the SCU in the
  Failed SOP Instance UID List rather than skipped, so a short study is never
  handed back looking complete, and it is logged apart from "cannot read"
  because a containment refusal is a stale index rather than a disk fault. A
  Q/R SCP that was never told which folders are its own now serves nothing and
  says so, where the previous default was to serve any path the index named.
  Found by reading the code closely enough to document it, not by a report.

### Changed
- **Renamed: Carino PACS is now Carino DICOM, and the bundled browser tool is Carino DICOM
  Editor.** The old name described the smallest thing the appliance does, and named the very system
  most of its users already have and are not replacing — so the product introduced itself by
  claiming to be the thing it sits beside. Nothing about the DICOM services, the config format or
  the wire behaviour changed with the name. **Read the rest of this entry before upgrading.**
  - **Data directory.** A fresh install keeps config, studies and logs in `~/CarinoDICOM`. An
    existing `~/CarinoPACS` keeps being used automatically for as long as it is there: the new name
    is preferred only when it exists, so nothing has to be moved, and a stale old directory can
    never pull a migrated install backwards into an archive it had left. To adopt the new name,
    stop the service and `mv ~/CarinoPACS ~/CarinoDICOM`.
  - **Desktop app.** The application is now `Carino DICOM.app` / `carino-dicom`, with a new bundle
    id, and it installs *beside* the old one rather than over it — delete `Carino-PACS.app` once
    the new one is running. Because the application name changed, Electron's per-app data directory
    changed with it, and the folder you chose was recorded in the old one; the new app reads it
    there and carries it forward, so it comes up on the archive you already have, a custom folder
    included. It only asks again if that folder has gone — and then the default it offers is the
    `~/CarinoDICOM`-or-existing-`~/CarinoPACS` resolution above.
  - **Podman / Docker.** The image is `carino-dicom:local`, the container and the quadlet unit are
    `carino-dicom`, and the unit file is `packaging/podman/carino-dicom.container`. systemd will not
    rename a unit for you: stop and disable `carino-pacs`, remove the old unit file, install the new
    one, `daemon-reload`, then start `carino-dicom`. The unit mounts `~/CarinoDICOM`, so move the
    directory first — a container is the one deployment the fallback above cannot help, because all
    it ever sees is `/data`.
  - **The system-wide systemd service did not change.** The unit is still `carino-pacs.service`, the
    service account `carino-pacs`, the data `/var/lib/carino-pacs`. Renaming those would have left
    an installed service pointed at a `StateDirectory` systemd had just created empty, with the
    archive stranded under an account the sysusers run had removed — the outcome the data-directory
    fallback above exists to prevent, arriving through the one door it cannot guard. Those names
    belong to a machine, not to a brand.
  - **AE titles.** The storage SCP's *default* AE title is now `CARINODICOM`. A saved config keeps
    whatever it already has, so no peer's allow-list changes; only a brand-new install answers to
    the new title.
  - **What emitted objects say.** De-identified studies now record `Carino DICOM <profile> profile`
    in Deidentification Method (0012,0063) and `CARINO-DICOM` in Implementation Version Name
    (0002,0013) — the de-identifier overwrites that tag because its value names the software that
    wrote the object, so leaving it would have made every scrubbed object contradict itself. The
    print SCP reports its model as `Carino DICOM Print`, and the editor writes `Carino DICOM
    Editor` in the same places it used to write its old name.
  - **Failover alert subjects changed.** The emergency-failover mail now has a `Carino DICOM:`
    subject prefix instead of `Carino PACS:`. The sender address did *not* change (below), but if
    you route these to an on-call queue with a rule matching the subject, update the rule — this is
    the one message that must arrive.
  - **Deliberately not renamed:** the `PACS_*` environment variables, the `.carinopacs_state.json`
    auto-send ledger (renaming it would re-send the whole outgoing tree), the de-identification
    pseudonym salt (renaming it would give one patient two pseudonyms and break longitudinal
    linkage), the `carino-pacs-ready` / `carino-pacs-files` hand-off messages the editor still
    accepts from builds already in the field, the outbound webhook `User-Agent` and the failover
    mail sender that receiving systems allow-list, and every domain — the DNS cutover is separate.
- **An order now has an identity, and ORC-1 is read.** Every `ORM` created a
  new order: nothing read the order control code, and nothing recognised a
  message as being about an order already here, so a repeat, an amendment and
  a cancellation all landed as duplicates. Seeding the manual's demo with
  three orders four times produced twelve open orders, which is how it was
  found. Untidy on an emergency trickle; on a live feed it is the failure this
  codebase is written against — two open orders for one accession carry two
  different Study Instance UIDs, the modality burns whichever the worklist
  handed it into the exam, and reconciliation then closes one order and
  orphans the other permanently. An order is identified by placer order number
  (ORC-2), filler order number (ORC-3) or accession, tried in that order and
  matched *independently* rather than as one composite key, because the filler
  number is routinely absent from the first message and present in the second
  and a composite would make that pair look like two orders. `CA`, `OC`, `CR`,
  `DC` and `OD` cancel; **everything else, including codes never seen before,
  upserts** — an unrecognised code treated as an upsert leaves an extra open
  order, which is visible and can be cancelled by hand, while treated as a
  cancel it would close a live order silently and the exam would simply never
  be performed. Four things an amendment must not do, each now a test: re-mint
  the Study Instance UID, which the modality may already have stamped into an
  exam; blank a field it does not carry, since a status message is nearly
  empty and writing its blanks over a full order erases the demographics the
  technologist is reading (the HL7 path takes non-empty values only; the
  dashboard's edit still clears, because an operator removing a wrong target
  modality has to be able to); wipe `station_aet`, which no `ORM` carries and
  whose loss sends the order back to every station; or reopen a closed order.
  A cancel for an order this PACS never received creates nothing — a phantom
  row would be a fact about the feed rather than about this department — but
  it is logged and counted, so a feed that is all no-ops does not read as
  silence. `/api/status` gains `orders_amended`, `orders_cancelled` and
  `orders_noop` beside `orders_in`, which now counts creations only.
  (`pacs/ris.py`)
- **Carino ends only the orders it created.** Provenance is the authority
  boundary: it may complete and withdraw what it created, while an order the
  real RIS created belongs to the RIS — this appliance serves it on a worklist
  and notices its study arriving, but does not decide the exam is off, and an
  order the RIS never completes is the RIS's business rather than a fault
  here. `origin` is an explicit field (`ris`, `carino-manual`, `carino-test`)
  instead of a prefix match on the `source` display string, which was doing
  load-bearing work it was never meant to; orders written before the field
  existed are stamped from their source on load, once. `close_order()` refuses
  an order of RIS origin and says where to cancel it instead. Relaying an
  ORC-1 cancel the RIS itself sent stays allowed — that is repeating the
  owner's decision rather than making one — and is recorded as
  `cancelled-by-ris` so the panel never credits it here. The close reasons are
  now constants (`matched`, `captured`, `cancelled-by-ris`, `cancelled-here`),
  because a study that arrived and somebody giving up both used to render as
  "cancelled", and a view that cannot separate those cannot be used to
  troubleshoot anything. Test orders are their own origin rather than sharing
  the manual one: a test order behaves identically all the way through, which
  is the point of testing with it, so the only thing separating it from a real
  patient's exam is a tag — and during an outage that tag is the most
  important thing on the row. Delete stays available on a RIS order, being
  housekeeping on this appliance's copy rather than a claim about the exam;
  cancelling asserts the exam is not happening, which is the only thing here
  that was ever the RIS's to say. (`pacs/ris.py`)
- **The dashboard's twelve sidebar rows are six.** Nine of the twelve were
  three questions about one pile of files, four things you set at
  commissioning and two ledgers; they are now Studies (History | Pending |
  Stuck), Configuration (Destinations | Routing | Settings | Modalities |
  People) and Activity (Logs | Audit | Caught), with Overview, Services and
  Orders unchanged. The nav needed 745px of column and got 674px at 1366×768 —
  an ordinary clinic resolution — so Audit and Sign out sat below a fold
  nothing announced. `data-cap` became a space-separated OR-list, and both
  halves are load-bearing: a merged row appears if the profile holds *any*
  capability its tabs need, and each tab is then gated on its own, because a
  Radiologist holds `routing.read` and the Settings pane behind that row
  carries the shutdown control and the API token. The absorbed panels keep
  their ids on the panes, so `#dlgStuck` still resolves. The URL tracks panel
  and tab (`#studies/stuck`) with `pushState`, so Back works and old `#dlgXxx`
  spellings still resolve. Count badges are real buttons beside the row rather
  than spans inside it, so a keyboard can reach them. Overview tiles leading
  to a forbidden panel render as plain readouts instead of dead clicks. The
  `.wrap` cap went 1180px → 1400px, since on the 1920px wall screens this
  appliance is sold for, 39% of the glass stayed dark. (`pacs/web/`)
- **The service chips are disabled rather than hidden for a profile without
  `services.control`.** Service state is not privileged — receiver, watcher,
  printer, mwl and qr are deliberately absent from `_STATUS_GATES` in
  `pacs/web.py`, so they reach every profile — and these chips are the only
  always-on-screen sign that the receiver died, for the two people standing
  nearest the modality. What was wrong was the click: six unconfirmed service
  stops in the permanent chrome, which the server then refuses with a 403
  anyway. Keep the dot, take the switch.
- **The manuals are re-shot for the six-panel dashboard**, all fifty-one
  figures captured from a live instance, with every passage that told a reader
  to click a sidebar row that is now a tab rewritten in three languages at the
  same anchors. The prose gained a description of the dashboard's actual
  shape, which the manuals never had. A verification pass found the alt text
  was describing the *previous* screenshots — the failure mode that directory
  exists to prevent — and it was corrected against the new images by opening
  them.
- **The landing page fits on one screen.** It was 2.5 screens at 1080p and 3.6
  on a 1366×768 laptop, which is the size the laptop in a reading room
  actually is. Everything below the fold is a `<dialog>` opened from a row of
  buttons: nothing was deleted and nothing is fetched, so it is still one
  Ctrl-F and still indexed. Twenty-four of twenty-five language-and-viewport
  combinations fit in one screen; Russian at 1280×720 needs 27px more and
  scrolls. Nothing forbids scrolling — no `overflow:hidden`, no fixed `100vh`,
  no `justify-content:center` on the hero, each of which would clip content
  for a reader at 200% zoom. The page is *sized* to fit and degrades into an
  ordinary scrolling page when it cannot.
- **The sign-in gate keeps its question when the language changes.**
  `#authTitle` and `#authLede` carry the token wording in the markup, and
  `setGateMode()` overwrites them at runtime for whichever shape the gate is
  in — so the language pass, which rewrites every `data-i18n` node from the
  markup, put the token question back over a screen showing no token field:
  "This PACS needs its access token" above four profile buttons. Anyone
  switching language at the gate saw it, which is the one moment a reader is
  most likely to.
- **One mark instead of two.** The favicon was a hand-drawn face and the
  desktop icon a concentric aperture, so the product shipped two unrelated
  logos. Both are now the same bold C: legible at 16px, which is the only size
  the mark is really seen at, and gold rather than black, so it survives a
  dark tab strip. `make_icon.py` draws it from constants rather than tracing a
  bitmap and now writes the mac and windows bundles itself — not for tidiness,
  but because ImageMagick writes a bare PNG under an `.icns` name: it exits
  clean, `identify` reads it, and macOS loads nothing. The `.icns` written
  here carries the same eight member types as the one that shipped before,
  every payload decodes at the size its type code promises, and the `.ico`
  gained six sizes while losing 11KB, the `auto-resize` path having emitted
  uncompressed BMP entries. (`desktop/assets/make_icon.py`)
- **The emergency prompt is acknowledged per person, not globally.** It was one
  flag, so a receptionist clearing a pop-up they could do nothing about took it
  off the radiologist's screen and off IT's at the same time — and the
  radiologist was the one who was going to forward the study somewhere it could
  be read. Each person is now asked, and answers, for themselves; the prompt
  text follows their role.
- **A restricted profile is refused DICOMweb and the audit export** rather than
  served identifiers it may not see. QIDO answers in DICOM tag keys and WADO-RS
  in raw Part 10 bytes, so the redactor cannot reach either; an audit export has
  to carry records exactly as written or the chain cannot be checked against it.
  Both refusals name what they would take. Unrestricted profiles and the access
  token are unaffected.
- **`POST /api/config` no longer accepts the profile list**, and re-checks
  `deid.manage` against what a save actually changes. Both are escalation paths
  out of `config.write`, which the IT preset holds: without the first, posting a
  document with an extra admin row would be a two-line path to full control.
- **Documentation corrected where it had become false.** README and SECURITY.md
  claimed no user management and no per-user audit trail; both now describe what
  exists and, more importantly, what it still does not do — the audit chain
  cannot detect truncation of its own tail, and there is still no encryption at
  rest. SECURITY.md gained *Why encryption at rest is deferred*, which argues
  for full-disk encryption underneath rather than an application-level scheme
  whose key would sit on the same disk as the data.
- **Carino Bridge** — the ✎ *Edit tags* hand-off to Carino DICOM Editor now goes
  through the shared `carino-bridge.js` used across the fleet, instead of a
  hand-rolled exchange on each side. The bundled same-origin editor behaves as
  before; an editor on another origin (`web.editor_url` pointing at a public
  build) now names the sending host and asks the operator once before loading
  a study, since the editor previously accepted files from any page that
  opened it. Older builds on either side keep working — the two ends settle on
  the old message format when one of them only speaks that. The editor now
  reports what it managed to parse rather than what it was handed, so a study
  `dcmjs` cannot read no longer announces itself as loaded.
- Description updated from "store-only PACS" to "store-and-reconcile PACS."
- Desktop package license corrected from **MIT** to **AGPL-3.0-or-later** to
  match the repository LICENSE.
- `__version__` bumped `1.0.0` → `1.1.0`.
- **The dashboard refuses to start off loopback with no token.** `web.host` at
  `127.0.0.1` still needs no credential; anything reachable from the network
  with an empty `web.auth_token` is now a hard startup error, checked before
  anything binds, and the same combination is refused at config-save time and by
  the container entrypoint. That address is the one mistake that publishes
  patient studies, storage paths and `/api/shutdown` to the LAN.
- **SIGTERM now unwinds the way Ctrl+C does.** Without a handler the process
  died where it stood: listeners never stopped, associations cut mid-transfer,
  the index writer's backlog dropped — and SIGTERM is what `docker stop` and
  `systemctl stop` send. Measured after the fix, both signals stop a running
  engine in about half a second, exit `0`, and end the log with the receiver
  stopping. The systemd unit's `KillSignal=SIGINT` was the workaround for the
  old behaviour and has been removed, so every supervisor now takes one shutdown
  path; drop the line from any local copy of the unit. The signal-converting
  wrapper the macOS notes used to require is likewise no longer needed.
- **README rewritten.** It described a store-only PACS that no longer exists.
  It now says what the project is for (degraded-mode operation: print-only
  modalities, hand-keyed accessions, a primary that went down), when to use
  Orthanc or dcm4chee instead, what has and has not been verified, and what it
  does not do — no encryption at rest, no user management, no per-user audit
  trail, not a medical device.
- `config.json` is written atomically at `0600` (`O_EXCL` + `O_NOFOLLOW`) and
  log files are created at `0640`: both carry patient identifiers, and the log
  files also carry the AE titles of every node the box talks to. Each save
  writes its own scratch file — `config.json.tmp.<pid>.<random>`, swept when
  stale — instead of the single shared `config.json.tmp` two concurrent savers
  used to fight over, one unlinking the other's file mid-write and leaving a
  config that would not load. The service account therefore needs write access
  to the *directory* holding `config.json`, not just to the file.
- Boolean config values are type-checked on load. A JSON `"false"` string read
  as **true** everywhere, which silently enabled things nobody enabled.
- Duplicate destination names are rejected. The name is the join key for routing,
  send state, retry backoff and the archive gate, so two destinations sharing one
  collapsed into a single entry — the study was marked delivered when *one* of
  them got it and the other node silently never received the images.
- The bundled editor's PS3.15 Table E.1-1 was regenerated from the standard as
  published: 617 → 656 attributes. The previous extract tracked an older edition
  and was short 35 rows, including the whole (0010,0011)–(0010,0047)
  pronoun/gender-identity block and the four diagnosis code sequences. The three
  alternative-calendar birth/death dates are now removed as well — their VR is
  LO/CS rather than DA, so a full date of birth survived anything keying off the
  table or the VR.
- The archive gate only judges files the current pass actually routed. A route
  recorded under yesterday's destination list is evidence about yesterday's
  config, and archiving on it is how a study reaches nobody and is deleted for
  it.

### Verification

- The automated suites listed above pass, and cover the index, routing, auth,
  de-identification, DICOMweb, Q/R and the print SCP end to end. The routing
  suite drives the real folder watcher — send state, retry, the archive gate,
  emergency pinning, the de-identification hold — mostly against a recording
  C-STORE stub, and where the wire is the evidence it forwards to a real Storage
  SCP on loopback and reads back the instances that landed on its disk. That is
  what settles "the held study did not leave" and "the copy that left was
  scrubbed"; a decision object asserting either proves nothing.
- HL7 order intake now has a suite of its own, covering identity, the ORC-1
  control codes, what an amendment must not overwrite, provenance and the
  cancel authority, the concurrency case a thread-per-connection listener
  makes real, and one pass through the MLLP handler itself. The Modality
  Worklist has no suite of its own, but its C-FIND serving is now genuinely
  exercised: the worklist-probe suite stands up a real `MwlSCP` over a socket
  and queries it, rather than mocking an answer that would only agree with
  itself. That coverage is incidental — shaped by what the probe needs to ask,
  not by what MWL needs proved — so treat it as evidence the wire works and
  not as a conformance suite. The failover monitor still has one regression
  test in the web-auth suite and none of its own, and remains the part of this
  release exercised by hand only.
- The mac and windows icon bundles are verified **structurally, not by loading
  them**: the `.icns` carries the same eight member types as the one that
  shipped in 1.0.0 and every payload decodes at its declared size, but nothing
  has opened either file on macOS or Windows. Tagging a release runs
  `desktop-build.yml` across the whole matrix below, which is the first real
  test of both.
- The desktop matrix is one runner per operating system **and architecture**
  rather than one per operating system, because the engine inside the shell is
  a PyInstaller freeze and PyInstaller builds for the machine it runs on: Linux
  x86-64 and arm64, macOS Intel and Apple Silicon, Windows x64 and arm64. Every artifact
  names its architecture in the filename now — electron-builder's default
  pattern omits that token from the x64 build, which meant two Windows jobs
  would have written the same filename over each other and no download page
  could tell an Intel `.dmg` from one built before any of this mattered.
  **None of the arm64 builds has been launched on arm64 hardware, and neither
  has the Intel `.dmg`.** What the workflow proves is that they packaged; it
  proves nothing about whether they start. The two arm64 legs are marked
  experimental for that reason, which lets them fail a manual build without
  taking their siblings down; a tag build is never forgiving, because a release
  that goes out missing an installer must go out red. Windows on arm64 is built
  but is not what the website offers a Windows visitor: that machine runs the
  x64 installer under emulation, so x64 is the answer that always works there
  and arm64 is a speed improvement for anyone who goes looking for it.
- **Nothing here has been validated against clinical equipment by anyone.**
  Development and testing use `pynetdicom`'s own SCU/SCP tools and synthetic
  studies, which proves protocol conformance and promises nothing about a
  specific modality.
- The Docker image, the compose file and the systemd units are Linux-only and
  are new in this release; treat a first deployment as something to watch rather
  than something proven. Nothing in this release has been through a formal
  validation of any kind, and none of it is a medical device.

## [1.0.0] — 2026-07-09

Upstream baseline. Store-and-forward only.

### Added
- **Storage SCP** — accepts C-STORE / C-ECHO and files studies to disk,
  optionally organised by Patient / Study / Series.
- **Auto-send watcher** — forwards new `.dcm` files to N remote nodes via
  C-STORE with per-host retry.
- Single `config.json`, head-less CLI, and local web dashboard.
- Optional TLS transport (TLS 1.2+), `allowed_aets` calling-AE filter.
- Cross-platform desktop packaging (Windows / macOS / Linux) via Electron +
  PyInstaller.
