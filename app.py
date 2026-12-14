import hashlib
import os
import pathlib
import sys

import streamlit as st

# Streamlit Cloud pulls a new version of the code without restarting the process, and keeps
# the old copies of already-imported modules: new pages then meet old shared code and crash.
# When any of the app's own code has changed, drop those modules so everything loads fresh.
_ROOT = pathlib.Path(__file__).parent
_CODE = hashlib.sha256("".join(f"{p.relative_to(_ROOT)}:{p.stat().st_mtime_ns}:{p.stat().st_size}"
                               for p in sorted(_ROOT.glob("core/**/*.py"))).encode()).hexdigest()
if os.environ.get("PORTFOLIO_CODE_VERSION") != _CODE:
    for _m in [m for m in sys.modules if m == "core" or m.startswith("core.")]:
        del sys.modules[_m]
    os.environ["PORTFOLIO_CODE_VERSION"] = _CODE
if st.session_state.get("_code") != _CODE:          # objects made by the old code aren't reused
    st.session_state.pop("batch", None)
    st.session_state["_code"] = _CODE

from core.auth import password_on, require_password  # noqa: E402
from core.state import REPORTING_CURRENCIES  # noqa: E402

st.set_page_config(page_title="Portfolio", page_icon="📈", layout="wide")
require_password()

with st.sidebar:
    st.session_state.setdefault("ccy", "EUR")
    st.selectbox("Reporting currency", REPORTING_CURRENCIES, key="ccy")
    _shown = st.session_state.get("show_amounts", False)
    if st.button("🙈 Hide amounts" if _shown else "👁  Show amounts", width="stretch",
                 help="Amounts are hidden when the app opens, on every page. Percentages are always shown."):
        st.session_state.show_amounts = not _shown
        st.rerun()
    if st.button("Refresh prices"):
        st.cache_data.clear()
    if password_on() and st.button("Lock"):                # no lock when the password is off
        st.session_state.clear()
        st.rerun()

# read what most pages need in parallel while the page starts (does nothing once it's cached)
try:
    from core import db as _db
    from core.state import engine as _engine
    _db.prefetch(_engine())
except Exception:  # noqa: BLE001 - the page shows any database problem itself
    pass

pg = st.navigation({
    "Portfolio": [
        st.Page("views/dashboard.py", title="Dashboard", icon="📊", default=True),
        st.Page("views/manual.py", title="Other holdings", icon="🏠"),
        st.Page("views/funds.py", title="Private funds", icon="🏛️"),
        st.Page("views/payments.py", title="Payments", icon="💸"),
        st.Page("views/tax.py", title="Tax (UK)", icon="🧾"),
        st.Page("views/history.py", title="Long-term history", icon="🕰️"),
    ],
    "Data & settings": [
        st.Page("views/import_statement.py", title="Import statement", icon="📥"),
        st.Page("views/accounts.py", title="Accounts", icon="🏦"),
        st.Page("views/mapping.py", title="Mapping & overrides", icon="🔗"),
        st.Page("views/lots.py", title="Opening lots", icon="📜"),
    ],
})
pg.run()
