"""Tests for check-migration-filenames."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ducks_devtools import migration_filenames as gate

DIRS = gate.DEFAULT_DIRS
M = "supabase/migrations"


@pytest.mark.parametrize("rel", [
    f"{M}/20260731061500_add_report_cover.sql",
    f"{M}/rollback/20260731061500_rollback_add_report_cover.sql",
])
def test_valid_names(rel: str) -> None:
    assert gate.check_one(rel) == []


@pytest.mark.parametrize("rel, fragment", [
    (f"{M}/1104_add_index.sql", "sequential numbering"),
    (f"{M}/20260731061500_Add-Index.sql", "out of convention"),
    (f"{M}/20260731_add_index.sql", "out of convention"),
    (f"{M}/20261341061500_add_index.sql", "not a valid UTC timestamp"),
    (f"{M}/rollback/20260731061500_add_index.sql", "rollback_"),
])
def test_invalid_names(rel: str, fragment: str) -> None:
    problems = gate.check_one(rel)
    assert problems and fragment in problems[0]


def test_is_migration_path_includes_rollback_only_one_level() -> None:
    assert gate.is_migration_path(f"{M}/x.sql", DIRS)
    assert gate.is_migration_path(f"{M}/rollback/x.sql", DIRS)
    assert not gate.is_migration_path(f"{M}/_archive/x.sql", DIRS)
    assert not gate.is_migration_path("other/x.sql", DIRS)
    assert not gate.is_migration_path(f"{M}/x.txt", DIRS)


def _touch(root: Path, rel: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("select 1;\n", encoding="utf-8")


def test_collision_with_existing_file(tmp_path: Path) -> None:
    _touch(tmp_path, f"{M}/20260101000000_old.sql")
    new = f"{M}/20260101000000_new.sql"
    _touch(tmp_path, new)
    problems = gate.check_collisions([new], tmp_path, DIRS)
    assert problems and "already used" in problems[0]


def test_two_new_migrations_same_prefix(tmp_path: Path) -> None:
    a, b = f"{M}/20260101000000_a.sql", f"{M}/20260101000000_b.sql"
    for rel in (a, b):
        _touch(tmp_path, rel)
    problems = gate.check_collisions([a, b], tmp_path, DIRS)
    assert any("used by 2 new migrations" in p for p in problems)


def test_migration_and_rollback_pair_is_fine(tmp_path: Path) -> None:
    pair = [f"{M}/20260101000000_a.sql", f"{M}/rollback/20260101000000_rollback_a.sql"]
    for rel in pair:
        _touch(tmp_path, rel)
    assert gate.check_collisions(pair, tmp_path, DIRS) == []


def test_new_rollback_for_old_migration_is_fine(tmp_path: Path) -> None:
    _touch(tmp_path, f"{M}/20260101000000_a.sql")
    rb = f"{M}/rollback/20260101000000_rollback_a.sql"
    _touch(tmp_path, rb)
    assert gate.check_collisions([rb], tmp_path, DIRS) == []


def test_restaged_migration_whose_namesake_is_its_rollback(tmp_path: Path) -> None:
    _touch(tmp_path, f"{M}/rollback/20260101000000_rollback_a.sql")
    mig = f"{M}/20260101000000_a.sql"
    _touch(tmp_path, mig)
    assert gate.check_collisions([mig], tmp_path, DIRS) == []


def test_baseline_freezes_history(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path, f"{M}/0001_legacy.sql")
    _touch(tmp_path, f"{M}/0001_legacy_twin.sql")
    baseline = tmp_path / gate.DEFAULT_BASELINE
    assert gate.write_baseline(tmp_path, DIRS, baseline) == gate.EXIT_OK
    frozen = gate.load_baseline(baseline)
    assert json.loads(baseline.read_text(encoding="utf-8"))["count"] == 2
    every = [p.relative_to(tmp_path).as_posix() for p in gate.iter_migrations(tmp_path, DIRS)]
    assert gate.check(every, tmp_path, DIRS, frozen, "tree") == gate.EXIT_OK
    _touch(tmp_path, f"{M}/0002_new.sql")
    every.append(f"{M}/0002_new.sql")
    assert gate.check(every, tmp_path, DIRS, frozen, "tree") == gate.EXIT_VIOLATION


def test_unreadable_baseline_is_empty(tmp_path: Path) -> None:
    b = tmp_path / "b.json"
    b.write_text("{not json", encoding="utf-8")
    assert gate.load_baseline(b) == set()
    assert gate.load_baseline(tmp_path / "missing.json") == set()


def test_suggest(capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.main(["--suggest", "Add Report Cover!"]) == gate.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    assert gate.check_one(out[0]) == [] and out[0].endswith("_add_report_cover.sql")
    assert gate.check_one(out[1]) == [] and "/rollback/" in out[1]


# ── git modes ───────────────────────────────────────────────────────────────
def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _touch(tmp_path, f"{M}/0001_legacy.sql")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.chdir(tmp_path)
    assert gate.main(["--update-baseline"]) == gate.EXIT_OK
    return tmp_path


def test_staged_mode(repo: Path) -> None:
    _touch(repo, f"{M}/0002_bad.sql")
    _git(repo, "add", f"{M}/0002_bad.sql")
    assert gate.main(["--staged"]) == gate.EXIT_VIOLATION
    _git(repo, "rm", "-q", "--cached", f"{M}/0002_bad.sql")
    _touch(repo, f"{M}/20260201000000_good.sql")
    _git(repo, "add", f"{M}/20260201000000_good.sql")
    assert gate.main(["--staged"]) == gate.EXIT_OK


def test_added_since_mode(repo: Path) -> None:
    _touch(repo, f"{M}/0002_bad.sql")
    _git(repo, "add", f"{M}/0002_bad.sql")
    _git(repo, "commit", "-q", "-m", "bad")
    assert gate.main(["--added-since", "HEAD~1"]) == gate.EXIT_VIOLATION


def test_custom_dir(repo: Path) -> None:
    _touch(repo, "db/migrations/0001_x.sql")
    _git(repo, "add", "db/migrations/0001_x.sql")
    assert gate.main(["--staged"]) == gate.EXIT_OK
    assert gate.main(["--staged", "--dir", "db/migrations"]) == gate.EXIT_VIOLATION
