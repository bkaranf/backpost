"""List, and only with --delete remove, stray plaintext copies of config.yaml that may
hold a ballchasing token. Paths come only from the command line (no path is built in).

    python tools/strip_token_copies.py <path> [<path> ...]            list: size and whether a token value is there
    python tools/strip_token_copies.py --delete <path> [<path> ...]   remove them

--delete removes only paths that exist, are regular files (not links, not folders) and whose name starts with
"config.yaml". When any path fails that check the run refuses (exit 2) and deletes nothing. Each path is printed
before it is removed. The token value itself is never printed."""
from __future__ import annotations

import argparse
import os
import re
import stat
import sys

PREFIX = "config.yaml"
_TOKEN_LINE = re.compile(r"^ballchasing_token[ \t]*:[ \t]*(.*)$")


def _has_token(path: str) -> bool:
    """True when the file has a top-level ballchasing_token line with a non-empty value."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _TOKEN_LINE.match(line.rstrip("\r\n"))
                if not m:
                    continue
                value = re.sub(r"(^|[ \t])#.*$", "", m.group(1)).strip()
                if value not in ("", '""', "''", "null", "~"):
                    return True
    except OSError:
        return False
    return False


def _refusal(path: str) -> str | None:
    """Why `path` may not be deleted, or None when it may."""
    if not os.path.basename(path).startswith(PREFIX):  # a trailing slash gives "" and is refused too
        return f"name does not start with {PREFIX}"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "does not exist"
    except OSError as exc:
        return f"cannot be read ({type(exc).__name__})"
    if stat.S_ISLNK(st.st_mode):
        return "is a link"
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--delete", action="store_true", help="remove the listed copies (default: list only)")
    parser.add_argument("paths", nargs="+", help="explicit config.yaml copies")
    args = parser.parse_args(argv)
    seen: set[str] = set()
    paths = []
    for path in args.paths:  # the same file named twice is listed and removed once
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            paths.append(path)

    refused = []
    for path in paths:
        why = _refusal(path)
        if why is None:
            size = os.path.getsize(path)
            token = "token value: yes" if _has_token(path) else "token value: no"
            print(f"{path}  {size} bytes  {token}", flush=True)
        else:
            print(f"{path}  refused: {why}", flush=True)
            refused.append(path)
    if not args.delete:
        print("list only (nothing deleted); add --delete to remove them", flush=True)
        return 0
    if refused:
        print(f"refused: {len(refused)} path(s) fail the check; nothing deleted", flush=True)
        return 2
    for path in paths:
        if _refusal(path) is not None:  # changed since the check: stop, delete nothing more
            print(f"{path}  changed since the check; stopping", flush=True)
            return 2
        print(f"deleting {path}", flush=True)
        os.remove(path)
    print(f"deleted {len(paths)} file(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
