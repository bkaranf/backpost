# Privacy

Backpost runs on your PC and is free and open source under [GPL-3.0](LICENSE). It has no account with us, no server,
no telemetry, no ads, and it sends no crash report of its own. This page says what the app reads, what it stores, what
it changes on your PC, what it draws over the game, and every case in which data leaves your PC.

Backpost is not affiliated with or endorsed by Psyonix or Epic Games. Rocket League and Psyonix are trademarks of
Psyonix LLC; Epic Games is a trademark of Epic Games, Inc.

## What the app reads

- **The game's Stats API**, while Rocket League runs and Backpost is **On**: a connection to `127.0.0.1` on port
  49124, the `WebPort` that Setup's **Turn on** writes and the game's own default (`stats_port` in `config.yaml` sets
  another port). It stays on your PC. To stop it, turn Backpost **Off** (see "On and Off" below).
- **Replay files**, while Backpost is **On**: new `.replay` files in
  `Documents\My Games\Rocket League\TAGame\DemosEpic`, or the folder that `demos_dir` names in Settings, "Settings
  as text".
- **The game's log files** `Launch*.log` in `Documents\My Games\Rocket League\TAGame\Logs`, for your rating
  history. The logs hold sign-in codes of the game; the app reads only the lines it needs and does not store
  those codes.
- **`TAStatsAPI.ini`** in `Documents\My Games\Rocket League\TAGame\Config`, to check the Stats API setting, and
  the game's own `DefaultStatsAPI.ini` in the game folder when that file is missing.
- **The Epic Games Launcher's install list** (`%ProgramData%\Epic\EpicGamesLauncher\Data\Manifests`) and Epic's
  default game folder (`Program Files\Epic Games\rocketleague`), to find Rocket League, and **Steam's registry keys
  and library files**, only to tell a PC with only the Steam version that Backpost does not support it.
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
- **The last input device**: Backpost notes whether a controller or the keyboard and mouse was used last.
- **The clipboard**, only during the Epic sign-in: each time the Backpost window gets the focus back while Settings'
  **Replay download** card waits for the code from Epic's page and the code field is empty. Only a sign-in code is taken
  from it; the clipboard text is not stored or logged.

## On and Off

The status button in the top bar of the app window reads **On** or **Off** (its tooltip says **Turn off** or
**Turn on**). The tray menu has the same item. After you close Rocket League, the button can read "Rocket League
closed" and the time instead.

**Off** stops only the engine (the live link and the overlay), not the app. Home then says "Backpost is Off. No live
stats, no overlay." While it is **Off**, the app does not connect to the Stats API, draws no windows over the game,
does not read new replays and does not download replays by itself. These still work while it is **Off**: the update
check and the update install, **Download now** in Settings (**Replay download**), and the nightly backup task.

Matches that you play while it is **Off** come in at the next **On**: the app then reads their replay files (saved
in the game or downloaded). Their stats come from the replay file only.

**Off** stays until you click **On**, also after a restart of the app or the PC. The app stores the choice in
`on-off.json` in `%LOCALAPPDATA%\Backpost\`.

## What the app changes on your PC

- **`TAStatsAPI.ini`**: only when you click **Turn on** on Setup, with Rocket League closed. The app writes
  `PacketSendRate` and `WebPort` into the file in `Documents\My Games\Rocket League\TAGame\Config`, keeps the old
  file as `TAStatsAPI.ini.backpost-bak`, and **Restore** in Settings, under Help, puts it back. The game folder's `DefaultStatsAPI.ini` is
  never written.
- **Shortcuts**: Setup adds a Desktop and a Start menu shortcut. **Start with Windows** is on by default: the first
  start makes a `Backpost.lnk` shortcut in your Startup folder, and each start makes it again while the setting is
  on. Turn it off: Settings, "Start with Windows".
- **One key to the game, Esc**: on by default. With Settings, "Pause Free Play when the report opens" on, the app
  presses Esc once when you open the report in Free Play, so the game's menu takes your clicks, and once more when
  you close the report, each time only while the game is in front. Before each press it reads whether Shift, Ctrl,
  Alt or the Windows key is down and waits until they are up. It sends no other key. Turn it off: Settings, "Pause
  Free Play when the report opens".
- **A scheduled task `BackpostBackup`**: only when backup is on (below).

## What the app draws over the game

With Settings, "In-game overlay" on, the app draws its own windows on top of the game: the result box after a
match, the report, and the **Pregame overlay** card at the start of a ranked match (reads only your database — no
live ranks or MMR). They are ordinary Windows windows. The app does not inject code into the game and does not read or
change the game's memory.

## What the app stores

All of it is on your PC. The data folder is `%LOCALAPPDATA%\Backpost\data` unless you chose another one in Settings.

| What | Where |
|---|---|
| Your settings: account ids, folders, shortcuts, switches | `config.yaml` (and its previous copy `config.yaml.bak`) in the data folder (`%LOCALAPPDATA%\Backpost\data\`) |
| The database `backpost.db`: your matches, the names, platform ids and stats of **every player in those matches**, your rating history, and saved Journal entries (mood, substances and hours of sleep for play sessions) | the data folder |
| A copy of the database before an app update changes its format. Only the nightly backup deletes these copies: it keeps the newest 2 in the backup folder and deletes older ones there | `backups\` in the data folder, or the backup folder when backup is on |
| Match reports | `reports\` in the data folder |
| Recordings of the Stats API stream of your ranked matches (names, ids and live stats of every player), with a copy of the replay; off unless you turn it on; the newest 200 are kept | `live-streams\` in the data folder. Turn on: `live_record: true` in Settings, "Settings as text" |
| Logs (the engine log is one file per day, kept 30 days) | `logs\` in the data folder |
| App state: data folder choice, Start with Windows choice, the On/Off choice `on-off.json`, window position `window.json`, tray notice mark `tray-notice-shown`, last input device `input-device.json`, first-run mark, the **Turn on** record `stats-ini.json`, lock files, crash logs | `%LOCALAPPDATA%\Backpost\` |

The app uses other players' names, ids and stats only to show your matches and your record with each player. It
sends them nowhere.

**After an Epic sign-in** the app also stores:
- the sign-in tokens (Epic access and refresh tokens, also those of the launcher sign-in), your Epic account id and
  display name, in `%LOCALAPPDATA%\Backpost\epic.tokens`, encrypted with Windows DPAPI for your Windows user. They
  are never logged and never written to `config.yaml`;
- the replays it downloads, in the replay folder, with a lock file `.backpost-fetch.lock` there. Both stay when you
  sign out;
- your PsyNet match history (the last 20 matches) and your ranks per playlist, in `backpost.db`;
- the result of the last download in `logs\replay-fetch.json`, and the cached build table in `logs\rlapi-build.json`.

## Backups

Backup is off for a new install. It is on without a click when the backup folder already holds a Backpost copy (for
example after a reinstall). When backup is on (Settings, "Back up every night"), the app copies the database and the
reports to the backup folder each night at 03:00 (a Windows scheduled task named `BackpostBackup`, also while
Backpost is **Off**). While Backpost is **On**, it also copies them after you close Rocket League, and at app start
when the newest copy is more than a day old. It keeps the newest 3 copies.

Backpost puts an empty marker file in each new backup folder. Cleanup also counts older unmarked copies with
exactly the old layout: a dated folder with a non-empty `backpost.db` and a `reports` folder, or a pre-upgrade
backup folder with only a non-empty `backpost.db`. A folder you make with that exact name and layout can also
rotate out. Cleanup leaves other unmarked folders alone, including temporary folders ending in `.part`.

The default folder is `OneDrive\BackpostBackup` in your user folder when OneDrive is present. Backpost requires an
existing parent folder before turning backup on: on a PC without OneDrive, Settings asks you to enter an existing
folder first. **If backup is on and a cloud service syncs the backup folder, the service uploads a copy of your database,
including saved Journal entries.** The default folder is in OneDrive, so OneDrive does that upload, not the app. Settings, "Backup folder" sets another folder.

## Diagnostics

Settings, **Copy diagnostics** makes a zip in your Downloads folder and copies it to the clipboard: the engine logs of
the last 7 days, crash logs, `config.yaml` without secret lines, and the last check results. Account ids, the player
names in your database (3 letters or more), configured/local player names (even before your first saved match), and
your Windows user name are replaced by placeholders; a name that is in the logs but not in the database or local
configuration, or is shorter than 3 letters, stays. It holds no database, replay or token. The app does not send it;
you choose whether to attach it to an issue. Look inside it first if you want.

## When data leaves your PC

**Backpost makes only the update check, plus calls to Epic's servers and (when Rocket League updates to an unknown
build) a public build-table fetch from `raw.githubusercontent.com` only while replay download is on.** Without replay
download turned on, the update check is the only network call. The app window loads only files that ship with the app.

The rank data files ship with the app. They are built from public data: the rank-band stats, medians and reference
values from ballchasing.com, the rank thresholds from rlstats.net, and the rank distribution
(`backpost/rank_distribution.json`) from Esports Tales and rlstats.net
([THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), "Data credits"). The app does not contact these sites. The
developer's own scripts that build these files call ballchasing.com with the developer's own token; they are not part
of the installed app. One of them lists the replays that uploaders already seen in its stored data uploaded, through the
site's uploader filter. It reads an uploader's account id from a stored site answer in memory for that call. The search
adds only a hash of it to its database, state, log and report; the stored site answers still hold the whole id.

The app window is Microsoft Edge WebView2, a part of Windows. Microsoft documents that WebView2 sends diagnostic data
to Microsoft as the Windows setting "Diagnostic data" allows, sends crash data when a WebView2 process crashes, and
has Microsoft Defender SmartScreen on. Backpost leaves these at Microsoft's defaults. See Microsoft's page "Data and
privacy in WebView2".

### The update check

The installed app checks the GitHub releases of this repository at start and then every 4 hours. The request goes
to GitHub (the Velopack update library makes it; Backpost adds nothing to it). GitHub sees your IP address. The check
cannot be turned off, also not with **Off**. A new version downloads from GitHub in the background. It installs by
itself when Rocket League is closed and the app window is closed (the app stays in the tray); then the app starts
again in the tray. While an update waits, the bar "Update ready" shows at the top of Home, Setup and Settings, with
the button **Restart to update**, which installs it now. After a failed install, the app does not try again by
itself until its next start; **Restart to update** still tries. When a folder `releases` exists in the data folder,
the app reads updates from that folder instead (a developer's local feed). A run from source never checks.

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
| `api.epicgames.dev` | The game's client id and secret, an exchange code, device code or refresh token | At sign-in; then, while Backpost is **On**, the app checks the stored sign-in about every 10 minutes and renews it when it is past half its life, also while Rocket League runs |
| `api.rlpp.psynet.gg`, then the game server address it returns | Your Epic access token, Epic account id and display name, the game version and build values, with each request signed with the game's signing key; then requests for your match history and your ranks | Only while Rocket League is closed. While Backpost is **On**: about 30 s after it starts or is turned **On**, every 45 to 60 minutes, and after you close the game (with retries in the next few minutes). Also on **Download now**, while **On** or **Off** |
| The replay download address PsyNet returns (HTTPS only) | A plain download request | Right after the match history, for each missing replay |
| `raw.githubusercontent.com` | A plain download request for a public build table (`dank/rlapi`) | Only during replay download, if Backpost does not recognize the game version. For the same version, Backpost waits at least 6 hours before an automatic retry. With **Download now**, you can retry after 60 seconds. |

To stop all of this: Settings, **Replay download**, **Sign out**. That deletes `epic.tokens`. The app does not tell
Epic; the tokens Epic issued then run out on their own.

## Delete your data

1. Uninstall Backpost (Windows Settings, Apps). While the app is installed, each start makes its folders and the
   Startup shortcut again. Uninstalling removes the program, its shortcuts and the `BackpostBackup` task. It does
   **not** delete your data or the backup folder.
2. Delete `%LOCALAPPDATA%\Backpost\` (settings, sign-in and the default data folder). If you chose another data
   folder, delete it too.
3. Delete the backup folder (default `OneDrive\BackpostBackup`).
4. In the replay folder, the replays Backpost downloaded are ordinary `.replay` files, and `.backpost-fetch.lock` is
   the app's lock file. Delete them if you want.
5. If you turned on the Stats API with **Turn on**, `TAStatsAPI.ini.backpost-bak` next to `TAStatsAPI.ini` is the
   old file.
