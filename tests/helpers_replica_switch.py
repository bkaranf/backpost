"""The two variables that turn the fake PsyNet on. The rule (a security finding of the 0.2.7 package audit): the
switch BACKPOST_FAKE_PSYNET works only in the replica sandbox, so only beside BACKPOST_REPLICA=1, never in normal
play."""

# (the switch is set, BACKPOST_REPLICA or None when absent): pairs outside the replica sandbox (normal play)
NORMAL_PLAY = [(True, None), (True, ""), (True, "0"), (True, "true"), (True, "1 "), (False, None), (False, "0")]
# Including BACKPOST_REPLICA=1 without BACKPOST_FAKE_PSYNET, where psynet.replica_fake() is still None
NO_FAKE_PSYNET = [*NORMAL_PLAY, (False, "1")]


def set_switch(monkeypatch, path, switch=True, replica="1"):
    """The environment of one pair, the replica sandbox's by default; `path` is the fake file."""
    for key, value in (("BACKPOST_FAKE_PSYNET", str(path) if switch else None), ("BACKPOST_REPLICA", replica)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
