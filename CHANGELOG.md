# Changelog

All notable changes to Backpost are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Public releases are git tags `v0.x.y`; the build takes its version from the tag at the release commit.
`tools/build_release.py --github-stage` copies the section of the version, else the `[Unreleased]` section, into
the release notes, with the SHA256 of each file.

## [Unreleased]

## [0.1.1] - 2026-12-14

### Changed
- Notes, one help text and one log line reworded; no change in what the app does.

## [0.1.0] - 2026-12-13

The first public beta.

### Added
- Post-game stats app for Windows (Epic Games version of Rocket League): match card, every player's stats, stat
  highlights, and trends after ranked 1v1, 2v2, and 3v3 matches.
- In-game overlay: post-match result box, match report sheet, and ranked lobby view with your record with and against
  each player, controlled by keyboard shortcuts, mouse buttons or controller buttons that you choose in Settings.
- Post-match pill notice (*"Replay not saved — save in-game for full stats"*) when a ranked match ends without a saved
  replay and replay download is off or expired.
- Replay download in Settings (**Replay download**), off until you turn it on: it signs in with your Epic account,
  downloads your replays and reads your own rank and MMR.
- Setup and Settings: Stats API check with **Turn on** (and **Restore** in Settings, under Help), a **Replay source**
  check row with an **Open Settings** button, a one-click player pick on Setup after your first match (automatic when
  signed in to Epic), optional nightly backups, and display scale in the tray menu (`display_scale` in
  `config.yaml`).
- **Settings → Help** buttons: **Report a bug**, **Open logs folder**, and **Check for updates**.
- Journal: per-session entries with mood, sleep, and substances fields, optional reminders over the game, and a
  Journal switch in Settings.
- Bundled rank-band baselines, rank thresholds, and rank distribution data (player share at each MMR) shipped with
  the app.
- Automatic updates from the GitHub releases of this repository, installed when Rocket League is closed or on
  **Restart to update**.
- **Copy diagnostics**: creates a zip of recent logs and redacted settings in your Downloads folder with account ids,
  most player names (your own configured names too, even before your first saved match), and your Windows user name
  removed.
