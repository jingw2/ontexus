"""Unit checks for the opt-in PostgreSQL template fixture guardrails."""

import pytest

from tests.agent import postgres_template


def test_database_url_preserves_credentials_and_unescaped_search_path(monkeypatch):
    base = "postgresql://runtime:secret@127.0.0.1:5432/source"
    url = postgres_template._database_url(base, "ontexus_ci_template")
    assert "runtime:secret@" in url
    assert "options=-csearch_path=ontexus_test_template,public" in url
    assert "%3D" not in url


def test_template_requires_admin_on_same_host(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://runtime:secret@127.0.0.1:5432/source")
    monkeypatch.setenv("TEST_DATABASE_ADMIN_URL", "postgresql://runtime:secret@localhost:5432/postgres")
    with pytest.raises(RuntimeError, match="same PostgreSQL host"):
        postgres_template._require_config()


def test_database_names_are_bounded_and_owned():
    postgres_template._validate_name("ontexus_ci_template_123")
    with pytest.raises(RuntimeError):
        postgres_template._validate_name("x" * 64)
    with pytest.raises(RuntimeError):
        postgres_template._validate_name("unsafe-name")
