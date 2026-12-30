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
# The other states of one replay in the Session page's match strip (session_strip.py); the page draws them as sent
REPLAY_LATE = "Not listed yet"
REPLAY_DOWNLOADING = "Downloading"
REPLAY_DOWNLOADED = "Downloaded"
REPLAY_READ = "Read"
REPLAYS_DOWNLOADING = "Downloading your replays"
REPLAYS_READING = "Reading replays: {done} of {total}"
REPLAYS_READ = "{done} of {total} {replays} read"
# The strip's line about what happens now. {match} is "match 3", "1 match" (no number yet) or "2 matches"
STRIP_WAITING = "Waiting to download"
STRIP_CHECKING = "Checking for replays"
STRIP_SIGN_IN_FAILED = "Sign-in failed"
STRIP_SIGN_IN_AGAIN = "Trying to sign in again"
STRIP_CHECK_FAILED = "Couldn't check for replays"
STRIP_DOWNLOADED = "Downloaded"
STRIP_READING = "Rocket League closed"
STRIP_LATE = "{match} not listed yet"
STRIP_NONE = "No replay for {match}"
STRIP_DOWNLOADING_ONE = "Downloading {match}"
STRIP_DOWNLOADING_AGAIN = "Downloading {match} again"
STRIP_DOWNLOAD_FAILED = "Couldn't download {match}"
STRIP_READ_FAILED = "Couldn't read {match}"
STRIP_READING_AGAIN = "Reading {match} again"
STRIP_READING_COPY = "Reading the new copy"
STRIP_READING_COPY_AGAIN = "Reading the new copy again"
# Its line about the time: the median of earlier closes, an estimate from this close, or the next real check
STRIP_USUALLY = "Usually about {n} s"
STRIP_LEFT = "About {n} s left"
STRIP_LEFT_SHORT = "A few seconds left"
STRIP_NEXT_TRY = "Next try in {n} s"
STRIP_NEXT_CHECK = "Next check in {n} s"
STRIP_LAST_CHECK = "Last check"
# Shown once the match history answered: the downloads need no sign-in, so the game can start. The longer one while the
# list does not hold the match that just ended. The last one while the files of a full list are on their way: the next
# match stops them and takes the oldest replay off the list
RL_CAN_OPEN = "Rocket League can open again."
RL_CAN_OPEN_LATE = f"{RL_CAN_OPEN} If you open it now, your last replay comes at the next close."
RL_CAN_OPEN_FULL = f"{RL_CAN_OPEN} Stay in the menu until your replays are downloaded."
REPLAYS_FAILED = "Couldn't read every replay. The stats below use the matches that worked."
# The replays that wait while Rocket League runs, on the Session page (replay_count.py)
REPLAYS_WAITING = "Replays waiting: {n} of {size}"
REPLAYS_AT_LEAST = "Replays waiting: at least {n} of {size}"  # A match may be missing from the count
REPLAYS_LOST = "Replays lost: {lost}. Waiting: {n} of {size}"
REPLAYS_LOST_AT_LEAST = "Replays lost: at least {lost}. Waiting: {n} of {size}"
# The start of the note while more replays wait or are lost than the session has matches
REPLAYS_ALL_COUNT = "All online matches count, from earlier sessions too."
REPLAYS_WAITING_NOTE = ("Rocket League lists your last {size} matches only. Backpost gets these replays when you close "
                        "it. A replay that you save in Match History is safe too.")
REPLAYS_FULL_NOTE = ("The next match removes the oldest replay. Backpost gets these replays when you close Rocket "
                     "League. A replay that you save in Match History is safe too.")
# The same two after a download that ended on a game update: a close brings nothing until Backpost knows the new version
REPLAYS_NO_DOWNLOAD_NOTE = ("Rocket League lists your last {size} matches only. A replay that you save in Match History "
                            "is safe.")
REPLAYS_FULL_NO_DOWNLOAD_NOTE = ("The next match removes the oldest replay. A replay that you save in Match History is "
                                 "safe.")
# The red notices over the game (replay_limit.py): title, line and hint
LIMIT_ONE_LEFT = "Replays: 1 game left"
LIMIT_ONE_LEFT_LINE = "Play one more game, then close Rocket League to keep all {size}."
LIMIT_AT_MOST = "Replays: at most 1 game left"
LIMIT_AT_MOST_LINE = "Backpost may have missed games. Close Rocket League now."
LIMIT_HINT = "Backpost stays open"
LIMIT_REACHED = "Replays: {size}-game limit reached"
LIMIT_REACHED_LINE = "Close Rocket League now. The next game loses your oldest replay."
LIMIT_REACHED_HINT = "Backpost stays open and saves all {size}"
LIMIT_NO_DOWNLOAD_LINE = "Backpost cannot download now. Save them in the game."
LIMIT_NO_DOWNLOAD_HINT = "Profile, Match History, oldest first"
# The same notice when Rocket League opens before the replays of its last close are here
LIMIT_TOO_SOON = "Replays: opened too soon"
LIMIT_TOO_SOON_LINE = "Close Rocket League again. The next game loses your oldest replay."
LIMIT_TOO_SOON_HINT = "Then wait 10 seconds before you open it"
LIMIT_DOWNLOADING = "Replays: still downloading"
LIMIT_DOWNLOADING_LINE = "Stay in the menu. The next game stops the download."
LIMIT_DOWNLOADING_HINT = "This goes away when all {size} are saved"
LIMIT_GAMES_LEFT = "Replays: {left} games left"
LIMIT_GAMES_AT_MOST = "Replays: at most {left} games left"
LIMIT_GAMES_LEFT_LINE = "Your last {waiting} replays come the next time you close Rocket League."
LIMIT_LAST_REPLAY_LINE = "Your last replay comes the next time you close Rocket League."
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
