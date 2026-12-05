"""Tests for check-rls-initplan."""
from __future__ import annotations

from pathlib import Path

import pytest

from ducks_devtools import rls_initplan as gate

BARE_USING = """
DROP POLICY IF EXISTS "p_own" ON public.posts;
CREATE POLICY "p_own" ON public.posts
  FOR SELECT USING (user_id = auth.uid());
"""

BARE_WITH_CHECK = """
CREATE POLICY "p_ins" ON public.comments
  FOR INSERT WITH CHECK (author_id = auth.uid());
"""

BARE_MULTILINE = """
DROP POLICY IF EXISTS story_views_select ON public.story_views;
CREATE POLICY story_views_select
  ON public.story_views
  FOR SELECT
  USING (
    owner_id = auth.uid()
    OR EXISTS (SELECT 1 FROM public.follows f WHERE f.target = owner_id)
  );
"""

BARE_ROLE = """
CREATE POLICY "p_role" ON public.bot_actions
  FOR ALL USING (auth.role() = 'service_role');
"""

BARE_JWT = """
CREATE POLICY "p_jwt" ON public.tenants
  FOR SELECT USING (tenant_id = (auth.jwt() ->> 'tid')::uuid);
"""

BARE_EMAIL = """
CREATE POLICY "p_email" ON public.invites
  FOR SELECT USING (email = auth.email());
"""

WRAPPED = """
DROP POLICY IF EXISTS "p_own" ON public.posts;
CREATE POLICY "p_own" ON public.posts
  FOR SELECT USING (user_id = (select auth.uid()));
"""

# The form Postgres renders back in pg_policies.qual for an optimized policy.
PG_RENDERED = """
CREATE POLICY "p_rendered" ON public.comments
  FOR SELECT USING (author_id = ( SELECT auth.uid() AS uid));
"""

WRAPPED_BOTH = """
CREATE POLICY "p_both" ON public.members
  FOR INSERT
  USING (user_id = (select auth.uid()))
  WITH CHECK (user_id = (SELECT auth.uid()));
"""

STORAGE_BARE = """
CREATE POLICY media_select ON storage.objects
  FOR SELECT TO authenticated
  USING (owner = auth.uid());
"""

REALTIME_BARE = """
CREATE POLICY "user_topic_read"
  ON realtime.messages
  FOR SELECT
  USING (realtime.topic() = 'user:' || auth.uid()::text);
"""

# A string literal with ")" and a nested sub-query must not confuse extraction.
TRICKY_PARENS = """
CREATE POLICY "p_tricky" ON public.notes
  FOR SELECT USING (
    label = 'a)b(c' AND owner = (select auth.uid())
    AND EXISTS (SELECT 1 FROM public.acl a WHERE a.note = id)
  );
"""


def _write(tmp_path: Path, name: str, sql: str) -> Path:
    d = tmp_path / "migrations"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(sql, encoding="utf-8")
    return d


@pytest.mark.parametrize("sql, clause, fn", [
    (BARE_USING, "USING", "auth.uid()"),
    (BARE_WITH_CHECK, "WITH CHECK", "auth.uid()"),
    (BARE_MULTILINE, "USING", "auth.uid()"),
    (BARE_ROLE, "USING", "auth.role()"),
    (BARE_JWT, "USING", "auth.jwt()"),
    (BARE_EMAIL, "USING", "auth.email()"),
])
def test_bare_calls_are_flagged(tmp_path, capsys, sql, clause, fn):
    d = _write(tmp_path, "20260101000000_bare.sql", sql)
    assert gate.check_rls_initplan(d) == gate.EXIT_VIOLATION
    err = capsys.readouterr().err
    assert "rls_initplan_violation" in err
    assert f"clause={clause}" in err and f"fn={fn}" in err


@pytest.mark.parametrize("sql", [WRAPPED, PG_RENDERED, WRAPPED_BOTH, TRICKY_PARENS])
def test_wrapped_calls_pass(tmp_path, capsys, sql):
    d = _write(tmp_path, "20260101000000_ok.sql", sql)
    assert gate.check_rls_initplan(d) == gate.EXIT_OK
    assert "OK:" in capsys.readouterr().out


def test_matching_does_not_demand_rewrapping():
    assert gate.raw_auth_calls("user_id = (select auth.uid())") == []
    assert gate.raw_auth_calls("author_id = ( SELECT auth.uid() AS uid)") == []
    assert gate.raw_auth_calls("user_id = auth.uid()") == ["auth.uid()"]


@pytest.mark.parametrize("sql", [STORAGE_BARE, REALTIME_BARE])
def test_other_schemas_are_ignored_by_default(tmp_path, sql):
    d = _write(tmp_path, "20260101000000_managed.sql", sql)
    assert gate.check_rls_initplan(d) == gate.EXIT_OK


def test_schema_option_extends_scope(tmp_path):
    d = _write(tmp_path, "20260101000000_managed.sql", STORAGE_BARE)
    assert gate.check_rls_initplan(d, schemas=frozenset({"public", "storage"})) == gate.EXIT_VIOLATION


def test_later_fix_supersedes_bare(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    (d / "20260201000000_fix.sql").write_text(WRAPPED, encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_OK


def test_bare_recreation_after_fix_is_flagged(tmp_path):
    """The regrowth scenario the lint exists for."""
    d = _write(tmp_path, "20260101000000_fix.sql", WRAPPED)
    (d / "20260201000000_hardening.sql").write_text(BARE_USING, encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_VIOLATION


def test_rollback_subdirectory_is_not_read(tmp_path):
    d = _write(tmp_path, "20260101000000_ok.sql", WRAPPED)
    (d / "rollback").mkdir()
    (d / "rollback" / "20260101000000_rollback_ok.sql").write_text(BARE_USING, encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_OK


def test_missing_directory_is_read_error(tmp_path, capsys):
    assert gate.check_rls_initplan(tmp_path / "nope") == gate.EXIT_READ_ERROR
    assert "rls_initplan_error" in capsys.readouterr().err


def test_baseline_tolerates_frozen_policy(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    baseline = tmp_path / "baseline.json"
    assert gate.check_rls_initplan(d, emit_baseline=baseline) == gate.EXIT_OK
    assert gate.check_rls_initplan(d) == gate.EXIT_VIOLATION
    assert gate.check_rls_initplan(d, baseline=baseline) == gate.EXIT_OK


def test_baseline_rejects_new_bare_policy(tmp_path, capsys):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    baseline = tmp_path / "baseline.json"
    gate.check_rls_initplan(d, emit_baseline=baseline)
    (d / "20260201000000_new.sql").write_text(BARE_WITH_CHECK, encoding="utf-8")
    capsys.readouterr()
    assert gate.check_rls_initplan(d, baseline=baseline) == gate.EXIT_VIOLATION
    err = capsys.readouterr().err
    assert "policy=p_ins" in err and "policy=p_own" not in err


def test_baseline_rejects_frozen_policy_recreated_bare(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    baseline = tmp_path / "baseline.json"
    gate.check_rls_initplan(d, emit_baseline=baseline)
    (d / "20260201000000_recreate.sql").write_text(BARE_USING, encoding="utf-8")
    assert gate.check_rls_initplan(d, baseline=baseline) == gate.EXIT_VIOLATION


def test_malformed_baseline_is_read_error(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    baseline = tmp_path / "baseline.json"
    baseline.write_text("[]", encoding="utf-8")
    assert gate.check_rls_initplan(d, baseline=baseline) == gate.EXIT_READ_ERROR


def test_alter_policy_can_fix(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    (d / "20260201000000_fix.sql").write_text(
        'ALTER POLICY "p_own" ON public.posts USING (user_id = (select auth.uid()));', encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_OK


def test_alter_policy_can_reintroduce(tmp_path):
    d = _write(tmp_path, "20260101000000_ok.sql", WRAPPED)
    (d / "20260201000000_regress.sql").write_text(
        "ALTER POLICY p_own ON public.posts USING (user_id = auth.uid());", encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_VIOLATION


def test_alter_with_check_only_keeps_using(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    (d / "20260201000000_check_only.sql").write_text(
        "ALTER POLICY p_own ON public.posts WITH CHECK (user_id = (select auth.uid()));",
        encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_VIOLATION


def test_rename_carries_definition(tmp_path, capsys):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    (d / "20260201000000_rename.sql").write_text(
        "ALTER POLICY p_own ON public.posts RENAME TO p_owner;", encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_VIOLATION
    assert "policy=p_owner" in capsys.readouterr().err


def test_drop_removes_policy(tmp_path):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    (d / "20260201000000_drop.sql").write_text("DROP POLICY IF EXISTS p_own ON public.posts;",
                                                encoding="utf-8")
    assert gate.check_rls_initplan(d) == gate.EXIT_OK


def test_cli_main(tmp_path, capsys):
    d = _write(tmp_path, "20260101000000_bare.sql", BARE_USING)
    assert gate.main(["--migrations-dir", str(d)]) == gate.EXIT_VIOLATION
    baseline = tmp_path / "b.json"
    assert gate.main(["--migrations-dir", str(d), "--emit-baseline", str(baseline)]) == gate.EXIT_OK
    assert gate.main(["--migrations-dir", str(d), "--baseline", str(baseline)]) == gate.EXIT_OK
