# Security

## Supported versions

Only the latest release gets fixes. The app updates itself from the GitHub releases of this repository (see
[README.md](README.md), "Updates, your data & uninstall").

## Report a vulnerability

Do not open a public issue. Use GitHub's private vulnerability reporting: the **Security** tab of this repository,
**Report a vulnerability**. Write what you found, the version (Settings, under Help), and the steps to show it.
Do not put tokens, passwords or other players' data in the report.

We answer as soon as we can. Backpost is free and open source under [GPL-3.0](LICENSE) with no paid staff, so we give
no fixed time. We tell you when a fix is out and credit you in `CHANGELOG.md` unless you ask us not to.

## What is in scope

- The Backpost app and its installer from this repository's releases.
- The local Stats API connection, the replay file parser path and the diagnostics zip.
- The update path: Velopack packages from this repository's GitHub releases over HTTPS (not code-signed).

Out of scope: Rocket League, the Epic Games Launcher, Epic's and Psyonix's servers, and third-party packages
(report those to their owners; tell us if Backpost needs an update because of one).

## Known facts that are not vulnerabilities

- The installer is not code-signed yet. Check each download with its SHA256 ([README.md](README.md), "Download").
