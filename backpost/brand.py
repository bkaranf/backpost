"""The product name and the names derived from it.

Titles, tray texts, messages and log lines take the name from NAME, so a later rename changes one line. The
stored and disk names (the database, the state and install folders) are literals at the end of this file, never
built from NAME: a change of NAME never moves the owner's data."""
NAME = "Backpost"
# The window and tray app (Velopack mainExe; also the root stub's name). The one beside the engine is the nightly
# backup task's command (windowed: no console window opens).
APP_EXE = f"{NAME}.exe"
ENGINE_EXE = f"{NAME.lower()}-engine.exe"  # the supervised engine (the task's command only when APP_EXE is missing)

# The replay words, one set for every surface (Session, Matches, Home's rows, the match view).
# A live-only match's replay is coming (Rocket League open, or the replays downloading), being read, missing, or
# skipped with its reason. The Session page says what happens to the run's replays. ui/src/shell/words.ts REPLAY
# holds the same words for the page's own fallbacks (tests/test_replay_words.py keeps the two equal).
REPLAY_COMING = "Replay coming"
REPLAY_READING = "Reading replay"
REPLAY_NONE = "No replay"
REPLAY_SKIPPED = "Skipped"  # "Skipped: <reason in words>", or the word alone
REPLAYS_DOWNLOADING = "Downloading your replays"
REPLAYS_READING = "Reading replays: {done} of {total}"
REPLAYS_FAILED = "Couldn't read every replay. The stats below use the matches that worked."
# One verb for getting replays from Epic, "download" (Settings' Download now and
# its outcome). ui/src/shell/words.ts DOWNLOAD holds the page's copies (tests/test_replay_words.py keeps them equal).
DOWNLOAD_RUNNING = "Downloading…"
DOWNLOAD_DONE = "Downloaded {n} new {replays}"
DOWNLOAD_FAILED = "Download failed. Try again in a minute."
DOWNLOAD_BUSY = "Another download is running. Try again in a minute."
DOWNLOAD_OFF = "Download is off during playback"

# Disk names, literals. The state folder holds settings.json, epic.tokens and ballchasing.token: never rename it
# without a verified-copy migration (design section 6).
STATE_FOLDER = "Backpost"  # %LOCALAPPDATA%\Backpost
INSTALL_FOLDER = "BackpostApp"  # %LOCALAPPDATA%\BackpostApp: the Velopack app id (tools/build_release.py PACK_ID)
DB_NAME = "backpost.db"  # The database in the data root, in each backup stamp and in each pre-schema copy
