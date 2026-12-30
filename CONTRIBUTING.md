# Contributing

Backpost is a Python app (package `backpost/`) with a React and TypeScript UI (`ui/`) built into
`backpost/static/ui/`. It runs on Windows only.

## Set up

You need Windows, Python 3.15 (x64, standard GIL build, 3.15.3 with SQLite 3.53.4) and Node.js with npm. The UI build needs Node.js 20.19 or a later 20 version, or
22.12 or later.

```
py -3.15 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

Build the UI bundle:

```
cd ui
npm ci
npm run typecheck
npm run build
cd ..
```

`npm run build` writes `backpost/static/ui/` (build output, not in git).

## Run from source

Quit any running copy of Backpost from the tray. In PowerShell, run this command from the repository root:

```powershell
.\.venv\Scripts\python.exe -m tools.run_source "$env:LOCALAPPDATA\Backpost-Source"
```

Use a new, writable folder outside the checkout. The launcher creates it if needed. Run the same command each
time to reuse it. Do not point it at an installed app’s data or change the data folder in Settings.

The launcher starts the window, tray and watcher. To check the first run, look for `config.yaml` and
`backpost.db` in `Backpost-Source\data`. The watcher also writes its logs there under `logs`. The new configuration
has no account and turns backups off. Setup asks which player you are after your first match.
`config.example.yaml` lists the settings you can edit.

The launcher keeps settings and Epic sign-in state in `Backpost-Source\Local\Backpost`. It does not isolate the
game or its replays. A source run makes no update check or Start with Windows shortcut.

Use the launcher, not `python -m backpost app` alone. The latter can use an installed app’s settings or default
to the checkout, where Backpost refuses to create a database. The launcher also lets the watcher import the
source package from its separate working folder.

Never commit the source data folder, a `.replay` file or a diagnostics zip. They can contain player names and ids.

## Check your changes

Run the UI typecheck and build, then the fast tests, on Windows before opening a pull request:

```
npm --prefix ui run typecheck
npm --prefix ui run build
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q -m "not slow"
```

The fast tests do not need FFmpeg. A full `pytest` run includes three slow tests in `tests/test_preview_clips.py`
that cut, crop and recover previews. These tests need `ffmpeg` on `PATH` with the `libx264` encoder.

Then follow [Run from source](#run-from-source) to verify your change.

## Build an installer

`tools/build_release.py` builds the UI bundle, a PyInstaller folder with `Backpost.exe` and `backpost-engine.exe`
(`packaging/backpost.spec`), and a Velopack package with `BackpostApp-win-Setup.exe`. It also needs
`pip install -r requirements-build.txt` and the `vpk` .NET tool in the version that `requirements-build.txt` pins for
`velopack`: `dotnet tool install -g vpk --version <version>`. The installer is not signed.

The build packs the Python runtime and packages that are installed. It refuses a wrong Python version or
architecture, a free-threaded build, an SQLite with the WAL-reset fault or that cannot be read, a packed
`sqlite3.dll` that differs from the build Python, a package whose version differs from `requirements.txt` or
`requirements-build.txt`, a `THIRD_PARTY_NOTICES.md` that names another version, and, for a package, a `vpk` of
another version.

To keep the start files identical across versions, `packaging/backpost.spec` builds with `append_pkg=False` (each
Python archive ships as a `.pkg` file beside its `.exe`), `tools/build_release.py` fixes `SOURCE_DATE_EPOCH` and
writes the fixed `0.2.7` version resource from `packaging/start_files.json`. The build checks the real version in
`build_info.json` and refuses any build or package whose `Backpost.exe`, `backpost-engine.exe`, or Velopack start
program SHA-256 differs from `packaging/start_files.json`. Windows file properties show `0.2.7` on those start
files; Settings and the Windows app list show the real version. A new icon, PyInstaller version, or `vpk` version
changes these bytes, and the build then refuses; update `packaging/start_files.json` only in a change made for that
purpose.

The build refuses a tree with uncommitted or untracked changes. A public release takes its version from a `v0.x.y`
git tag at HEAD; with no such tag the version is `0.1.<commit count>`, and a HEAD past the newest tag refuses. The
package goes to the `releases` folder of the data folder (`BACKPOST_DATA_DIR` sets another data folder).

Every public release updates [CHANGELOG.md](CHANGELOG.md), [README.md](README.md) and `website/index.html` for its
version. You can run `--check-docs <version>` in the public checkout before a build.

### Maintainer release commands

Use the maintainer checkout for `--promote`, `--ship` and `--github-stage`. All three need a watch record from
the maintainer's installation checks. **Do not run `--ship` from the public checkout.** It can change the local
feed and close the app before it needs the install observer (`tools/frozen_check.py`), which the public checkout
lacks.

`--github-stage` refuses a release when the commit it was built from has:

- no `## [<version>] - <YYYY-MM-DD>` section in the changelog, or one that holds only headings and
  comments. The release notes copy this section.
- another series than the version's `0.x` in the README heading "What's new in 0.x" or the page heading "New in 0.x".

It also refuses a package folder without the filled website page of that build, and a package that was not built from
the commit of its `v0.x.y` tag. `--promote` and `--ship` refuse such a package too, and they run only from a checkout
of that commit. `--promote`, `--ship`, and `--github-stage` also refuse any package whose start files lack a clean
24-hour watch record with Start with Windows on (`--watch-record`) or differ from `packaging/start_files.json` or the
watched digests, and `--ship` holds a read-only 10-minute post-Setup observer before reporting success.

A build that makes a package refuses a `backpost/site_baseline.json` whose `built_at` date is more than 60 days
old, or whose newest game date (`replay_dates`) is missing, invalid, or more than 365 days old, and warns when any
rank's last game date is 180 days old or more; `--no-pack` builds without a package and goes on. The tool that
refreshes that file is not in this repository.

## Rules for changes

- Stats only: the app shows stats, stat highlights and trends. No coach and no advice text.
- Scope: ranked 1v1, 2v2 and 3v3 (rank-band comparisons cover all three), Epic Games version of Rocket League,
  Windows.
- No new network call without a line in [PRIVACY.md](PRIVACY.md).
- No reads or writes of the game's memory and no change to game files beyond `TAStatsAPI.ini`.
- A new third-party package, or a new version of one, needs its exact version in the requirements file, and its
  licence and version in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Never include real player names, account ids or personal data in commits, issues or screenshots.

Each release replaces the files of this repository with those of the development repository. A maintainer copies a
merged pull request there, and the release tool refuses a release that would undo one.

By contributing, you agree that your contribution is licensed under the GPL-3.0 licence of this repository
([LICENSE](LICENSE)).

## Reporting

Bugs and ideas: use the issue forms in `.github/ISSUE_TEMPLATE/`. Security problems: [SECURITY.md](SECURITY.md), not
a public issue. Everyone here follows [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
