#!/usr/bin/env python3
"""Lint: RLS policies call ``auth.<fn>()`` through ``(select ...)`` (initplan).

Why
---
Inside ``USING``/``WITH CHECK`` of a row level security policy, ``auth.uid()``
(and ``auth.role()``, ``auth.jwt()``, ``auth.email()``) is a ``STABLE`` function
whose value does not depend on the row. Called bare, the Postgres planner does
not hoist it into an *InitPlan* and evaluates it once per scanned row. On a feed
or list that scans thousands of rows under RLS that becomes thousands of function
calls per query. The semantically identical form that keeps one evaluation per
query wraps the call in a sub-select::

    USING (user_id = auth.uid())              -- bare: evaluated per row
    USING (user_id = (select auth.uid()))     -- ok:   InitPlan, once per query

Supabase documents this and its database advisor flags it on a live database
(``auth_rls_initplan``). This lint catches it statically, in the migration files,
before anything is applied: in pre-commit and in CI.

The regrowth problem
--------------------
Fixing every policy once is not enough. Later migrations recreate policies with
``DROP POLICY`` + ``CREATE POLICY`` and, by copying older SQL, bring the bare form
back. The lint therefore judges the EFFECTIVE definition of every policy.

Effective state (last definition wins)
--------------------------------------
Migrations are replayed in file-name order (the order the Supabase CLI applies
them): ``CREATE POLICY`` defines, ``ALTER POLICY ... USING/WITH CHECK`` replaces
only the clause it names, ``ALTER POLICY ... RENAME TO`` renames, ``DROP POLICY``
removes. A bare policy fixed by a later migration does not fail. SQL built in
dynamic strings (``format(...)``/``EXECUTE``) is not read. Only the top level of
the migrations directory is scanned (``rollback/``, ``_archive/`` are ignored).

Scope and heuristic
-------------------
* Only the schemas given with ``--schema`` (default ``public``). An unqualified
  table counts as ``public``.
* Only the ``USING`` and ``WITH CHECK`` expressions are inspected, extracted by
  parenthesis balancing that respects string literals.
* A call ``auth.(uid|role|jwt|email)()`` is BARE when the text right before it
  does not end in ``( select`` (case-insensitive, any spacing). That accepts both
  the hand-written ``(select auth.uid())`` and what Postgres renders back,
  ``( SELECT auth.uid() AS uid)``.

Baseline
--------
Bare policies written before the lint live in migrations that were already
applied and are not rewritten. ``--emit-baseline FILE`` freezes today's
violations; ``--baseline FILE`` tolerates them and fails only on NEW ones (a new
bare policy, or a frozen policy recreated bare by a later migration).

Usage::

    check-rls-initplan [--migrations-dir supabase/migrations] [--schema public]
                       [--baseline FILE | --emit-baseline FILE]

Exit codes: 0 ok, 1 violation (one ``rls_initplan_violation:`` line per hit on
stderr), 2 read error. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Final, NamedTuple

DEFAULT_MIGRATIONS_DIR: Final[str] = "supabase/migrations"

EXIT_OK: Final[int] = 0
EXIT_VIOLATION: Final[int] = 1
EXIT_READ_ERROR: Final[int] = 2

_GATE: Final[str] = "rls_initplan"

# ``CREATE POLICY <name> ON [schema.]<table>``. Groups: 1/2 name (quoted/bare),
# 3 optional schema. Tolerates line breaks between the name and ``ON``.
_CREATE_POLICY_RE: Final[re.Pattern[str]] = re.compile(
    r"CREATE\s+POLICY\s+"
    r"(?:\"([^\"]+)\"|([A-Za-z_]\w*))"
    r"\s+ON\s+"
    r"(?:\"?([A-Za-z_]\w*)\"?\s*\.\s*)?"
    r"(?:\"?[A-Za-z_]\w*\"?)",
    re.IGNORECASE,
)
# ``ALTER POLICY`` / ``DROP POLICY [IF EXISTS]``. Groups: 1/2 name, 3 schema, 4 table.
_ALTER_POLICY_RE: Final[re.Pattern[str]] = re.compile(
    r"ALTER\s+POLICY\s+"
    r"(?:\"([^\"]+)\"|([A-Za-z_]\w*))"
    r"\s+ON\s+"
    r"(?:\"?([A-Za-z_]\w*)\"?\s*\.\s*)?"
    r"\"?([A-Za-z_]\w*)\"?",
    re.IGNORECASE,
)
_DROP_POLICY_RE: Final[re.Pattern[str]] = re.compile(
    r"DROP\s+POLICY\s+(?:IF\s+EXISTS\s+)?"
    r"(?:\"([^\"]+)\"|([A-Za-z_]\w*))"
    r"\s+ON\s+"
    r"(?:\"?([A-Za-z_]\w*)\"?\s*\.\s*)?"
    r"\"?([A-Za-z_]\w*)\"?",
    re.IGNORECASE,
)
_RENAME_TO_RE: Final[re.Pattern[str]] = re.compile(
    r"\bRENAME\s+TO\s+(?:\"([^\"]+)\"|([A-Za-z_]\w*))", re.IGNORECASE
)
_TABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"\bON\s+(?:\"?[A-Za-z_]\w*\"?\s*\.\s*)?\"?([A-Za-z_]\w*)\"?", re.IGNORECASE
)
_AUTH_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"auth\.(uid|role|jwt|email)\s*\(\s*\)", re.IGNORECASE
)
# Text right before a WRAPPED call ends in ``( select``.
_WRAPPED_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"\(\s*select\s+\Z", re.IGNORECASE)
_USING_RE: Final[re.Pattern[str]] = re.compile(r"\bUSING\b", re.IGNORECASE)
_WITH_CHECK_RE: Final[re.Pattern[str]] = re.compile(r"\bWITH\s+CHECK\b", re.IGNORECASE)
_NON_ASCII_RUN_RE: Final[re.Pattern[str]] = re.compile(r"[^\x00-\x7f]+")


class PolicyDef(NamedTuple):
    schema: str
    table: str
    name: str
    file: Path
    using_expr: str | None
    with_check_expr: str | None


class PolicyEvent(NamedTuple):
    """A statement that changes a policy, in the order it was applied."""

    kind: str  # "create" | "alter" | "drop"
    order: tuple[str, int]  # (file name, offset in the file)
    schema: str
    table: str
    name: str
    file: Path
    using_expr: str | None = None
    with_check_expr: str | None = None
    rename_to: str | None = None


class Violation(NamedTuple):
    file: Path
    table: str
    policy: str
    clause: str
    fn: str
    snippet: str


def _emit_read_error(reason: str) -> int:
    print(f"{_GATE}_error: {reason}", file=sys.stderr)
    return EXIT_READ_ERROR


def _identity(schema: str, table: str, name: str) -> tuple[str, str, str]:
    """Policy identity key, robust to encoding drift in non-ASCII names.

    The same accented policy name can reach the files with different encodings
    (for example a dump with mojibake and a later hand-written fix). Comparing the
    literal name would then fail to collapse the SAME policy. Every run of
    non-ASCII characters becomes a single ``~`` in the key; reported names are
    left untouched.
    """
    return tuple(_NON_ASCII_RUN_RE.sub("~", s) for s in (schema, table, name))  # type: ignore[return-value]


def _extract_paren_group(text: str, start: int) -> tuple[str, int] | None:
    """Content of the parenthesis group starting at or after *start*.

    Only whitespace may sit between *start* and the ``(``. Respects nesting and
    single-quoted literals (``''`` escapes). ``None`` if unbalanced or absent.
    """
    i, n = start, len(text)
    while i < n and text[i] != "(":
        if not text[i].isspace():
            return None
        i += 1
    if i >= n:
        return None
    depth, in_str, content_start = 0, False, i + 1
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[content_start:i], i + 1
        i += 1
    return None


def _statement_end(text: str, start: int) -> int:
    """Index of the ``;`` that ends the statement (depth 0), or the end of text."""
    i, n, depth, in_str = start, len(text), 0, False
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            return i
        i += 1
    return n


def _clause_expr(stmt: str, keyword_re: re.Pattern[str]) -> str | None:
    match = keyword_re.search(stmt)
    if match is None:
        return None
    grp = _extract_paren_group(stmt, match.end())
    return grp[0] if grp else None


def _name(match: re.Match[str]) -> str:
    return (match.group(1) or match.group(2) or "").strip().lower()


def extract_events(sql_text: str, path: Path) -> list[PolicyEvent]:
    """CREATE/ALTER/DROP POLICY statements of one migration, with positions."""
    events: list[PolicyEvent] = []
    for m in _CREATE_POLICY_RE.finditer(sql_text):
        stmt = sql_text[m.start():_statement_end(sql_text, m.end())]
        tbl = _TABLE_RE.search(stmt)
        events.append(PolicyEvent(
            "create", (path.name, m.start()),
            (m.group(3) or "public").strip().lower(),
            (tbl.group(1) if tbl else "").strip().lower(),
            _name(m), path,
            _clause_expr(stmt, _USING_RE), _clause_expr(stmt, _WITH_CHECK_RE),
        ))
    for m in _ALTER_POLICY_RE.finditer(sql_text):
        rest = sql_text[m.end():_statement_end(sql_text, m.end())]
        rename = _RENAME_TO_RE.search(rest)
        events.append(PolicyEvent(
            "alter", (path.name, m.start()),
            (m.group(3) or "public").strip().lower(), m.group(4).strip().lower(),
            _name(m), path,
            None if rename else _clause_expr(rest, _USING_RE),
            None if rename else _clause_expr(rest, _WITH_CHECK_RE),
            (rename.group(1) or rename.group(2)).strip().lower() if rename else None,
        ))
    for m in _DROP_POLICY_RE.finditer(sql_text):
        events.append(PolicyEvent(
            "drop", (path.name, m.start()),
            (m.group(3) or "public").strip().lower(), m.group(4).strip().lower(),
            _name(m), path,
        ))
    return events


def effective_policies(events: list[PolicyEvent]) -> list[PolicyDef]:
    """Replay the history in order and return each policy's effective definition."""
    state: dict[tuple[str, str, str], PolicyDef] = {}
    for ev in sorted(events, key=lambda e: e.order):
        ident = _identity(ev.schema, ev.table, ev.name)
        if ev.kind == "create":
            state[ident] = PolicyDef(ev.schema, ev.table, ev.name, ev.file,
                                     ev.using_expr, ev.with_check_expr)
        elif ev.kind == "drop":
            state.pop(ident, None)
        elif ident in state:
            current = state.pop(ident)
            if ev.rename_to:
                state[_identity(ev.schema, ev.table, ev.rename_to)] = current._replace(name=ev.rename_to)
                continue
            state[ident] = current._replace(
                file=ev.file,
                using_expr=ev.using_expr if ev.using_expr is not None else current.using_expr,
                with_check_expr=(ev.with_check_expr if ev.with_check_expr is not None
                                 else current.with_check_expr),
            )
    return list(state.values())


def _snippet(expr: str) -> str:
    collapsed = re.sub(r"\s+", " ", expr).strip()
    return collapsed[:120] + ("…" if len(collapsed) > 120 else "")


def raw_auth_calls(expr: str) -> list[str]:
    """Bare auth calls in *expr*, as ``auth.<fn>()`` names."""
    out: list[str] = []
    for m in _AUTH_CALL_RE.finditer(expr):
        if not _WRAPPED_PREFIX_RE.search(expr[: m.start()]):
            out.append(f"auth.{m.group(1).lower()}()")
    return out


def find_violations(policy: PolicyDef) -> list[Violation]:
    found: list[Violation] = []
    seen: set[tuple[str, str]] = set()
    for clause, expr in (("USING", policy.using_expr), ("WITH CHECK", policy.with_check_expr)):
        if not expr:
            continue
        for fn in raw_auth_calls(expr):
            if (clause, fn) in seen:
                continue
            seen.add((clause, fn))
            found.append(Violation(policy.file, policy.table, policy.name, clause, fn, _snippet(expr)))
    return found


def _baseline_key(v: Violation) -> str:
    """Stable key of a violation (the snippet is illustrative only)."""
    return f"{v.file.name} table={v.table} policy={v.policy} clause={v.clause} fn={v.fn}"


def check_rls_initplan(
    migrations_dir: Path,
    schemas: frozenset[str] = frozenset({"public"}),
    baseline: Path | None = None,
    emit_baseline: Path | None = None,
) -> int:
    frozen: set[str] = set()
    if baseline is not None and emit_baseline is None:
        try:
            raw = json.loads(baseline.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return _emit_read_error(f"cannot read baseline {baseline}: {exc}")
        if not isinstance(raw, dict) or not isinstance(raw.get("violations"), list):
            return _emit_read_error(f'baseline {baseline} must be {{"violations": [...]}}')
        frozen = {str(item) for item in raw["violations"]}

    if not migrations_dir.is_dir():
        return _emit_read_error(f"migrations directory not found: {migrations_dir}")
    try:
        sql_files = sorted(p for p in migrations_dir.glob("*.sql") if p.is_file())
    except OSError as exc:
        return _emit_read_error(f"cannot list {migrations_dir}: {exc}")

    events: list[PolicyEvent] = []
    for path in sql_files:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            return _emit_read_error(f"{path} is not valid UTF-8: {exc}")
        except OSError as exc:
            return _emit_read_error(f"cannot read {path}: {exc}")
        events.extend(extract_events(text, path))

    violations: list[Violation] = []
    for policy in effective_policies(events):
        if policy.schema in schemas:
            violations.extend(find_violations(policy))

    if emit_baseline is not None:
        keys = sorted({_baseline_key(v) for v in violations})
        payload = {
            "_comment": "Bare auth.<fn>() policies frozen when the lint was adopted. "
                        "Grow it only on purpose.",
            "violations": keys,
        }
        try:
            emit_baseline.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
        except OSError as exc:
            return _emit_read_error(f"cannot write {emit_baseline}: {exc}")
        print(f"baseline: {len(keys)} violations frozen in {emit_baseline}")
        return EXIT_OK

    gone = frozen - {_baseline_key(v) for v in violations}
    violations = [v for v in violations if _baseline_key(v) not in frozen]
    if violations:
        violations.sort(key=lambda v: (str(v.file), v.table, v.policy, v.clause, v.fn))
        for v in violations:
            print(
                f"{_GATE}_violation: file={v.file.as_posix()} table={v.table} policy={v.policy} "
                f"clause={v.clause} fn={v.fn} :: {v.snippet}",
                file=sys.stderr,
            )
        print(
            "\n  Wrap the call in a sub-select so Postgres evaluates it once per query:"
            "\n    USING (user_id = (select auth.uid()))",
            file=sys.stderr,
        )
        return EXIT_VIOLATION

    if gone:
        print(f"note: {len(gone)} baseline entries no longer occur; regenerate the baseline to tighten it")
    print(
        "OK: no bare auth.<fn>() call in the effective RLS policies"
        + (f" ({len(frozen - gone)} frozen in baseline)" if frozen else "")
    )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check-rls-initplan",
        description="Fail when the effective definition of an RLS policy calls auth.<fn>() "
                    "without (select ...), which loses the initplan optimization.",
    )
    parser.add_argument("--migrations-dir", default=DEFAULT_MIGRATIONS_DIR,
                        help=f"migrations directory (default: {DEFAULT_MIGRATIONS_DIR})")
    parser.add_argument("--schema", action="append", dest="schemas", metavar="NAME",
                        help="schema to check (repeatable; default: public)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--baseline", help="JSON of frozen violations; only new ones fail")
    group.add_argument("--emit-baseline", help="write the current violations as a baseline and exit 0")
    args = parser.parse_args(argv)
    return check_rls_initplan(
        Path(args.migrations_dir),
        schemas=frozenset(s.lower() for s in (args.schemas or ["public"])),
        baseline=Path(args.baseline) if args.baseline else None,
        emit_baseline=Path(args.emit_baseline) if args.emit_baseline else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
