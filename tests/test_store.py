"""The storage dialect adapter.

The SSL-mode bug caught during development belongs here permanently: forcing
`sslmode=require` on every Postgres URL broke a local/Docker database, which
has no TLS listener. These tests pin the fix so it cannot regress silently.
"""

from gbilewatch.store import Store, is_postgres_url, normalise_postgres_url


def test_detects_postgres_url_schemes():
    assert is_postgres_url("postgres://u:p@host/db")
    assert is_postgres_url("postgresql://u:p@host/db")
    assert is_postgres_url("postgres+psycopg://u:p@host/db")
    assert not is_postgres_url("")
    assert not is_postgres_url("data/gbilewatch.sqlite3")
    assert not is_postgres_url("C:\\Users\\x\\data.sqlite3")


def test_rewrites_postgres_scheme_to_postgresql():
    out = normalise_postgres_url("postgres://u:p@host/db")
    assert out.startswith("postgresql://")


def test_adds_sslmode_for_a_hosted_database():
    """Neon, Supabase and Vercel Postgres all need TLS."""
    out = normalise_postgres_url("postgres://u:p@ep-x.aws.neon.tech/db")
    assert "sslmode=require" in out


def test_does_not_force_ssl_on_localhost():
    """Regression: a local/Docker Postgres has no SSL listener - forcing
    sslmode=require against one fails the connection outright."""
    for host in ("127.0.0.1", "localhost"):
        out = normalise_postgres_url("postgres://u:p@%s:5432/db" % host)
        assert "sslmode=" not in out, "must not force SSL on %s" % host


def test_respects_an_explicit_sslmode():
    out = normalise_postgres_url("postgres://u:p@ep-x.neon.tech/db?sslmode=disable")
    assert out.count("sslmode=") == 1
    assert "sslmode=disable" in out


def test_strips_non_libpq_pooler_hints():
    out = normalise_postgres_url("postgres://u:p@host/db?supa=base-pool")
    assert "supa=" not in out


def test_sqlite_translate_is_a_no_op(tmp_path):
    store = Store(tmp_path / "x.sqlite3")
    sql = "SELECT * FROM t WHERE a = ? AND b = ?"
    assert store.translate(sql) == sql
    store.close()


def test_postgres_translate_rewrites_placeholders():
    store = Store("postgres://u:p@host/db")
    sql = "SELECT * FROM t WHERE a = ? AND b = ?"
    assert store.translate(sql) == "SELECT * FROM t WHERE a = %s AND b = %s"


def test_dialect_detection_from_target(tmp_path):
    assert Store(tmp_path / "x.sqlite3").dialect == "sqlite"
    assert Store("postgres://u:p@host/db").dialect == "postgres"
