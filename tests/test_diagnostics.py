"""The Copy diagnostics zip (backpost/diagnostics.py, Api.copy_diagnostics) and the engine log's 20 MB day cap
(app_engine.Supervisor._log). Every folder a test writes is a tmp folder (one test reads the real Downloads known
folder); every id and name here is made up."""
import datetime as dt
import re
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app_engine, brand, diagnostics

EPIC = "0123456789abcdef0123456789abcdef"  # made up
EPIC2 = "deadbeefdeadbeefdeadbeefdeadbeef"  # made up
STEAM = "76561190000000042"  # made up, 17 digits
USER = "Testuser"
NOW = dt.datetime(2026, 11, 25, 18, 42, 0)
ALLOWED = re.compile(r"^(engine-\d{8}\.txt|crash-[\w.-]+\.txt|build_info\.json|config\.yaml|checks\.txt|manifest\.txt)$")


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


def _build(f, **kw):
    return diagnostics.build(f.dest, NOW, state_dir=f.state, data_dir=f.data, user_name=USER, home=f.home,
                             checks=f"Replay folder: ok: C:\\Users\\{USER}\\Documents\n", build_info=f.info, **kw)


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name).decode("utf-8") for name in zf.namelist()}


def test_the_zip_holds_only_the_allowed_files_with_no_id_user_or_secret(folders):
    path = _build(folders)
    assert path.parent == folders.dest and path.name == "Backpost-diagnostics-20261125-184200.zip"
    members = _members(path)
    assert sorted(members) == ["build_info.json", "checks.txt", "config.yaml", "crash-Backpost.txt",
                               "engine-20261124.txt", "engine-20261125.txt", "manifest.txt"], sorted(members)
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
    )
    members = _members(path)
    for secret in ("AlphaPilot", "BravoWing", "CallerMate"):
        assert secret not in members["engine-20261125.txt"], (secret, members["engine-20261125.txt"])
        assert secret not in members["checks.txt"], (secret, members["checks.txt"])
    assert "display names: no database at no-matches-yet.db" in members["manifest.txt"]
    assert "player display names: 3 distinct" in members["manifest.txt"]


def test_an_unreadable_database_still_gives_the_zip_and_says_so(folders):
    """A broken database is when the zip matters most: it still goes out, the manifest says the names stay."""
    members = _members(_build(folders))  # the fixture's database is junk bytes
    manifest = members["manifest.txt"]
    assert f"display names: not read from {brand.DB_NAME} (DatabaseError" in manifest, manifest
    assert "player display names: 0 distinct, 0 replaced" in members["manifest.txt"]


def test_the_same_id_gets_the_same_tag_in_every_file(folders):
    members = _members(_build(folders))
    assert "old day <id-1>" in members["engine-20261124.txt"]
    assert "id <id-1>" in members["crash-Backpost.txt"] and "Epic:<id-1>" in members["engine-20261125.txt"]


def test_the_manifest_lists_the_files_and_the_redaction_counts(folders):
    manifest = _members(_build(folders))["manifest.txt"]
    for name in ("engine-20261125.txt", "crash-Backpost.txt", "config.yaml", "checks.txt", "build_info.json"):
        assert re.search(rf"^  {re.escape(name)}  \d+ bytes$", manifest, flags=re.M), (name, manifest)
    assert "account ids: 3 distinct" in manifest
    m = re.search(r"user name and user folder: (\d+) replaced", manifest)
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
    ))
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
    ))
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
    cases = [
        ("1MB a", "a" * 1_000_000),
        ("1MB =", "=" * 1_000_000),
        ("1MB unclosed quote", 'token="' + "a" * 1_000_000),
        ("5000 unclosed BEGIN", ("-----" + "BEGIN PRIVATE KEY----- ") * 5_000),
    ]
    for label, sample in cases:
        t0 = time.process_time()
        out = red.text(sample)
        elapsed = time.process_time() - t0
        assert out == sample
        assert elapsed < 1.0, f"{label} took {elapsed:.3f}s CPU"
    assert red.secrets == 0


def test_the_size_cap_drops_the_oldest_engine_log_first(folders, monkeypatch):
    sizes = {n: len(t.encode()) for n, t in _members(_build(folders)).items() if n != "manifest.txt"}
    monkeypatch.setattr(diagnostics, "SIZE_CAP", sum(sizes.values()) - 1)
    members = _members(_build(folders))
    assert "engine-20261124.txt" not in members and "engine-20261125.txt" in members
    assert "left out (size cap" in members["manifest.txt"] and "engine-20261124.txt" in members["manifest.txt"]


def test_a_second_zip_in_the_same_second_gets_its_own_name(folders):
    first, second = _build(folders), _build(folders)
    assert first != second and first.is_file() and second.is_file()
    assert not list(folders.dest.glob("*.part"))


def test_api_copy_diagnostics_saves_copies_and_logs_one_line(folders, monkeypatch):
    from backpost import app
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
    assert reply == {"ok": False, "path": "", "text": "Couldn't save the diagnostics zip: Access is denied."}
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


def test_the_clipboard_call_passes_the_path_in_the_environment_only(tmp_path):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return SimpleNamespace(returncode=0, stderr=b"")
    zip_path = tmp_path / "a b's.zip"
    assert diagnostics.copy_file_to_clipboard(zip_path, run=run) is None
    assert str(zip_path) not in " ".join(seen["cmd"]) and seen["env"][diagnostics.CLIP_ENV] == str(zip_path)
    assert diagnostics.copy_file_to_clipboard(zip_path, run=lambda c, **k: SimpleNamespace(
        returncode=1, stderr=b"no clipboard")) == "powershell exit 1: no clipboard"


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
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    found = diagnostics.downloads_dir()
    assert found != tmp_path / "Downloads", "Windows did not answer the Downloads known folder id"
    assert found.is_dir()
