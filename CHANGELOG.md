# Changelog

All notable changes to Backpost are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Public releases are git tags `v0.x.y`; the build takes its version from the tag at the release commit.
Every public release has a dated section here, and the README and the website page describe that version too.
`tools/build_release.py --github-stage` refuses a release without them. It copies the section into the release notes,
with the changes a user sees first and the SHA256 of each file to download last.

## [0.3.0] - 2026-12-30

### In short
- Compare 2v2 and 3v3 with your exact rank from Gold to Grand Champion.
- You choose a **Target rank**. Before, it was always SSL.
- The match page shows your rank at kickoff from match history.
- **Restore a backup** in Settings brings your matches and Journal back.
- Settings adds Display size and folder picks for backups and replays.
- A shortcut change saves at once, with **Undo**.

### Added
- In 2v2 and 3v3, you can compare with an exact rank. Gold to Grand Champion have the steps I, II and III beside the whole rank. In 3v3, Grand Champion has I and II only. The match page, Session and Progress open on your own step.
- **Target rank** with **Change target** on Home, and on Session and Progress in 2v2 and 3v3, sets the rank that you want to reach: Bronze to SSL. It is SSL until you change it. The report uses it too.
- After a session with more than one mode, Home and Session show the stats of each mode on its own.
- The Top X% line on Progress is back. It uses the Season 24 rank shares that Psyonix published, counted from September 23 to December 9, 2026. In Season 25 it shows after 10 ranked matches in a playlist, or 14 days after the season starts when the app has no match count.
- While the replays of a session come in, Session shows the state of each match: Replay coming, Not listed yet, Downloading, Downloaded, Reading replay, Read, No replay or Skipped. It says when the next check comes. After five sessions of about the same size without a fault, it also says how long this usually takes.
- Each play session in Matches has the link **Open session**.
- The Journal table has the periods 30 days, 90 days and All time. It opens on 90 days. Its first row, **All entries**, counts each match once, and a line says how many matches have a complete entry.
- **Past entries** in the Journal lists the entries of earlier sessions, three at a time, each with **Open session**. The list is closed until you open it.
- **Clear** in the Journal takes the hours of sleep away.
- A click on a point of a stat chart on Progress opens that match. The arrow keys and Enter do the same. Esc, **Alt+Left** and the mouse Back button return to the chart. A narrow window also has the button **Back to Progress**.
- When Epic's sign-in page does not open, Settings shows **Copy address** and **Try again**. The pasted code shows as dots, with **Show**.
- Settings, Replay download: **Share ranked replays** sends each new ranked replay to ballchasing.com, where it is public. It is off until you turn it on, asks first and needs your own upload key. Replays go only while Rocket League is closed.
- **Restore a backup** in Settings opens your backup copies on their own page, each with its date, matches and Journal entries. Pick one to bring its matches, reports and Journal back. Backpost keeps your previous files. If the original database was damaged, you cannot use **Undo**. When available, **Undo** brings back your previous data. It stays on that page until you restore another copy, change data folders or quit Backpost. Matches and Journal entries that you add before an Undo are kept in a copy of their own, not joined with the old data.
- When repeated faults stop the overlay, the status button reads **On, overlay stopped** and **Restart** stands beside it. Restart turns the overlay on again, also during a match.
- The diagnostics zip holds more facts for a bug report: Setup or Portable, the Windows version and language, screens, WebView2, free disk space, database size and the details of each check. Nothing is sent.
- **Copy diagnostics** says when some player names may still be in the zip. That zip is saved to Downloads and is not copied to the clipboard.
- Settings has **Display size**: Auto-size, or 50% to 200%.
- Settings has **Show the session when Rocket League closes**. It is on, as before.
- **Change** on Your account in Setup, and in Settings when you sign in with another Epic account, opens a list with a tick for each account. Saved matches stay.
- Setup says when Rocket League is in Fullscreen, because the overlay cannot show there.
- Setup has a **Backup folder** check. It says when no backup folder is chosen and when the folder is not there. **Choose folder…** turns the nightly backup on, and **Not now** ends the reminder.
- Setup offers a controller button. **Not now** removes the offer from Setup; the setting stays in Settings.
- **Look in a folder…** on the Restore page shows the copies in any folder, for example on a drive from an old PC. Your backup folder stays the same.
- Settings, Replay download: **Save downloaded replays in** takes the game's folder, as before, Backpost's own folder, or any folder you choose. No replay you have moves.
- Settings, Help: **Support Backpost** opens Ko-fi in your browser, and **What is new** beside the version lists the main changes of the version you run.
- **Your lobbies** in the rank row of the match page, Session and Progress compares you with the other players in your own ranked matches of the mode this season: the average of each stat on Session and Progress, and the median on the match page. Your own accounts in Backpost do not count, and one player counts with 6 matches at most. It needs 50 ranked matches of this season with a read replay; before that the button is off and shows how many you have. Backpost works it out on your PC, and nothing is sent.
- The match page shows your rank and MMR at kickoff under the scoreboard, for example "At kickoff Diamond III 1,004 to 1,013 MMR +9". It shows for ranked matches that Backpost read from your match history.
- **Ctrl+1** to **Ctrl+6** open the pages and **Ctrl+,** opens Settings. **Alt+Left** and the mouse Back button return from a match to the list, or to the page before.
- When Backpost gives no answer for 15 seconds, a bar says so with **Restart**, and the status button reads **Not answering**.
- When **Restart** or **Open the data folder** in a fault bar fails, a line says so. Before, nothing changed.
- Setup says when its checks did not run again, with **Try again**. The last results stay under the line.
- Home says when its recent matches did not load, with **Try again**.
- With replay download on, Session shows how far back your oldest waiting replay is in the list of 20, from 15 on: "Replays waiting: 15 of 20". A saved or private match in between counts too. Rocket League lists your last 20 matches only, and Backpost downloads replays when you close the game. At 20 the next match removes the oldest replay, and past 20 the line counts the lost ones. A replay that you save in the game does not wait. When Backpost may have missed a match, the line says "at least".
- A red notice over the game says when one more match fits in that list, and another one when the list is full. Each comes after the match and stays until the next one starts. Close Rocket League then, and Backpost downloads the replays.
- The red notice also comes in the menu when you open Rocket League before your replays are saved. With a full list it says "Replays: opened too soon", or "Replays: still downloading" until the download ends. With fewer replays waiting it says how many matches are left.
- After such an early start, close Rocket League again without a match: Session opens on the matches before it and shows their download.
- After you close Rocket League, Session says when it can open again, and when your last replay is not in the list yet. The downloads go on.
- The pregame overlay shows your ranked MMR total for that playlist since Rocket League opened, before every ranked match, starting at ±0 and also in parties. Backpost counts each win and loss at match end, keeps the total across restarts of Backpost from stored matches of the open game run in `backpost.db`, and corrects itself from the game's own solo queue number in `Launch.log`, so the total can be off by about 1 per match until the game logs a new solo MMR (a match left early without a known result can be off by more until then). In a party the game logs less, so the total can stay off by about 1 per match until a later solo reading corrects it.

### Changed
- Backpost runs on Python 3.15.3 with a repaired SQLite.
- The comparison with a rank uses averages of 10 matches of players of that rank. It compared your average with single matches.
- Powerslides, small pads stolen and boost stolen show per 5 minutes of play.
- The line under the ranks names the dates of the matches behind the numbers. It names the number of matches when it is under 500.
- The numbers of Bronze and Silver no longer hold players whose rank is not known.
- The pages say "match" where they said "game".
- In **Stats per match**, the columns Mean and Usual now stay in place beside Stat when you scroll. The colours have a key, and a goal on the match timeline names its scorer. On Home, the card of your latest match shows the day also when the match has no replay.
- The first read of Session, Matches, the latest match and the Journal table is faster: 17% to 35% less time with 3,000 matches.
- Backpost does less work in the tray, behind other windows and while you play.
- Backpost makes its Startup shortcut and its nightly backup task through Windows itself. It no longer starts hidden PowerShell or schtasks commands, which some antivirus rules look for.
- You choose the backup folder: on this PC, another drive, your network or a cloud folder. Backpost uses the folder you pick if it already holds backup copies or has the name **BackpostBackup**. Otherwise, it makes a **BackpostBackup** folder inside it. It no longer picks a OneDrive folder by itself. When your copies are already in OneDrive, that folder stays your backup folder.
- The Settings card **Files and folders** holds the data folder, the replay folder, the nightly backup and the backup folder, each with its path. **Choose…** opens a folder window for the replay and the backup folder. The Journal switches are in the App card.
- **Files and folders** shows the last backup copy with its time and size. It warns when a drive that Backpost writes to is low on space, and names the drive with the least space. It looked only at the drive of the data folder.
- A shortcut change saves at once. The row shows **Saved**, the old key and **Undo**. A change was lost when you left the page before **Apply**.
- Home shows your 8 most recent matches. It showed 5.
- On Home, **Recent matches** stands beside your latest match, and **Last session** goes across the page below them, with one line of four stats for each mode. The empty space under the latest match is gone.
- **Last download** shows its day when it was not today.
- On the report, the list **Moved toward SSL** is now **Moved the way SSL sits**. SSL stands for the target rank that you choose. A stat that went past the number of that rank reads, for example, "past SSL 41%". The other moved stats have their own line, **Also moved toward SSL** or **Also moved away from SSL**. They no longer stand under **About the same as your usual**.
- The match page shows your usual from 10 earlier matches, as the report and Session do. It showed it from 5.
- Home, Matches, Session's match rows, the match page and the report compare a match with your rank at kickoff. Before, an old match compared with your newest rank. A match without a rank at kickoff still compares with your newest rank, and a rank you pick still wins.
- Matches show the names the game gives its arenas, for example Futura Garden, Champions Field and Salty Shores.
- The pregame overlay reads only the ranked matches since the last start. It read the players of every past ranked match at each start.
- An open report no longer measures the whole page each second.
- The diagnostics zip stays under 25 MB in total and keeps the newest log lines. With a long match history, Backpost makes it much faster than before.
- Backpost works out the boost and powerslide stats of a new match in under a second. It took 5 to 10 seconds.
- Backpost checks for updates and downloads them only while Rocket League is closed. A download that runs when you start the game goes on to its end. **Check for updates** in Settings still checks at once.
- When Microsoft Edge WebView2 is missing, Backpost asks to open its download page. At a start with Windows it shows no window and writes a line in its log.
- **Start with Windows** is off for a new install until you turn it on in Settings, and its Startup shortcut now opens `current\Backpost.exe --tray` (the same file as the Desktop shortcut) without needing the separate start program. An install that already has the Startup shortcut keeps it after the update.
- A Portable copy shows "Only in the installed Backpost" beside **Start with Windows** and no switch, because it cannot start with Windows.
- **Copy diagnostics** no longer uses PowerShell. Some antivirus rules look for it.
- After this update Backpost reads each stored match again, the newest first. A new match always comes before a stored one, and the reading waits while Rocket League runs. A match without its replay file keeps its stats. Its win or loss follows the live result when Backpost saved one.
- Backups keep 3 copies: the newest, one a day old and one a week old. When the day-old copy becomes the week-old one, a 4th stays for about a day. An older copy also stays when it holds more matches or more Journal entries than the newest one, or when Backpost cannot read it. Before, one busy evening could remove every older copy.
- Each backup also holds your settings, without the sign-in and keys.
- The **Match database damaged** message opens **Restore a backup**, which keeps your current files as a copy.
- The Session page follows your play: a new session opens on it by itself. An older session that you opened stays.
- Matches and Session keep your place when you leave the page and come back. Press the tab again for the newest.
- The Replay column in Matches uses the words of the other pages: Read, Replay coming, Reading replay, Skipped, No replay.
- Session, Matches, Progress and Journal show a fault bar too. Only Home, Setup and Settings showed one.
- The hint in the pregame overlay says "Left stick press" and "Right stick press", as Settings does.
- Two hints in Settings are shorter. The hint of **Settings as text** says that the file holds only the settings that you changed.
- The preview of a setting opens on hover and with the keyboard. It no longer stays open after a click.
- Long names show whole on Home, Matches, the match page and in **Find a stat**.
- Easier to see: the Grand Champion red, the marks for zero boost, the lines of the field and the cross that closes the window. **Edit list**, **Clear** and **Reset** are taller.
- After a new match, Home, Session and Progress load with less work. Matches loads with less work when you open it again.
- On Session and Progress, the target rank column of **This session and your usual** and **Comparison to peers** shows only the number. It also said Higher, Lower or Same.
- Backpost's start program files (`Backpost.exe`, `backpost-engine.exe` and the Velopack start program) keep the same bytes from this version on, version to version; Windows file properties show `0.2.7` on those files while Settings and the Windows app list show the real version.

### Fixed
- Update checks and downloads now work on PCs where a company or school HTTPS filter installs its own root certificate in Windows. Versions up to 0.2.7 cannot find this update on such a PC: download Setup once.
- Session and Home show the right MMR change, or no MMR change, after matches played without Backpost.
- A mouse click on the open report no longer reaches Rocket League behind it, also when a controller button or Mouse 3, 4 or 5 opened the report. The first click after you clicked the game can still reach it.
- The Journal notice waits while another app is in front and opens when you return to Rocket League.
- The pregame overlay no longer opens over another app when a ranked match starts. It opens when you return to Rocket League, unless its time is over.
- A win by forfeit reads Win on the pill and the report, also when the score was behind or level, and is saved as a win. A forfeit win that was stored as a loss corrects itself when Backpost reads the match again.
- A match that Rocket League cancels reads **Match abandoned** and counts as no win and no loss, when Backpost saw its end. It counted as a loss. Such a match is in the Matches list only when Backpost has its replay.
- At the first start after the update, Backpost corrects the cancelled matches that it saved as a win or a loss. It can correct a match only when it still holds the end event of that match.
- After you leave a match and join it again, the live card, the score and the stored result follow the match to its end, also when Backpost starts again in between.
- A match no longer reads **Abandoned** when Backpost closed or lost its link to Rocket League before the end, and the replay shows that you played to the end. It shows the result and the score of the replay. Backpost also corrects the stored matches that still have their replay file. A match that you left stays **Abandoned**. A match also stays **Abandoned** when its link was lost and you closed Rocket League before the next match.
- One fault no longer ends the overlay until the next start. The overlay goes on after a fault, and a window that fails is started again.
- The controller button for **Open the match in Backpost** works only while Rocket League or Backpost is in front. A press in another game or app did open Backpost. During a match the button does nothing.
- When you press the shortcut **Open the match in Backpost** during a match, Backpost opens that match after it ends. It opened the match before it.
- When Backpost cannot read your history, the pregame overlay reads **Not read**. It read "No history".
- With two Epic accounts, each match compares with the rank of the account that played it: on Home, in Matches, on the match page, on the Session page, on the pill and on the report. It could compare with the rank of the other account. An account whose rank Backpost has not read yet shows **Rank not read yet**.
- With two Epic accounts, the rank, the MMR and the rank line of Progress are those of one account: the account you ticked in Setup, or the one with the most stored matches when you ticked both. The MMR that Rocket League logs when you queue names no account, so with a second known account Progress shows it only when a match of the same run of the game names yours. An account that Backpost does not know can still show there until you tick it in Setup. The page could show the other account's rank, and the line could jump between the two.
- On the match page, a click on your own rank always ends the rank you picked. A pick that was also your own rank of the open match stayed for the next match.
- **Behind the ball** was up to 5 points too low. It now agrees with the replay site to within half a point, also for stored matches once Backpost has read them again.
- Progress: a chart with more than 400 matches keeps the 10-match average at each point, and its highest and lowest point.
- Progress: the change in **Trends** and in **Find a stat** is the difference of the two numbers beside it.
- Progress: after a playlist, range or rank that does not load, the next click starts from the page on the screen.
- Overtime counts as play, also when no goal ends it.
- When the detailed stats of a match are missing, Backpost makes them at its next start.
- A start no longer reads old replays without a match ID again.
- Progress and the Journal work before the first replay, with the account that you picked in Setup.
- Progress and the Journal count sessions as the other pages do: one run of Rocket League is one session.
- The Journal reads the MMR change of a match from the record of that match first.
- A match with a date in the future is in no range, such as the last 30 days.
- An unknown playlist shows **Other**.
- A match without a winner no longer shows as a loss.
- Session says why an abandoned or a short match is not in the averages.
- The charts on Progress show their units, and each average names its number of matches.
- A new Journal starts with the substances Caffeine, Medication and Other. A Journal that is in use keeps its names.
- The Journal table groups its MMR change columns under one heading.
- When a chart fails, the numbers of the match stay on the page.
- Progress: a new range dims the old stat line until its own line comes, and shows an error when it cannot load.
- Progress: leaving the page while a playlist loads no longer puts the old numbers under the new playlist's name.
- Progress: the chart note names the matches in its average, such as "3-match average" at your third match.
- Progress: **Find a stat** counts a match as soon as it ends.
- An open Progress page counts a new match as soon as its stats are ready.
- An open Progress page updates its match count and averages when an older replay of a batch finishes after a newer one.
- Progress: without a rank reading, **Trends** says where to pick a rank.
- Progress: a long date axis prints each month once. A screen reader hears the full number of matches.
- Progress: a rating that the game logged for a party's leader no longer counts as your MMR.
- Progress: after you choose another data folder, no number of the old folder stays, also when the first load fails.
- Progress: when the page did not load and **Try again** brings it, the Stat trend card draws its line at once. It stayed on its loading shape.
- Progress asks for its numbers again each time you open it or change its playlist, and after you choose another account in Setup. It could keep old numbers: after a session with two playlists it left out the matches of the first one, and after a change of account it showed the numbers of the account before. A corrected result now shows too, and a page opened while a database upgrade ran no longer stays empty.
- Progress: with **Last 20 matches**, the MMR change on the Rank card is the change of those 20 matches and includes the first of them. It also counted an older match when a reading was missing or when you left the match before. When the reading at the start is missing, the card names the day it counts from.
- The Rank card no longer takes the number of matches of an earlier season for this one.
- An older session shows the rank of its own day beside its MMR. It showed your newest rank.
- On the Session page, a click on your own rank ends the rank you picked. Each session then compares with the own rank of the account that played it, also after a promotion or in another data folder. The click kept that one rank for every session and for Progress. On a session of your second account it no longer ends **Your lobbies** on Progress.
- In the Journal, a playlist with matches but no MMR reading shows a dash (–). It read "no games".
- A match keeps its own stats and timeline when the replay file at its place now holds another match.
- After a Rocket League update, a match with no replay keeps **No replay** until Rocket League's servers answer Backpost again. It went back to "Replay coming" when a later download failed for another reason.
- After Rocket League closes, Session is ready as soon as the replays that Rocket League still lists are read. After a long session or a cancelled match, it waited more than 3 minutes for replays that cannot come.
- A session whose replay download failed says later how many of its replays Rocket League no longer keeps. Its matches went to **No replay** with no reason.
- Without live stats, a session whose replays download late shows on Home and Session. It stayed hidden for good. A session that an earlier version hid comes back at the first start after the update.
- Backpost keeps a downloaded replay that it cannot read when it is the only copy. It deleted that file after 7 days.
- A replay download no longer waits for one slow file, and it stops a file that is too large.
- **Download now** is refused while the data folder that you chose is not there.
- After **Sign out**, the Epic account stays signed out. When the sign-out cannot finish, Settings says so.
- A sign-in stays after a network fault. A sign-in that expired can sign out.
- One damaged entry in your match history no longer stops the download of the others.
- When a power cut damages `config.yaml`, Backpost puts its last good copy back before it writes the file. The damaged file stays beside it as `config.yaml.damaged`.
- When a data folder that you chose has no `config.yaml`, Backpost takes the settings from the copy in that folder. All pages change with the folder.
- When the match database is damaged, Backpost says so at once.
- A badly damaged match database shows **Match database damaged** and opens **Restore a backup** when a good copy exists.
- A backup, a restore safety copy and **Download now** no longer write to a damaged match database.
- When the backup drive is away, a database upgrade saves its copy in the data folder of Backpost.
- When the backup folder is full or read-only, a database upgrade saves its copy in the data folder.
- A busy database at a start no longer delays the correction of a cancelled match.
- A busy database at a start no longer delays the repair of a missing match.
- Matches and Session keep **Replay coming** while a replay can still come, for example when you start Rocket League again before the download is done. They changed to **No replay** too early. A match that you played on another Epic account keeps it only when Backpost got no match list after that session. When you sign out, these matches change to **No replay**. While Rocket League is closed, Backpost looks for the missing replays of the signed-in account every 45 to 60 minutes. When Rocket League lists no replay for a match, this search stops 3 hours after the match. Backpost looks again when you close the game, when Backpost starts and when you choose **Download now**.
- When a replay keeps failing to download, Backpost stops the timed sign-ins to Epic after a limit. Your next game or **Download now** tries again.
- A failed update no longer stops the later ones, and Backpost no longer tries it again at each restart. A newer version takes its place.
- After a failed update check, Backpost tries again after 1, 5 and 30 minutes. It waited 4 hours.
- "No live stats" shows 2 minutes after Rocket League starts at the earliest, so a slow start shows no false fault. When live stats came in and then stop, it still shows after 20 seconds.
- **Restore** no longer drops a change that you made to the live-stats file after **Turn on**. It then says "The file changed since; nothing restored."
- When **Turn on** cannot write the live-stats file, Setup names the cause when it finds one: a read-only file, or Controlled folder access in Windows.
- Setup says when it does not find Rocket League. It asked you to press **Turn on**.
- Live stats on the port of another tool count as on. Backpost connects to the port in the game's live-stats file, and **Turn on** does not change that port.
- **Start with Windows** reads off, with "Turned off in Windows Settings", while Windows blocks it.
- Backup off in a Portable copy now removes the nightly task of that copy. An uninstall of the installed app no longer removes the task of a Portable copy.
- The diagnostics zip names no folder you chose and no other program that was in front of Rocket League, also in the log lines of older versions. The part of a folder inside Desktop, Documents, Downloads, OneDrive or AppData of your user folder still shows.
- When a player name held your Windows user name or another player's name, the diagnostics zip could show the rest of it. The whole name goes now.
- Backpost reads controller buttons only while one is set in Settings. With none set, the hints name the key, as before.
- Backpost no longer leaves browser folders in the temp folder of Windows. It does not delete the folders that earlier versions left there.
- A program that hangs while it talks to Backpost no longer blocks Show, Open and Quit.
- The log names a failed update download, and a setting in `config.yaml` that Backpost does not know.
- A backup to a network folder works, and so does the copy before a database upgrade there.
- A report that changes or that another program holds open no longer stops a backup.
- Backpost writes its nightly backup task again only when the task differs.
- Two Windows users on one PC each have their own nightly backup task. Before, both tasks had one name.
- Two PCs that share one backup folder each keep their own copies, and none deletes a marked copy of the other. The Restore page marks the copies of another PC or data folder. Copies from earlier versions have no mark, so the two PCs can still remove each other's old copies. Copies of another PC no longer turn the nightly backup on after a new install.
- Backup cleanup also keeps an older copy that holds more Journal entries than the new one. After a new install your matches came back from the replays, and cleanup then deleted the last copy with your Journal.
- A new backup folder no longer turns the nightly backup off. It could after a new install.
- While another program holds `config.yaml` open, the copy before a database upgrade stays on your PC. It could go to the backup folder, also with backup off.
- The diagnostics zip takes out the player names and the folders you set in `config.yaml`, also when that file has a typo. PRIVACY.md lists what can stay, such as a name of 1 or 2 letters in the logs.
- A diagnostics zip made in the evening holds the log of that evening. In the Americas it was left out.
- When a check on the Setup page breaks, the log now holds the error.
- A late answer no longer replaces a newer one: the latest match, the session list, the picked rank and a saved setting stay right.
- **Previous session** and **Next session** no longer show the numbers of the session before while the next one loads.
- An older match without its replay opens from Session. One match without a date no longer stops its page of Matches.
- Left and Right step through the matches while the next match loads.
- The list of matches no longer jumps when new matches come. Under a filter, a session shows the times of the matches that you see.
- The clocks of the goals keep their place when you change the width of the window. The goals of a match without a replay have their team colour.
- **Stats per match** keeps its place when a match arrives.
- On Session, a match that Backpost does not count, such as a Casual match, has no number. It moved the numbers of the matches after it.
- **Download now** no longer reports a failure after one slow answer. The replay count is right at once after a download.
- An older match in the newest sessions no longer keeps "Replay coming" after its replay was read.
- **Open latest match** in the tray always opens the window, also when there is no match yet.
- **Reset app position** works with a minimized or a maximized window. In a match it opens nothing, and the window comes back at its new place.
- Backpost opens maximized when you closed it maximized.
- After a minimize the window comes back at the size it had. It grew by the height of a title bar each time.
- Settings no longer shows an old note, such as "Up to date" from an earlier visit.
- Settings stays still when **Saved** appears and when it disappears. Before, the lower cards could jump down when **Saved** went away after 4 seconds.
- Settings stays still when the 12-second note about earlier backup copies appears and when it disappears.
- At a high Display size, the tabs no longer cover Settings and the window buttons.
- On a narrow Home page, the text of a stat tile on the latest match card no longer runs into the next tile.
- On a narrow match page, the text of a stat highlight tile no longer runs into the next tile.
- Settings waits as long as the engine for the controller button that you record. It stopped 2 seconds early.
- When you record a shortcut, **Cancel** and Esc end it, and it ends when you leave Settings. The keys of the number pad and of other keyboard layouts work. A mouse button works for the whole time of the recording.
- In a narrow window, Shortcuts shows each full name and both buttons.
- The pregame overlay ends when Rocket League closes in a match, and the overlay opens on the screen of the game.
- **Close** on the report works also when Windows did not give the report the focus.
- On a 16:10 screen, the pregame overlay and the Journal notice have the same margin as the pill.
- On a controller, the hints of the overlay no longer change between the button and the key.
- In a contrast theme of Windows, the switches and the chosen options are easy to tell apart.
- A fault in the window shows a message with **Restart**. It left an empty window.
- With the keyboard, the focus stays where you were after a page change, a saved setting or shortcut and a session step. It moves to the new view at each step of **Restore a backup**.
- With the keyboard, the focus stays on Matches when its first load brings no match. It went back to the top of the window.
- In Settings, the sample report in the preview of **In-game overlay** ends with a complete row.
- A screen reader hears each match row as a button, the last results in order, the status with its subject, the whole name of a short stat, and the date of its copy on each **Restore** button.
- On Session, the line above the stats table names the number of stats that the table shows. It always said 10.
- When **Last session** or **Recent matches** on Home cannot be drawn, its place says so, with **Try again**. The place was empty.
- Session says why more replays can wait than the session has matches.
- While a full list of replays downloads, Session says to stay in the menu.
- Backpost opens when you start it while the old one closes.
- On the match page, the empty **Your usual** column and its note stay hidden until you have 10 earlier matches in that playlist.
- On Progress in 1v1, **Comparison to peers** hides the empty target rank column and **Change target**.
- On Session, when more than 20 replays wait and the count may be low, the note says that at least that many replays are lost.
- Session and Progress round a rank median and target rank with the same rule, so one rank number reads the same on both pages.
- On Session, **Stats per match** leaves out the empty **Usual** column until you have 10 earlier matches in that mode.

### Documentation
- Rewrote the README, the website and PRIVACY.md for 0.3.0: new pictures (including **Replays in Session**, **Restore a backup**, and the updated Settings and pregame overlay), manual backup recovery steps that keep your current database files in `old-data` and delete none, and updated descriptions of privacy, backups, replay counts and session MMR.

### For developers
- `requirements.txt` pins every package that ships, also those that `pywebview` and `pystray` bring. `tools/build_release.py` refuses a build when an installed package, the notices or `vpk` has another version.
- The release checks build the UI before the fast tests, and a refusal names the failed tests.
- CONTRIBUTING.md names the Node.js versions that the UI build needs, and says how a merged pull request stays in the next release.
- `packaging/backpost.spec` builds with `append_pkg=False` (sidecar `.pkg` archives), fixed `SOURCE_DATE_EPOCH`, and the fixed `0.2.7` version resource recorded in `packaging/start_files.json`; `tools/build_release.py` checks the real version in `build_info.json` and refuses any build or package whose start-file SHA-256 values differ from `packaging/start_files.json`.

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
