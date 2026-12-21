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
  <a href="#download">Download</a> ·
  <a href="#whats-new-in-02">What's new</a> ·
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
> **Public Beta** — Backpost is built and tested on **Windows 11 x64** with the **Epic Games** version of Rocket League (Windows 10 x64 with WebView2 is untested; the installer bootstraps WebView2 automatically; Steam is not supported). The beta installer is currently unsigned (see SmartScreen & Smart App Control steps under [Download](#download)). Known beta caveats: clicks on the open in-game overlay can reach Rocket League — Settings includes **"Pause Free Play when the report opens"**; rank-band comparisons use an April 2026 baseline with bands under 500 replays showing their replay count.

## What's new in 0.2

The main changes since 0.1.1. [CHANGELOG.md](CHANGELOG.md) lists the notable changes of each version.

- **Ranked 1v1 rank bands:** Ranked 1v1 has rank-band comparisons. Most bands of 2v2 and 3v3 rest on a larger sample of replays, and a band under 500 replays shows its replay count.
- **Progress:** the Rank chart marks the season start. The recent mean of a stat shows above its chart in larger type.
- **Overlay:** the pregame overlay, the pill and the report sheet fade in. With reduced motion on, they show at once. The pill and the sheet have a darker background.
- **Live stats status:** the status chip and Session say when Rocket League runs without sending live stats. Session counts the replays it could not read.
- **Speed:** the app starts sooner, and its pages load faster as match history grows.
- **Backups:** the automatic database backup keeps its newest 3 copies.

## Features

Every feature is free, with no ads.

- **Home** — Your latest match card with key stat highlights, last session summary, and recent matches at a glance.
- **Session** — Session win/loss record, MMR movement, and per-game stat deltas against your usual and chosen rank band. Works without signing in.
- **Matches** — Full history across ranked `1v1`, `2v2`, and `3v3`: scoreboard, stat highlights, **Overview**, **Positioning and speed**, and **All stats** tabs.
- **Progress** — Rank MMR, win rate, weekly game volume, and any stat over time plotted against the middle band of your target rank.
- **Journal** — Optional local log of mood, sleep, and substances tied to your sessions so you can compare your win rate and MMR across entries. The open session works without signing in.
- **In-game overlay** — A pregame overlay for ranked matches (`Ctrl+Shift+L`), a 10-second post-match pill, and a full report sheet (`Ctrl+Shift+F8`). `Ctrl+Shift+R` opens the match in Backpost. You can also assign controller buttons or Mouse 3–5 in Settings.

![Backpost walkthrough: Home to a match's Overview, Positioning and speed, and All stats tabs, then Progress](.github/media/backpost.gif)

| | |
| :---: | :---: |
| ![The match view](.github/media/match.png) | ![The Session page](.github/media/session.png) |
| **Match view** — Scoreboard, rank-band comparisons, and match stat tabs. | **Session** — One session's games and MMR against your usual. |
| ![The Progress page](.github/media/progress.png) | ![The Journal page](.github/media/journal.png) |
| **Progress** — Rank MMR, win rate, weekly games, and stat trends. | **Journal** — Local mood, sleep, and substance entries beside MMR. |
| ![The Setup page](.github/media/setup.png) | ![The Settings page](.github/media/settings.png) |
| **Setup** — Live Stats API checks, Replay source row, account status, and replay folder. | **Settings** — Replay download, overlay toggles, shortcuts, backups, and diagnostics. |

<table>
  <tr><th colspan="2">Before the match</th></tr>
  <tr>
    <td width="50%"><img src=".github/media/lobby.png" alt="Pregame overlay with both teams and your session record in Ranked 2v2"></td>
    <td><strong>Pregame overlay</strong> — Your session record and your wins and losses with teammates and against opponents. <code>Ctrl+Shift+L</code> shows or hides the overlay.</td>
  </tr>
  <tr><th colspan="2">After the match</th></tr>
  <tr>
    <td align="center"><img src="website/img/pill.png" width="360" alt="Post-match pill showing a 3–1 win in 2v2, the boost stat and the report shortcut"></td>
    <td><img src=".github/media/sheet.png" alt="Post-match report sheet over Rocket League"></td>
  </tr>
  <tr>
    <td><strong>Post-match pill</strong> — Your score and one stat appear for 10 seconds.</td>
    <td><strong>Post-match report sheet</strong> — Match highlights, rank-band comparisons, and goals. <code>Ctrl+Shift+R</code> opens the match in Backpost.</td>
  </tr>
</table>

### Post-match pill and report sheet

In this 3–1 win, you spent 39% of the match at 0 to 25 boost. That’s 7 percentage points above your usual.

Press `Ctrl+Shift+F8` (the default shortcut) to expand the pill into the report sheet. Here, the sheet shows 3 saves. It compares boost, powerslides and time high in the air with your usual stats and the Champion median.

![Expanded report sheet for the same win: 39% at 0 to 25 boost, 65 powerslides and 4% of the match high in the air](website/img/report.png)

### Pregame overlay

Before kickoff in a ranked `1v1`, `2v2`, or `3v3` match, Backpost shows a compact, click-through overlay in Rocket League:

- **Your stored player history:** shows both Blue and Orange teams with your W–L record with teammates and against opponents (or `New` on a first meeting), backed by your stored games played with and against each player and last meeting, plus your current session's W–L record.
- **Read from your database only:** reads strictly from your Backpost SQLite database (`backpost.db`, read-only) — no tracker sites and no live rank or MMR lookups while Rocket League runs.
- **Kickoff auto-fade & controls:** fades out automatically before the kickoff countdown reaches `1` (toggleable in Settings → **Hide during the countdown**). Press `Ctrl+Shift+L` or a controller button (Settings → **Shortcuts**) to show or hide it anytime during a ranked match, or turn it off completely in Settings → **Pregame overlay**.

### Session Journal

Track how your ranked results line up with your play sessions — entries stay in your local database unless backup is on and a cloud service syncs the backup folder:

- **Three per-session fields:** before or during a Rocket League session, record **Mood** (5-step scale from *Very low* to *Very good*), **Substances** (`None` or your own custom list), and **Hours of sleep** (in half-hour steps). Entries tie to that play session rather than the calendar day.
- **Subtle, optional in-game reminders:** if a session entry is incomplete, Backpost shows at most two brief in-game overlay notices per session — once at the menu when Rocket League starts and once after your first ranked match (no Windows toast notifications).
- **One aggregated stats table:** once all three fields are saved, the **Journal** page groups your ranked games by mood, sleep group, and substance into one table showing **win rate**, **+/- MMR per game**, and **MMR gain across `2v2`, `3v3`, `1v1`, and total**, with thin sample tiers clearly marked.
- **Stored with your database:** saved entries stay in your local SQLite database (`%LOCALAPPDATA%\Backpost\data\`). If backup is on and a cloud service syncs the backup folder, the service uploads a copy of your database, including saved Journal entries. Both **Journal** and **Journal reminders** can be switched off independently in Settings without deleting stored entries.

## Replay download

Replay download is optional and off until you turn it on. Its one home is the **Replay download** card, the first card on **Settings** (**Setup** shows a **Replay source** check row with an **Open Settings** button).

- **Off (default):** shows **Turn on replay download**. Saving replays in-game stays the way to get full stats without replay download.
- **On:** replays come in on their own, and Backpost reads your own rank and MMR per playlist. The card shows **Sign out** and **Download now**.
- **Expired:** if Epic no longer takes the sign-in, the card shows **Sign in again**.

> [!WARNING]
> Replay download signs in with your Epic account. Epic does not support third-party tools and could act against an account that uses one.

## Download

**Download:** [newest release](https://github.com/bkaranf/backpost/releases/latest) · [Backpost page](https://bkaranf.github.io/backpost/).

**Requirements:** 64-bit Windows 11 (WebView2 runtime is bootstrapped automatically by the installer; Windows 10 x64 is untested) and the **Epic Games** version of Rocket League. Steam is not supported.

1. Download `BackpostApp-win-Setup.exe` from <https://github.com/bkaranf/backpost/releases/latest> (the only official download source). Your browser may warn that the file is not commonly downloaded: keep the file, then check its hash in step 2.
2. Verify the SHA-256 hash against the release notes in PowerShell before running:

   ```powershell
   Get-FileHash .\BackpostApp-win-Setup.exe -Algorithm SHA256
   ```

   If the hash does not match the release notes, do not run the file.
3. Run the installer. Because the beta installer is not yet code-signed:
   - **Windows SmartScreen** displays *"Windows protected your PC"*. Click **More info**, confirm the file name is `BackpostApp-win-Setup.exe`, and click **Run anyway**.
   - **Smart App Control** (if set to *On / Enforcement* in Windows Security) blocks unsigned apps it does not recognize; Backpost cannot run on a PC with Smart App Control enforced until the installer is signed.

Backpost installs per-user into `%LOCALAPPDATA%\BackpostApp`, adds Start menu and Desktop shortcuts, and starts with Windows (toggleable in Settings → **Start with Windows**).

The release also lists `BackpostApp-win-Portable.zip`: the same app without the installer, to unzip into a folder and start from there. The steps here use Setup. To remove a portable copy, quit Backpost from the tray (**Quit Backpost**) and delete its folder. If backups were on, also delete the `BackpostBackup` task in Windows Task Scheduler. Its data stays in `%LOCALAPPDATA%\Backpost\`, as with Setup ([PRIVACY.md](PRIVACY.md), "Delete your data").

### First start

1. **Turn on the Stats API.** Close Rocket League. On the **Setup** page, click **Turn on**. Backpost writes `PacketSendRate` and `WebPort` into `Documents\My Games\Rocket League\TAGame\Config\TAStatsAPI.ini` and keeps a backup of the original file (**Restore** in Settings → **Help** puts it back).
2. **Play a ranked match.** Run Rocket League in **Borderless** or **Windowed** display mode: exclusive **Fullscreen** hides the overlay. After the match finishes, Setup asks *"Which player are you?"* — pick your player name.
3. **Get replays for full stats.** Full match stats come from each match's `.replay` file in `Documents\My Games\Rocket League\TAGame\DemosEpic` (`demos_dir` in Settings → **Help** → **Settings as text** (`config.yaml`) sets another folder):
   - **Save replays in-game:** save a replay at match end, or batch-save recent games in Rocket League via **Profile → Match History**. Backpost watches the replay folder and imports saved `.replay` files automatically. While replay download is off or expired, leaving a ranked match without saving shows *"No replay saved: live stats only"* on the post-match pill.
   - **Optional replay download:** turn on **Replay download** in **Settings** if you want replays downloaded automatically along with your own rank and MMR readings (see [Replay download](#replay-download)).

<details>
<summary><strong>Updates, your data &amp; uninstall</strong></summary>

<br>

- **Updates:** Installed builds check GitHub Releases at start and every 4 hours (or on demand via Settings → **Help** → **Check for updates**) and download new releases in the background. Updates install automatically when both Rocket League and the Backpost window are closed, or immediately via **Restart to update**.
- **Your data:** Settings, the SQLite database, and logs live in `%LOCALAPPDATA%\Backpost\data\` (app state and sign-in tokens stay in `%LOCALAPPDATA%\Backpost\`).
- **Uninstall:** Remove Backpost in **Windows Settings → Apps**. This removes the application, shortcuts, and any scheduled backup task while keeping your data folder intact; [PRIVACY.md](PRIVACY.md) explains how to delete your data completely.

</details>

## How it works

| Local-only by default | No memory injection | Full On/Off switch |
| :--- | :--- | :--- |
| Settings, database, and logs stay in `%LOCALAPPDATA%\Backpost\data\`. No Backpost account, no telemetry, no ads. | Connects to Rocket League's local Stats API (`127.0.0.1`, default `WebPort` `49124`) and reads `.replay` files on disk. Draws its own overlay windows. | Click **On** / **Off** in the top bar (or tray menu) to pause the live watcher, overlay, and replay reader. Matches played while **Off** import at the next **On**. |

Rank-band comparisons use bundled data files that ship inside the app — Backpost never fetches stat baselines from your PC.

- **Data credits:** `ballchasing.com` (rank-band stats, medians, and reference values), `rlstats.net` (rank thresholds), and **Esports Tales** with `rlstats.net` (rank distribution in `backpost/rank_distribution.json`). Full attributions: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Privacy

Data leaves your PC in four cases: the update check goes to GitHub; the app window (Microsoft WebView2) sends diagnostic data to Microsoft by default; replay download, when you turn it on, talks to Epic's and Rocket League's servers and can fetch a public build table from GitHub; and, when backup is on and a cloud service syncs the backup folder (OneDrive by default), that service uploads your backups. [PRIVACY.md](PRIVACY.md) lists what the app reads, what it stores, and what still runs while Backpost is **Off**.

## FAQ

<details>
<summary><strong>Troubleshooting &amp; frequently asked questions</strong></summary>

<br>

**Can I get banned?**
Backpost reads Rocket League's own Stats API on your PC and the `.replay` files on disk, and draws its own windows over the game. It injects no code, does not read or change the game's memory, and changes no game file except `TAStatsAPI.ini`, when you click **Turn on** or **Restore**. The one key it sends to the game is Esc, in Free Play only, when the report opens and closes (Settings, **Pause Free Play when the report opens**, turns it off). Replay download is different: it signs in with your Epic account and saves replays in the game's replay folder. Epic does not support third-party tools and could act against an account that uses one. Replay download is off unless you turn it on. Backpost is not approved by Epic or Psyonix and cannot speak for their rules.

**Is Backpost affiliated with or approved by Psyonix or Epic Games?**
No.

**Does Backpost support Steam?**
No. Backpost works with the Epic Games version of Rocket League only.

**Does it run on Windows 10?**
Windows 11 x64 is the primary tested platform. Windows 10 x64 with the WebView2 runtime is untested; the installer bootstraps WebView2 automatically if it is missing.

**Why does Windows SmartScreen or Smart App Control warn me?**
The public beta installer is not yet code-signed. On SmartScreen, click **More info** → **Run anyway** after verifying the SHA-256 hash. If Smart App Control is set to *On / Enforcement*, Windows blocks unknown unsigned apps until they are signed.

**Why doesn't the in-game overlay appear over Rocket League?**
Rocket League must be in **Borderless** or **Windowed** display mode for external overlay windows to appear on top. Exclusive **Fullscreen** hides external windows.

**Why does Setup ask me to close Rocket League before turning on the Stats API?**
Rocket League reads `TAStatsAPI.ini` at launch and can overwrite changes if the game is running. Close Rocket League, click **Turn on**, then start the game.

**Where do backups go? Can I use a non-OneDrive folder?**
Backups are off for a new install; turn them on in Settings. They are on without a click when the backup folder already holds a Backpost copy, as after a reinstall. The default backup folder is inside your OneDrive folder so OneDrive can sync copies to your account, and you can choose any local non-OneDrive folder in Settings.

**Why are there no coaching tips?**
Backpost shows numbers only. You decide what they mean.

</details>

---

## Feedback & Bug Reports

Found an issue or want to share feedback on the Public Beta?
- Open **Settings → Help → Copy diagnostics** to create a redacted log archive in your Downloads folder (account ids, most player names, and your Windows user name are stripped), then click **Report a bug** or open an issue on [GitHub Issues](https://github.com/bkaranf/backpost/issues).
- Questions and feature ideas: [GitHub Discussions](https://github.com/bkaranf/backpost/discussions).

## License

**Source and licence:** Backpost is free and open source under the GNU General Public License, version 3 ([GPL-3.0](LICENSE)).
Copyright 2026 Backpost. The source is in this repository ([bkaranf/backpost](https://github.com/bkaranf/backpost)); build steps live in [CONTRIBUTING.md](CONTRIBUTING.md).

**Support:** Backpost is free. Donations help cover its running costs: [Ko-fi](https://ko-fi.com/backpost).

**Policies & Docs:** [LICENSE](LICENSE) · [CONTRIBUTING.md](CONTRIBUTING.md) · [PRIVACY.md](PRIVACY.md) · [SECURITY.md](SECURITY.md) · [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) · [CHANGELOG.md](CHANGELOG.md)

<sub>Backpost is not affiliated with or endorsed by Psyonix or Epic Games. Rocket League and Psyonix are trademarks of Psyonix LLC; Epic Games is a trademark of Epic Games, Inc.</sub>
