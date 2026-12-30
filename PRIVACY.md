# Privacy

Backpost runs on your PC and is free and open source under [GPL-3.0](LICENSE). It has no account with us, no server,
no telemetry, no ads, and it sends no crash report of its own. This page says what the app reads, what it stores, what
it changes on your PC, what it draws over the game, and every case in which data leaves your PC.

Backpost is not affiliated with or endorsed by Psyonix or Epic Games. Rocket League and Psyonix are trademarks of
Psyonix LLC; Epic Games is a trademark of Epic Games, Inc.

## What the app reads

- **The game's Stats API**, while Rocket League runs and Backpost is **On**: a connection to `127.0.0.1` on port
  49124, the game's own default, or on the `WebPort` in `TAStatsAPI.ini` when you or another tool set one there
  (`stats_port` in `config.yaml` is the port while that file names none). It stays on your PC. To stop it, turn Backpost **Off** (see "On and Off" below).
- **Replay files**, while Backpost is **On** (while it is **Off**, only the newest one, see "On and Off"): new `.replay` files in
  `Documents\My Games\Rocket League\TAGame\DemosEpic`, or the folder that you choose in Settings, "Replay folder", in
  Backpost's own folder `%LOCALAPPDATA%\Backpost\data\replays` once downloaded replays go there, in the folder you choose in
  Settings, "Save downloaded replays in" (`replay_download_dir`), and in an earlier chosen download folder while an
  unread downloaded replay remains there.
- **The game's log files** `Launch*.log` in `Documents\My Games\Rocket League\TAGame\Logs`, for your rating
  history and for the game version in `Launch.log` during replay download. While Rocket League runs, Backpost also
  uses `Launch.log` in memory to correct your ranked session MMR total on the pregame overlay. On the first read,
  it reads the time the log opened and can catch up on earlier matchmaking queues in that log. It then reads new
  queue lines. Backpost counts wins and losses at match end,
  reads stored matches of the open game run and the rating stored before it from `backpost.db` read-only across
  restarts, and corrects itself from the game's own solo queue number, so it can be off by about 1 per match until
  then, or more after a match left early without a known result; in a party the game logs less, so the total can stay
  off by about 1 per match until a later solo reading corrects it. The game logs contain sign-in codes.
  Backpost scans the logs for the values it needs. To find the game version, it can briefly read all of
  `Launch.log` into memory. It does not save or log sign-in codes or raw lines.
- **`TAStatsAPI.ini`** in `Documents\My Games\Rocket League\TAGame\Config`, to check the Stats API setting, and
  the game's own `DefaultStatsAPI.ini` in the game folder when that file is missing.
- **`TASystemSettings.ini`** in the same `Config` folder, only to see whether the game is in Fullscreen, where the
  overlay cannot show. The app never writes this file.
- **The Epic Games Launcher's install lists** (the files in `%ProgramData%\Epic\EpicGamesLauncher\Data\Manifests` and
  `%LOCALAPPDATA%\com.epicgames.eglv2\installations.jsonl`) and Epic's
  default game folder (`Program Files\Epic Games\rocketleague`), to find Rocket League, and **Steam's registry keys
  and library files**, only to tell a PC with only the Steam version that Backpost does not support it.
- **Windows settings** in the registry, read only: whether WebView2 is installed (at each start), whether you turned
  the Startup shortcut off in Windows, and, after a **Turn on** that Windows refused, whether Controlled folder access
  is on.
- **Running programs and windows**: whether `RocketLeague.exe` runs, and which window is in front (so the windows
  over the game show only over the game, and the app does not jump in front of a full-screen app).
- **Keyboard shortcuts**: the app registers system-wide shortcuts with Windows (`Ctrl+Shift+F8` toggles the report
  sheet over the game, `Ctrl+Shift+R` opens the match in Backpost, `Ctrl+Shift+L` shows or hides the pregame overlay; Settings
  changes them). Windows passes the app only these key presses. While the report is open but Windows did not give
  it the focus, the app also takes the Esc key, so Esc closes the report; the next Esc goes to the other apps again.
- **Mouse buttons**, only when you bind Mouse 3, 4 or 5 to a shortcut in Settings: while Rocket League is in front,
  the app checks about 20 times a second whether that button is down (Windows' `GetAsyncKeyState`, no input hook).
  The poll reads no other button and no mouse movement.
- **Controller buttons**, only when you pick one in Settings (all three are Off by default): the pregame overlay's button during
  a ranked match, the report sheet's button while a report can show after a match, and the button that opens the
  match in Backpost. They are read through Windows' XInput. Nothing is sent to the controller or the game.
- **The last input device**: while Rocket League runs and a controller button is set in Settings, the app reads the buttons and triggers of all controllers four
  times a second, and the time of the last input in Windows. With no controller button set, it does not poll controllers. It
  keeps only "controller" or "keyboard", so that a hint over the game names the right one. It keeps no button.
- **The clipboard**, only during the Epic sign-in: each time the Backpost window gets the focus back while **Settings**
  is open, its **Replay download** card waits for the code from Epic's page and the code field is empty. On another page
  of the app, or after the sign-in ends, Backpost does not read it. Only a sign-in code is taken from it; the clipboard
  text is not stored or logged. **Copy address** on that card puts the address of Epic's page on the clipboard.

## On and Off

The status button in the top bar of the app window reads **On** or **Off** (its tooltip says **Turn off** or
**Turn on**). The tray menu has the same item. After you close Rocket League, the button can read "Rocket League
closed" and the time instead.

**Off** stops only the engine (the live link and the overlay), not the app. Home then says "Backpost is Off. No live
stats, no overlay." While it is **Off**, the app does not connect to the Stats API, draws no windows over the game, does
not read new replays, does not download replays by itself and sends no replay. Three things still open the newest replay file while it is **Off**. The first is the list of accounts that can be yours (only for the names in it): on **Setup**, at the first start, after an Epic sign-in and when you save an account. The second is **Copy diagnostics**, to hide the names. The third is **Home**, which reads the header of the latest match's replay for its team colour and arena. These still work while it is **Off**: the
update check and the update install, **Download now** in Settings (**Replay download**), and the nightly backup task.

Matches that you play while it is **Off** come in at the next **On**: the app then reads their replay files (saved
in the game or downloaded). Their stats come from the replay file only.

**Off** stays until you click **On**, also after a restart of the app or the PC. The app stores the choice in
`on-off.json` in `%LOCALAPPDATA%\Backpost\`.

## What the app changes on your PC

- **`TAStatsAPI.ini`**: only when you click **Turn on** on Setup, with Rocket League closed. The app writes
  `PacketSendRate`, and `WebPort` when the file has no port, into the file in `Documents\My Games\Rocket League\TAGame\Config`, keeps the old
  file as `TAStatsAPI.ini.backpost-bak`, and **Restore** in Settings, under Help, puts it back. When the file changed after
  **Turn on**, **Restore** leaves it as it is. The game folder's `DefaultStatsAPI.ini` is never written.
- **Shortcuts**: Setup adds a Desktop and a Start menu shortcut. **Start with Windows** is off until you turn it on
  in Settings ("Start with Windows"): turning it on makes a `Backpost.lnk` shortcut in your Startup folder that opens
  `current\Backpost.exe --tray` (the same file as the Desktop shortcut), and each start makes it again while the setting
  is on. Existing installs that already have the shortcut keep it after an update. When you turn it off in Windows
  Settings, the app does not change that. A Portable copy makes no Startup shortcut.
- **One key to the game, Esc**: on by default. With Settings, "Pause Free Play when the report opens" on, the app
  presses Esc once when you open the report in Free Play, so the game's menu takes your clicks, and once more when
  you close the report, each time only while the game is in front. Before each press it reads whether Shift, Ctrl,
  Alt or the Windows key is down and waits until they are up. It sends no other key. Turn it off: Settings, "Pause
  Free Play when the report opens".
- **A scheduled task**: only when backup is on (below). Its name is `BackpostBackup-` and a code of 12 letters and
  digits. The code is a hash of your Windows account number, so each Windows user of one PC has their own task.

## What the app draws over the game

With Settings, "In-game overlay" on, the app draws its own windows on top of the game: the post-match pill, the report,
the Journal notices, and the **Pregame overlay** card at the start of a ranked match (your player history from
`backpost.db` and your ranked session MMR total for that playlist, counted from wins and losses at match end,
seeded read-only from stored matches of the open game run and the rating stored before it in `backpost.db` across
restarts, and corrected from solo queue lines in the local `Launch.log` in memory, so it can be off by about 1 per
match until the game logs a new solo MMR, or more after a match left early without a known result; in a party the game
logs less, so the total can stay off by about 1 per match until a later solo reading corrects it — no tracker sites or
network calls). They are ordinary Windows windows. The app does not inject code into the game and does not read or
change the game's memory.

## What the app stores

All of it is on your PC. When backup is on, copies of the settings, the database and the reports also go to the backup
folder ("Backups", below). The data folder is `%LOCALAPPDATA%\Backpost\data` unless you chose another one in Settings.
When you choose another one, the logs, the recordings and the downloaded replays in Backpost's own folder stay in
`%LOCALAPPDATA%\Backpost\data`.

| What | Where |
|---|---|
| Your settings: account ids, folders, shortcuts, switches | `config.yaml` (its previous copy `config.yaml.bak`, and `config.yaml.damaged` after a power cut damaged the file) in the data folder (`%LOCALAPPDATA%\Backpost\data\`). When backup is on, each copy in the backup folder holds them too, without tokens and keys |
| The database `backpost.db`: your matches, the names, platform ids and stats of **every player in those matches**, your rating history, and saved Journal entries (mood, substances and hours of sleep for play sessions) | the data folder |
| A copy of the database before an app update changes its format. Only the nightly backup deletes these copies: it keeps the newest 2 in the backup folder and deletes older ones there | `backups\` in the data folder, or the backup folder when backup is on and that folder takes the copy |
| The database and the reports as they were before you restored a backup (Settings, "Restore a backup"). The app never deletes these copies | `backups\before-restore-<date and time>\` in the data folder |
| While a restore runs: the new files before they take their place, and a small note of how far it came. Both go when the restore ends, or at the next start | `.restore-stage-<date and time>` and `.restore-in-progress.json` in the data folder |
| A random number for the data folder. It marks the copies that this data folder made, and it is on their marker files in the backup folder | `.backpost-backup-source` in the data folder |
| Match reports | `reports\` in the data folder |
| Recordings of the Stats API stream of your ranked matches (names, ids and live stats of every player), with a copy of the replay; off unless you turn it on; the newest 200 are kept | `%LOCALAPPDATA%\Backpost\data\live-streams\`. Turn on: `live_record: true` in Settings, "Settings as text" |
| Logs (the engine log is one file per day; a file older than 30 days goes at the next start while Backpost is **On**, or when you turn it **On**) | `%LOCALAPPDATA%\Backpost\data\logs\` |
| App state: the data folder choice `settings.json` (and its copy `settings.json.bak`), the Start with Windows choice `startup.json`, the On/Off choice `on-off.json`, the window position `window.json`, the last result of the shortcut registration `hotkeys.json`, the Setup offers you answered with **Not now** `setup-offers.json`, the last input device `input-device.json`, the **Turn on** record `stats-ini.json`, marks with no personal data (`first-run-done`, `tray-window-shown`, `tray-notice-shown`, `update-restart.marker`, `epic.signed_out`), a random key for the app's own pipe `app.key`, lock files such as `app.lock`, crash logs `logs\crash-<name>.txt` | `%LOCALAPPDATA%\Backpost\` |
| While a session closes: the state of each replay (for example downloading or read), whether something failed, times and random match keys; no names, scores, ids or addresses. The file is deleted when the session is ready or Backpost stops, and after a crash at the next start | `replay-status\` in `%LOCALAPPDATA%\Backpost\` |
| How long the last sessions took to get ready: up to 30 durations in seconds for each of three session sizes, with no date and no match. Never in a backup or in a diagnostics file | `replay-times.json` in `%LOCALAPPDATA%\Backpost\` |
| Only while **Share ranked replays** is on: your ballchasing.com upload key, the time you turned it on, the ids of the matches sent and of those the site could not take, how many replays wait, and whether the limit is reached or the key refused. The file is encrypted with Windows DPAPI for your Windows user. The key is never in a log, a backup or a diagnostics file. Turning the switch off deletes the file | `replay-share.dat` in `%LOCALAPPDATA%\Backpost\` |
| The browser files of WebView2, which draws the app's windows: one folder for each running part of the app. The app deletes its folder when it closes. After a crash or a forced close, a later start deletes it | `webview\` in `%LOCALAPPDATA%\Backpost\`. Earlier versions used `%TEMP%`; the app does not delete a folder that they left there |
| Temporary update index and package files while a GitHub update check or download runs. Backpost deletes update files by name in each check’s subfolder when the check or download ends or at the next check after a crash, and removes only empty folders | `update-stage\` in `%LOCALAPPDATA%\Backpost\` |

The app uses other players' names, ids and stats only to show your matches, your record with each player and the
middle values and averages of the players in your ranked games. It sends them nowhere, except into the backup folder
when backup is on, and to ballchasing.com when you turn on Share ranked replays.

**After an Epic sign-in** the app also stores:
- the sign-in tokens (Epic access and refresh tokens, also those of the launcher sign-in), your Epic account id and
  display name, in `%LOCALAPPDATA%\Backpost\epic.tokens`, encrypted with Windows DPAPI for your Windows user. The
  tokens are never logged and never written to `config.yaml`. When `config.yaml` holds no account, the app also writes
  your Epic account id there: it is the account whose matches count as yours;
- the replays it downloads, in the replay folder, in Backpost's own folder `%LOCALAPPDATA%\Backpost\data\replays`, or in another folder you choose
  (`replay_download_dir`) when Settings, "Save downloaded replays in" says so, with a lock file `.backpost-fetch.lock`
  there. To test a chosen folder, Backpost writes a small file there and deletes it at once. If a chosen folder is not
  there, Backpost saves new replays in `%LOCALAPPDATA%\Backpost\data\replays` until it is back and moves no replay. If a cloud
  service syncs that folder, it copies the replays too; other Windows accounts on this PC can read a folder directly on
  a drive. Replays and the lock file stay when you sign out. A downloaded replay that is damaged is set aside there as `.replay.bad`. The app deletes that copy only when the replay comes again;
- your PsyNet match history: each match that the servers listed at a download, with the names and ids of all its players
  and the rest of that answer. The servers list only the last 20 matches at a time, but the app keeps each match that it
  got. Also your ranks per playlist. All of it is in `backpost.db`, and so in each backup;
- the result of the last download in `logs\replay-fetch.json`, and the cached build table in `logs\rlapi-build.json`.

## Backups

Backup is off for a new install, and Backpost picks no backup folder by itself: you choose it on Setup or in Settings
("Backup folder"). Earlier versions could use `OneDrive\BackpostBackup` without a choice. When your copies are there,
that folder stays your backup folder after the update. When backup is on (Settings, "Back up every night"), the app
copies the database, the reports and your settings to the backup folder each night at 03:00 (a Windows scheduled task,
also while Backpost is **Off**). While Backpost is **On**, it also copies them after you close Rocket League, and at app
start when the newest copy is more than a day old. A report that another program holds open or that leaves during the
copy is left out of that copy.
When you turn backup off, the app removes your task that starts this copy of the app. While Backpost is **On** and no match runs, it does so within a minute; while a match runs, after the match ends; while Backpost is **Off**, at the next start while Backpost is **On** or when you turn it **On**. Until then the task stays, but it copies nothing.

The settings in a copy are the ones Backpost knows from `config.yaml`: account ids, folders, shortcuts and switches. A
backup leaves out the `ballchasing_token` and `psynet_build` lines, comments, lines Backpost does not know and values
that do not fit their setting. The Epic sign-in file `epic.tokens` and the file with your upload key,
`replay-share.dat`, are not in a backup.

Backpost keeps 3 copies: the newest, one at least a day old and one at least a week old. While no copy is that old, it
keeps the oldest one. When the day-old copy becomes a week old, Backpost keeps a 4th copy until the next one is a day
old. It also keeps an older copy that holds more matches or more Journal entries than the newest one, or that it cannot
read. After you clear a Journal entry, the copies that still hold it can stay until you have saved as many entries again.

Two PCs can use one backup folder. Each keeps its own copies and deletes no marked copy of the other PC. Copies from
version 0.2.7 and earlier have no mark, so the two PCs can still remove each other's old copies. When you copy the data
folder to the second PC, both PCs have one mark and count as one. An empty marker file
in each new copy holds the number of the data folder that made it.

Settings, "Restore a backup" puts the database and the reports of a copy in the place of your current ones. It first
keeps your current ones in the data folder. It does not change your replays or settings, and it sends nothing. The list
also shows the copies in the `OneDrive\BackpostBackup` folder of earlier versions, and "Look in a folder…" adds the copies
in a folder you pick. The app only reads those folders and saves no choice.

Backpost puts an empty marker file in each new backup folder. Cleanup also counts older unmarked copies with
exactly the old layout: a dated folder with only a non-empty `backpost.db` and a `reports` folder, or a pre-upgrade
backup folder with only a non-empty `backpost.db`. A folder you make with that exact name and layout can also
rotate out. Cleanup leaves other unmarked folders alone, including temporary folders ending in `.part`.

The backup folder can be on this PC, on another drive, on your network or in a folder that a cloud service syncs. The app
makes the folder `BackpostBackup` in the place you pick. It uses the picked folder itself when that has this name or
already holds copies. To test the folder, it writes a small file there and deletes it at once. **When backup is on, a copy
can leave your PC in two ways. The copy holds your database with your saved Journal entries, your match reports and your
settings with your account ids:**
- A cloud service that syncs the backup folder uploads the copy. That service does the upload, not the app.
- When you choose a network folder, the app writes the copy to the computer or drive that holds that folder. No cloud
  service is needed for that.

Other Windows accounts on this PC can read a folder that is directly on a drive, such as `C:\BackpostBackup`.

## Diagnostics

Settings, **Copy diagnostics** makes a zip of at most 25 MB in your Downloads folder and copies it to the clipboard. It
holds:
- the engine logs of the last 7 days and the newest crash logs. Over the size limit, the oldest lines and files stay out;
- `config.yaml` without secret lines and player names, also when the file has a typo. A folder you chose (`data_dir`,
  `demos_dir`, `backup_dir`, `replay_download_dir`) shows as a placeholder, except for the part inside a usual folder
  of your user folder, such as Documents;
- the last check results with the details of each check;
- `system.txt`: how Backpost was installed (Setup or Portable), your Windows version, language and region, the size and
  scale of each screen, the WebView2 version, the free disk space, the size and version of the database, and the small
  state files `on-off.json`, `startup.json` and `stats-ini.json`;
- the version of the app and a list of what the zip holds.

Placeholders replace account ids, your Windows user name, the folders you chose, and the player names in your database,
your settings, your Epic sign-in and your newest replay. The logs, the check details and `system.txt` also hide every
other folder outside your user folder and the game's usual folder, and own folders inside your user folder also go. The
zip names no other program that was in front of the game.

These can stay in the zip:
- a name that is only in the logs, or is shorter than 3 letters;
- a name that is one of the words Backpost uses for its placeholders: epic, steam, user, player, secret, org, onedrive,
  path or hidden;
- a name that stands only in a comment of `config.yaml`, when it has no capital letter or when other words stand beside
  it. The comment itself never shows in the zip's copy of that file;
- a name in the logs that `config.yaml` holds outside the settings whose key starts with `player`, for example under a
  misspelled key;
- the part of a folder inside Desktop, Documents, Downloads, OneDrive or AppData in your user folder.

Backpost says that some names may still be in the zip, and does not copy the zip to the clipboard, when it cannot read
its database, settings, Epic sign-in or newest replay. It says so too when the settings do not load and they name a
replay folder: Backpost then looks in the game's default folder only.

The zip holds no database, replay, token or upload key. The app does not send it; you choose whether to attach it to an
issue. Look inside it first if you want.

## When data leaves your PC

**Data leaves your PC in five cases:**
1. The update check goes to GitHub.
2. The app window (Microsoft WebView2) sends diagnostic data to Microsoft by default.
3. Replay download, when you turn it on, talks to the servers of Epic and Rocket League. When Rocket League has a build
   that Backpost does not know, it also gets a public build table from `raw.githubusercontent.com`.
4. **Share ranked replays**, when you turn it on, sends each new ranked replay to `ballchasing.com`, where it is public.
5. When backup is on, your backups leave the PC when a cloud service syncs the backup folder or when you choose a network
   folder. "Backups", above, says more.

With replay download and Share ranked replays off, the update check is the only call that Backpost itself makes to the
internet. The app window loads only files that ship with the app.

Four buttons open a page in your browser, and the browser then talks to that site: **Support Backpost** (ko-fi.com),
**Report a bug** (github.com), **Open the upload page** (ballchasing.com) and the Epic sign-in (epicgames.com). Backpost puts no data of yours in the first three
addresses.

The rank data files ship with the app. They are built from public data: the rank-band stats, medians and reference
values from ballchasing.com, the rank thresholds from rlstats.net, and the rank distribution
(`backpost/rank_distribution.json`) from Psyonix's Rocket Rundown page (rocketleague.com/rundown) and rlstats.net
([THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), "Data credits"). The app gets none of this data from these sites
itself. It contacts only ballchasing.com, only to read your upload limit and to send your replays, and only while **Share ranked replays** is on. The
developer's own scripts that build these files call ballchasing.com with the developer's own token; they are not part
of the installed app. One of them lists the replays that uploaders already seen in its stored data uploaded, through the
site's uploader filter. It reads an uploader's account id from a stored site answer in memory for that call. The search
adds only a hash of it to its database, state, log and report; the stored site answers still hold the whole id. For later
versions of the rank numbers, a script also asks Rocket League's servers for the ranks of the players in those replays, by
their account ids. The files in this version use the ranks that ballchasing.com shows.

The app window is Microsoft Edge WebView2, a part of Windows. Microsoft documents that WebView2 sends diagnostic data
to Microsoft as the Windows setting "Diagnostic data" allows, sends crash data when a WebView2 process crashes, and
has Microsoft Defender SmartScreen on. Backpost leaves these at Microsoft's defaults. See Microsoft's page "Data and
privacy in WebView2". When WebView2 is missing, Setup downloads it from Microsoft. When it is still missing at a start,
Backpost asks first and opens Microsoft's download page in your browser only on **Yes**.

### The update check

The installed app checks the GitHub releases of this repository at start and then every 4 hours. After a check or a
download that failed, it tries again after 1 minute, then after 5 and after 30 minutes, and then every 4 hours. The
automatic check and its download wait until Rocket League is closed; a download that runs when you start the game goes
on to its end. **Check for updates** in Settings checks at once, also while the game runs. The request goes
to GitHub (Backpost reads the GitHub releases and downloads the update files with Windows' certificate store, then hands
them to Velopack to verify and install; Backpost sends no data of yours). GitHub sees your IP address and the app's name. The check
cannot be turned off, also not with **Off**. A new version downloads from GitHub in the background. It installs by
itself when Rocket League is closed and the app window is closed (the app stays in the tray); then the app starts
again in the tray. While an update waits, the bar "Update ready" shows at the top of Home, Setup and Settings, with
the button **Restart to update**, which installs it now. After a failed install, the app runs on and does not try that
version again by itself until you start the app again; **Restart to update** still tries. The checks go on, and a newer
version takes its place. When the folder `releases` in the data folder holds
an update index (`releases.win.json`), the app reads updates from that folder instead (a developer's local feed). A
run from source never checks.

### Replay download (only while turned on in Settings, **Replay download**)

The app signs in with the client ids and secrets of the Rocket League game and of the Epic Games Launcher, and signs
PsyNet requests with the game's signing key and build values (`backpost/epic.py`, `backpost/psynet.py`). These values
are the ones the open-source projects dank/rlapi and Rockpload use; Backpost's code is a port of parts of those
projects ([THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). The app sends a launcher User-Agent to Epic and the
game's User-Agent and build values to PsyNet. Epic does not offer this to other apps; [README.md](README.md) names
the risks.

| Server | What is sent | When |
|---|---|---|
| `www.epicgames.com` (in your browser) | Your Epic login, typed by you; the app never sees your password | When you sign in |
| `account-public-service-prod03.ol.epicgames.com` | The launcher's client id and secret, then the code from Epic's page or the launcher refresh token; the launcher access token for an exchange code | At sign-in, when the launcher token is past half its life, and when the game's sign-in has run out and is renewed |
| `api.epicgames.dev` | The game's client id and secret, an exchange code, device code or refresh token | At sign-in. While Backpost is **On**, the app checks the stored sign-in about every 10 minutes and renews it when it is past half its life, also while Rocket League runs. A replay download renews it first when it ends in less than 15 minutes, also with **Download now** while Backpost is **Off** |
| `api.rlpp.psynet.gg`, then the game server address it returns | Your Epic access token, Epic account id and display name, the game version and build values, with each request signed with the game's signing key; then requests for your match history and your ranks | Only while Rocket League is closed on this PC. While Backpost is **On**: about 30 s after it starts or is turned **On**, and after you close the game (with retries in the next few minutes). Every 45 to 60 minutes the app looks if a call is needed. It calls in three cases only: the game ran since the last good download, the last download failed, or a match still waits for its replay. Also on **Download now**, while **On** or **Off** |
| The replay download address PsyNet returns (HTTPS only) | A plain download request | Right after the match history, for each missing replay |
| `raw.githubusercontent.com` | A request for a public build table (`dank/rlapi`). GitHub sees your IP address and the app's name. | Only during replay download, if Backpost does not recognize the game version. For the same version, Backpost waits at least 6 hours before an automatic retry. With **Download now**, you can retry after 60 seconds. |

To stop all of this: Settings, **Replay download**, **Sign out**. That deletes `epic.tokens`. The app does not tell
Epic; the tokens Epic issued then run out on their own.

### Share ranked replays (only while turned on in Settings, **Replay download**)

Off by default. The switch asks first and needs your own upload key of ballchasing.com, a site that Backpost does not
run. While it is on, the app sends each new ranked 1v1, 2v2 and 3v3 replay there, where it is **public**: anyone can
watch, download and copy it.

| Server | What is sent | When |
|---|---|---|
| `ballchasing.com`, the call that reads your upload limit | Your upload key | After you turn it on, and before replays go |
| `ballchasing.com`, the upload | Your upload key and the replay file, whole. It holds the names and account ids of everyone in the match. The file name is the match id | Once for each ranked match that started after you turned it on |

Both calls go only while Backpost is **On** and Rocket League is closed. An upload that runs when you start the game
stops, and goes again after you close it. ballchasing.com sees your IP address and the app's name. The app sends no
match record, rank or other data with a replay. When the site cannot take a replay now, the app tries again: after the
time that the site names, after 15 minutes when your upload limit is reached, and after 1 to 60 minutes when the site
does not answer. With replay download off, only the ranked replays that you save go.

To stop: turn **Share ranked replays** off. That deletes `replay-share.dat` with your key, and nothing goes any more.
Replays that were sent stay on ballchasing.com until you delete them there; copies that other people made stay.

## Delete your data

1. If you turned on the Stats API with **Turn on**: before you uninstall, close Rocket League and click **Restore** in
   Settings, under Help. It puts `TAStatsAPI.ini` back as it was. If you changed the file after **Turn on**, Restore
   changes nothing and says so. The uninstall does not do this. If Backpost is gone already, copy
   `TAStatsAPI.ini.backpost-bak` over `TAStatsAPI.ini`. If there is no such copy and Backpost made the file itself,
   delete `TAStatsAPI.ini`.
2. Uninstall Backpost (Windows Settings, Apps). While the app is installed, each start makes its folders again (and
   the Startup shortcut while **Start with Windows** is on). Uninstalling removes the program, its shortcuts and your
   backup task. It does **not** delete your data or the backup folder. [README.md](README.md), "Download", tells how
   to remove a Portable copy.
3. Delete `%LOCALAPPDATA%\Backpost\` (settings, sign-in, upload key and the default data folder). If you chose another
   data folder, delete only the files of Backpost there: `backpost.db` and the files that start with that name,
   `config.yaml` and its copies, `.backpost-backup-source`, `backpost.lock`, `backpost-backup.lock`, what is left of a
   restore (`.restore-stage-…`, `.restore-in-progress.json`), and the folders `reports` and `backups`, and `old-data`
   if you made it. Delete the folders `logs`, `replays` and `live-streams` too if they are there. Your chosen folder can hold other files of yours.
4. Delete the backup folder: `BackpostBackup` in the place you chose (earlier versions could use
   `OneDrive\BackpostBackup`). When a second PC or other files of yours use that folder, delete only the dated folders of this PC.
5. In the replay folder (and in any folder you chose for downloaded replays), the replays Backpost downloaded are
   ordinary `.replay` files, and `.backpost-fetch.lock` is the app's lock file. Delete them if you want.
