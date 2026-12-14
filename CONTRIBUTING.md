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

```
.venv\Scripts\python -m backpost app
```

This starts the app window and tray, which run the watcher. From source, the repository root is the data folder:
the first start writes a default `config.yaml` there with no account, and Setup asks which player you are after
your first match. `config.example.yaml` lists the keys you can set by hand. A run from source makes no update check
and no Start with Windows shortcut.

A run from source shares `%LOCALAPPDATA%\Backpost` with an installed Backpost: the Epic sign-in, the On/Off choice
and the lock that keeps one app running. If you chose a data folder in the installed app, a run from source uses
that folder, not the repository root.

`.gitignore` covers what a run from source writes into the repository folder: `config.yaml` with its `.bak` and
`.damaged` copies, the database, the lock files, and the `reports`, `logs`, `live-streams`, `backups`, `releases`
and `playback` folders. Never commit them, a `.replay` file or a diagnostics zip: they hold player names and ids.

## Check your changes

Run the UI typecheck and build, then the fast tests, on Windows before opening a pull request:

```
npm --prefix ui run typecheck
npm --prefix ui run build
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q -m "not slow"
```

Then run the app from source (`.venv\Scripts\python -m backpost app`) to verify your change.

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
- Scope: ranked 1v1, 2v2 and 3v3 (rank-band comparisons cover 2v2 and 3v3), Epic Games version of Rocket League,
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
