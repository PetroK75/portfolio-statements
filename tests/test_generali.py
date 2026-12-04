"""Banca Generali account movements: made-up statement text."""
import pytest

from core.parsers import generali
from core.payments import with_defaults

TEXT = """01 dicembre 2026 10.00
Lista movimenti contabili
Conto: 100 - 200 - 3000000 IT00 J000 0000 000C C000 0000 000
Intestato a: EXAMPLE CLIENT
Saldo Contabile Attuale: EUR 104.390,00
Data Valuta Divisa Importo Descrizione Operazione Saldo Movimento
20/11/2026 20/11/2026 EUR 10.000,00 STORNO 104.390,00
BONIFICO N. / /000 O/C EXAMPLE CLIENT NOTE: Transfer
Motivo storno AC01 Incorrect account
number
18/11/2026 18/11/2026 EUR -10.000,00 VS.DISPOSIZIONE 94.390,00
BONIFICO DA VOI DISPOSTO CRO
00000000000 A FAVORE DI Example Self C.
BENEF. CH0000000000000000000 NOTE: Transfer
15/11/2026 15/11/2026 EUR -1.200,00 DELEGA UNICA 104.390,00
Canale :I01 Dt.conf.: 15/11/2026 Dt.pag.:
10/11/2026 12/11/2026 EUR 4.500,00 COMPRAVENDITA TITOLI 105.590,00
Vendita azioni: EXAMPLE AUTO (MILANO) quantità
300,000 . Dossier: 000/0000000 - titoli
05/11/2026 05/11/2026 EUR 9.900,00 COMPRAVENDITA TITOLI 101.090,00
Vendita BTP EXAMPLE 01/01/2030 valore nominale
10.000,000 EUR. Dossier: 000/0000000
con * sono evidenziati i movimenti non ancora consolidati Pag.1 di 2
01 dicembre 2026
10.00
Data Valuta Divisa Importo Descrizione Operazione Saldo Movimento
01/11/2026 01/11/2026 EUR 91.200,00 BONIFICO 91.190,00
BIC: XXXXITMMXXX CRO:
00000/00000 O/C EXAMPLE BUYER SRL NOTE: Saldo
31/10/2026 31/10/2026 EUR -10,00 CANONE PERIODICO -10,00
con * sono evidenziati i movimenti non ancora consolidati Pag.2 di 2
"""


def test_parse_rows_trades_and_checks():
    st = generali.parse_text(TEXT)
    assert st.account_ref == "Generali 100-200-3000000" and st.base_currency == "EUR"
    kinds = [t.tx_type for t in st.transactions]
    assert kinds == ["deposit", "withdrawal", "withdrawal", "sell", "sell", "deposit", "fee"]
    sale, btp = st.transactions[3], st.transactions[4]
    assert sale.symbol == "EXAMPLE AUTO" and sale.quantity == -300 and sale.price == pytest.approx(15)
    assert btp.quantity == -10000 and btp.instrument_key == "GEN:BTP EXAMPLE 01/01/2030"
    assert st.transactions[2].description.startswith("Tax payment (F24)")
    assert st.transactions[5].description == "Transfer in: EXAMPLE BUYER SRL — Saldo"
    assert st.cash[0].amount == pytest.approx(104390)
    assert {c.name: c.status for c in st.checks}["Running balance: each row = the one before + its amount"] == "ok"
    assert st.all_checks_ok


def test_payment_defaults_tax_and_returned_transfer():
    import pandas as pd
    st = generali.parse_text(TEXT)
    p = pd.DataFrame([dict(id=i, account_id=1, fingerprint=str(i), trade_date=t.trade_date, tx_type=t.tx_type,
                           currency=t.currency, amount=t.amount, description=t.description, bank="Generali",
                           account_ref=st.account_ref, label=None, category=None)
                      for i, t in enumerate(st.transactions) if t.tx_type in ("deposit", "withdrawal")])
    out = with_defaults(p).set_index("id")
    assert out.loc[2, "category"] == "tax"
    assert out.loc[0, "label"] == out.loc[1, "label"] == "Returned transfer (bounced back)"
    assert out.loc[5, "label"] == "EXAMPLE BUYER SRL"
