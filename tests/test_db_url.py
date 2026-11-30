import pytest
from sqlalchemy.engine import make_url

from core.db import normalize_url


@pytest.mark.parametrize("raw", [
    "postgresql://postgres.ref:pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres",
    "postgres://postgres.ref:pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres",
    "postgresql+psycopg://postgres.ref:pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres",
    "  postgresql://postgres.ref:pw@host:5432/postgres  ",
])
def test_postgres_urls_pinned_to_psycopg2(raw):
    u = make_url(normalize_url(raw))
    assert u.drivername == "postgresql+psycopg2"
    assert u.password == "pw"


def test_other_urls_untouched():
    assert normalize_url("sqlite:///local.db") == "sqlite:///local.db"
    assert normalize_url("postgresql+psycopg2://a:b@h/d") == "postgresql+psycopg2://a:b@h/d"
