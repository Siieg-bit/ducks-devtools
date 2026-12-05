"""Tests for check-swallowed-errors."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ducks_devtools import swallowed_errors as gate


def _fn(body: str) -> str:
    return (
        "CREATE OR REPLACE FUNCTION public.f(p text)\n RETURNS int\n LANGUAGE plpgsql\n"
        " SET search_path TO 'public'\nAS $function$\nBEGIN\n"
        + body
        + "\nEND;\n$function$;\n"
    )


SWALLOWS = [
    "  PERFORM 1;\nEXCEPTION WHEN OTHERS THEN\n  NULL;",
    "  RETURN 1;\nEXCEPTION WHEN others THEN RETURN 0;",
    "  BEGIN\n    v := p::uuid;\n  EXCEPTION WHEN OTHERS THEN\n    v := NULL;\n  END;\n  RETURN 1;",
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  RAISE WARNING 'failed';\n  RETURN 0;",
    "  RETURN 1;\nEXCEPTION WHEN unique_violation OR OTHERS THEN\n  RETURN 0;",
    # CASE ... END inside the handler does not end the handler early
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  RETURN CASE WHEN p IS NULL THEN 0 ELSE 1 END;",
    # an empty reason does not count
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  -- swallow-ok:\n  RETURN 0;",
    # the exact condition is fine, the OTHERS after it is not
    "  RETURN 1;\nEXCEPTION WHEN invalid_text_representation THEN RETURN 0;\nWHEN OTHERS THEN RETURN -1;",
    # a logging function only counts when it is declared
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  PERFORM audit.log_failure('public.f');\n  RETURN 0;",
]

OK = [
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  RAISE;",
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  RAISE EXCEPTION 'failed: %', SQLERRM USING ERRCODE = 'P0001';",
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n"
    "  INSERT INTO public.job_errors (error) VALUES (SQLSTATE || ': ' || SQLERRM);\n  RETURN 0;",
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n"
    "  GET STACKED DIAGNOSTICS v_state = RETURNED_SQLSTATE;\n  v_errors := v_errors || v_state;\n  RETURN 0;",
    "  RETURN 1;\nEXCEPTION WHEN invalid_text_representation OR untranslatable_character THEN\n  RETURN 0;",
    "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  -- swallow-ok: optional key, missing on most databases\n  RETURN 0;",
    "  RETURN 1;\n-- swallow-ok: the cache is optional and the read is the same\nEXCEPTION WHEN OTHERS THEN RETURN 0;",
    # quoted in a comment or a literal is not a handler
    "  -- before: EXCEPTION WHEN OTHERS THEN NULL;\n  RAISE NOTICE 'WHEN OTHERS THEN NULL';\n  RETURN 1;",
]


@pytest.mark.parametrize("body", SWALLOWS)
def test_swallowing_handler_is_a_violation(body: str) -> None:
    assert len(gate.violations(_fn(body))) == 1


@pytest.mark.parametrize("body", OK)
def test_handler_with_a_trace_passes(body: str) -> None:
    assert gate.violations(_fn(body)) == []


def test_declared_log_function_counts_as_trace() -> None:
    body = "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN\n  PERFORM audit.log_failure('public.f');\n  RETURN 0;"
    assert gate.violations(_fn(body), log_functions=("log_failure",)) == []


def test_do_block_is_checked() -> None:
    sql = "DO $$\nBEGIN\n  PERFORM 1;\nEXCEPTION WHEN OTHERS THEN NULL;\nEND\n$$;\n"
    assert [v.line for v in gate.violations(sql)] == [4]


def test_reports_each_handler_and_line() -> None:
    sql = _fn(
        "  BEGIN PERFORM 1; EXCEPTION WHEN OTHERS THEN NULL; END;\n"
        "  BEGIN PERFORM 2; EXCEPTION WHEN OTHERS THEN RAISE; END;\n"
        "  RETURN 1;\nEXCEPTION WHEN OTHERS THEN RETURN 0;"
    )
    assert [v.line for v in gate.violations(sql)] == [7, 10]


def test_crlf_and_custom_dollar_tag() -> None:
    sql = (
        "CREATE FUNCTION internal.g() RETURNS trigger LANGUAGE plpgsql AS $body$\r\n"
        "BEGIN\r\n  RETURN NEW;\r\nEXCEPTION WHEN OTHERS THEN\r\n  RETURN NEW;\r\nEND;\r\n$body$;\r\n"
    )
    assert len(gate.violations(sql)) == 1


# ── git modes ───────────────────────────────────────────────────────────────
def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    migrations = tmp_path / "supabase/migrations"
    (migrations / "rollback").mkdir(parents=True)
    (migrations / "20260101000000_old.sql").write_text(_fn(SWALLOWS[0]), encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_staged_checks_new_migration(repo: Path) -> None:
    rel = "supabase/migrations/20260201000000_new.sql"
    (repo / rel).write_text(_fn(SWALLOWS[1]), encoding="utf-8")
    _git(repo, "add", rel)
    assert gate.main(["--staged"]) == gate.EXIT_VIOLATION


def test_staged_skips_rollback(repo: Path) -> None:
    rel = "supabase/migrations/rollback/20260201000000_rollback_new.sql"
    (repo / rel).write_text(_fn(SWALLOWS[1]), encoding="utf-8")
    _git(repo, "add", rel)
    assert gate.main(["--staged"]) == gate.EXIT_OK


def test_staged_skips_restaged_old_migration(repo: Path) -> None:
    rel = "supabase/migrations/20260101000000_old.sql"
    (repo / rel).write_text("-- comment\n" + _fn(SWALLOWS[0]), encoding="utf-8")
    _git(repo, "add", rel)
    assert gate.main(["--staged"]) == gate.EXIT_OK


def test_staged_reads_the_index_not_the_disk(repo: Path) -> None:
    rel = "supabase/migrations/20260201000000_new.sql"
    target = repo / rel
    target.write_text(_fn(SWALLOWS[1]), encoding="utf-8")
    _git(repo, "add", rel)
    target.write_text(_fn(OK[0]), encoding="utf-8")
    assert gate.main(["--staged"]) == gate.EXIT_VIOLATION


def test_added_since(repo: Path) -> None:
    rel = "supabase/migrations/20260201000000_new.sql"
    (repo / rel).write_text(_fn(SWALLOWS[2]), encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", "new")
    assert gate.main(["--added-since", "HEAD~1"]) == gate.EXIT_VIOLATION
    (repo / rel).write_text(_fn(OK[0]), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "fix")
    assert gate.main(["--added-since", "HEAD~2"]) == gate.EXIT_OK


def test_files_mode(tmp_path: Path) -> None:
    bad = tmp_path / "bad.sql"
    bad.write_text(_fn(SWALLOWS[0]), encoding="utf-8")
    assert gate.main([str(bad)]) == gate.EXIT_VIOLATION
    assert gate.main([]) == gate.EXIT_ERROR
