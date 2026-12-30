"""The gate lint of one rule: no `except` in the product drops its error without a log line.

Usage: python tools/lint_silent_except.py [--root PATH] [--allow FILE]

An AST pass (no regex on the source text) over <root>/backpost/**/*.py. The rule:
- A handler is silent when nothing in its body (nested statements included) does one of these:
  1. logs: a call whose dotted name ends in `warn`, `_log_exc` or `print`, or has a part that starts with `log`
     (leading `_` and case ignored): `logutil.warn(...)`, `log.warning(...)`, `logging.exception(...)`, `self._log(...)`;
  2. re-raises: any `raise` statement;
  3. uses its error: a read of the bound name (`except OSError as exc:` and then `exc` read), so it returns or
     stores the error for a caller that reports it.
- A bare `except:` follows the same rule (its type reads `<bare>`).
The site key is (file, enclosing qualified name, caught type): `backpost/x.py | Class.method | OSError`. The
enclosing name is the chain of classes and functions around the handler, `<module>` at the top level. The caught
type is the source text of the `except` expression without outer brackets (`OSError, ValueError`). No line numbers.

Allow list (default tools/lint_silent_except.allow): one site per line, `file | qualname | type | reason`; `#`
starts a comment line. An entry covers every silent handler with that key. An entry that matches no silent handler
now is stale, and a stale entry fails like a new finding, so the list cannot rot. An entry whose file is absent
from the tree is not stale (one list serves the private and the public tree).

Output: one line per finding, `path:line: function: reason`, then one line per stale entry, then the verdict line
`silent except: ok (N allowed sites, M entries)` or `silent except: FAIL ...`. Exit 0 when every silent handler is
on the list and no entry is stale, else 1 (2 for a bad allow-list line or an unreadable file).
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

PACKAGE = "backpost"
ALLOW_DEFAULT = Path(__file__).resolve().with_name("lint_silent_except.allow")
LOG_ENDS = ("warn", "_log_exc", "print")


class AllowError(ValueError):
    """A line of the allow list that is not `file | qualname | type | reason`."""


def _dotted(func):
    """The parts of a call's dotted name, outer first: `self._log.warn` -> ['self', '_log', 'warn']."""
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return parts[::-1]


def _logs(call):
    parts = _dotted(call.func)
    return bool(parts) and (parts[-1] in LOG_ENDS or any(p.lstrip("_").lower().startswith("log") for p in parts))


def handled(handler):
    """True when the handler logs, re-raises or reads its bound name (the module docstring's rule)."""
    for statement in handler.body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Raise):
                return True
            if isinstance(node, ast.Call) and _logs(node):
                return True
            if (handler.name and isinstance(node, ast.Name) and node.id == handler.name
                    and isinstance(node.ctx, ast.Load)):
                return True
    return False


def caught(handler):
    """The caught type as the allow list keys it: `<bare>`, `OSError`, `OSError, ValueError`."""
    if handler.type is None:
        return "<bare>"
    text = ast.unparse(handler.type)
    if isinstance(handler.type, ast.Tuple) and text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    return text


class _Finder(ast.NodeVisitor):
    def __init__(self):
        self.scope, self.found = [], []

    def _scoped(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scoped

    def visit_ExceptHandler(self, node):
        if not handled(node):
            self.found.append((node.lineno, ".".join(self.scope) or "<module>", caught(node)))
        self.generic_visit(node)


def silent_handlers(root):
    """[(rel_path, line, qualname, type)] for every silent handler under <root>/backpost, sorted by file and line."""
    root = Path(root)
    out = []
    for path in sorted((root / PACKAGE).rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        finder = _Finder()
        finder.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        out.extend((rel, line, qual, kind) for line, qual, kind in finder.found)
    return out


def read_allow(path):
    """{(file, qualname, type): reason} from the allow list; a missing file is an empty list."""
    path = Path(path)
    allow = {}
    if not path.is_file():
        return allow
    for no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        parts = [p.strip() for p in text.split(" | ", 3)]
        if len(parts) != 4 or not all(parts):
            raise AllowError(f"{path.name}:{no}: want `file | qualname | type | reason`: {text[:120]}")
        key = tuple(parts[:3])
        if key in allow:
            raise AllowError(f"{path.name}:{no}: entry given twice: {' | '.join(key)}")
        allow[key] = parts[3]
    return allow


def lint(root, allow_path=ALLOW_DEFAULT):
    """(new, stale, allowed): new = silent handlers whose key is not on the list, as (file, line, qualname, type);
    stale = allow keys no silent handler has now; allowed = the number of silent handlers the list covers."""
    allow = read_allow(allow_path)
    sites = silent_handlers(root)
    new = [s for s in sites if (s[0], s[2], s[3]) not in allow]
    seen = {(s[0], s[2], s[3]) for s in sites}
    # An entry for a file this tree lacks is not stale: one list serves the private and the public tree
    stale = [key for key in allow if key not in seen and (Path(root) / key[0]).is_file()]
    return new, stale, len(sites) - len(new)


def report(root, allow_path=ALLOW_DEFAULT):
    """(exit code, output lines) of one lint run; the last line is the verdict."""
    try:
        new, stale, allowed = lint(root, allow_path)
        entries = len(read_allow(allow_path))
    except (AllowError, OSError, SyntaxError, UnicodeDecodeError) as error:
        return 2, [f"silent except: FAIL {type(error).__name__}: {error}"[:300]]
    lines = [f"{rel}:{line}: {qual}: except {kind} drops its error (no log, raise or use)"
             for rel, line, qual, kind in new]
    lines += [f"{Path(allow_path).name}: stale: {' | '.join(key)} (no such silent handler now)" for key in stale]
    if new or stale:
        first = lines[0]
        lines.append(f"silent except: FAIL {len(new)} new, {len(stale)} stale; first: {first}"[:300])
        return 1, lines
    lines.append(f"silent except: ok ({allowed} allowed sites, {entries} entries)")
    return 0, lines


def main(argv=None):
    p = argparse.ArgumentParser(prog="lint_silent_except.py",
                                description="no except in backpost/ drops its error without a log line")
    p.add_argument("--root", default=str(Path(__file__).resolve().parents[1]),
                   help="the tree that holds backpost/ (default: this script's checkout)")
    p.add_argument("--allow", default=str(ALLOW_DEFAULT), help="the allow list (default: %(default)s)")
    args = p.parse_args(argv)
    code, lines = report(Path(args.root), Path(args.allow))
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
