<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/media/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/media/hero-light.svg">
  <img src=".github/media/hero-light.svg" alt="Backpost" width="380">
</picture>

<p>
  <strong>Post-match Rocket League stats for Windows</strong> — match cards, rank-band comparisons, trends, and session tracking. Numbers only, no advice.
</p>

<p>
  <a href="https://github.com/bkaranf/backpost/releases"><img src="https://img.shields.io/github/v/release/bkaranf/backpost?label=Latest%20Release&color=26c0fd" alt="Latest Release"></a>
  <a href="https://github.com/bkaranf/backpost/releases"><img src="https://img.shields.io/github/downloads/bkaranf/backpost/BackpostApp-win-Setup.exe?label=Setup%20downloads&color=0a1123" alt="Setup downloads"></a>
  <img src="https://img.shields.io/badge/Status-Public%20Beta-fe761d" alt="Public Beta">
  <img src="https://img.shields.io/badge/Platform-Windows%2011%20x64-0a1123" alt="Windows 11 x64">
  <img src="https://img.shields.io/badge/Rocket%20League-Epic%20Games-0a1123" alt="Epic Games">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-475569" alt="License: GPL-3.0"></a>
</p>

<p>
  <a href="#whats-new-in-03">What's new</a> ·
  <a href="#download">Download</a> ·
  <a href="#features">Features</a> ·
  <a href="#replay-download">Replay download</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#privacy">Privacy</a> ·
  <a href="#faq">FAQ</a>
</p>

<br>

![Backpost: Home after a ranked match](.github/media/home.png)

<sub>All screenshots and recordings show synthetic demo data with made-up players and matches.</sub>

</div>

> [!NOTE]
> **Public Beta.** Built and tested on **Windows 11 x64** with the **Epic Games** version of Rocket League (Steam is not supported).
>
> - The installer is unsigned; see [Download](#download) for hash verification, SmartScreen, and Smart App Control details.
> - A click on the open report stays on the report. The first click after you clicked the game can still reach Rocket League. Settings has **Pause Free Play when the report opens**.
> - The rank numbers come from ranked matches from May 2024 to April 2026. A rank with fewer than 500 matches shows that number.

## What's new in 0.3

The main changes since 0.2.7. [CHANGELOG.md](CHANGELOG.md) lists the notable changes of each version.

- **Exact ranks:** in 2v2 and 3v3 you compare with your exact rank from Gold to Grand Champion (in 3v3, Grand Champion has I and II only), such as Diamond II, and not only with Diamond. A rank with fewer than 500 matches shows that number.
- **Target rank:** you choose the rank that you want to reach on Home, or on Session and Progress in 2v2 and 3v3. Before, it was always SSL.
- **Rank at kickoff:** the match page shows your rank and MMR at kickoff, and Home, Matches, Session, the match page and the report compare each match with that rank. This works for ranked matches that Backpost read from your match history.
- **Restore a backup:** a page in Settings brings your matches, reports and Journal back from a backup copy. **Undo** requires an undamaged original database and lasts until you restore another copy, change data folders or quit Backpost.
- **Replays in Session:** Session shows what happens to each replay after you close Rocket League.
- **Your settings:** Settings has a Display size, a folder choice for backups and downloaded replays, **Share ranked replays**, and shortcuts that save at once.
- **Report over the game:** a click on the open report no longer reaches Rocket League. The first click after you clicked the game can still reach it.
- **Backups:** the automatic backup keeps 3 copies: the newest, one a day old and one a week old. At times a 4th stays for about a day, and it also keeps an older copy that holds more matches or Journal entries than the newest one.
- **Your lobbies:** compare yourself with the other players of your own ranked matches this season. It needs 50 ranked matches of this season in the mode with a read replay.
- **Session MMR in the pregame overlay:** the pregame overlay shows your ranked MMR total for that playlist since Rocket League opened, before every ranked match (starting at ±0, including in parties). Backpost counts each win and loss at match end, keeps the total across restarts of Backpost from stored matches of the open game run in `backpost.db`, and corrects itself from the game's own solo queue number in `Launch.log`, so the total can be off by about 1 per match until the game logs a new solo MMR (a match you leave early without a known result can be off by more until then). In a party the game logs less, so the total can stay off by about 1 per match until a later solo reading corrects it.
- **Updates behind a web filter:** Backpost finds and downloads updates on PCs where a company or school filter reads web traffic. Versions up to 0.2.7 cannot find this update there: download Setup once.

## Download

**Download:** [newest release](https://github.com/bkaranf/backpost/releases/latest) · [Backpost page](https://bkaranf.github.io/backpost/).

**Requirements:** 64-bit Windows 11 (WebView2 runtime is bootstrapped automatically by the installer; Windows 10 x64 is untested) and the **Epic Games** version of Rocket League. Steam is not supported.

1. Download `BackpostApp-win-Setup.exe` from <https://github.com/bkaranf/backpost/releases/latest> (the only official download source). Your browser may warn that the file is not commonly downloaded: keep the file, then check its hash in step 2.
2. Check the file before you run it. Open a new **PowerShell** window from the Start menu, paste this line and press Enter:

   ```powershell
   Get-FileHash "$env:USERPROFILE\Downloads\BackpostApp-win-Setup.exe" -Algorithm SHA256
   ```

   Compare the long text under **Hash** with the SHA-256 in the release notes. Capital and small letters count as the same. If the two differ, do not run the file.

   The line reads the file in your **Downloads** folder. If your browser saved it in another folder or with another name, such as `BackpostApp-win-Setup (1).exe`, change that part of the line.
3. Run the installer. Because the beta installer is not yet code-signed:
   - **Windows SmartScreen** displays *"Windows protected your PC"*. Click **More info**, confirm the file name is `BackpostApp-win-Setup.exe`, and click **Run anyway**.
   - **Smart App Control** (if set to *On / Enforcement* in Windows Security) blocks unsigned apps it does not recognize; Backpost cannot run on a PC with Smart App Control enforced until the installer is signed.

Setup is about 45 MB. Backpost installs per-user into `%LOCALAPPDATA%\BackpostApp` and adds Start menu and Desktop shortcuts. To start Backpost with Windows, turn on **Start with Windows** in Settings; the Startup shortcut opens `current\Backpost.exe` in the tray, the same file as the Desktop shortcut.

The release also lists `BackpostApp-win-Portable.zip`: the same app without the installer, to unzip into a folder and start from there. The steps here use Setup. A portable copy does not start with Windows: Settings shows *"Only in the installed Backpost"*. To remove a portable copy, first turn **Back up every night** off in Settings while Backpost is **On** and no match runs: within a minute, Backpost removes its nightly backup task from Windows Task Scheduler. Then quit Backpost from the tray (**Quit Backpost**) and delete its folder. Its data stays in `%LOCALAPPDATA%\Backpost\`, as with Setup ([PRIVACY.md](PRIVACY.md), "Delete your data").

### First start

1. **Turn on the Stats API.** Close Rocket League. On the **Setup** page, click **Turn on**. Backpost writes `PacketSendRate`, and `WebPort` when the file has no port, into `Documents\My Games\Rocket League\TAGame\Config\TAStatsAPI.ini` and keeps a backup of the original file (**Restore** in Settings → **Help** puts it back, unless the file changed since).
2. **Play a ranked match.** Run Rocket League in **Borderless** or **Windowed** display mode: exclusive **Fullscreen** hides the overlay, and Setup says so. After your first match, open Backpost. Setup asks *"Which player are you?"* Pick your own name. The post-match pill and the report over the game start with the first match after that pick.
3. **Get replays for full stats.** Full match stats come from each match's `.replay` file in `Documents\My Games\Rocket League\TAGame\DemosEpic` (Settings → **Files and folders** → **Replay folder** sets another folder):
   - **Save replays in-game:** save a replay at match end, or save the replay of a recent match in **Profile → Match History**. Backpost watches the replay folder and imports saved `.replay` files automatically. While replay download is off or expired, leaving a ranked match without saving shows *"No replay saved: live stats only"* on the post-match pill.
   - **Optional replay download:** turn on **Replay download** in **Settings** if you want replays downloaded automatically along with your own rank and MMR readings (see [Replay download](#replay-download)).
   - **Your usual:** the *"your usual"* baseline appears once Backpost has at least 10 earlier matches in that playlist.

<details>
<summary><strong>Updates, your data &amp; uninstall</strong></summary>

<br>

- **Updates:** Installed builds check GitHub Releases at start and every 4 hours, and sooner after a failed check. The check and its background download wait while Rocket League runs. Settings → **Help** → **Check for updates** checks at once. Updates install automatically when both Rocket League and the Backpost window are closed, or immediately via **Restart to update**.
- **Your data:** Settings and the SQLite database live in `%LOCALAPPDATA%\Backpost\data\`, unless you chose another data folder in Settings (logs stay in `%LOCALAPPDATA%\Backpost\data\`, and app state and sign-in tokens stay in `%LOCALAPPDATA%\Backpost\`).
- **Uninstall:** First, close Rocket League and click **Restore** in Settings → **Help**. This puts the game's live stats file (`TAStatsAPI.ini`) back as it was before **Turn on**. The row shows only when Backpost can put it back. If you changed the file after **Turn on**, Restore changes nothing and says so. Then remove Backpost in **Windows Settings → Apps**. This removes the app, its shortcuts and its own backup task, and keeps your data folder. The backup task of a Portable copy stays. [PRIVACY.md](PRIVACY.md) explains how to delete your data completely.

</details>

## Features

Every feature is free, with no ads.

- **Home** — Your latest match card with key stat highlights, last session summary, and recent matches at a glance.
- **Session** — Your wins and losses, MMR movement, and the stats of the session per match beside your usual and a rank. A session with more than one mode shows each mode on its own. It works without signing in.
- **Matches** — Your ranked `1v1`, `2v2` and `3v3` matches: scoreboard, your rank at kickoff when it is known, stat highlights, and the tabs **Overview**, **Positioning and speed** and **All stats**. **Open session** shows the whole session of a match.
- **Progress** — Rank MMR, win rate, matches per week, and any stat over time beside the middle half of a rank. It is your own rank until you pick another one. In 2v2 and 3v3, your target rank stands beside your average in **Comparison to peers**.
- **Journal** — Optional local log of mood, sleep and substances for your sessions. A table shows your win rate and MMR change for each group over 30 days, 90 days or all time. **Past entries** lists earlier entries. The Journal works without signing in.
- **In-game overlay** — Compact pregame and post-match windows drawn over Rocket League, with keyboard, controller, or Mouse 3–5 shortcuts in Settings. Backpost asks Windows to leave the overlay out of recordings and streams.

![Backpost walkthrough: Home to a match's Overview, Positioning and speed, and All stats tabs, then Progress](.github/media/backpost.gif)

| | |
| :---: | :---: |
| ![The match view](.github/media/match.png) | ![The Session page](.github/media/session.png) |
| **Match view** — Scoreboard, rank comparison, and match stat tabs. | **Session** — One session's matches and MMR beside your usual. |
| ![The Progress page](.github/media/progress.png) | ![The Journal page](.github/media/journal.png) |
| **Progress** — Rank MMR, win rate, matches per week, and stat trends. | **Journal** — Local mood, sleep, and substance entries beside MMR. |
| ![The Setup page](.github/media/setup.png) | ![The Settings page](.github/media/settings.png) |
| **Setup** — Live Stats API checks, Backup folder and Replay source rows, your account, and optional extras. | **Settings** — Replay download and sharing, display size, Start with Windows, session and Journal options, overlay controls, and data and replay folders. |
| ![Replays in Session](.github/media/replays.png) | ![Restore a backup](.github/media/restore.png) |
| **Replays in Session** — The state of each replay after you close Rocket League. | **Restore a backup** — Each copy with its date, matches and Journal entries. |

### Pregame overlay

Before kickoff in a ranked `1v1`, `2v2`, or `3v3` match, Backpost shows a compact, click-through overlay over Rocket League:

<img src="website/img/lobby.png" width="460" alt="Pregame overlay with both teams, your session record, and your session MMR total in Ranked 2v2">

- **Your stored player history:** shows both Blue and Orange teams with your W–L record with teammates and against opponents (or `Not met` on a first meeting), backed by your stored games played with and against each player, plus your current session's W–L record and your ranked MMR total for this playlist since Rocket League opened, before every ranked match (starting at ±0, including in parties). Backpost counts each win and loss at match end, keeps the total across restarts of Backpost from stored matches of the open game run in `backpost.db`, and corrects itself from the game's own solo queue number in `Launch.log`, so the total can be off by about 1 per match until the game logs a new solo MMR (a match you leave early without a known result can be off by more until then). In a party the game logs less, so the total can stay off by about 1 per match until a later solo reading corrects it.
- **Local only:** player history reads strictly from your Backpost SQLite database (`backpost.db`, read-only), and session MMR reads stored matches and ratings from `backpost.db` (read-only) plus Rocket League's local `Launch.log` in memory — no tracker sites and no sign-in. The pregame overlay itself makes no network call (an Epic sign-in can still be renewed while you play when Replay download is on).
- **Kickoff auto-fade & controls:** fades out automatically before the kickoff countdown reaches `1` (toggleable in Settings → **Hide during the countdown**). Press `Ctrl+Shift+L` or a controller button (Settings → **Shortcuts**) to show or hide it anytime during a ranked match, or turn it off completely in Settings → **Pregame overlay**.

### Post-match pill and report

After a ranked match, a 10-second pill shows your score and one stat highlight:

<img src="website/img/pill.png" width="360" alt="Post-match pill showing a 3–1 win in 2v2, distance to opponent's ball (25.1 m) and the report shortcut">

In this 3–1 win, your average distance when opponents held the ball was 25.1 m, which is 3.5 m closer than your usual.

Press `Ctrl+Shift+F8` (the default shortcut) to expand the pill into the report, or `Ctrl+Shift+R` to open the match in Backpost. Here, the report shows 2 saves and compares distance to their ball, small pads per 5 min and supersonic time with your usual stats, Champion I and your target rank (SSL by default):

![Expanded report for the same win: 25.1 m distance to their ball, 21 small pads per 5 min and 17% supersonic](website/img/report.png)

### Session Journal

Track how your ranked results line up with your play sessions — entries stay in your local database, and in your backups when backup is on. A backup leaves your PC when a cloud service syncs the backup folder or when that folder is on your network:

- **Three per-session fields:** before or during a Rocket League session, record **Mood** (5-step scale from *Very low* to *Very good*), **Substances** (`None` or your own custom list), and **Hours of sleep** (in half-hour steps). Entries tie to that play session rather than the calendar day.
- **Subtle, optional in-game reminders:** if a session entry is incomplete, Backpost shows at most two brief in-game overlay notices per session — once at the menu when Rocket League starts and once after your first ranked match (no Windows toast notifications).
- **One stats table:** the **Journal** page groups your ranked matches with a complete entry by mood, sleep or substance. It shows **win rate**, **MMR per match** and **MMR change** for `1v1`, `2v2`, `3v3` and All, over 30 days, 90 days or all time. The first row, **All entries**, counts each match once. A group with few matches shows its counts only.
- **Stored with your database:** saved entries stay in your local SQLite database (`%LOCALAPPDATA%\Backpost\data\`, unless you chose another data folder in Settings). When backup is on, each backup holds them too: a cloud service that syncs the backup folder uploads that copy, and Backpost writes it to another computer or drive when you choose a network folder. Both **Journal** and **Journal reminders** can be switched off independently in Settings without deleting stored entries.

## Replay download

Replay download is optional and off until you turn it on. Its one home is the **Replay download** card, the first card on **Settings** (**Setup** shows a **Replay source** check row with an **Open Settings** button).

- **Off (default):** shows **Turn on replay download**. Saving replays in-game stays the way to get full stats without replay download.
- **On:** after you close Rocket League, Backpost downloads your new replays and reads your own rank and MMR per playlist. Rocket League lists your last 20 matches only. From 15 on, Session shows how far back your oldest waiting replay is in the list of 20 (a saved or private match in between counts too), and a red notice over the game says when the list is almost full. The card shows **Sign out** and **Download now**. **Save downloaded replays in** sets the folder: the game's folder, Backpost's own folder, or any folder you choose.
- **Expired:** if Epic no longer takes the sign-in, the card shows **Sign in again** and **Sign out**.
- **Share ranked replays (off by default):** sends each new ranked replay to ballchasing.com, where it is public, with your own upload key of that site. It works without replay download too, for the replays you save.

> [!WARNING]
> Replay download signs in with your Epic account. Epic does not support third-party tools and could act against an account that uses one. If the same Epic account plays Rocket League on another PC or console while Backpost runs here, a replay download is likely to end that match (untested): turn replay download off or quit Backpost while you play on another device.

## How it works

| Local-only by default | No memory injection | Full On/Off switch |
| :--- | :--- | :--- |
| Settings and the database stay in `%LOCALAPPDATA%\Backpost\data\` (unless you chose another data folder in Settings), and logs stay in `%LOCALAPPDATA%\Backpost\data\`. No Backpost account, no telemetry, no ads. | Connects to Rocket League's local Stats API (`127.0.0.1`, the `WebPort` in `TAStatsAPI.ini`, `49124` by default) and reads `.replay` files on disk. Draws its own overlay windows. | Click **On** / **Off** in the top bar (or tray menu) to pause the live watcher, overlay, and replay reader. Matches played while **Off** import at the next **On**. |

Rank-band comparisons use bundled data files that ship inside the app. Backpost downloads no numbers for the comparison with ranks while it runs (your own rank comes with optional replay download).

The rank numbers come from public games on ballchasing.com. Ranked replays that you upload there as public can count in a later version.

- **Data credits:** `ballchasing.com` (rank-band stats, medians, and reference values), `rlstats.net` (rank thresholds), and Psyonix's Season 24 **Rocket Rundown** page (`rocketleague.com/rundown`) with `rlstats.net` (rank distribution in `backpost/rank_distribution.json`). Full attributions: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Privacy

Data leaves your PC in five cases: the update check goes to GitHub; the app window (Microsoft WebView2) sends diagnostic data to Microsoft by default; replay download, when you turn it on, talks to Epic's and Rocket League's servers, can fetch a public build table from GitHub, and a cloud service that syncs the folder of your replays copies them too; **Share ranked replays**, when you turn it on, sends each new ranked replay to ballchasing.com, where it is public and holds the names and account ids of everyone in the match; and, when backup is on, your backups leave it when a cloud service syncs the backup folder you chose or when you choose a network folder. [PRIVACY.md](PRIVACY.md) lists what the app reads, what it stores, and what still runs while Backpost is **Off**.

## FAQ

<details>
<summary><strong>Troubleshooting &amp; frequently asked questions</strong></summary>

<br>

**Can I get banned?**
Backpost reads Rocket League's own Stats API on your PC and the `.replay` files on disk, and draws its own windows over the game. It injects no code, does not read or change the game's memory, and changes no game file except `TAStatsAPI.ini`, when you click **Turn on** or **Restore**. The one key it sends to the game is Esc, in Free Play only, when the report opens and closes (Settings, **Pause Free Play when the report opens**, turns it off). Replay download is different: it signs in with your Epic account and saves replays in the game's replay folder (or another folder you choose in Settings). Epic does not support third-party tools and could act against an account that uses one. Replay download is off unless you turn it on. Backpost is not approved by Epic or Psyonix and cannot speak for their rules.

**Is Backpost affiliated with or approved by Psyonix or Epic Games?**
No.

**Does Backpost support Steam?**
No. Backpost works with the Epic Games version of Rocket League only.

**Why doesn't the in-game overlay appear over Rocket League?**
Rocket League must be in **Borderless** or **Windowed** display mode for external overlay windows to appear on top. Exclusive **Fullscreen** hides external windows. Setup says when the game is in Fullscreen.

**Why does Setup ask me to close Rocket League before turning on the Stats API?**
Rocket League reads `TAStatsAPI.ini` at launch and can overwrite changes if the game is running. Close Rocket League, click **Turn on**, then start the game.

**Where do backups go?**
In the folder you choose: on this PC, another drive, your network or a cloud folder. Backups are off until you turn them on: click **Choose folder…** on Setup, or turn on **Back up every night** in Settings and choose the folder there. Backpost makes a `BackpostBackup` folder in it, unless the folder already has that name or already holds copies. When an earlier version keeps your copies in OneDrive, that folder stays your backup folder until you choose another. Each copy holds your matches, reports and settings, without the Epic sign-in and keys.

**How do I put a backup back?**
Close Rocket League. In Settings, beside **Restore a backup**, click **Choose a copy**. Pick a copy by its date and number of matches, then click **Restore this copy**. **Look in a folder…** adds the copies in another folder to the list, for example on a drive from an old PC. Your matches, reports and Journal come back from that copy; your replays and settings stay as they are. Backpost keeps your previous files. If the original database was damaged, you cannot use **Undo**. When available, **Undo** brings back your previous data. You can find it under **Choose a copy** until you restore another copy, change data folders or quit Backpost.

When Backpost opens and finds a damaged match database, its message offers **Restore a backup** when a good copy exists, which keeps your current files as a copy. If the app does not start, keep your current files before you change anything:

1. Quit Backpost from the tray, if its icon is there.
2. In the data folder, make a folder `old-data`. Move `backpost.db` into it, and `backpost.db-wal` and `backpost.db-shm` too if they are there. Keep these files together and delete none of them.
3. In the backup folder, open the newest folder that has a date as its name. Copy `backpost.db` from it into the data folder.
4. Start Backpost. Matches and Journal entries that are newer than the copy are not in it. They are still in `old-data`.

To go back, quit Backpost, move the new `backpost.db` files out of the data folder and move the files from `old-data` back. If Backpost still does not start with the copy, the database was not the cause: go back, and report a bug.

**Why are there no coaching tips?**
Backpost shows numbers only. You decide what they mean.

</details>

---

## Feedback & Bug Reports

Found an issue or want to share feedback on the Public Beta?
- Open **Settings → Help → Copy diagnostics** to create a redacted log archive in your Downloads folder (account ids, most player names, most folders you chose, and your Windows user name are stripped), then click **Report a bug** or open an issue on [GitHub Issues](https://github.com/bkaranf/backpost/issues).
- Questions and feature ideas: [GitHub Discussions](https://github.com/bkaranf/backpost/discussions).

## License

**Source and licence:** Backpost is free and open source under the GNU General Public License, version 3 ([GPL-3.0](LICENSE)).
Copyright 2026 Backpost. The source is in this repository ([bkaranf/backpost](https://github.com/bkaranf/backpost)); build steps live in [CONTRIBUTING.md](CONTRIBUTING.md).

**Support:** Backpost is free. Donations help cover its running costs: [Ko-fi](https://ko-fi.com/backpost).

**Policies & Docs:** [LICENSE](LICENSE) · [CONTRIBUTING.md](CONTRIBUTING.md) · [PRIVACY.md](PRIVACY.md) · [SECURITY.md](SECURITY.md) · [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) · [CHANGELOG.md](CHANGELOG.md)

<sub>Backpost is not affiliated with or endorsed by Psyonix or Epic Games. Rocket League and Psyonix are trademarks of Psyonix LLC; Epic Games is a trademark of Epic Games, Inc.</sub>
