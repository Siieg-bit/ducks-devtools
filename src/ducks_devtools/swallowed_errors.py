#!/usr/bin/env python3
"""Lint: a NEW migration does not swallow errors in ``EXCEPTION WHEN OTHERS``.

Why
---
``EXCEPTION WHEN OTHERS THEN NULL`` (or ``RETURN NEW``, or a default value)
turns any failure into silence. ``RAISE WARNING``/``NOTICE``/``LOG`` do not help
either: with a production ``log_min_messages`` above them, or on a managed host
whose logs nobody reads, the message goes nowhere. The function "works", the
data is wrong, and nobody can tell when it started.

Rule (new migrations only; files under ``rollback/`` are skipped because they
restore old bytes on purpose)
-----------------------------
Every ``WHEN ... OTHERS ... THEN`` handler, in a function/procedure body or in a
``DO`` block, must do ONE of these inside the handler:

* re-raise: a ``RAISE`` that is not ``WARNING``/``NOTICE``/``LOG``/``INFO``/
  ``DEBUG`` (``RAISE;``, ``RAISE EXCEPTION ...``, ``RAISE USING ...``);
* read the error to carry it on: ``SQLERRM``, ``SQLSTATE`` or
  ``GET STACKED DIAGNOSTICS`` (store it in a jobs/alerts table, return it to the
  caller). Known limit: the lint does not follow the variable afterwards;
* call one of your own logging functions, named with ``--log-function``
  (for example ``--log-function log_failure``).

Catching the exact condition (``WHEN invalid_text_representation THEN``) is not
checked. To swallow on purpose, write ``-- swallow-ok: <reason>`` inside the
handler or on the line right above the ``WHEN`` (the reason is mandatory).

Usage::

    check-swallowed-errors --staged                     # pre-commit
    check-swallowed-errors --added-since origin/main    # CI
    check-swallowed-errors path/to/file.sql ...

Exit codes: 0 ok, 1 violation (file, line and snippet on stderr), 2 runtime error.
Standard library only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_DIRS: Final[tuple[str, ...]] = ("supabase/migrations",)

_RE_TOKEN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*|;|\S")
_RE_DOLLAR: Final[re.Pattern[str]] = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")
_RE_RERAISE: Final[re.Pattern[str]] = re.compile(
    r"\bRAISE\b(?!\s+(?:WARNING|NOTICE|LOG|INFO|DEBUG)\b)", re.IGNORECASE
)
_RE_READS_ERROR: Final[re.Pattern[str]] = re.compile(
    r"\bSQLERRM\b|\bSQLSTATE\b|\bGET\s+STACKED\s+DIAGNOSTICS\b", re.IGNORECASE
)
_RE_ESCAPE: Final[re.Pattern[str]] = re.compile(r"--[ \t]*swallow-ok[ \t]*:[ \t]*\S", re.IGNORECASE)
_OPENS: Final[frozenset[str]] = frozenset({"BEGIN", "CASE"})
_OPENS_UNLESS_END: Final[frozenset[str]] = frozenset({"IF", "LOOP"})

EXIT_OK: Final[int] = 0
EXIT_VIOLATION: Final[int] = 1
EXIT_ERROR: Final[int] = 2


@dataclass(frozen=True)
class Violation:
    line: int
    snippet: str


def _emit_error(reason: str) -> int:
    print(f"swallowed_errors_error: {reason}", file=sys.stderr)
    return EXIT_ERROR


def neutralize(sql: str) -> str:
    """Blank out comments and ``'...'`` literals (same length) and erase only the
    ``$tag$`` MARKERS: a function body between them is code and must be read."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", sql[i:j]))
            i = j
            continue
        c = sql[i]
        if c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'" and j + 1 < n and sql[j + 1] == "'":
                    j += 2
                    continue
                if sql[j] == "'":
                    break
                j += 1
            j = min(j + 1, n)
            out.append(re.sub(r"[^\n]", " ", sql[i:j]))
            i = j
            continue
        if c == "$":
            m = _RE_DOLLAR.match(sql, i)
            if m:
                out.append(" " * len(m.group(0)))
                i = m.end()
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _log_re(log_functions: tuple[str, ...]) -> re.Pattern[str] | None:
    if not log_functions:
        return None
    names = "|".join(re.escape(f) for f in log_functions)
    return re.compile(rf"\b(?:{names})\b", re.IGNORECASE)


def violations(sql: str, log_functions: tuple[str, ...] = ()) -> list[Violation]:
    """``WHEN ... OTHERS ... THEN`` handlers that swallow the failure without a trace."""
    clean = neutralize(sql)
    log_re = _log_re(log_functions)
    toks = [(m.group(0), m.start(), m.end()) for m in _RE_TOKEN.finditer(clean)]
    up = [t[0].upper() for t in toks]
    found: list[Violation] = []
    for k, tok in enumerate(up):
        if tok != "WHEN":
            continue
        j = k + 1
        condition: list[str] = []
        while j < len(up) and up[j] != "THEN" and j - k < 60:
            condition.append(up[j])
            j += 1
        if j >= len(up) or up[j] != "THEN" or "OTHERS" not in condition:
            continue
        # The handler body runs until the next WHEN or the END at depth 0.
        depth = 0
        e = j + 1
        while e < len(up):
            t = up[e]
            if t in _OPENS:
                depth += 1
            elif t in _OPENS_UNLESS_END and up[e - 1] != "END":
                depth += 1
            elif t == "END":
                if e + 1 < len(up) and up[e + 1] in ("IF", "LOOP", "CASE"):
                    depth -= 1
                    e += 1
                else:
                    if depth == 0:
                        break
                    depth -= 1
            elif t == "WHEN" and depth == 0:
                break
            e += 1
        body_start = toks[j][2]
        body_end = toks[e][1] if e < len(toks) else len(clean)
        body = clean[body_start:body_end]
        if (_RE_RERAISE.search(body) or _RE_READS_ERROR.search(body)
                or (log_re is not None and log_re.search(body))):
            continue
        line_start = sql.rfind("\n", 0, toks[k][1]) + 1
        prev_line_start = sql.rfind("\n", 0, max(line_start - 1, 0)) + 1
        if _RE_ESCAPE.search(sql[prev_line_start:body_end]):
            continue
        line = sql.count("\n", 0, toks[k][1]) + 1
        snippet = re.sub(r"\s+", " ", sql[toks[k][1]:body_end]).strip()[:120]
        found.append(Violation(line, snippet))
    return found


def _repo_root() -> Path:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=False)
    except OSError:
        return Path.cwd()
    top = out.stdout.strip()
    return Path(top) if out.returncode == 0 and top else Path.cwd()


def is_migration_path(rel_posix: str, dirs: tuple[str, ...]) -> bool:
    """Top level of a migration directory only: rollback/ is not checked."""
    if not rel_posix.endswith(".sql"):
        return False
    parent = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else ""
    return parent in {d.strip("/").replace("\\", "/") for d in dirs}


def _git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str] | int:
    try:
        done = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", cwd=str(root), check=False)
    except OSError as exc:
        return _emit_error(f"cannot run git: {exc}")
    if done.returncode != 0:
        return _emit_error(f"git {' '.join(args[:2])} exited with {done.returncode}: "
                           f"{(done.stderr or '').strip()[:200]}")
    return done


def added_files(root: Path, diff_args: list[str], from_index: bool,
                dirs: tuple[str, ...]) -> dict[str, str] | int:
    """``{path: content}`` of ADDED migrations, read from the index or the tree."""
    listing = _git(root, ["diff", *diff_args, "--name-only", "--diff-filter=A"])
    if isinstance(listing, int):
        return listing
    contents: dict[str, str] = {}
    for rel in (line.strip() for line in listing.stdout.splitlines()):
        if not rel or not is_migration_path(rel, dirs):
            continue
        if from_index:
            blob = _git(root, ["show", f":{rel}"])
            if isinstance(blob, int):
                return blob
            contents[rel] = blob.stdout
        else:
            try:
                contents[rel] = (root / rel).read_text(encoding="utf-8")
            except OSError as exc:
                return _emit_error(f"cannot read {rel}: {exc}")
    return contents


def check(contents: dict[str, str], label: str, log_functions: tuple[str, ...] = ()) -> int:
    bad = {rel: v for rel, sql in sorted(contents.items()) if (v := violations(sql, log_functions))}
    if not bad:
        print(f"OK: no new migration swallows errors in WHEN OTHERS ({label})")
        return EXIT_OK
    print("swallowed_error_violation: WHEN OTHERS that neither re-raises, reads the error "
          "nor logs it", file=sys.stderr)
    for rel, items in bad.items():
        for v in items:
            print(f"  - {rel}:{v.line}: {v.snippet}", file=sys.stderr)
    print(
        "\n  Re-raise (RAISE;), catch the exact condition (WHEN unique_violation THEN),"
        "\n  record SQLSTATE/SQLERRM somewhere someone reads, or call a logging function"
        "\n  passed with --log-function. Swallowing on purpose: '-- swallow-ok: <reason>'.",
        file=sys.stderr,
    )
    return EXIT_VIOLATION


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check-swallowed-errors",
        description="Fail when a new migration swallows errors in EXCEPTION WHEN OTHERS.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="new migrations in the git index")
    mode.add_argument("--added-since", metavar="REF", help="migrations added since REF (CI)")
    parser.add_argument("--dir", action="append", dest="dirs", metavar="PATH",
                        help=f"migration directory relative to the repo root "
                             f"(repeatable; default: {DEFAULT_DIRS[0]})")
    parser.add_argument("--log-function", action="append", dest="log_functions", metavar="NAME",
                        help="a function whose call inside the handler counts as a trace (repeatable)")
    parser.add_argument("files", nargs="*", help=".sql files to check")
    args = parser.parse_args(argv)
    dirs = tuple(args.dirs) if args.dirs else DEFAULT_DIRS
    logs = tuple(args.log_functions or ())

    if args.staged or args.added_since:
        root = _repo_root()
        if args.staged:
            contents = added_files(root, ["--cached"], True, dirs)
            label = "staged"
        else:
            contents = added_files(root, [f"{args.added_since}...HEAD"], False, dirs)
            label = f"added since {args.added_since}"
        if isinstance(contents, int):
            return contents
        return check(contents, label, logs)

    if not args.files:
        parser.print_usage(sys.stderr)
        return EXIT_ERROR
    read: dict[str, str] = {}
    for name in args.files:
        try:
            read[name] = Path(name).read_text(encoding="utf-8")
        except OSError as exc:
            return _emit_error(f"cannot read {name}: {exc}")
    return check(read, "files", logs)


if __name__ == "__main__":
    raise SystemExit(main())
