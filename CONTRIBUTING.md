# Contributing

Backpost is a Python app (package `backpost/`) with a React and TypeScript UI (`ui/`) built into
`backpost/static/ui/`. It runs on Windows only.

## Set up

You need Windows, Python 3.12 and Node.js with npm.

```
py -3.12 -m venv .venv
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

Then follow [Run from source](#run-from-source) to verify your change.

## Build an installer

`tools/build_release.py` builds the UI bundle, a PyInstaller folder with `Backpost.exe` and `backpost-engine.exe`
(`packaging/backpost.spec`), and a Velopack package with `BackpostApp-win-Setup.exe`. It also needs
`pip install -r requirements-build.txt` and the `vpk` .NET tool. The installer is not signed.

The build refuses a tree with uncommitted or untracked changes. A public release takes its version from a `v0.x.y`
git tag at HEAD; with no such tag the version is `0.1.<commit count>`, and a HEAD past the newest tag refuses. The
package goes to the `releases` folder of the data folder (`BACKPOST_DATA_DIR` sets another data folder).
`--github-stage` copies the `## [<version>] - <YYYY-MM-DD>` section of [CHANGELOG.md](CHANGELOG.md) into the release
notes, else its `## [Unreleased]` section.

A build that makes a package refuses a `backpost/site_baseline.json` whose `built_at` date is more than 60 days
old; `--no-pack` builds without a package and goes on. The tool that refreshes that file is not in this repository.

## Rules for changes

- Stats only: the app shows stats, stat highlights and trends. No coach and no advice text.
- Scope: ranked 1v1, 2v2 and 3v3 (rank-band comparisons cover all three), Epic Games version of Rocket League,
  Windows.
- No new network call without a line in [PRIVACY.md](PRIVACY.md).
- No reads or writes of the game's memory and no change to game files beyond `TAStatsAPI.ini`.
- A new third-party package needs its licence in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Never include real player names, account ids or personal data in commits, issues or screenshots.

By contributing, you agree that your contribution is licensed under the GPL-3.0 licence of this repository
([LICENSE](LICENSE)).

## Reporting

Bugs and ideas: use the issue forms in `.github/ISSUE_TEMPLATE/`. Security problems: [SECURITY.md](SECURITY.md), not
a public issue. Everyone here follows [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
