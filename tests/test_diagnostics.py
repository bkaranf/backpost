"""The Copy diagnostics zip (backpost/diagnostics.py, Api.copy_diagnostics) and the engine log's 20 MB day cap
(app_engine.Supervisor._log). Every folder a test writes is a tmp folder (one test reads the real Downloads known
folder); every id and name here is made up."""
import ctypes
import datetime as dt
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app_engine, brand, diagnostics, paths
from helpers_clipboard import OWN_CLIPBOARD

EPIC = "0123456789abcdef0123456789abcdef"  # made up
EPIC2 = "deadbeefdeadbeefdeadbeefdeadbeef"  # made up
STEAM = "76561190000000042"  # made up, 17 digits
USER = "Testuser"
NOW = dt.datetime(2026, 11, 25, 18, 42, 0)
ALLOWED = re.compile(r"^(engine-\d{8}\.txt|crash-[\w.-]+\.txt|build_info\.json|config\.yaml|checks\.txt|system\.txt|manifest\.txt)$")


@pytest.fixture(autouse=True)
def _scratch_pc(tmp_path, monkeypatch):
    """Windows names the real Documents folder whatever USERPROFILE says, and a made-up demos_dir can exist on this PC:
    no test here reads this PC's own replays or its Rocket League install."""
    from backpost import app, paths, roster
    newest = roster.newest_replay
    monkeypatch.setattr(roster, "newest_replay", lambda folder, strict=False: (
        newest(folder, strict) if Path(folder).is_relative_to(tmp_path) else None))
    monkeypatch.setattr(paths, "documents_dir", lambda: tmp_path / "no-documents")
    monkeypatch.setattr(app, "EPIC_MANIFESTS", tmp_path / "no-manifests")
    monkeypatch.setattr(app, "EPIC_INSTALLS", tmp_path / "no-installs.jsonl")
    monkeypatch.setattr(app, "RL_DEFAULT_ROOTS", (tmp_path / "no-install",))


@pytest.fixture
def folders(tmp_path, monkeypatch):
    home = tmp_path / "Users" / USER
    for var, value in (("LOCALAPPDATA", tmp_path / "local"), ("USERPROFILE", home), ("HOME", home)):
        monkeypatch.setenv(var, str(value))
    state, data = tmp_path / "state", tmp_path / "data"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    log = (f"2026-11-25T10:00:00Z live: player Epic|{EPIC}|0 scored\n"
           f"2026-11-25T10:00:01Z app: ids Epic:{EPIC} Steam:{STEAM} Steam|{STEAM}|0 bare {EPIC2} {STEAM}\n"
           f"2026-11-25T10:00:02Z replay folder C:\\Users\\{USER}\\Documents\\My Games and json C:\\\\Users\\\\{USER.lower()}\\\\x\n"
           f"2026-11-25T10:00:03Z app: signed in as {USER} on this PC; player BackpostPlayer saved\n")
    (data / "logs" / "engine-20261125.txt").write_text(log, encoding="utf-8")
    (data / "logs" / "engine-20261124.txt").write_text(f"old day {EPIC}\n", encoding="utf-8")
    (data / "logs" / "engine-20261001.txt").write_text("too old\n", encoding="utf-8")  # outside the 7 days
    (data / "logs" / "engine-20261125.txt.1").write_text("not a day file\n", encoding="utf-8")
    (state / "logs" / "crash-Backpost.txt").write_text(
        f"2026-11-25 10:00:00 start exe {home}\\AppData\\Local\\BackpostApp\\current\\Backpost.exe pid 1\n"
        f"Fatal Python error: Segmentation fault\nid {EPIC}\n", encoding="utf-8")
    (data / "config.yaml").write_text(f"player_ids:\n  - Epic:{EPIC}\n  - Steam:{STEAM}\n"
                                      "ballchasing_token: SECRETTOKENVALUE123\noverlay: true\n", encoding="utf-8")
    for name in (brand.DB_NAME, brand.DB_NAME + "-wal", "x.replay"):
        (data / name).write_bytes(b"data " + EPIC.encode())
    for name in ("epic.tokens", "app.key", "settings.json", "hotkeys.json"):
        (state / name).write_text(f"secret {EPIC}", encoding="utf-8")
    info = tmp_path / "build_info.json"
    info.write_text('{"version": "0.1.99", "sha": "abc1234"}', encoding="utf-8")
    return SimpleNamespace(state=state, data=data, home=home, info=info, dest=tmp_path / "Downloads")


def _built(f, now=NOW, **kw):
    return diagnostics.build(f.dest, now, state_dir=f.state, data_dir=f.data, user_name=USER, home=f.home,
                             checks=f"Replay folder: ok: C:\\Users\\{USER}\\Documents\n", build_info=f.info, **kw)


def _build(f, now=NOW, **kw):
    return _built(f, now, **kw).path


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name).decode("utf-8") for name in zf.namelist()}


def test_the_zip_holds_only_the_allowed_files_with_no_id_user_or_secret(folders):
    path = _build(folders)
    assert path.parent == folders.dest and path.name == "Backpost-diagnostics-20261125-184200.zip"
    members = _members(path)
    assert sorted(members) == ["build_info.json", "checks.txt", "config.yaml", "crash-Backpost.txt",
                               "engine-20261124.txt", "engine-20261125.txt", "manifest.txt", "system.txt"], sorted(members)
    assert all(ALLOWED.match(name) for name in members)
    for name, text in members.items():
        for secret in (EPIC, EPIC2, STEAM, "SECRETTOKENVALUE123", "ballchasing_token"):
            assert secret.lower() not in text.lower(), (name, secret)
        assert not re.search(rf"(?<!\w){USER}(?!\w)", text, flags=re.I), (name, text)
        assert "Users\\" not in text and "Users\\\\" not in text, (name, text)
    log = members["engine-20261125.txt"]
    assert "Epic|<id-1>|0 scored" in log and "Epic:<id-1>" in log and "Steam:<id-2>" in log and "Steam|<id-2>|0" in log
    assert "bare <id-3> <id-2>" in log
    assert "replay folder <user>\\Documents" in log and "signed in as <user> on this PC" in log
    assert "player BackpostPlayer saved" in log  # a name the database does not hold stays
    assert "Fatal Python error" in members["crash-Backpost.txt"] and "<user>\\AppData" in members["crash-Backpost.txt"]
    assert "overlay: true" in members["config.yaml"] and "Epic:<id-1>" in members["config.yaml"]
    assert "0.1.99" in members["build_info.json"] and "Replay folder: ok: <user>\\Documents" in members["checks.txt"]


def _names_db(path, rows):
    import sqlite3
    path.unlink(missing_ok=True)  # the fixture's made-up junk file
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE stat_values (game_id INTEGER, player_name TEXT)")
    con.execute("CREATE TABLE live_goals (scorer_name TEXT, assister_name TEXT)")  # no last_touch_name: skipped
    con.executemany("INSERT INTO stat_values VALUES (1, ?)", [(r,) for r in rows])
    con.execute("INSERT INTO live_goals VALUES ('Mate One', NULL)")
    con.commit()
    con.close()


def test_player_display_names_become_stable_placeholders(folders):
    """The zip carries no display name of any player in the database; each name gets one "Player N" in
    every member, so the logs stay readable. A short name or a tag word is left alone."""
    _names_db(folders.data / brand.DB_NAME, ["Player One", "Mate", "Jo", "Epic", None, "BackpostPlayer"])
    with open(folders.data / "logs" / "engine-20261125.txt", "a", encoding="utf-8") as fh:
        fh.write("2026-11-25T10:00:04Z live: goal Mate One assist Player One; Mate saved; Mateo and Jo OK\n")
    (folders.state / "logs" / "crash-Backpost.txt").write_text("last scorer Mate One\n", encoding="utf-8")
    members = _members(_build(folders, names=["Extra Name"]))
    for name, text in members.items():
        for secret in ("Player One", "Mate One", "BackpostPlayer"):
            assert secret not in text, (name, secret, text)
    log = members["engine-20261125.txt"]
    # longest first: "Mate One" is one name, not "Mate" + " One"
    mate_one = re.search(r"live: goal (Player \d+) assist (Player \d+); (Player \d+) saved; Mateo and Jo OK", log)
    assert mate_one, log
    assert len({mate_one.group(1), mate_one.group(2), mate_one.group(3)}) == 3, log
    assert f"last scorer {mate_one.group(1)}" in members["crash-Backpost.txt"]  # the same name, the same tag
    assert re.search(r"player Player \d+ saved", log) and "Epic|<id-1>|0" in log
    manifest = members["manifest.txt"]
    assert re.search(r"player display names: 4 distinct, [5-9] replaced", manifest), manifest
    assert "player display names: kept" not in manifest


def test_names_come_from_the_database_read_only_and_a_missing_one_is_noted(folders):
    db_file = folders.data / brand.DB_NAME
    _names_db(db_file, ["Mate One"])
    before = db_file.read_bytes()
    names, note = diagnostics.player_names(db_file)
    assert names == ["Mate One"] and note == ""
    assert db_file.read_bytes() == before and not (folders.data / (brand.DB_NAME + "-journal")).exists()
    assert diagnostics.player_names(folders.data / "none.db") == ([], "no database at none.db")
    manifest = _members(_build(folders, db_path=folders.data / "none.db"))["manifest.txt"]
    assert "display names: no database at none.db" in manifest, manifest


def test_pre_first_match_redacts_configured_and_local_player_names_without_db(folders):
    """Before backpost.db exists, configured player_name in config.yaml and caller-passed names are still redacted
    in engine logs and checks.txt."""
    missing_db = folders.data / "no-matches-yet.db"
    assert not missing_db.exists()
    (folders.data / "config.yaml").write_text(
        f"player_ids:\n  - Epic:{EPIC}\nplayer_name: AlphaPilot\nplayer_aliases:\n  - BravoWing\noverlay: true\n",
        encoding="utf-8",
    )
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z live: AlphaPilot queued with BravoWing and CallerMate\n",
        encoding="utf-8",
    )
    path = diagnostics.build(
        folders.dest, NOW, state_dir=folders.state, data_dir=folders.data, user_name=USER, home=folders.home,
        checks="Account: ok: AlphaPilot (CallerMate)\n", build_info=folders.info, db_path=missing_db,
        names=["CallerMate"],
    ).path
    members = _members(path)
    for secret in ("AlphaPilot", "BravoWing", "CallerMate"):
        assert secret not in members["engine-20261125.txt"], (secret, members["engine-20261125.txt"])
        assert secret not in members["checks.txt"], (secret, members["checks.txt"])
    assert "display names: no database at no-matches-yet.db" in members["manifest.txt"]
    assert "player display names: 3 distinct" in members["manifest.txt"]


def test_an_unreadable_database_still_gives_the_zip_and_says_so(folders):
    """A broken database is when the zip matters most: it still goes out, the manifest says the names stay."""
    path, names_left = _built(folders)  # the fixture's database is junk bytes
    members = _members(path)
    manifest = members["manifest.txt"]
    assert f"display names: not read from {brand.DB_NAME} (DatabaseError" in manifest, manifest
    assert "player display names: 0 distinct, 0 replaced" in manifest
    assert names_left is True
    assert f"some player names can still be in this zip, not read: {brand.DB_NAME}" in manifest, manifest


def test_the_same_id_gets_the_same_tag_in_every_file(folders):
    members = _members(_build(folders))
    assert "old day <id-1>" in members["engine-20261124.txt"]
    assert "id <id-1>" in members["crash-Backpost.txt"] and "Epic:<id-1>" in members["engine-20261125.txt"]


def test_the_manifest_lists_the_files_and_the_redaction_counts(folders):
    manifest = _members(_build(folders))["manifest.txt"]
    for name in ("engine-20261125.txt", "crash-Backpost.txt", "config.yaml", "checks.txt", "build_info.json"):
        assert re.search(rf"^  {re.escape(name)}  \d+ bytes$", manifest, flags=re.M), (name, manifest)
    assert "account ids: 3 distinct" in manifest
    m = re.search(r"user name, user folders and paths: (\d+) replaced", manifest)
    assert m and int(m.group(1)) >= 5, manifest
    assert "secrets: 0 replaced" in manifest


def test_secret_shapes_are_redacted_across_members_while_ids_and_ordinary_lines_stay(folders):
    """Every token/key shape becomes <secret> across engine logs, crash logs and checks.txt; ordinary lines,
    empty values and 32-char hex account ids keep their behaviour; manifest.txt reports the exact count."""
    # Constructed in parts so the public-copy secrets scanner never flags the test fixtures.
    bearer_val = "tok_" + "fakeBearerVal99"
    basic_val = "dXNl" + "cm5hbWU6cGFzcw=="
    jwt_val = "eyJhbGciOiJGQUtFIn0." + "eyJzdWIiOiIxMjM0NSJ9." + "ZmFrZXNpZ25hdHVyZTk5"
    gh_tokens = [
        "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
        "gho_" + "b1C2d3E4f5G6h7I8j9K0l1M2n3O4p5Q6r7S8",
        "ghu_" + "c1D2e3F4g5H6i7J8k9L0m1N2o3P4q5R6s7T8",
        "ghs_" + "d1E2f3G4h5I6j7K8l9M0n1O2p3Q4r5S6t7U8",
        "ghr_" + "e1F2g3H4i5J6k7L8m9N0o1P2q3R4s5T6u7V8",
        "github_pat_" + "11FAKEPART00_" + "x" * 30,
    ]
    aws_akia = "AKIA" + "IOSFODNN7EXAMPLE"
    aws_asia = "ASIA" + "1234567890ABCDEF"
    pem_body = "MIIEFAKEKEYBODYLINE111111111111"
    pem = "-----" + "BEGIN RSA PRIVATE KEY-----\n" + pem_body + "\n-----END RSA PRIVATE KEY-----"
    kv_vals = [
        "val_tok_1", "val_sec_2", "val_pwd_3", "val_pswd_4", "val_apikey_5",
        "val_apikey2_6", "val_acc_7", "val_ref_8", "val_cli_9", "val_auth_10",
    ]

    engine_lines = [
        f"auth header Authorization: Bearer {bearer_val}",
        f"auth header Basic {basic_val}",
        f"jwt payload {jwt_val} done",
        "gh " + " ".join(gh_tokens),
        f"aws {aws_akia} and {aws_asia}",
        f"kv1 token={kv_vals[0]} secret: {kv_vals[1]} \"password\": \"{kv_vals[2]}\" passwd={kv_vals[3]}",
        f"kv2 API_KEY: {kv_vals[4]} apikey={kv_vals[5]} \"access_token\": \"{kv_vals[6]}\"",
        f"kv3 refresh_token={kv_vals[7]} client_secret: {kv_vals[8]}",
        "ordinary token refresh ok",
        "ordinary password field empty",
        'empty {"token": ""} and grant_type=refresh_token',
        f"account bare {EPIC}",
    ]
    (folders.data / "logs" / "engine-20261125.txt").write_text("\n".join(engine_lines) + "\n", encoding="utf-8")
    (folders.state / "logs" / "crash-Backpost.txt").write_text(f"dump\n{pem}\nend\n", encoding="utf-8")
    checks_text = f"HTTP check: Authorization: {kv_vals[9]}\n"

    members = _members(diagnostics.build(
        folders.dest, NOW, state_dir=folders.state, data_dir=folders.data, user_name=USER, home=folders.home,
        checks=checks_text, build_info=folders.info,
    ).path)
    planted = [bearer_val, basic_val, jwt_val, *gh_tokens, aws_akia, aws_asia, pem_body, *kv_vals]
    for name, text in members.items():
        for val in planted:
            assert val not in text, (name, val, text)

    log = members["engine-20261125.txt"]
    assert "Authorization: Bearer <secret>" in log
    assert "auth header Basic <secret>" in log
    assert "jwt payload <secret> done" in log
    assert "gh <secret> <secret> <secret> <secret> <secret> <secret>" in log
    assert "aws <secret> and <secret>" in log
    assert 'kv1 token=<secret> secret: <secret> "password": "<secret>" passwd=<secret>' in log
    assert 'kv2 API_KEY: <secret> apikey=<secret> "access_token": "<secret>"' in log
    assert "kv3 refresh_token=<secret> client_secret: <secret>" in log
    assert "ordinary token refresh ok" in log
    assert "ordinary password field empty" in log
    assert 'empty {"token": ""} and grant_type=refresh_token' in log
    assert "account bare <id-1>" in log
    assert members["crash-Backpost.txt"].splitlines() == ["dump", "<secret>", "end"]
    assert members["checks.txt"] == "HTTP check: Authorization: <secret>\n"
    # 1 Bearer + 1 Basic + 1 JWT + 6 GitHub + 2 AWS + 1 PEM + 10 KV = 22 secrets
    assert "secrets: 22 replaced" in members["manifest.txt"], members["manifest.txt"]


def test_secret_redaction_edges_auth_schemes_compound_kv_and_ordinary_prose(folders):
    """Edge forms (EOL JWT, quoted tokens, Bearer+comma, uppercase/JSON-with-spaces KV, multiline PEM,
    short Bearer/Basic and Token auth headers, compound KV) leave no secret; ordinary prose (including
    'secret santa', 'Basic settings', version and 40-hex git hash) and cross-member <id-1> tags stay."""
    jwt_eol = "eyJhbGciOiJGQUtFIn0." + "eyJzdWIiOiJlZGdlIn0." + "ZmFrZXNpZ25hdHVyZTEy"
    jwt_pad = "eyJhbGciOiJGQUtFIn0." + "eyJzdWIiOiJwYWQifQ." + "ZmFrZXNpZ25hdHVyZQ=="
    gh_q = "ghp_" + "q1W2e3R4t5Y6u7I8o9P0a1S2d3F4g5H6j7K8"
    gh_tail = "ghp_" + "z9Y8x7W6v5U4t3S2"
    aws_head = "AKIA" + "IOSFODNN7EXAMPLE"
    bearer_comma = "tok_" + "commaBearer99"
    short_bearer = "ab123"
    short_basic = "YTo="
    auth_tok = "tok_" + "schemeVal99"
    json_acc = "my secret json val"
    json_api = "k_json_99"
    upper_cli = "UPPER_CLI_99"
    pem_lines = [f"MIIEFAKEKEYLINE{i:02d}AAAAAAAAAAAAAAAA" for i in range(1, 6)]
    pem_multi = "-----" + "BEGIN EC PRIVATE KEY-----\r\n" + "\r\n".join(pem_lines) + "\r\n-----END EC PRIVATE KEY-----"
    pgp_body = "FAKEPGPKEYBODYLINE999999999999"
    pgp_block = "-----" + "BEGIN PGP PRIVATE KEY BLOCK-----\n" + pgp_body + "\n-----END PGP PRIVATE KEY BLOCK-----"
    git_sha40 = "a1b2c3d4e5f60123456789abcdef0123456789ab"

    _names_db(folders.data / brand.DB_NAME, ["Mate One"])
    engine_lines = [
        f"jwt eol {jwt_eol}",
        f'quoted "{gh_q}" and "{jwt_pad}"',
        f"header Authorization: Bearer {bearer_comma}, X-Req: 1",
        f"short Authorization: Bearer {short_bearer} and Authorization: Basic {short_basic}",
        f"scheme Authorization: Token {auth_tok}",
        f"compound1 token={aws_head}:secretpart99 compound2 token={gh_tail}-extra99",
        f'compound3 token="prefix {gh_tail} suffix"',
        f'json {{ "access_token" : "{json_acc}" , "api_key" : "{json_api}" }}',
        f"upper CLIENT_SECRET: {upper_cli}",
        "ordinary secret santa",
        "ordinary Basic settings loaded and basic authentication failed",
        f"version 1.2.3-rc1 commit {git_sha40}",
        f"id {EPIC} user {USER} player Mate One",
    ]
    (folders.data / "logs" / "engine-20261125.txt").write_text("\n".join(engine_lines) + "\n", encoding="utf-8")
    (folders.data / "logs" / "engine-20261124.txt").write_text(f"other day {EPIC}\n", encoding="utf-8")
    (folders.state / "logs" / "crash-Backpost.txt").write_text(
        f"crash {EPIC}\n{pem_multi}\nmid\n{pgp_block}\nend\n", encoding="utf-8",
    )
    checks_text = f"Check: jwt {jwt_eol}"  # at EOF with no trailing newline

    members = _members(diagnostics.build(
        folders.dest, NOW, state_dir=folders.state, data_dir=folders.data, user_name=USER, home=folders.home,
        checks=checks_text, build_info=folders.info,
    ).path)
    planted = [
        jwt_eol, jwt_pad, gh_q, gh_tail, aws_head, "secretpart99", "extra99",
        bearer_comma, short_bearer, short_basic, auth_tok, json_acc, json_api, upper_cli,
        *pem_lines, pgp_body,
    ]
    for name, text in members.items():
        for val in planted:
            assert val not in text, (name, val, text)

    log = members["engine-20261125.txt"]
    assert "jwt eol <secret>" in log.splitlines()
    assert 'quoted "<secret>" and "<secret>"' in log
    assert "header Authorization: Bearer <secret>, X-Req: 1" in log
    assert "short Authorization: Bearer <secret> and Authorization: Basic <secret>" in log
    assert "scheme Authorization: Token <secret>" in log
    assert "compound1 token=<secret> compound2 token=<secret>" in log
    assert 'compound3 token="<secret>"' in log
    assert 'json { "access_token" : "<secret>" , "api_key" : "<secret>" }' in log
    assert "upper CLIENT_SECRET: <secret>" in log
    assert "ordinary secret santa" in log
    assert "ordinary Basic settings loaded and basic authentication failed" in log
    assert f"version 1.2.3-rc1 commit {git_sha40}" in log
    assert "id <id-1> user <user> player Player 1" in log
    assert "other day <id-1>" in members["engine-20261124.txt"]
    assert members["crash-Backpost.txt"].splitlines() == ["crash <id-1>", "<secret>", "mid", "<secret>", "end"]
    assert members["checks.txt"] == "Check: jwt <secret>"
    # Engine: 1 jwt + 2 quoted + 1 bearer + 2 short auth + 1 Token auth + 3 compound + 2 json + 1 upper = 13
    # Crash: 2 PEM blocks; Checks: 1 EOF jwt -> 16 secrets total
    assert "secrets: 16 replaced" in members["manifest.txt"], members["manifest.txt"]

    # Idempotency: re-running Redactor on already-redacted text changes nothing and adds 0 secrets
    again = diagnostics.Redactor(USER, folders.home, ["Mate One"])
    assert again.text(log) == log and again.secrets == 0


def test_redactor_stays_linear_on_long_and_unclosed_inputs(tmp_path):
    """1 MB runs of 'a', '=', unclosed quoted KV values and repeated unclosed PEM headers stay well under 1 s each."""
    import time

    red = diagnostics.Redactor(USER, tmp_path / "Users" / USER, ["Mate One"])
    alice = "Alice"
    cases = [
        ("1MB a", "a" * 1_000_000),
        ("1MB =", "=" * 1_000_000),
        ("1MB unclosed quote", 'token="' + "a" * 1_000_000),
        ("5000 unclosed BEGIN", ("-----" + "BEGIN PRIVATE KEY----- ") * 5_000),
        ("1MB OneDrive org", "OneDrive - " + "a" * 1_000_000),
        ("1MB unclosed spaced user", rf"C:\Users\{alice} " + "a" * 1_000_000),
        ("1MB after a known folder", rf"C:\Users\{USER}" + " a" * 500_000),
        ("user name on user name", f"{USER} " * 100_000),
    ]
    for label, sample in cases:
        t0 = time.process_time()
        out = red.text(sample)
        elapsed = time.process_time() - t0
        if label == "1MB OneDrive org":
            assert out == "OneDrive - <org>"
        elif label in ("1MB unclosed spaced user", "1MB after a known folder", "user name on user name"):
            assert out.startswith("<user> ") and USER not in out
        else:
            assert out == sample
        assert elapsed < 1.0, f"{label} took {elapsed:.3f}s CPU"
    assert red.secrets == 0


def test_a_second_zip_in_the_same_second_gets_its_own_name(folders):
    first, second = _build(folders), _build(folders)
    assert first != second and first.is_file() and second.is_file()
    assert not list(folders.dest.glob("*.part"))


def test_api_copy_diagnostics_saves_copies_and_logs_one_line(folders, monkeypatch):
    from backpost import app
    _names_db(folders.data / brand.DB_NAME, ["Mate One"])
    monkeypatch.setenv("USERNAME", USER)
    logged = []
    sup = SimpleNamespace(log_dir=folders.data / "logs", _log=logged.append)
    api = app.Api(sup, folders.data / "reports", folders.data / "config.yaml")
    copied = []
    reply = api._copy_diagnostics(dest=folders.dest, copy=lambda p: copied.append(p))
    assert reply["ok"] is True and reply["text"] == "Saved to Downloads and copied. Attach it to a GitHub bug report."
    assert Path(reply["path"]).is_file() and copied == [Path(reply["path"])]
    assert len(logged) == 1 and logged[0].startswith("app: diagnostics saved: Backpost-diagnostics-")
    members = _members(reply["path"])
    assert "checks.txt" in members and EPIC not in "".join(members.values())
    # the clipboard fails: the zip stays and the line says where it is
    reply = api._copy_diagnostics(dest=folders.dest, copy=lambda p: "powershell exit 1")
    assert reply["ok"] is True and "couldn't be copied" in reply["text"] and Path(reply["path"]).is_file()


def test_api_copy_diagnostics_says_why_in_player_words_when_the_zip_fails(folders, monkeypatch):
    from backpost import app

    def boom(*a, **k):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(diagnostics, "build", boom)
    logged = []
    api = app.Api(SimpleNamespace(log_dir=folders.data / "logs", _log=logged.append), folders.data / "reports",
                  folders.data / "config.yaml")
    reply = api._copy_diagnostics(dest=folders.dest, copy=lambda p: None)
    assert reply == {"ok": False, "path": "", "text": "Couldn't save the diagnostics zip: Windows refused access."}
    assert len(logged) == 1 and "diagnostics zip failed" in logged[0]


def test_the_page_cannot_name_a_folder_or_a_data_root(folders, monkeypatch):
    """pywebview puts every Api method whose name does not start with "_" on the page's bridge. None of them
    takes a destination folder or a data root from the page: copy_diagnostics takes no argument (Downloads, as
    always), and the root rebind is not on the bridge."""
    import inspect
    from backpost import app
    exposed = {name: getattr(app.Api, name) for name in dir(app.Api)
               if not name.startswith("_") and callable(getattr(app.Api, name))}
    assert "rebind_root" not in exposed, "the page can point the app at any folder"
    assert list(inspect.signature(exposed["copy_diagnostics"]).parameters) == ["self"], \
        "the page can pass the diagnostics zip's folder"
    seen = {}
    _names_db(folders.data / brand.DB_NAME, ["Mate One"])
    monkeypatch.setattr(diagnostics, "downloads_dir", lambda: folders.dest)
    monkeypatch.setattr(diagnostics, "copy_file_to_clipboard", lambda p: seen.setdefault("copied", p) and None)
    api = app.Api(SimpleNamespace(log_dir=folders.data / "logs", _log=lambda line: None), folders.data / "reports",
                  folders.data / "config.yaml")
    reply = api.copy_diagnostics()
    assert reply["ok"] is True and Path(reply["path"]).parent == folders.dest and seen["copied"] == Path(reply["path"])


def test_copy_diagnostics_button_zip_redacts_all_four_planted_values(tmp_path, monkeypatch):
    """Settings' Copy diagnostics button (`Api.copy_diagnostics`) writes a real zip with all four planted made-up
    values removed: player name (from DB + logs), Epic account id, Windows home path/user name, and config token."""
    from backpost import app, frozen
    user = "FakeOwner"
    player = "MadeUpPilot"
    token = "FAKE_TOKEN_VALUE_123"
    home = tmp_path / "Users" / user
    state, data, dest = tmp_path / "state", tmp_path / "data", tmp_path / "Downloads"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    _names_db(data / brand.DB_NAME, [player])
    today = dt.date.today().strftime("%Y%m%d")
    (data / "logs" / f"engine-{today}.txt").write_text(
        f"2026-12-09T10:00:00Z live: {player} Epic:{EPIC} C:\\Users\\{user}\\Documents\\Replays\n",
        encoding="utf-8",
    )
    (state / "logs" / "crash-Backpost.txt").write_text(
        f"crash in {home}\\AppData\\Local\\BackpostApp for {player} ({EPIC})\n",
        encoding="utf-8",
    )
    (data / "config.yaml").write_text(
        f"player_ids:\n  - Epic:{EPIC}\nballchasing_token: {token}\n"
        f"demos_dir: C:\\Users\\{user}\\Documents\\Replays\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("USERNAME", user)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(frozen, "state_dir", lambda: state)
    monkeypatch.setattr(diagnostics, "downloads_dir", lambda: dest)
    monkeypatch.setattr(diagnostics, "copy_file_to_clipboard", lambda p: None)

    api = app.Api(SimpleNamespace(log_dir=data / "logs", _log=lambda line: None), data / "reports",
                  data / "config.yaml")
    reply = api.copy_diagnostics()
    assert reply["ok"] is True
    zip_path = Path(reply["path"])
    assert zip_path.is_file() and zip_path.parent == dest
    members = _members(zip_path)
    assert f"engine-{today}.txt" in members and "config.yaml" in members and "crash-Backpost.txt" in members
    for name, text in members.items():
        for planted in (player, EPIC, user, token, "ballchasing_token"):
            assert planted.lower() not in text.lower(), (name, planted)
        assert "Users\\" not in text and "Users\\\\" not in text, (name, text)
    assert "Player 1" in members[f"engine-{today}.txt"]
    assert "Epic:<id-1>" in members["config.yaml"]
    assert "<user>\\Documents\\Replays" in members["config.yaml"]


def test_copy_diagnostics_does_not_call_state_changing_roster_or_modify_config(tmp_path, monkeypatch):
    """Copying diagnostics reads display names read-only without calling Api.roster or _take_signed_in, so an
    unpicked config.yaml stays unchanged, no watcher restart or token migration runs, and signed-in plus live
    roster names are still redacted."""
    from backpost import app, db, epic, frozen, roster, secrets as token_store

    user = "FakeOwner"
    home = tmp_path / "Users" / user
    state, data, dest = tmp_path / "state", tmp_path / "data", tmp_path / "Downloads"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    con = db.connect(data / brand.DB_NAME)
    try:
        con.execute(
            "INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) VALUES (?, ?, ?, ?, ?)",
            ("MK001", 1000.0, f"Epic:{EPIC2}", "SquadPartner", 0),
        )
        con.commit()
    finally:
        con.close()
    cfg_path = data / "config.yaml"
    cfg_path.write_text("player_ids: []\noverlay: true\n", encoding="utf-8")
    cfg_before = cfg_path.read_bytes()
    today = dt.date.today().strftime("%Y%m%d")
    (data / "logs" / f"engine-{today}.txt").write_text(
        "2026-12-09T10:00:00Z live: QuietPilot queued with SquadPartner; Epic account checked\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("USERNAME", user)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(frozen, "state_dir", lambda: state)
    monkeypatch.setattr(epic, "account", lambda: {"account_id": EPIC, "display_name": "QuietPilot"})

    forbidden_calls: list[str] = []

    def forbid(name):
        def _fail(*a, **k):
            forbidden_calls.append(name)
            raise AssertionError(f"copy_diagnostics must not call {name}")
        return _fail

    monkeypatch.setattr(app.Api, "roster", forbid("roster"))
    monkeypatch.setattr(app.Api, "_take_signed_in", forbid("_take_signed_in"))
    monkeypatch.setattr(app.Api, "_restart_when_free", forbid("_restart_when_free"))
    monkeypatch.setattr(app.Api, "run_checks", forbid("run_checks"))
    monkeypatch.setattr(token_store, "migrate", forbid("token_store.migrate"))

    api = app.Api(SimpleNamespace(log_dir=data / "logs", _log=lambda line: None), data / "reports", cfg_path)
    reply = api._copy_diagnostics(dest=dest, copy=lambda p: None)
    assert reply["ok"] is True
    assert forbidden_calls == []
    assert cfg_path.read_bytes() == cfg_before
    members = _members(reply["path"])
    for member_name, text in members.items():
        assert "QuietPilot" not in text, (member_name, text)
        assert "SquadPartner" not in text, (member_name, text)
    assert "Epic account checked" in members[f"engine-{today}.txt"]

    # Blank Epic display_name must not turn the fallback phrase "Epic account" into a Player N placeholder.
    monkeypatch.setattr(epic, "account", lambda: {"account_id": EPIC, "display_name": ""})
    reply_blank = api._copy_diagnostics(dest=dest, copy=lambda p: None)
    assert reply_blank["ok"] is True
    assert forbidden_calls == []
    assert "Epic account checked" in _members(reply_blank["path"])[f"engine-{today}.txt"]

    # If the replay read raises, the Epic display name is still redacted and the zip still builds, but the player
    # hears that names can be left and the zip stays off the clipboard.
    monkeypatch.setattr(epic, "account", lambda: {"account_id": EPIC, "display_name": "QuietPilot"})
    monkeypatch.setattr(roster, "replay_players",
                        lambda folder, strict: (_ for _ in ()).throw(PermissionError("locked")))
    copied = []
    reply_locked = api._copy_diagnostics(dest=dest, copy=copied.append)
    assert reply_locked["ok"] is False and reply_locked["text"] == diagnostics.NAMES_LEFT_TEXT and copied == []
    assert forbidden_calls == []
    locked = _members(reply_locked["path"])
    assert "QuietPilot" not in locked[f"engine-{today}.txt"]
    assert "not read: the newest replay" in locked["manifest.txt"], locked["manifest.txt"]


def test_redactor_hides_onedrive_org_folders_across_separators_and_stays_idempotent(folders):
    """OneDrive - <Org> folders hide the organization name across backslash, JSON-escaped, forward-slash,
    quoted, and non-C paths (even when the org shares a word with the username), while personal OneDrive and
    ordinary prose stay intact."""
    smith = "Smith"
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        f"2026-11-25T10:00:00Z sync C:\\Users\\{smith}\\OneDrive - Smith Consulting\\Documents\\My Games\n"
        f'2026-11-25T10:00:01Z json "C:\\\\Users\\\\{USER}\\\\OneDrive - Contoso, Inc. (US)\\\\BackpostBackup"\n'
        f"2026-11-25T10:00:02Z posix C:/Users/{USER}/OneDrive - Northwind Traders/Documents\n"
        f'2026-11-25T10:00:03Z end "C:\\\\Users\\\\{USER}\\\\OneDrive - Alpine Labs"\n'
        "2026-11-25T10:00:04Z drive D:\\OneDrive - Redwood Studio\\Backpost\n"
        f"2026-11-25T10:00:05Z personal C:\\Users\\{USER}\\OneDrive\\BackpostBackup\n"
        "2026-11-25T10:00:06Z prose OneDrive is not on this PC.\n",
        encoding="utf-8",
    )
    (folders.data / "config.yaml").write_text(
        f"player_ids: []\nbackup_dir: C:\\Users\\{USER}\\OneDrive - Contoso Corp\\BackpostBackup\n",
        encoding="utf-8",
    )
    path = diagnostics.build(
        folders.dest, NOW, state_dir=folders.state, data_dir=folders.data, user_name=smith, home=folders.home,
        checks=f"Backup: ok: C:\\Users\\{smith}\\OneDrive - Smith Consulting\\BackpostBackup\n",
        build_info=folders.info,
    ).path
    members = _members(path)
    for member_name, text in members.items():
        for org in ("Smith Consulting", "Consulting", "Contoso", "Northwind", "Alpine Labs", "Redwood Studio"):
            assert org not in text, (member_name, org, text)
    log = members["engine-20261125.txt"]
    assert "sync <user>\\OneDrive - <org>\\Documents\\My Games" in log
    assert 'json "<user>\\\\OneDrive - <org>\\\\BackpostBackup"' in log
    assert "posix <user>/OneDrive - <org>/Documents" in log
    assert 'end "<user>\\\\OneDrive - <org>"' in log
    # a OneDrive folder outside the user folder is one that the player chose, so the whole path goes
    assert "2026-11-25T10:00:04Z drive <path>" in log.splitlines()
    assert "personal <user>\\OneDrive\\BackpostBackup" in log
    assert "prose OneDrive is not on this PC." in log
    assert "backup_dir: <user>\\OneDrive - <org>\\BackpostBackup" in members["config.yaml"]
    assert "Backup: ok: <user>\\OneDrive - <org>\\BackpostBackup" in members["checks.txt"]

    again = diagnostics.Redactor(smith, folders.home)
    assert again.text(log) == log and again.users == 0


def test_redactor_hides_user_folders_with_spaces_for_active_and_other_users(tmp_path):
    """Windows user folders with spaces lose every word of the user name for both the active profile (even when
    USERNAME differs from the profile folder) and other user profiles across backslash, JSON, slash, and quoted forms."""
    jane, alex, mary, sam, chris, patrik = (
        "Jane Doe", "Alex Morgan", "Mary Jane Watson", "Sam Taylor", "Chris Lee", "Patrik",
    )
    home = tmp_path / "Users" / jane
    state, data, dest = tmp_path / "state", tmp_path / "data", tmp_path / "Downloads"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    (data / "config.yaml").write_text(
        f"player_ids: []\ndemos_dir: C:\\Users\\{jane}\\Documents\\My Games\\Rocket League\\TAGame\\DemosEpic\n",
        encoding="utf-8",
    )
    (data / "logs" / "engine-20261125.txt").write_text(
        f"2026-11-25T10:00:00Z active C:\\Users\\{jane}\\Documents\\Replays and C:\\\\Users\\\\{jane}\\\\AppData\\\\Local\n"
        f"2026-11-25T10:00:01Z posix C:/Users/{jane}/OneDrive - Contoso Corp/BackpostBackup\n"
        f"2026-11-25T10:00:02Z who signed in as {jane} (jdoe)\n"
        f"2026-11-25T10:00:03Z other C:\\Users\\{alex}\\Documents\\Replays and C:\\Users\\{mary}\\AppData\n"
        f'2026-11-25T10:00:04Z json {{"home": "C:\\\\Users\\\\{sam}", "slash": "C:/Users/{chris}/Documents"}}\n'
        f"2026-11-25T10:00:05Z single C:\\Users\\{patrik} saved cleanly\n",
        encoding="utf-8",
    )
    path = diagnostics.build(
        dest, NOW, state_dir=state, data_dir=data, user_name="jdoe", home=home,
        checks=f"Folder: C:\\Users\\{alex}\\Documents\\Replays\n",
        build_info=tmp_path / "missing-build-info.json",
    ).path
    members = _members(path)
    leaked_words = ("Jane", "Doe", "jdoe", "Alex", "Morgan", "Mary", "Watson", "Sam", "Taylor",
                    "Chris", "Lee", "Patrik", "Contoso")
    for member_name, text in members.items():
        for word in leaked_words:
            assert not re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, flags=re.I), (member_name, word, text)
    log = members["engine-20261125.txt"]
    assert "active <user>\\Documents\\Replays and <user>\\\\AppData\\\\Local" in log
    assert "posix <user>/OneDrive - <org>/BackpostBackup" in log
    assert "who signed in as <user> (<user>)" in log
    assert "other <user>\\Documents\\Replays and <user>\\AppData" in log
    assert 'json {"home": "<user>", "slash": "<user>/Documents"}' in log
    assert "single <user> saved cleanly" in log
    assert "demos_dir: <user>\\Documents\\My Games\\Rocket League\\TAGame\\DemosEpic" in members["config.yaml"]

    again = diagnostics.Redactor("jdoe", home)
    assert again.text(log) == log and again.users == 0


def test_redactor_hides_custom_path_roots_while_keeping_standard_user_subfolders(tmp_path, monkeypatch):
    """Custom path roots from config.yaml, caller arguments, and Api._copy_diagnostics (data_dir, demos_dir,
    backup_dir, missing_root, UNC roots) become <path>, while bare drives, relative words, and standard
    C:\\Users\\<user>\\Documents paths stay readable."""
    from backpost import app, frozen

    user = "Testuser"
    home = tmp_path / "Users" / user
    state, data, dest = tmp_path / "state", tmp_path / "data", tmp_path / "Downloads"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    (data / "config.yaml").write_text(
        "player_ids: []\n"
        "data_dir: D:\\StudioWork\\BackpostData\n"
        "demos_dir: E:\\Archive\\My Team\\DemosEpic\n"
        "backup_dir: F:\\WorkBackups\\BackpostBackup\n",
        encoding="utf-8",
    )
    today = dt.date.today().strftime("%Y%m%d")
    (data / "logs" / f"engine-{today}.txt").write_text(
        "2026-12-09T10:00:00Z db D:\\StudioWork\\BackpostData\\backpost.db and d:/studiowork/backpostdata/logs\n"
        '2026-12-09T10:00:01Z replays "E:\\\\Archive\\\\My Team\\\\DemosEpic\\\\m1.replay"\n'
        "2026-12-09T10:00:02Z backup F:\\WorkBackups\\BackpostBackup\\2026-12-09\n"
        "2026-12-09T10:00:03Z unc \\\\FileServer\\PrivateShare\\Backpost\\state.json\n"
        f"2026-12-09T10:00:04Z standard C:\\Users\\{user}\\Documents\\My Games\n"
        "2026-12-09T10:00:05Z safe drive D:\\ data ok\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("USERNAME", user)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(frozen, "state_dir", lambda: state)
    monkeypatch.setattr(frozen, "missing_root", lambda: Path(r"H:\OfflineDrive\Backpost"))

    api = app.Api(SimpleNamespace(log_dir=data / "logs", _log=lambda line: None), data / "reports",
                  data / "config.yaml")
    monkeypatch.setattr(api, "checks", lambda: {"items": [
        {"label": "Data folder", "level": "problem", "text": r"Your data folder H:\OfflineDrive\Backpost was not found."},
    ]})
    reply = api._copy_diagnostics(dest=dest, copy=lambda p: None)
    assert reply["ok"] is True
    members = _members(reply["path"])
    for member_name, text in members.items():
        for secret_root in ("StudioWork", "BackpostData", "My Team", "WorkBackups", "OfflineDrive"):
            assert secret_root not in text, (member_name, secret_root, text)
    log = members[f"engine-{today}.txt"]
    assert "db <path>\\backpost.db and <path>/logs" in log
    assert 'replays "<path>\\\\m1.replay"' in log
    assert "backup <path>\\2026-12-09" in log
    assert "standard <user>\\Documents\\My Games" in log
    assert "safe drive D:\\ data ok" in log
    assert "Your data folder <path> was not found." in members["checks.txt"]
    assert "data_dir: <path>" in members["config.yaml"]
    assert "demos_dir: <path>" in members["config.yaml"]
    assert "backup_dir: <path>" in members["config.yaml"]

    # Explicit UNC path_roots and safe rejection of bare drive / relative roots.
    red = diagnostics.Redactor(user, home, path_roots=[r"\\FileServer\PrivateShare\Backpost", r"D:\\", "data"])
    out = red.text(r"unc \\FileServer\PrivateShare\Backpost\state.json drive D:\ data ok")
    assert out == r"unc <path>\state.json drive D:\ data ok"
    assert red.text(out) == out


def test_player_names_reads_psynet_matches_entry_and_match_detail_payload_readonly(tmp_path):
    """player_names and diagnostics.build extract and redact player display names stored inside
    psynet_matches.entry JSON and match_detail.payload zlib blobs without modifying the database, while
    corrupt and empty rows are counted in the note and do not block valid rows. A failed build stores no payload
    (NULL), which is no unread match."""
    import sqlite3
    from backpost import db, match_store, psynet

    home = tmp_path / "Users" / USER
    state, data, dest = tmp_path / "state", tmp_path / "data", tmp_path / "Downloads"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    db_path = data / brand.DB_NAME
    con = db.connect(db_path)
    try:
        match_obj = {
            "MatchGUID": "AB12CD34-0000-0000-0000-000000000099",
            "RecordStartTimestamp": 1764000000,
            "Playlist": 11,
            "SecondsPlayed": 300.0,
            "WinningTeam": 0,
            "Players": [
                {"PlayerID": f"Epic|{EPIC}|0", "PlayerName": "CobaltDriver", "LastTeam": 0},
                {"PlayerID": f"Epic|{EPIC2}|0", "PlayerName": "EmberWing", "LastTeam": 1},
            ],
        }
        assert psynet.store_history(con, [{"guid": match_obj["MatchGUID"], "match": match_obj}], f"Epic:{EPIC}") == 1
        con.execute(
            "INSERT INTO psynet_matches (match_key, guid, entry, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
            ("CORRUPT01", "CORRUPT-01", "{not valid json", "2026-11-25T10:00:00Z", "2026-11-25T10:00:00Z"),
        )
        con.execute(
            "INSERT INTO psynet_matches (match_key, guid, entry, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
            ("EMPTY01", "EMPTY-01", "", "2026-11-25T10:00:00Z", "2026-11-25T10:00:00Z"),
        )
        detail = {
            "version": match_store.DETAIL_VERSION,
            "players": [{"remote_id": f"Epic:{EPIC}", "name": "FrostStriker", "team": 0, "is_bot": False,
                         "goals": 1, "shots": 2, "saves": 1, "assists": 0, "score": 320}],
            "boost_players": [{"id": f"Epic:{EPIC2}", "name": "GaleKeeper", "team": 1, "series": []}],
            "heat_players": [{"id": f"Epic:{EPIC2}", "name": "HarborAce", "team": 1, "cells": []}],
            "marks": [{"s": 42.0, "team": 0, "name": "IndigoShot"}],
            "goals": [[0, "JadePass", 142.0, False]],
        }
        match_store.write(con, 1, detail)
        con.execute(
            "INSERT INTO match_detail (game_id, match_key, detail_version, payload, error, written_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (2, "CORRUPTDETAIL", match_store.DETAIL_VERSION, b"not-valid-zlib-or-json", None, "2026-11-25T10:00:00Z"),
        )
        con.execute(
            "INSERT INTO match_detail (game_id, match_key, detail_version, payload, error, written_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (3, "EMPTYDETAIL", match_store.DETAIL_VERSION, b"", None, "2026-11-25T10:00:00Z"),
        )
        match_store.write(con, 4, None, "frames missing")
        con.commit()
    finally:
        con.close()

    # Verify the DB stays read-only and has no names in scalar columns.
    check_con = sqlite3.connect(db_path)
    try:
        assert check_con.execute("SELECT COUNT(*) FROM stat_values").fetchone()[0] == 0
        assert check_con.execute("SELECT COUNT(*) FROM live_scoreboard").fetchone()[0] == 0
    finally:
        check_con.close()
    db_before = db_path.read_bytes()

    expected_names = ["CobaltDriver", "EmberWing", "FrostStriker", "GaleKeeper", "HarborAce", "IndigoShot", "JadePass"]
    found, note = diagnostics.player_names(db_path)
    assert note == f"not read from 4 stored matches of {brand.DB_NAME}; their names in the logs stay"
    for pname in expected_names:
        assert pname in found, (pname, found)
    assert db_path.read_bytes() == db_before

    (data / "config.yaml").write_text("player_ids: []\noverlay: true\n", encoding="utf-8")
    (data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z psynet: CobaltDriver vs EmberWing\n"
        "2026-11-25T10:00:01Z detail: FrostStriker GaleKeeper HarborAce IndigoShot JadePass\n",
        encoding="utf-8",
    )
    (state / "logs" / "crash-Backpost.txt").write_text("last match: CobaltDriver and JadePass\n", encoding="utf-8")
    zip_path, names_left = diagnostics.build(
        dest, NOW, state_dir=state, data_dir=data, user_name=USER, home=home,
        checks="Match: FrostStriker vs EmberWing\n",
        build_info=tmp_path / "missing-build-info.json",
        db_path=db_path,
    )
    assert names_left is True  # the names of the four unreadable rows are not known
    assert db_path.read_bytes() == db_before
    members = _members(zip_path)
    for member_name, text in members.items():
        for pname in expected_names:
            assert pname not in text, (member_name, pname, text)
    assert "player display names: 7 distinct" in members["manifest.txt"], members["manifest.txt"]


# The child reads the clipboard back as a program that takes a pasted file does; any program start fails it.
FILE_CHILD = OWN_CLIPBOARD + """
import subprocess
def no_program(*a, **k):
    raise AssertionError(f"the copy started a program: {a}")
subprocess.Popen = no_program
from backpost import diagnostics
problem = diagnostics.copy_file_to_clipboard(sys.argv[1])
if problem:
    sys.exit(problem)
shell32 = ctypes.WinDLL("shell32")
if not user32.OpenClipboard(None):
    sys.exit("the copy left the clipboard open")
drop = ctypes.c_void_p(user32.GetClipboardData(15))
out = ctypes.create_unicode_buffer(1024)
count = shell32.DragQueryFileW(drop, 0xFFFFFFFF, None, 0)
shell32.DragQueryFileW(drop, 0, out, 1024)
user32.CloseClipboard()
print(count, ascii(out.value))
"""


def test_the_copied_zip_is_a_file_on_the_clipboard(tmp_path):
    """The real Windows calls: one file, its whole path (a space, an apostrophe, a letter outside ASCII)."""
    zip_path = tmp_path / "a b's \u00e9.zip"
    got = subprocess.run([sys.executable, "-c", FILE_CHILD, str(zip_path)], cwd=Path(__file__).parents[1],
                         capture_output=True, text=True, timeout=60)
    assert (got.stdout.strip(), got.stderr, got.returncode) == (f"1 {ascii(str(zip_path))}", "", 0)


class _Clipboard:
    """user32 and kernel32 for copy_file_to_clipboard: `busy` opens fail before one works, `window` is the owner's
    handle; `calls` in order."""

    def __init__(self, busy=0, takes=True, window=7):
        self.busy, self.takes, self.window, self.calls = busy, takes, window, []
        self.room = ctypes.create_string_buffer(2048)

    def __getattr__(self, name):
        def call(*args):
            self.calls.append(name)
            if name == "OpenClipboard":
                self.busy -= 1
                return self.busy < 0
            if name == "SetClipboardData":
                return self.takes
            if name == "CreateWindowExW":
                return self.window
            return ctypes.addressof(self.room) if name == "GlobalLock" else 7
        return call


@pytest.mark.parametrize("busy, takes, waits, words", [
    (0, True, 0, None), (3, True, 3, None),
    (99, True, diagnostics.CLIP_TRIES - 1, "another program holds the clipboard"),
    (0, False, 0, "the clipboard refused the file")])
def test_a_busy_clipboard_is_tried_again(monkeypatch, tmp_path, busy, takes, waits, words):
    fake, slept = _Clipboard(busy, takes), []
    monkeypatch.setattr(diagnostics, "_clipboard_calls", lambda: (fake, fake))
    problem = diagnostics.copy_file_to_clipboard(tmp_path / "d.zip", sleep=slept.append)
    assert (problem is None) if words is None else problem.startswith(words), problem
    assert slept == [diagnostics.CLIP_WAIT_S] * waits
    # the clipboard is let go when it was opened, the window always; the block only when the clipboard did not take it
    assert ("CloseClipboard" in fake.calls) is (busy < 99) and fake.calls.count("DestroyWindow") == 1, fake.calls
    assert ("GlobalFree" in fake.calls) is (words is not None), fake.calls


def test_without_a_window_the_copy_leaves_the_clipboard_as_it_is(monkeypatch, tmp_path):
    """An open with no window works, the clear after it too, and only then Windows refuses the file."""
    fake = _Clipboard(window=None)
    monkeypatch.setattr(diagnostics, "_clipboard_calls", lambda: (fake, fake))
    problem = diagnostics.copy_file_to_clipboard(tmp_path / "d.zip")
    assert problem.startswith("no window for the clipboard"), problem
    assert not {"OpenClipboard", "EmptyClipboard"} & set(fake.calls) and fake.calls[-1] == "GlobalFree", fake.calls


# ---------------------------------------------------------------- the settings file: typos, comments, the old copy
_NAMED = ("AlphaPilot", "Bravo Wing", "CharlieAce", "StudioWork")  # the names and the folder of each file below
_IDS_LINES = f"overlay: true\nplayer_ids:\n  - Epic:{EPIC}\n"
_FOLDER_LINE = "demos_dir: D:\\StudioWork\\Replays\n"


@pytest.mark.parametrize("settings", [
    pytest.param(_IDS_LINES + 'player_name: "AlphaPilot\nplayer_aliases: [Bravo Wing, \'CharlieAce\']\n' + _FOLDER_LINE,
                 id="a quote is missing"),
    pytest.param(_IDS_LINES + "player_name AlphaPilot\nplayer_aliases\n  - Bravo Wing\n  - CharlieAce\n" + _FOLDER_LINE,
                 id="a colon is missing"),
    pytest.param(_IDS_LINES + "player_name: AlphaPilot\nplayer_aliases:\n\t- Bravo Wing\n\t- CharlieAce\n" + _FOLDER_LINE,
                 id="a tab indents the list"),
    pytest.param(_IDS_LINES + "player_name: AlphaPilot\n   player_aliases: [Bravo Wing, CharlieAce]\n" + _FOLDER_LINE,
                 id="a key is indented"),
    pytest.param(_IDS_LINES + "player_nam: AlphaPilot\nplayer_aliases: [Bravo Wing, CharlieAce\n" + _FOLDER_LINE,
                 id="a key is misspelled and a bracket is missing"),
    pytest.param(_IDS_LINES + "player_name: AlphaPilot\nplayer_aliases: [Bravo Wing, CharlieAce]\n"
                 'demos_dir: "D:\\StudioWork\\Replays"\n', id="a folder stands in double quotes"),
])
def test_a_settings_file_with_a_typo_shows_no_name_and_no_folder_in_any_member(folders, settings):
    """The names and folders of a config.yaml that is not valid YAML leave the shown settings and every log; the
    settings that name nobody stay readable, and the manifest says why values are hidden."""
    (folders.data / brand.DB_NAME).unlink()  # the settings are the only place that knows the names
    (folders.data / "config.yaml").write_text(settings, encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z live: AlphaPilot queued with Bravo Wing and CharlieAce\n"
        "2026-11-25T10:00:01Z app: read D:\\StudioWork\\Replays\\m1.replay\n", encoding="utf-8")
    path, names_left = _built(folders)
    members = _members(path)
    for name, text in members.items():
        for planted in (*_NAMED, EPIC):
            assert planted not in text, (name, planted, text)
    log = members["engine-20261125.txt"]
    assert re.search(r"live: Player \d+ queued with Player \d+ and Player \d+\b", log), log
    assert "read <path>\\m1.replay" in log, log
    assert "overlay: true" in members["config.yaml"] and "Epic:<id-1>" in members["config.yaml"]
    assert "config.yaml is not valid YAML" in members["manifest.txt"], members["manifest.txt"]
    assert names_left is False and "can still be in this zip" not in members["manifest.txt"]


def test_a_value_in_whole_quotes_is_read_whole_when_another_line_is_broken(folders):
    """The quotes make "True" a name and \\u00e9 the letter \u00e9, as YAML reads them; the logs hold the read form."""
    (folders.data / "config.yaml").write_text(
        f'player_ids: [Epic:{EPIC}]\nplayer_name: "True"\nplayer_aliases:\n  - "Jos\\u00e9 #1"  # main\n'
        "  - 'Bravo''s Wing'\n" 'demos_dir: "D:/Ren\\u00e9/RL"\noverlay: [\n', encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z app: True, Jos\u00e9 #1 and Bravo's Wing; main window, live true\n"
        "2026-11-25T10:00:01Z app: read D:/Ren\u00e9/RL/m1.replay\n", encoding="utf-8")
    members = _members(_build(folders))
    for name, text in members.items():
        for planted in ("Jos", "Bravo", "Ren\u00e9", "Ren\\u00e9"):
            assert planted not in text, (name, planted, text)
    log = members["engine-20261125.txt"]
    assert re.search(r"app: Player \d+, Player \d+ and Player \d+; main window, live true", log), log
    assert "read <path>/m1.replay" in log, log


def test_a_hidden_value_keeps_its_brackets_and_a_long_gap_in_it_costs_no_time():
    import time
    from backpost import config_redact
    gap = " " * 200_000
    t0 = time.process_time()
    assert config_redact._hide(f' - ["Alpha{gap}Wing" ]  ', False) == ' - ["<hidden>" ]  '
    assert time.process_time() - t0 < 1.0


@pytest.mark.parametrize("ids", [f"player_ids: [Epic:{EPIC}]  # main\n", f'player_ids: ["Epic:{EPIC}]  # main\n',
                                 f"player_ids:\n  - Epic:{EPIC}  # main\n"])
def test_a_comment_hides_a_name_and_leaves_an_ordinary_word_in_the_logs(folders, ids):
    (folders.data / "config.yaml").write_text(f"{ids}player_name: AlphaPilot  # AlphaSmurf\n", encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z app: main window opened for AlphaPilot and AlphaSmurf\n", encoding="utf-8")
    members = _members(_build(folders))
    for name, text in members.items():
        assert "AlphaPilot" not in text and "AlphaSmurf" not in text, (name, text)
    log = members["engine-20261125.txt"]
    assert re.search(r"app: main window opened for Player \d+ and Player \d+\b", log), log


def test_a_comment_on_any_line_hides_its_names_and_shows_only_a_setting_that_is_switched_off(folders):
    from backpost import config
    (folders.data / "config.yaml").write_text(
        config.bootstrap_text() + "# AlphaPilot\nlive: true  # Bravo Wing, CharlieAce\n# 12345\n# stats_port: 49124\n"
        "# main\n", encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z app: main window for AlphaPilot, Bravo Wing and CharlieAce\n", encoding="utf-8")
    members = _members(_build(folders))
    assert members["config.yaml"] == config.bootstrap_text() + (
        "# <hidden>\nlive: true  # <hidden>\n# <hidden>\n# stats_port: 49124\n# <hidden>\n")
    log = members["engine-20261125.txt"]
    assert re.search(r"app: main window for Player \d+, Player \d+ and Player \d+\b", log), log


def test_a_name_in_the_place_of_an_id_is_a_name_and_a_real_id_keeps_its_tag(folders):
    """A number of 17 digits that is no Steam id gets no tag, so it counts as a name."""
    number = "12345678901234567"
    (folders.data / "config.yaml").write_text(
        f"player_ids: [Epic:{EPIC}, Steam:{STEAM}, Epic:Bravo Wing, {number}]\n", encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        f"2026-11-25T10:00:00Z live: Bravo Wing, {number}, {EPIC}, {STEAM}\n", encoding="utf-8")
    members = _members(_build(folders))
    for name, text in members.items():
        for planted in ("Bravo", "Wing", number, EPIC, STEAM):
            assert planted not in text, (name, planted, text)
    log = members["engine-20261125.txt"]
    assert re.search(r"live: Player \d+, Player \d+, <id-\d+>, <id-\d+>", log), log


@pytest.mark.parametrize("file", ["config.yaml", "config.yaml.bak"])
@pytest.mark.parametrize("items", [
    pytest.param(f"- Epic:Bravo Wing\n- Epic:{EPIC}\n- AlphaPilot\n", id="dashes at the left edge"),
    pytest.param(f"Epic:Bravo Wing\nEpic:{EPIC}\n- AlphaPilot\n", id="dashes are missing"),
    pytest.param(f"-Epic:Bravo Wing\n-Epic:{EPIC}\n-AlphaPilot\n", id="spaces after the dashes are missing"),
])
def test_an_item_at_the_left_edge_stays_in_its_list_until_the_next_setting(folders, items, file):
    """There "Epic:" reads as a key, and the broken last line leaves no YAML to correct it."""
    (folders.data / "config.yaml").write_text("player_ids: []\n", encoding="utf-8")
    (folders.data / file).write_text(f"player_ids:\n{items}live: Ordinary\noverlay: [\n", encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        f"2026-11-25T10:00:00Z live: Bravo Wing, AlphaPilot, Epic:{EPIC}, Ordinary\n", encoding="utf-8")
    members = _members(_build(folders))
    for name, text in members.items():
        for planted in ("Bravo", "Wing", "AlphaPilot", EPIC):
            assert planted not in text, (name, planted, text)
    log = members["engine-20261125.txt"]
    assert re.search(r"live: Player \d+, Player \d+, Epic:<id-\d+>, Ordinary", log), log


@pytest.mark.parametrize("end", ["", "overlay: [\n"], ids=["valid YAML", "broken YAML"])
@pytest.mark.parametrize("lines", [
    pytest.param("player_names:\nAlphaPilot:\n\nBravo-Wing: 1\n", id="plain"),
    pytest.param("player_names:\n\"AlphaPilot\":\n'Bravo-Wing': 1\n", id="in quotes"),
    pytest.param('player_names:\n"Alph\\u0061Pilot":\nBravo-Wing:\n', id="with an escape"),
    pytest.param("player_names:\n!!str AlphaPilot:\n&a Bravo-Wing:\n", id="with a tag and an anchor"),
    pytest.param("player_names: null\n? AlphaPilot\n: 1\nBravo-Wing:\n", id="under null, with a question mark"),
    pytest.param("player_names:\n# player_ids:\nAlphaPilot: # player_id of a friend\nBravo-Wing:\n", id="with comments"),
    pytest.param("player_ids:\nEpic: x\nAlphaPilot:\nBravo-Wing:\n", id="after a platform"),
])
def test_a_name_typed_as_a_key_is_hidden_where_the_log_names_the_unknown_key(folders, lines, end):
    """config.load writes "unknown key AlphaPilot" for such a line. A misspelled setting stays readable there."""
    log = _log_of_unknown_keys(folders, f"{lines}demos_dir: null\noverlay_hotkey_togle: f9\n{end}")
    assert len(re.findall(r"unknown key Player \d+ \(", log)) == 2 and "unknown key overlay_hotkey_togle (" in log, log


@pytest.mark.parametrize("name", ['"AlphaPilot:', "'AlphaPilot: 1", 'AlphaPilot":', "AlphaPilot"])
def test_a_typed_name_with_a_broken_quote_or_no_colon_is_hidden_and_so_is_the_next_one(folders, name):
    log = _log_of_unknown_keys(folders, f"player_names:\n{name}\nBravo-Wing:\n")
    assert len(re.findall(r"unknown key Player \d+ \(", log)) == 2, log


@pytest.mark.parametrize("before", ["# player_names:\n", "overlay: true # player_names:\n", "player_ids: []\n",
                                    "player_names:\n- Mate One\n"])
def test_a_misspelled_setting_stays_readable_outside_an_empty_player_setting(folders, before):
    log = _log_of_unknown_keys(folders, f"{before}overlay_hotkey_togle: f9\n")
    assert "unknown key overlay_hotkey_togle (" in log, log


def _log_of_unknown_keys(folders, config_text):
    """The log in the zip, with the line of config.load for two names and a misspelled setting."""
    (folders.data / "config.yaml").write_text(config_text, encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text("".join(
        f"2026-11-25T10:00:00Z config: unknown key {key} (key ignored)\n"
        for key in ("AlphaPilot", "Bravo-Wing", "overlay_hotkey_togle")), encoding="utf-8")
    members = _members(_build(folders))
    if "Pilot" in config_text:
        for name, text in members.items():
            for planted in ("Pilot", "Bravo", "Wing"):
                assert planted not in text, (name, planted, text)
    return members["engine-20261125.txt"]


def test_an_item_that_starts_with_the_word_of_a_setting_is_hidden_and_leaves_its_list_open(tmp_path):
    from backpost import config_redact
    path = tmp_path / "config.yaml"
    path.write_text(f"player_ids:\n- live: true\n- Epic:{EPIC}\n- Overlay\noverlay: [\n", encoding="utf-8")
    assert config_redact.read(path).text == (
        f"player_ids:\n- <hidden>\n- Epic:{EPIC}\n- <hidden>\noverlay: [\n")


def test_a_key_without_its_colon_shows_and_its_value_does_not(tmp_path):
    from backpost import config_redact
    path = tmp_path / "config.yaml"
    path.write_text("player_name AlphaPilot\nplayer_aliases\n  - Overlay King\noverlay: true\nlive true\n",
                    encoding="utf-8")
    assert config_redact.read(path).text == (
        "player_name <hidden>\nplayer_aliases\n  - <hidden>\noverlay: true\nlive true\n")


def test_a_list_that_holds_itself_a_hundred_times_is_read_once():
    from backpost import config_redact
    names = ["AlphaPilot"]
    names += [names] * 100
    assert list(config_redact._strings({"player_aliases": names, "more": [[[[[["Bravo Wing"]]]]]]})) == [
        "Bravo Wing", "AlphaPilot", "more", "player_aliases"]


def test_the_names_and_folders_of_the_settings_before_the_last_save_leave_the_logs_too(folders):
    """A save keeps the settings from before it as config.yaml.bak; the logs of the week still hold what those named."""
    (folders.data / "config.yaml").write_text("player_ids: []\n", encoding="utf-8")
    (folders.data / "config.yaml.bak").write_text(
        "player_ids: []\nplayer_name: AlphaPilot\nbackup_dir: D:\\StudioWork\\Copies\n", encoding="utf-8")
    (folders.data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z app: AlphaPilot, copy in D:\\StudioWork\\Copies\\2026-11-24\n", encoding="utf-8")
    members = _members(_build(folders))
    assert "config.yaml.bak" not in members
    for name, text in members.items():
        assert "AlphaPilot" not in text and "StudioWork" not in text, (name, text)
    assert "copy in <path>\\2026-11-24" in members["engine-20261125.txt"]


# ---------------------------------------------------------------- the warning that names can be left
def test_api_keeps_a_zip_that_can_still_show_names_off_the_clipboard(folders, monkeypatch):
    from backpost import app
    monkeypatch.setenv("USERNAME", USER)
    logged, copied = [], []
    api = app.Api(SimpleNamespace(log_dir=folders.data / "logs", _log=logged.append), folders.data / "reports",
                  folders.data / "config.yaml")
    reply = api._copy_diagnostics(dest=folders.dest, copy=copied.append)  # the fixture's database is junk bytes
    assert (reply["ok"], reply["text"]) == (False, diagnostics.NAMES_LEFT_TEXT)
    assert Path(reply["path"]).is_file() and Path(reply["path"]).parent == folders.dest and copied == []
    assert len(logged) == 1 and "not copied: some player names may still be in it" in logged[0], logged


def _api(folders):
    from backpost import app
    return app.Api(SimpleNamespace(log_dir=folders.data / "logs", _log=lambda line: None), folders.data / "reports",
                   folders.data / "config.yaml")


@pytest.mark.parametrize("settings, warned", [
    pytest.param("demos_dir: 'D:\\StudioWork\\Replays'\noverlay: [\n", True, id="another line is broken"),
    pytest.param("demos_dir D:\\StudioWork\\Replays\noverlay: true\n", True, id="its colon is missing"),
    pytest.param("demos_dir: D:\\StudioWork\\Replays\nstats_port: none\n", True, id="a value is wrong"),
    pytest.param("# demos_dir: D:\\Old\ndemos_dir: null  # the usual one\noverlay: [\n", False, id="it is not set"),
])
def test_a_replay_folder_in_settings_that_do_not_load_gives_the_warning(folders, settings, warned):
    """The names of the newest replay in that folder are not known, whatever the game's default folder holds."""
    _names_db(folders.data / brand.DB_NAME, ["Mate One"])
    (folders.data / "config.yaml").write_text(settings, encoding="utf-8")
    api, copied = _api(folders), []
    assert api._cfg_or_none() is None
    reply = api._copy_diagnostics(dest=folders.dest, copy=copied.append)
    assert (reply["ok"], len(copied)) == ((False, 0) if warned else (True, 1))
    assert ("not read: the newest replay\n" in _members(reply["path"])["manifest.txt"]) is warned


def test_a_broken_database_loses_no_name_of_the_newest_replay(folders, tmp_path, monkeypatch):
    from backpost import paths, replay
    monkeypatch.setattr(paths, "documents_dir", lambda: tmp_path / "scratch-documents")
    demos = paths.demos_dir(None)
    demos.mkdir(parents=True)
    (demos / "newest.replay").write_bytes(b"read by the fake below")
    monkeypatch.setattr(replay, "load_info", lambda path: SimpleNamespace(players=[
        SimpleNamespace(remote_id=f"Epic:{EPIC2}", name="AlphaPilot", team=0, is_bot=False),
        SimpleNamespace(remote_id=f"Steam:{STEAM}", name="Bravo Wing", team=1, is_bot=False)]))
    today = f"engine-{dt.datetime.now(dt.timezone.utc):%Y%m%d}.txt"
    (folders.data / "logs" / today).write_text("live: AlphaPilot and Bravo Wing\n", encoding="utf-8")
    members = _members(_api(folders)._copy_diagnostics(dest=folders.dest, copy=lambda p: None)["path"])
    assert f"not read: {brand.DB_NAME}\n" in members["manifest.txt"], members["manifest.txt"]  # the fixture's junk file
    assert re.fullmatch(r"live: Player \d+ and Player \d+\s*", members[today]), members[today]


@pytest.mark.parametrize("broken, unread", [("sign-in", "the Epic account"), ("replay", "the newest replay"),
                                            ("replay folder", "the newest replay")])
def test_an_unreadable_sign_in_or_newest_replay_gives_the_warning_and_a_missing_one_does_not(
        folders, tmp_path, monkeypatch, broken, unread):
    """Both reads answer "nothing there" to the rest of the app when they fail."""
    from backpost import epic, paths
    _names_db(folders.data / brand.DB_NAME, ["Mate One"])
    today = f"engine-{dt.datetime.now(dt.timezone.utc):%Y%m%d}.txt"
    (folders.data / "logs" / today).write_text("live: Mate One scored\n", encoding="utf-8")
    documents = tmp_path / "scratch-documents"
    monkeypatch.setattr(paths, "documents_dir", lambda: documents)
    demos = paths.demos_dir(None)
    demos.mkdir(parents=True)
    copied = []
    api = _api(folders)
    reply = api._copy_diagnostics(dest=folders.dest, copy=copied.append)  # signed out, an empty replay folder
    assert reply["ok"] is True and copied == [Path(reply["path"])]
    if broken == "sign-in":
        epic.tokens_path().parent.mkdir(parents=True, exist_ok=True)
        epic.tokens_path().write_bytes(b"not what Windows protected")
    elif broken == "replay":
        (demos / "newest.REPLAY").write_bytes(b"not a replay")
    else:
        scandir = os.scandir

        def refuse_the_demos(path="."):
            if Path(path) == demos:
                raise PermissionError(13, "Access is denied")
            return scandir(path)
        monkeypatch.setattr(os, "scandir", refuse_the_demos)
    copied.clear()
    reply = api._copy_diagnostics(dest=folders.dest, copy=copied.append)
    assert (reply["ok"], reply["text"], copied) == (False, diagnostics.NAMES_LEFT_TEXT, [])
    members = _members(reply["path"])
    assert f"can still be in this zip, not read: {unread}\n" in members["manifest.txt"], members["manifest.txt"]
    assert re.fullmatch(r"live: Player \d+ scored\s*", members[today]), members[today]  # the read name is hidden


def test_an_unreadable_copy_of_the_older_settings_gives_the_warning(folders, monkeypatch):
    from backpost import config_redact
    read = config_redact.read

    def refuse_the_copy(path):
        if path.name.endswith(".bak"):
            raise PermissionError(13, "Access is denied")
        return read(path)
    (folders.data / brand.DB_NAME).unlink()
    (folders.data / "config.yaml.bak").write_text("player_name: AlphaPilot\n", encoding="utf-8")
    monkeypatch.setattr(config_redact, "read", refuse_the_copy)
    path, names_left = _built(folders)
    members = _members(path)
    assert names_left is True and "config.yaml" in members
    assert "can still be in this zip, not read: config.yaml.bak" in members["manifest.txt"], members["manifest.txt"]


def test_settings_that_cannot_be_read_are_left_out_with_the_warning(folders, monkeypatch):
    def refuse(path):
        raise PermissionError(13, "Access is denied")
    (folders.data / brand.DB_NAME).unlink()
    monkeypatch.setattr(diagnostics.config_redact, "read", refuse)
    path, names_left = _built(folders)
    members = _members(path)
    assert names_left is True and "config.yaml" not in members
    assert "left out (unreadable): config.yaml: Access is denied" in members["manifest.txt"], members["manifest.txt"]
    assert "can still be in this zip, not read: config.yaml" in members["manifest.txt"], members["manifest.txt"]


def test_settings_over_the_read_limit_are_cut_with_the_warning(folders):
    (folders.data / brand.DB_NAME).unlink()
    filler = ("# " + "x" * 997 + "\n") * 270  # past READ_CAP, so the name after it is never read
    (folders.data / "config.yaml").write_text(f"overlay: true\n{filler}player_name: AlphaPilot\n", encoding="utf-8")
    path, names_left = _built(folders)
    members = _members(path)
    assert names_left is True and "overlay: true" in members["config.yaml"]
    assert "AlphaPilot" not in members["config.yaml"]
    assert "not read: the end of config.yaml" in members["manifest.txt"], members["manifest.txt"]


# ---------------------------------------------------------------- which logs, and how much of them
def test_an_evening_zip_holds_the_log_that_the_engine_names_by_the_utc_day(folders):
    """At 20:30 in New York the engine already writes the log of the next UTC day; the zip keeps its local name."""
    logs = folders.data / "logs"
    for day in ("20261126", "20261120", "20261119"):
        (logs / f"engine-{day}.txt").write_text(f"day {day}\n", encoding="utf-8")
    evening = dt.datetime(2026, 11, 25, 20, 30, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
    path = _build(folders, evening)
    assert path.name == "Backpost-diagnostics-20261125-203000.zip"
    assert [name for name in _members(path) if name.startswith("engine-")] == [
        "engine-20261120.txt", "engine-20261124.txt", "engine-20261125.txt", "engine-20261126.txt"]


def _numbered(count, text=""):
    """`count` lines of 100 bytes, each with its number."""
    return b"".join(f"{i:06d} {text}".ljust(99, "x").encode() + b"\n" for i in range(count))


def test_the_size_limit_holds_for_all_members_and_keeps_the_newest_lines(folders, monkeypatch):
    """The newest day stays whole, the day before keeps its newest whole lines and an older day is left out. The
    placeholders are longer than the name here, and the limit still holds."""
    monkeypatch.setattr(diagnostics, "SIZE_CAP", 1024 * 1024)
    logs = folders.data / "logs"
    for day, count in (("20261125", 6000), ("20261124", 6000), ("20261123", 10)):
        (logs / f"engine-{day}.txt").write_bytes(_numbered(count, "Abc "))
    path = _build(folders, names=["Abc"])
    with zipfile.ZipFile(path) as zf:
        assert sum(info.file_size for info in zf.infolist()) <= 1024 * 1024
    members = _members(path)
    assert len(members["engine-20261125.txt"].splitlines()) == 6000 and "engine-20261123.txt" not in members
    older = members["engine-20261124.txt"].splitlines()
    assert 1000 < len(older) < 6000 and older[-1].startswith("005999 ")
    assert re.fullmatch(r"\d{6} Player 1 x+", older[0]), older[0]
    manifest = members["manifest.txt"]
    assert "cut (size limit 1 MB): engine-20261124.txt holds its newest lines only" in manifest, manifest
    assert "left out (size limit 1 MB): engine-20261123.txt" in manifest, manifest


def test_crash_files_take_their_share_only(folders, monkeypatch):
    monkeypatch.setattr(diagnostics, "CRASH_CAP", 100_000)
    crashes = folders.state / "logs"
    (crashes / "crash-old.txt").write_bytes(b"old\n")
    (crashes / "crash-Backpost.txt").write_bytes(_numbered(1500))
    os.utime(crashes / "crash-old.txt", (1_700_000_000, 1_700_000_000))
    log = (folders.data / "logs" / "engine-20261125.txt").read_text(encoding="utf-8")
    members = _members(_build(folders))
    newest = members["crash-Backpost.txt"].splitlines()
    assert [len(newest), newest[0][:6], newest[-1][:6]] == [1000, "000500", "001499"]
    assert "crash-old.txt" not in members
    assert len(members["engine-20261125.txt"].splitlines()) == len(log.splitlines())


def test_only_the_newest_crash_files_go_in(folders):
    crashes = folders.state / "logs"
    (crashes / "crash-Backpost.txt").unlink()
    for i in range(diagnostics.CRASH_FILES + 2):
        (crashes / f"crash-{i:02d}.txt").write_text(f"crash {i}\n", encoding="utf-8")
        os.utime(crashes / f"crash-{i:02d}.txt", (1_700_000_000 + i, 1_700_000_000 + i))
    members = _members(_build(folders))
    assert sorted(n for n in members if n.startswith("crash-")) == [
        f"crash-{i:02d}.txt" for i in range(2, diagnostics.CRASH_FILES + 2)]
    assert "left out: 2 older crash files" in members["manifest.txt"], members["manifest.txt"]


def test_a_cut_inside_a_private_key_leaves_no_part_of_the_key(folders, monkeypatch):
    """The cut takes the first line of the key block away, so the key pattern alone would not know the rest."""
    monkeypatch.setattr(diagnostics, "CRASH_CAP", 1000)
    monkeypatch.setattr(diagnostics, "MIN_PART", 100)
    body = "".join(f"MIIEFAKE{i:02d}".ljust(49, "A") + "\n" for i in range(40))
    # Made of parts, so a scan of the source for keys never stops at this made-up one
    (folders.state / "logs" / "crash-Backpost.txt").write_bytes(
        ("-----" + "BEGIN RSA PRIVATE KEY-----\n" + body + "-----" + "END RSA PRIVATE KEY-----\n"
         + "".join(f"after {i}\n" for i in range(10))).encode())
    crash = _members(_build(folders))["crash-Backpost.txt"]
    assert crash.split("\n") == ["", *(f"after {i}" for i in range(10)), ""], crash


# The owner's choice on the zip: "Keep both names out" (folders and other programs), and no part of a player name.
# The zip holds 7 days of logs, so these are the lines of the public versions up to 0.2.7.
def test_the_logs_name_no_folder_that_the_player_chose(folders, monkeypatch):
    from backpost import app
    portable = r"D:\Smith Family Games\Backpost\current"
    monkeypatch.setattr(app.sys, "executable", portable + r"\Backpost.exe")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path(rf"C:\Users\{USER}")))
    monkeypatch.setenv("USERNAME", USER)
    monkeypatch.setattr(app.frozen, "state_dir", lambda: folders.state)
    (folders.data / "config.yaml").write_text("backup_dir: 'Q:\\Smith Family Drive\\Backpost'\n", encoding="utf-8")
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    log = folders.data / "logs" / f"engine-{today}.txt"
    want = {
        # the parent of the chosen folder, which no setting names
        r"backup: catch-up off: Q:\Smith Family Drive does not exist": "backup: catch-up off: <path>",
        rf"backup: task BackpostBackup-c1 already up to date for {portable}\Backpost.exe":
            r"backup: task BackpostBackup-c1 already up to date for <path>\Backpost.exe",
        r"app: low disk: 3.0 GB free on \\janes-nas\Smith Family (below 10 GB)":
            "app: low disk: 3.0 GB free on <path>",
        r"app: data folder now E:\New Box (was Q:\Smith Family Drive\Backpost); settings follow it":
            "app: data folder now <path>",
        r"watcher: Q:\Smith Family Drive\Backpost Two\x.replay": r"watcher: <path>\x.replay",
        r"watcher: Q:/Smith Family Drive/Backpost/x.replay": "watcher: <path>/x.replay",
        r"app: 'Q:\\Smith Family Drive\\Backpost' and '\\\\janes-nas\\Smith Family'": "app: '<path>' and '<path>",
        # inside the user folder: a folder of its own goes, the usual ones stay
        rf"watching C:\Users\{USER}\Smith Team\Demos (ctrl-c to stop)": "watching <path>",
        rf"watching C:\Users\{USER}\Documents Smith\Demos": "watching <path>",
        rf"watching C:\Users\{USER}\Documents\My Games (ctrl-c to stop)":
            r"watching <user>\Documents\My Games (ctrl-c to stop)",
        "app: 3 GB free on D:\\ now": "app: 3 GB free on D:\\ now",
        "app: asks https://epicgames.com/id now": "app: asks https://epicgames.com/id now",
    }
    log.write_text("".join(f"{line}\n" for line in want), encoding="utf-8")
    (folders.state / "logs" / "crash-Backpost.txt").write_text(
        rf"2026-12-20 16:35:47 start exe {portable}\Backpost.exe version 0.2.7 pid 5", encoding="utf-8")
    api = app.Api(SimpleNamespace(log_dir=folders.data / "logs", _log=lambda line: None), folders.data / "reports",
                  folders.data / "config.yaml")
    monkeypatch.setattr(api, "checks", lambda: {"items": []})
    members = _members(api._copy_diagnostics(dest=folders.dest, copy=lambda p: None)["path"])
    assert members[log.name].splitlines() == list(want.values())
    assert members["crash-Backpost.txt"] == r"2026-12-20 16:35:47 start exe <path>\Backpost.exe version 0.2.7 pid 5"
    assert not [name for name, text in members.items() if "Smith" in text or "janes-nas" in text]


@pytest.mark.parametrize("line", [
    "debrief: another app in front ({}), hide in 1.5 s unless Rocket League returns",
    "debrief: chord gave the front back to {}", "debrief: chord front back to {} failed (no answer)",
    "debrief: focus back to {}", "debrief: focus back refused ({})", "debrief: focus kept by {}",
    "debrief: blur kept the sheet (front {})", "debrief: page close (outside) front {}",
    "debrief: hidden (foreground) {}", "report: chord opens the report (front {})"])
def test_the_logs_name_no_other_program(line):
    red = diagnostics.Redactor(USER)
    log = "".join(f"2026-12-20T10:00:00Z {line}\r\nnext\n".format(desc) for desc in (
        "my bank (beta).exe HwndWrapper[Bank;;1f]", "rocketleague.exe LaunchUnrealUWindowsClient", "backpost.exe Forms"))
    assert red.log(log) == "".join(f"2026-12-20T10:00:00Z {line}\r\nnext\n".format(front) for front in (
        "another app", "Rocket League", "Backpost"))


@pytest.mark.parametrize("user, names, line, want", [
    ("Max", ["Max Power"], "NEW Max Power 3v3.replay by Max", "NEW Player 1 3v3.replay by <user>"),
    ("Max", ["Kraki Max", "Max Power"], "x Kraki Max Power y", "x Player 1 y"),
    ("Jane Doe", ["Doe Rocket"], "x Jane Doe Rocket y", "x Player 1 y"),
    ("Max", ["Max"], "x Max y", "x <user> y"),
    ("Max", ["Max Power"], "2026-12-20_Max Power_3v3.replay", "2026-12-20_Player 1_3v3.replay"),
    # what marks a secret or an id is read before a name can hide it
    ("Tom", ["refresh_token"], "refresh_token=SECRETVALUE99", "Player 1=<secret>"),
    ("id", [], f"Epic|{EPIC}|0 of id", "Epic|<id-1>|0 of <user>"),
], ids=["user name inside", "two names overlap", "user name overlaps", "same name", "underscore", "secret", "id"])
def test_no_part_of_a_player_name_stays_beside_another_name(user, names, line, want):
    assert diagnostics.Redactor(user, player_names=names).log(line) == want


def test_names_are_found_as_whole_words_the_longest_first():
    red = diagnostics.Redactor(player_names=["Mate", "Mate One", "[TAG] Kim", "\u00dcnal", "xX_Pro_Xx"])
    assert red.text("Mate One, Mate's Mates; [TAG] Kim \u00dcnal xX_Pro_Xx2 xX_Pro_Xx") == (
        "Player 1, Player 2's Mates; Player 3 Player 4 xX_Pro_Xx2 Player 5")
    assert red.names == 5


@pytest.mark.parametrize("tag", ["", "[TAG] "], ids=["no team tag", "all names start with one team tag"])
def test_a_long_match_history_does_not_slow_the_redaction(tag):
    """20,000 names over a long log. One pattern of all the names tries each of them at each word, and one list for a
    shared first sign tries each of them at each bracket. The first letters differ on purpose: re skips the names
    that share a start with one look, which hides the cost."""
    import time
    red = diagnostics.Redactor(player_names=[f"{tag}{chr(97 + i % 26)}{i:05d}" for i in range(20_000)])
    line = f"{tag}b00001 scored {tag}qwertyuiop against {tag}zxcvbnm [3] at {tag}asdfghjkl; "
    count = 2_000_000 // len(line)
    start = time.process_time()
    out = red.text(line * count)
    elapsed = time.process_time() - start
    assert "00001" not in out and red.names == count
    assert elapsed < 3.0, f"{elapsed:.3f}s CPU"


# ---------------------------------------------------------------- the facts beside the logs
def test_checks_txt_holds_the_tooltip_of_each_check_without_a_folder_the_player_chose(folders, monkeypatch):
    from backpost import app, app_settings
    _names_db(folders.data / brand.DB_NAME, ["Mate One"])
    usual = r"C:\Program Files\Epic Games\rocketleague"
    install = [r"G:\MyGames\rocketleague"]
    monkeypatch.setattr(app, "_check_env", lambda: {
        "documents": Path(r"K:\Private\Papers"), "manifests_dir": None, "installs_file": None, "default_roots": (usual,)})
    monkeypatch.setattr(app_settings, "find_install", lambda *a, **k: Path(install[0]))
    api = app.Api(SimpleNamespace(log_dir=folders.data / "logs", _log=lambda line: None), folders.data / "reports",
                  folders.data / "config.yaml")

    def checks_txt():
        monkeypatch.setattr(api, "checks", lambda: {"items": [
            {"label": "Live match stats", "level": "ok", "text": "On.",
             "title": rf"{install[0]}\TAGame\Config\Stats.ini: PacketSendRate=30"},
            {"label": "Replay folder", "level": "ok", "text": "Found.", "title": r"K:\Private\Papers\My Games"},
            {"label": "Older check", "level": "ok", "text": r"M:\Moved Box\Demos (newest replay 3 h ago)",
             "title": r"N:\Gone Box\Stats.ini: [Errno 13] Permission denied: 'N:\\Gone Box\\Stats.ini'"},
            {"label": "Your settings", "level": "ok", "text": "Fine.", "title": ""}]})
        return _members(api._copy_diagnostics(dest=folders.dest, copy=lambda p: None)["path"])["checks.txt"]

    assert checks_txt().splitlines() == [
        "Live match stats: ok: On.", r"  <path>\TAGame\Config\Stats.ini: PacketSendRate=30",
        "Replay folder: ok: Found.", r"  <path>\My Games",
        # no setting names these two folders any more, so each path goes whole
        "Older check: ok: <path>", "  <path>: [Errno 13] Permission denied: '<path>", "Your settings: ok: Fine."]
    install[0] = usual  # the game's usual folder names nobody and stays readable
    assert rf"  {usual}\TAGame\Config\Stats.ini: PacketSendRate=30" in checks_txt().splitlines()


def test_system_txt_hides_the_user_and_every_folder_that_a_state_file_names(folders):
    """The app writes the state files as JSON, with \\u00f6 for the letter \u00f6; the folder can be one of long ago."""
    import json
    friend = "J\u00f6rg"
    (folders.state / "stats-ini.json").write_text(
        json.dumps({"ini": f"Q:\\{friend} Box\\Stats.ini", "other": f"C:\\Users\\{friend}\\Documents\\Stats.ini",
                    "path": rf"C:\Users\{USER}\Documents\Stats.ini", "sha256": "ab12"}), encoding="utf-8")
    system = _members(_build(folders))["system.txt"]
    assert (r'stats-ini.json: {"ini": "<path>", "other": "<user>\\Documents\\Stats.ini", '
            r'"path": "<user>\\Documents\\Stats.ini", "sha256": "ab12"}') in system, system


# ---------------------------------------------------------------- the engine log's day cap
def _sup(tmp_path):
    return app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")


def test_the_day_log_takes_one_cap_line_then_no_more_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(app_engine, "LOG_CAP_BYTES", 400)
    monkeypatch.setattr(app_engine.timeutil, "now_iso", lambda: "2026-11-25T10:00:00Z")
    sup = _sup(tmp_path)
    for i in range(40):
        sup._log(f"app: line {i:02d} " + "x" * 20)
    day = tmp_path / "logs" / "engine-20261125.txt"
    lines = day.read_text(encoding="utf-8").splitlines()
    assert sum(app_engine.LOG_CAP_LINE in l for l in lines) == 1 and lines[-1].endswith(app_engine.LOG_CAP_LINE)
    assert day.stat().st_size < 400 + 200
    assert sup.lines()[-1].startswith("app: line 39")  # the ring keeps every line
    # a new app start on the same day adds no second cap line
    _sup(tmp_path)._log("app: after a restart")
    assert day.read_text(encoding="utf-8").splitlines() == lines
    # the next day starts a new file; the capped file stays as it was
    monkeypatch.setattr(app_engine.timeutil, "now_iso", lambda: "2026-11-26T00:00:01Z")
    sup._log("app: a new day")
    assert (tmp_path / "logs" / "engine-20261126.txt").read_text(encoding="utf-8") == "2026-11-26T00:00:01Z app: a new day\n"
    assert day.read_text(encoding="utf-8").splitlines() == lines


def test_the_real_cap_is_20_mb_and_a_sparse_file_at_it_takes_the_cap_line(tmp_path, monkeypatch):
    assert app_engine.LOG_CAP_BYTES == 20 * 1024 * 1024
    monkeypatch.setattr(app_engine.timeutil, "now_iso", lambda: "2026-11-25T10:00:00Z")
    day = tmp_path / "logs" / "engine-20261125.txt"
    day.parent.mkdir()
    with open(day, "wb") as fh:
        fh.truncate(app_engine.LOG_CAP_BYTES)
    sup = _sup(tmp_path)
    sup._log("app: one")
    sup._log("app: two")
    with open(day, "rb") as fh:
        fh.seek(app_engine.LOG_CAP_BYTES)
        tail = fh.read().replace(b"\r\n", b"\n")  # the log is a text file: CRLF on Windows
    assert tail == f"2026-11-25T10:00:00Z {app_engine.LOG_CAP_LINE}\n".encode()


def test_the_zip_folder_is_the_downloads_folder_windows_names_not_the_home_fallback(tmp_path, monkeypatch):
    """Windows answers the Downloads known folder (a moved Downloads folder too), so the zip never lands in a
    ~\\Downloads that Windows does not use. Reads the real known folder only; writes nothing."""
    if sys.platform != "win32":
        pytest.fail("the Downloads known folder is a Windows lookup (this suite runs on Windows)")
    for switch in ("BACKPOST_REPLICA", paths.ISOLATED_ENV):  # a sandbox does not ask Windows
        monkeypatch.delenv(switch, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    found = diagnostics.downloads_dir()
    assert found != tmp_path / "Downloads", "Windows did not answer the Downloads known folder id"
    assert found.is_dir()
