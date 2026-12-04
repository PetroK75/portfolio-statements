"""Shared app state: DB engine and reporting currency."""
from __future__ import annotations

import streamlit as st

from core import db

REPORTING_CURRENCIES = ["EUR", "USD", "GBP"]

# Known connection failures → what to fix. Matched against the error text,
# which is never shown raw (it can contain host names / user names).
_DB_HINTS = [
    ("password authentication failed", "The database password in the URL was rejected. Check it, or reset it in Supabase and update Secrets."),
    ("tenant or user not found", "The user part of the URL must be `postgres.<project-ref>`. Copy the Session pooler string again from Supabase → Connect."),
    ("network is unreachable", "That looks like the Direct connection string. Use the Session pooler one (host ends in pooler.supabase.com, port 5432)."),
    ("cannot assign requested address", "That looks like the Direct connection string. Use the Session pooler one (host ends in pooler.supabase.com, port 5432)."),
    ("could not translate host name", "The host name in the URL can't be found. Check for typos, or a password containing @ : / # ? which breaks the URL."),
    ("timeout", "The database didn't answer. The Supabase project may be paused. Restore it from the Supabase dashboard."),
    ("connection refused", "The database refused the connection. The Supabase project may be paused or still starting."),
    ("no module named", "A database driver is missing from the app's packages. This is a code problem, not your settings."),
]


# The cached engine is keyed on the schema (tables, columns, nullability) and the migrations version. Streamlit Cloud reloads code
# without restarting the process, so a new table or column in an update must give a new key —
# otherwise the old cached engine is reused and the change is never applied.
SCHEMA_VERSION = ";".join(t.name + ":" + ",".join(c.name + ("?" if c.nullable else "!") for c in t.columns)
                           for t in sorted(db.metadata.sorted_tables, key=lambda t: t.name)) + f";m{db.MIGRATIONS}"


@st.cache_resource(show_spinner="Connecting to database…")
def _engine(url: str, schema_version: str):
    return db.make_engine(url)


def engine():
    try:
        url = st.secrets["connections"]["db"]["url"]
    except Exception:
        st.error("No database configured. Add `[connections.db] url` to Streamlit Secrets.")
        st.stop()
    try:
        return _engine(url, SCHEMA_VERSION)
    except Exception as e:  # show a plain message, never the raw error/URL
        msg = str(e).lower()
        hint = next((h for k, h in _DB_HINTS if k in msg), None)
        st.error("Can't connect to the database.")
        st.info(hint or f"Unrecognised error ({type(e).__name__}). Details are in Manage app → logs.")
        print(f"[db] connection failed: {type(e).__name__}: {e}")  # visible to owner in Cloud logs
        st.stop()


def reporting_currency() -> str:
    return st.session_state.get("ccy", "EUR")
