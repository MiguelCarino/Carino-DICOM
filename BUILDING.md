# Building Carino DICOM

A release is the desktop app (Electron 31 around a PyInstaller-frozen copy of the Python engine) as
installers for Linux, macOS and Windows, plus one SPDX SBOM per build. A `v*` tag pushed to Forgejo starts
`.forgejo/workflows/release.yml`, which builds Linux x86-64 on the Beelink and macOS Arm64 on the Mac and
attaches the files to the Forgejo release. A frozen Python cannot be cross-built, so every OS and every
architecture needs its own machine: the three that Carino has no machine for (Linux Arm64, Intel macOS,
Windows) are built on GitHub by `.github/workflows/desktop-build.yml` once the tag is published there, and
exist only on the GitHub release.

## Release files

| Platform | Architecture | Files | Built on | Job |
|---|---|---|---|---|
| Linux | x86-64 | `Carino-DICOM-<v>.AppImage`, `carino-dicom-desktop-<v>.x86_64.rpm`, `carino-dicom-desktop_<v>_amd64.deb`, `carino-dicom-linux-x64.spdx.json` | Beelink (`docker`, python:3.12-bookworm, Node 22 from nodejs.org) | `linux-x64` |
| macOS | Arm64 | `Carino-DICOM-<v>-arm64.dmg`, `Carino-DICOM-<v>-arm64-mac.zip`, `carino-dicom-mac-arm64.spdx.json` | Mac (`macos`, Homebrew python3.12, or 3.13) | `mac-arm64` |
| Linux | Arm64 | `Carino-DICOM-<v>-arm64.AppImage`, `carino-dicom-desktop-<v>.aarch64.rpm`, `carino-dicom-desktop_<v>_arm64.deb`, `carino-dicom-linux-arm64.spdx.json` | GitHub (ubuntu-24.04-arm, Python 3.12, Node 20) | `desktop-build.yml` on GitHub |
| macOS | x86-64 | `Carino-DICOM-<v>.dmg`, `Carino-DICOM-<v>-mac.zip`, `carino-dicom-mac-x64.spdx.json` | GitHub (macos-15-intel, Python 3.12, Node 20) | `desktop-build.yml` on GitHub |
| Windows | x86-64 | `Carino-DICOM-Setup-<v>-x64.exe`, `carino-dicom-win-x64.spdx.json` | GitHub (windows-2025, Python 3.12, Node 20) | `desktop-build.yml` on GitHub |
| Windows | Arm64 | — | not built | — |

Each Forgejo job attaches `SHA256SUMS-<job>.sig`: its files' hashes with the version and channel, signed with
Carino's build key. The SBOM names carry no version.

Testing builds: release.yml also builds `main` every night (09:00 UTC) when it has commits since the last
one, and whenever it's started without a tag (`git/ci run Carino-DICOM release.yml`). Each is the Forgejo
pre-release `testing-<YYYYMMDD>.<run>`, `<v>` = the newest tag, then `+testing.<YYYYMMDD>.<run>`
(`1.3.0+testing.20261127.12`): written into the job's `pacs/__init__.py` and given to electron-builder on its
command line, never committed. The newest five are kept. They have `linux-x64` and `mac-arm64` only: the
GitHub legs never see them.

## Release a version

1. Bump the version. It is written out in `desktop/package.json` (and `desktop/package-lock.json`),
   `pacs/__init__.py`, and in the `expect` lists of `.github/workflows/desktop-build.yml` (a name left at
   the old version fails its "Verify" step). `.forgejo/workflows/release.yml` checks the tag is the version
   in both files.
2. Tag and push to Forgejo:
   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```
   `plan` makes the Forgejo release (a pre-release when the tag has a hyphen, e.g. `v1.5.0-rc1`), then
   `linux-x64` and `mac-arm64` run in parallel and attach their files. While the Mac's runner
   is offline, `mac-arm64` waits in Forgejo and the Linux files are attached already. See the runs with
   `git/ci runs Carino-DICOM` (git/ci is in carino/beelink).
3. Build a tag's files again: `git/ci run Carino-DICOM release.yml tag=vX.Y.Z` (without `tag`: a testing
   build of `main`), or re-run the tag's run from its page in Forgejo. A re-run replaces files with the same
   name.
4. Publish to GitHub: Forgejo → Carino-DICOM → Actions → **publish** → Run workflow on `main`, with
   **release** `vX.Y.Z` (`.forgejo/workflows/publish.yml`). It pushes the tag to GitHub (never forced) and
   creates or updates the GitHub release from the Forgejo one: name, notes, pre-release flag and every
   file. Pushing a tag to Forgejo publishes nothing by itself. With **release** empty it pushes `main` only.
5. The tag reaching GitHub starts `.github/workflows/desktop-build.yml` there: it builds `linux-arm64`,
   `mac-x64` and `win-x64`, and its `release` job uploads them to the same GitHub release with `--clobber`
   (or creates the release, `--prerelease` for a hyphenated tag and `--latest` otherwise, if it gets there
   before Forgejo's publish). Run by hand from GitHub's Actions tab (`workflow_dispatch`), it only builds
   artifacts and publishes nothing.

CI: `.forgejo/workflows/ci.yml` runs on every branch pushed to Forgejo (syntax gate in python:3.12-trixie,
the test suite on Python 3.10–3.15 in python:<v>-trixie, and on `main` only the Mac with Homebrew's
python3). `.github/workflows/ci.yml` runs the suite on Windows (Python 3.10 and 3.14, `windows-latest`) for
`main` pushed to GitHub and for pull requests opened there.

## Build by hand

Builds for others come from Forgejo's runners only (and GitHub for the three legs above). Build on your own
computer only to test. There is no cross-building: you get installers for the OS and architecture you build
on.

### Run from source (no build)

Needs Python 3.10+ (3.10–3.15). Nothing is compiled.

```bash
./setup.sh            # once: creates .venv and installs requirements.txt  (Windows: .\setup.ps1)
./run.sh serve        # dashboard at http://127.0.0.1:8042                  (Windows: .\run.ps1 serve)
./run.sh receive      # storage SCP only
./run.sh send         # folder auto-forward only
./run.sh echo --host 10.0.0.5 --port 104 --aet REMOTE
```

`setup.sh` uses `$PYTHON` if set (`PYTHON=python3.12 ./setup.sh`); `setup.ps1` uses `py`, else `python`.

The desktop app in dev mode runs against that `.venv`, no build needed:

```bash
cd desktop && npm install && npm start
```

### Freeze the engine (every platform)

The installers bundle Python, so the target machine needs nothing. Freeze first; `desktop/build/before-build.js`
stops electron-builder if `desktop/engine/pacs-engine` is missing.

Use Python 3.10–3.13: on 3.14 `requirements.txt` skips `pyjpegls` (no wheels), and the engine loses JPEG-LS
encoding. The releases freeze with 3.12.

> **Freeze with the venv that has the project's dependencies.** A bare Python gives an app that starts and
> then fails with `ModuleNotFoundError: No module named 'pydicom'`; `packaging/pacs-engine.spec` now stops
> with "Cannot freeze Carino DICOM: missing dependencies". A `.venv` copied from another folder is broken
> (absolute paths): delete it and run `setup.sh` again in that copy.

```bash
rm -rf .venv
PYTHON=python3.12 ./setup.sh
./.venv/bin/pip install --only-binary=:all: -r requirements.txt pyinstaller
./.venv/bin/python -m PyInstaller packaging/pacs-engine.spec --distpath desktop/engine --workpath build/pyi --noconfirm
```

Windows: `.\.venv\Scripts\pip install ...` and `.\.venv\Scripts\python -m PyInstaller ...` with the same
arguments. `--only-binary=:all:` is what the workflows use: a dependency that loses its wheel for one
platform fails pip instead of building from source.

Then package, with the architecture given explicitly (with no flag electron-builder uses the machine's own,
which is how v1.1.0-rc02 shipped an arm64 dmg and no Intel one). Output lands in `desktop/dist/`.

### Linux (x86-64)

Prerequisites: Python 3.12 (3.10–3.13), Node 20+ (the release uses 22), `rpmbuild` for the `.rpm`;
electron-builder brings its own fpm and appimagetool. Fedora (in a toolbox on an Atomic desktop):
`sudo dnf install python3 python3-pip python3.12 nodejs nodejs-npm rpm-build libxcrypt-compat dpkg fakeroot fuse-libs`.
Debian/Ubuntu: `sudo apt install python3 python3-venv python3-pip nodejs npm rpm fakeroot libfuse2`
(`libfuse2t64` on Debian 13 and Ubuntu 24.04+).

```bash
# after freezing the engine
cd desktop && npm install
npx --no-install electron-builder --linux --x64 --publish never
```

Gives `Carino-DICOM-<v>.AppImage`, `carino-dicom-desktop-<v>.x86_64.rpm`, `carino-dicom-desktop_<v>_amd64.deb`.
The release builds in Debian bookworm, so its engine needs glibc 2.36 or later; a build on a newer distro
needs that distro's glibc. SBOM: `python packaging/make_sbom.py --out sbom/carino-dicom-linux-x64.spdx.json`
(from the venv, after freezing).

### Linux (Arm64)

On an arm64 Linux machine, the same steps with `--arm64`. electron-builder's downloaded fpm is x86 only,
so install a native one (needs Ruby) and tell electron-builder to use it, as `desktop-build.yml` does:

```bash
sudo gem install --no-document fpm
cd desktop && npm install
USE_SYSTEM_FPM=true npx --no-install electron-builder --linux --arm64 --publish never
```

### Windows

On Windows x64: Python 3.12 and Node (`winget install --id Python.Python.3.12 -e`,
`winget install --id OpenJS.NodeJS.22 -e`), then `.\setup.ps1`, freeze as above, and:

```powershell
cd desktop; npm install
npx --no-install electron-builder --win --x64 --publish never
```

Gives `Carino-DICOM-Setup-<v>-x64.exe` (NSIS; the name is set by `build.nsis.artifactName` in
`desktop/package.json`).

### macOS

Prerequisites, Homebrew only: `xcode-select --install`, `brew install python@3.12 node`, then
`PYTHON=python3.12 ./setup.sh` and freeze as above.

```bash
cd desktop && npm install
npx --no-install electron-builder --mac --arm64 --publish never   # on Apple silicon
npx --no-install electron-builder --mac --x64 --publish never     # on an Intel Mac (needs an Intel Python)
```

Gives `Carino-DICOM-<v>-arm64.dmg` and `Carino-DICOM-<v>-arm64-mac.zip` (Intel: `Carino-DICOM-<v>.dmg`,
`Carino-DICOM-<v>-mac.zip`). Check the bundle as the release does:
`codesign --verify --deep --strict --verbose=2 desktop/dist/mac-arm64/Carino-DICOM.app`.

## Notes

- **Signing:** builds are unsigned unless these secrets are set: `CSC_LINK`, `CSC_KEY_PASSWORD` (a `.p12`,
  base64; macOS and Windows) and `APPLE_ID`, `APPLE_APP_SPECIFIC_PASSWORD`, `APPLE_TEAM_ID` (notarization,
  `desktop/build/notarize.js`). On Forgejo they are carino org secrets (used by `mac-arm64`); on GitHub,
  repository secrets (used by `desktop-build.yml`). Only non-empty ones are passed on: an empty `CSC_LINK`
  makes electron-builder fail instead of building unsigned. unknown: whether any of them are set today.
- **Unsigned macOS app:** without a Developer ID, `desktop/build/adhoc-sign.js` ad-hoc signs the bundle so it
  runs on Apple silicon. Gatekeeper still blocks the first launch of a downloaded copy: open it once, then
  System Settings → Privacy & Security → **Open Anyway** (right-click → Open no longer works on macOS 15+).
  If there is no button or macOS says "damaged": `xattr -dr com.apple.quarantine /Applications/Carino-DICOM.app`.
  1.2.0 and earlier were not signed at all and can be refused on Apple silicon; use 1.2.1 or later. Every
  macOS release build checks `codesign --verify --strict` and starts the app (and the engine's `--version`)
  before attaching it.
- **Mac runner Python:** `mac-arm64` takes `python3.12`, else `python3.13`, else `python3` if below 3.14,
  and stops otherwise (`brew install python@3.12`). The `hdiutil detach … Resource busy` failure seen on
  GitHub's Intel leg is covered by three tries of electron-builder; Spotlight is switched off there
  (`sudo mdutil -a -i off`) but not on the Mac.
- **Windows Arm64:** no leg, because `pylibjpeg-openjpeg`, `pylibjpeg-rle`, `pylibjpeg-libjpeg` and
  `pyjpegls` publish no `win_arm64` wheels. The comment in `desktop-build.yml` says
  `Carino-DICOM-Setup-<v>-arm64.exe` is built on a Windows ARM machine and attached to the GitHub release
  by hand. unknown: whether that is still done.
- **Linux Arm64 on GitHub** is marked `experimental`: it may fail a `workflow_dispatch` run, never a tag build.
- **No `.rpm` or `.deb` locally?** electron-builder skips or fails a target whose tools are missing:
  `rpm-build` + `libxcrypt-compat` for the `.rpm`, `dpkg` + `fakeroot` for the `.deb`, `fuse-libs`/`libfuse2`
  to run the AppImage (or `--appimage-extract-and-run`). One target only: `npx electron-builder --linux rpm`.
- **The AppImage adds itself to the app menu** on each start (`~/.local/share/applications/carino-dicom.desktop`
  and `~/.local/share/icons/hicolor/512x512/apps/carino-dicom.png`, under `$XDG_DATA_HOME` if set), so GNOME
  on Wayland shows its icon. It follows the AppImage, disappears once the AppImage is deleted, is removed once
  the `.deb`/`.rpm` is installed, and never overwrites a `carino-dicom.desktop` without the
  `X-Carino-AppImage=true` line.
- **What the engine bundles:** `packaging/pacs-engine.spec` freezes `docs/manual/` in, served at `/manual/`;
  `docs/manual/tools/` is held back (as in `.dockerignore`: change both together). Don't change a path in
  `docs/manual/` to suit one host; `tests/test_manual.py` checks both. In a packaged build the config and
  data folders live in the per-user data directory (`~/.config/Carino DICOM`, `%APPDATA%\Carino DICOM`),
  and an upgrade reads the old `Carino PACS` directory once (see the rename entry in `CHANGELOG.md`).
- **`.gitattributes`** keeps `pacs/web/editor/**` byte-exact (`-text`): its `sbom.spdx.json` pins a SHA-256 per
  file, and a CRLF checkout on Windows would ship altered bytes.
- **Clean slate:** `./reset.sh` (`-y` skips the prompt) deletes `~/CarinoDICOM/`, `~/CarinoPACS/`, `.venv/`,
  `build/`, `desktop/{node_modules,dist,engine}`, `__pycache__/` and Electron's userData for both app names,
  then prints the rebuild commands. Source is not touched.
- **Stopping the service:** dashboard Settings → **Shut down service** (`POST /api/shutdown`), the tray menu's
  **Quit**, or `Ctrl+C` / `curl -X POST http://127.0.0.1:8042/api/shutdown` headless.
- **Website:** `docs/` is the landing page (`docs/CNAME`: dicom.carino.systems). Its download buttons read the
  latest GitHub release; with no API answer they fall back to `PINNED_TAG` in `docs/app.js` (v1.3.0 now),
  which is updated by hand. unknown: where the site is served from now (GitHub Pages from `main`/`docs` per
  the old instructions).
