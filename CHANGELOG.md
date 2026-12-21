# Changelog

All notable changes to Backpost are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Public releases are git tags `v0.x.y`; the build takes its version from the tag at the release commit.
`tools/build_release.py --github-stage` copies the section of the version, else the `[Unreleased]` section, into
the release notes, with the SHA256 of each file.

## [Unreleased]

## [0.2.7] - 2026-12-21

### Added
- Source launch: `tools/run_source.py` runs Backpost from a source clone with a data folder separate from an installed copy. CONTRIBUTING.md gives the command.

### Changed
- Settings, the shortcut list and the overlay hint now call the switch **Pregame overlay**, like its preview, the README, the privacy notice and the website. Your settings and shortcuts stay the same.
- Match Overview shows your usual average and the difference from it beside the trend.

### Fixed
- Match Overview, highlights and the report use the same history: up to 20 earlier values per stat in the same playlist. For whole-number stats, averages below 10 keep one decimal when needed.
- The report calculates both differences from the numbers it shows, including fractional values.
- Backup cleanup removes only marked backups and older copies with the exact previous layout. Other folders are kept, including unmarked temporary `.part` folders.
- Session refreshes the player's rank for the affected playlist after a new match, even when Session's results have not changed.
- Each account's replay stats stay separate when two accounts' replays share a match. Reports, highlights and match stats use the game's account, Progress uses the account with the most stored games, and session summaries count both accounts.
- Refreshing the roster from a replay keeps the other account's rows.
- This version does not repair stats or backups that earlier versions wrote.

### Documentation
- The README, privacy notice and website explain when a cloud service uploads a database copy, including saved Journal entries: backup must be on and the service must sync the backup folder.
- The privacy notice and website give the wait for another build table check for the same unknown game version: at least 6 hours automatically or 60 seconds with **Download now**.
- Website: the gallery shows the pregame overlay before the post-match results, and a shared Backpost link shows a large preview.
- README: the post-match pill sits beside the report sheet.

0.2.5 and 0.2.6 were not released publicly.

## [0.2.4] - 2026-12-19

### Fixed
- Replay downloads and rank reads work again.

## [0.2.3] - 2026-12-18

### Added
- The pill, the sheet and the pregame overlay fade in after they draw. With reduced motion on, they show at once.

### Changed
- The Progress page shows the recent mean above the stat chart in larger, bold type.
- The pill and the sheet use a darker background, so their text reads better over bright game frames.
- The automatic database backup keeps its newest 3 copies instead of 7.
- The Session page loads faster after a game closes and when several pages load at the same time.

### Fixed
- Matches and Session say "No replay" for a match with no saved replay when replay download is off, as the post-match pill does.

## [0.2.2] - 2026-12-17

### Added
- The Progress Rank chart marks the season start, and a card line reads "No reading since <day>" when no reading has come since the season began.

### Changed
- The app starts sooner: backup registration waits ten seconds after start instead of running at once.
- The Session rank chip shows the after value alone across a season start, with no change number.
- The games counter keeps the first read time of its value, so the season start rule uses the span of an unchanged value.
- The installer and the public tree leave out owner-only modules.
- Unused design tokens leave the product style sheet.

### Fixed
- The PsyNet client accepts only a secure address on a public host, and it caps the size of each answer it reads.
- The live writer retries its last write at match end and at close, and a full queue no longer drops match rows.
- Copying the diagnostics no longer changes any state or settings, and it hides more player names and folder paths; some short or unknown names can still appear.

## [0.2.0] - 2026-12-14

### Added
- Ranked 1v1 now has rank-band comparisons, and most 2v2 and 3v3 rank bands rest on a larger sample of replays; bands
  under 500 replays show their replay count beside the band value.
- The status chip and Session now state when Rocket League is running without sending live stats, and Session notes
  how many replays could not be read.
- An offline close with a replay still owed now shows "Replay coming" instead of leaving the match unexplained.

### Changed
- The install no longer holds natively compiled modules; the app code ships as Python bytecode and the install package
  is smaller (about 39 MB, was 44 MB).
- Pages load faster as match history grows: Session, Matches, and Progress reuse cached stats and parsed timestamps,
  Progress keeps its loaded stats while a match is played, and stored stats load once shortly after start rather than
  while Rocket League runs.
- Each page's UI now mounts when that page is first shown, the shared style sheet ships only the rules the windows use,
  and the overlay's hidden extra window is gone.
- Lighter work while playing: live stats reach the database at most once every two seconds, the Home match card redraws
  only when its shown data changes, and reading a new replay no longer holds a database write lock during frame
  parsing.
- The post-match pill for a game with no saved replay now states plainly that only live stats are shown.
- Raw live-stream recording now runs only when explicitly turned on.

### Fixed
- The default backup folder now follows the folder OneDrive is configured to use, even when OneDrive sits outside its
  usual location.
- In a small Settings window, the backup panel stays within the pane, truncates long folder paths with an ellipsis, and
  keeps every copy row whole.
- A session that starts with a live-only game now starts its time span at that game's start time rather than its end.
- After joining a match late, a goal list shorter than the final score is no longer shown as the complete goal list.
- On a Stat trend chart without a rank band, an end label that would collide with a zigzag line now stands above the
  plot with a leader line.
- A fetched replay from an ended run with no recorded games is now queued on the next start scan.

### Removed
- The app no longer stores raw live snapshots, unused replay stats, live moment rows, or old report files that no page
  shows.

## [0.1.1] - 2026-12-14

### Changed
- Notes, one help text and one log line reworded; no change in what the app does.

## [0.1.0] - 2026-12-13

The first public beta.

### Added
- Post-game stats app for Windows (Epic Games version of Rocket League): match card, every player's stats, stat
  highlights, and trends after ranked 1v1, 2v2, and 3v3 matches.
- In-game overlay: post-match result box, match report sheet, and ranked pregame overlay with your record with and against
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
