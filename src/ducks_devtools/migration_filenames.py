#!/usr/bin/env python3
"""Lint: new migration files use a UTC timestamp prefix and never collide.

Why
---
When several people (or coding agents) add migrations to the same tree in
parallel, sequential numbering (``0104_add_index.sql``) is a read-then-write
race: everyone looks for the highest number and writes ``max + 1``. Two
contributors who look at the same moment pick the same number. Renumbering
afterwards does not help, because the file may already be applied and referenced
elsewhere.

The fix is the one Rails, Django, Flyway and the Supabase CLI already use: the
name carries a UTC timestamp, not a counter, so nobody has to read the directory
to pick a name.

Convention (new files only)
---------------------------
``YYYYMMDDHHMMSS_snake_case_slug.sql``

    supabase/migrations/20260731061500_add_report_cover.sql
    supabase/migrations/rollback/20260731061500_rollback_add_report_cover.sql

* prefix = 14 digits, the UTC time the file was created;
* an optional rollback file lives in ``<dir>/rollback/`` and reuses the prefix
  of the migration it reverts, with a ``rollback_`` slug;
* the slug is ``[a-z0-9_]`` only (file names travel through shells, CI and scp).

Generate a name instead of guessing one::

    check-migration-filenames --suggest add_report_cover

History is frozen
-----------------
Run ``--update-baseline`` once when adopting the lint. Every file that exists at
that point goes into the baseline and is ignored, collisions included. Never
rename a migration that already shipped: the past is frozen, the future does not
regress (a "ratchet").

Usage
-----
    check-migration-filenames --staged               # pre-commit
    check-migration-filenames --added-since origin/main   # CI
    check-migration-filenames --all                  # local diagnosis
    check-migration-filenames --suggest <slug>
    check-migration-filenames --update-baseline

Exit codes: 0 ok, 1 violation (one line per problem on stderr), 2 runtime error.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

DEFAULT_DIRS: Final[tuple[str, ...]] = ("supabase/migrations",)
DEFAULT_BASELINE: Final[str] = ".migration_naming_baseline.json"

# Valid new name: 14 digits + lowercase snake_case slug.
_RE_VALID: Final[re.Pattern[str]] = re.compile(
    r"^(?P<prefix>\d{14})_(?P<slug>[a-z0-9]+(?:_[a-z0-9]+)*)\.sql$"
)
# Legacy sequential numbering (1 to 6 digits): fine in the baseline, refused in a
# new file because it is exactly the shape that collides.
_RE_LEGACY_SEQ: Final[re.Pattern[str]] = re.compile(r"^(?P<prefix>\d{1,6})_")
_RE_ANY_PREFIX: Final[re.Pattern[str]] = re.compile(r"^(?P<prefix>\d+)_")

EXIT_OK: Final[int] = 0
EXIT_VIOLATION: Final[int] = 1
EXIT_ERROR: Final[int] = 2


def _emit_error(reason: str) -> int:
    print(f"migration_filenames_error: {reason}", file=sys.stderr)
    return EXIT_ERROR


def _repo_root() -> Path:
    """Top level of the current git checkout, or the current directory."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return Path.cwd()
    top = out.stdout.strip()
    return Path(top) if out.returncode == 0 and top else Path.cwd()


def _all_dirs(dirs: tuple[str, ...]) -> tuple[str, ...]:
    """Each migration directory plus its ``rollback/`` sibling."""
    out: list[str] = []
    for d in dirs:
        d = d.strip("/").replace("\\", "/")
        out.extend((d, f"{d}/rollback"))
    return tuple(dict.fromkeys(out))


# ── Baseline ────────────────────────────────────────────────────────────────
def load_baseline(path: Path) -> set[str]:
    """Frozen relative POSIX paths. A missing baseline is an empty set."""
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # An unreadable baseline must not block everyone's commit: treat it as
        # empty and let the lint report whatever is out of convention.
        return set()
    return {str(f) for f in data.get("files", []) if isinstance(f, str)}


def iter_migrations(repo_root: Path, dirs: tuple[str, ...]) -> list[Path]:
    out: list[Path] = []
    for rel in _all_dirs(dirs):
        d = repo_root / rel
        if d.is_dir():
            out.extend(sorted(p for p in d.glob("*.sql") if p.is_file()))
    return out


def write_baseline(repo_root: Path, dirs: tuple[str, ...], path: Path) -> int:
    """Freeze every migration file that exists today."""
    files = sorted(p.relative_to(repo_root).as_posix() for p in iter_migrations(repo_root, dirs))
    payload = {
        "_comment": (
            "Migration files that existed when the naming lint was adopted. "
            "Ignored by check-migration-filenames. Do NOT rename shipped "
            "migrations; new names use YYYYMMDDHHMMSS_slug.sql."
        ),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(files),
        "files": files,
    }
    try:
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError as exc:
        return _emit_error(f"cannot write baseline {path}: {exc}")
    print(f"baseline updated: {len(files)} files frozen in {path}")
    return EXIT_OK


# ── Candidate collection ────────────────────────────────────────────────────
def _git_lines(repo_root: Path, args: list[str]) -> list[str] | int:
    try:
        done = subprocess.run(
            ["git", *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", cwd=str(repo_root), check=False,
        )
    except OSError as exc:
        return _emit_error(f"cannot run git: {exc}")
    if done.returncode != 0:
        return _emit_error(
            f"git {' '.join(args[:2])} exited with {done.returncode}: "
            f"{(done.stderr or '').strip()[:200]}"
        )
    return [line.strip() for line in done.stdout.splitlines() if line.strip()]


def is_migration_path(rel_posix: str, dirs: tuple[str, ...]) -> bool:
    if not rel_posix.endswith(".sql"):
        return False
    parent = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else ""
    return parent in _all_dirs(dirs)


# ── Rules ───────────────────────────────────────────────────────────────────
def _prefix_of(name: str) -> str | None:
    m = _RE_ANY_PREFIX.match(name)
    return m.group("prefix") if m else None


def check_one(rel_posix: str) -> list[str]:
    """Problems with ONE new file. Empty list means ok."""
    name = rel_posix.rsplit("/", 1)[-1]
    m = _RE_VALID.match(name)
    if not m:
        if _RE_LEGACY_SEQ.match(name):
            return [
                f"{rel_posix}: sequential numbering is not accepted in a NEW file "
                f"(it is the shape that collides). Use YYYYMMDDHHMMSS_slug.sql; "
                f"generate one with: check-migration-filenames --suggest <slug>"
            ]
        return [
            f"{rel_posix}: name out of convention. Expected "
            f"YYYYMMDDHHMMSS_snake_case_slug.sql (14 digits, slug in [a-z0-9_])"
        ]

    problems: list[str] = []
    prefix = m.group("prefix")
    try:
        datetime.strptime(prefix, "%Y%m%d%H%M%S")
    except ValueError:
        problems.append(
            f"{rel_posix}: prefix '{prefix}' has 14 digits but is not a valid "
            f"UTC timestamp (YYYYMMDDHHMMSS)"
        )
    # A rollback must announce itself, so the pair is obvious in a listing.
    if "/rollback/" in rel_posix and not m.group("slug").startswith("rollback_"):
        problems.append(f"{rel_posix}: files in rollback/ must be {prefix}_rollback_<slug>.sql")
    return problems


def check_collisions(new: list[str], repo_root: Path, dirs: tuple[str, ...]) -> list[str]:
    """A new file's prefix may not repeat ANY other prefix (legacy included)."""
    problems: list[str] = []

    in_use: dict[str, list[str]] = {}
    for p in iter_migrations(repo_root, dirs):
        rel = p.relative_to(repo_root).as_posix()
        if rel in new:
            continue
        pref = _prefix_of(p.name)
        if pref:
            in_use.setdefault(pref, []).append(rel)

    by_prefix: dict[str, list[str]] = {}
    for rel in new:
        pref = _prefix_of(rel.rsplit("/", 1)[-1])
        if pref:
            by_prefix.setdefault(pref, []).append(rel)

    for pref, files in sorted(by_prefix.items()):
        # A migration + rollback pair sharing a prefix is the design, not an error.
        forward = [f for f in files if "/rollback/" not in f]
        if len(forward) > 1:
            problems.append(
                f"prefix {pref} used by {len(forward)} new migrations: " + ", ".join(sorted(forward))
            )
        if pref in in_use:
            old_forward = [f for f in in_use[pref] if "/rollback/" not in f]
            only_new_rollback = all("/rollback/" in f for f in files)
            # Symmetric case: ONE re-staged migration (e.g. a comment fix in a
            # committed migration) whose only namesake is its own rollback.
            only_new_migration = len(files) == 1 and "/rollback/" not in files[0] and not old_forward
            valid_pair = (only_new_rollback and old_forward) or (only_new_migration and in_use[pref])
            if not valid_pair:
                problems.append(
                    f"prefix {pref} of {', '.join(sorted(files))} is already used by: "
                    f"{', '.join(sorted(in_use[pref]))}; pick another timestamp "
                    f"(the baseline freezes history, it does not allow new duplicates)"
                )
    return problems


def check(candidates: list[str], repo_root: Path, dirs: tuple[str, ...],
          baseline: set[str], label: str) -> int:
    new = [c for c in candidates if c not in baseline]
    if not new:
        print(f"OK: no new migration to check ({label})")
        return EXIT_OK

    problems: list[str] = []
    for rel in sorted(new):
        problems.extend(check_one(rel))
    problems.extend(check_collisions(new, repo_root, dirs))

    if problems:
        print("migration_filename_violation:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print(
            "\n  Convention: YYYYMMDDHHMMSS_slug.sql (UTC timestamp, not a counter)."
            "\n  Do not rename shipped migrations: history is frozen in the baseline.",
            file=sys.stderr,
        )
        return EXIT_VIOLATION

    print(f"OK: {len(new)} migration file(s) within convention ({label})")
    return EXIT_OK


def suggest(slug: str, dirs: tuple[str, ...]) -> int:
    clean = re.sub(r"[^a-z0-9]+", "_", slug.strip().lower()).strip("_")
    if not clean:
        return _emit_error("empty slug after normalization")
    prefix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    d = dirs[0].strip("/")
    print(f"{d}/{prefix}_{clean}.sql")
    print(f"{d}/rollback/{prefix}_rollback_{clean}.sql")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check-migration-filenames",
        description="Check that NEW migrations use YYYYMMDDHHMMSS_slug.sql and do not collide.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="check staged files (pre-commit)")
    mode.add_argument("--all", action="store_true", help="check the whole tree (local diagnosis)")
    mode.add_argument("--added-since", metavar="REF",
                      help="check only files ADDED since REF (CI mode)")
    mode.add_argument("--suggest", metavar="SLUG", help="print the right name for a new migration")
    mode.add_argument("--update-baseline", action="store_true",
                      help="freeze the current files (run once, when adopting)")
    parser.add_argument("--dir", action="append", dest="dirs", metavar="PATH",
                        help=f"migration directory relative to the repo root "
                             f"(repeatable; default: {DEFAULT_DIRS[0]}). Its rollback/ "
                             f"subdirectory is included.")
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, metavar="FILE",
                        help=f"baseline JSON relative to the repo root (default: {DEFAULT_BASELINE})")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dirs = tuple(args.dirs) if args.dirs else DEFAULT_DIRS

    if args.suggest:
        return suggest(args.suggest, dirs)

    root = _repo_root()
    baseline_path = root / args.baseline
    if args.update_baseline:
        return write_baseline(root, dirs, baseline_path)
    baseline = load_baseline(baseline_path)

    if args.staged:
        staged = _git_lines(root, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"])
        if isinstance(staged, int):
            return staged
        return check([f for f in staged if is_migration_path(f, dirs)], root, dirs, baseline, "staged")

    if args.added_since:
        added = _git_lines(root, ["diff", "--name-only", "--diff-filter=A", f"{args.added_since}...HEAD"])
        if isinstance(added, int):
            return added
        return check([f for f in added if is_migration_path(f, dirs)], root, dirs, baseline,
                     f"added since {args.added_since}")

    every = [p.relative_to(root).as_posix() for p in iter_migrations(root, dirs)]
    return check(every, root, dirs, baseline, "whole tree")


if __name__ == "__main__":
    raise SystemExit(main())
