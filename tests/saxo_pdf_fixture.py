"""Synthetic word layouts mimicking Saxo's 'Transaction and balance report' PDF.
Made-up numbers; positions and column layout follow the real report."""
from core.parsers.saxo_pdf import Word


def line(top, *cells):
    """cells: (x0, text) pairs; a text with spaces becomes several words."""
    out = []
    for x0, text in cells:
        x = x0
        for part in str(text).split():
            out.append(Word(part, x, x + 4.2 * len(part), top))
            x += 4.2 * len(part) + 3
    return out


def flow(top, text, x0=28):
    return line(top, (x0, text))


def tx_header(top=60):
    return (line(top, (28, "TradeDate"), (79, "ValueDate"), (128, "TradeID"), (173, "Product"),
                 (227, "Instrument"), (353, "Type"), (394, "Open/Close"), (451, "Quantity"), (513, "Price"),
                 (538, "ConversionRate"), (607, "RealizedP/L"), (763, "Totalcosts"))
            + line(top + 9, (227, "Instrument"), (676, "Booked"), (718, "Booked"))
            + line(top + 18, (292, "currency"), (676, "amount"), (718, "Costs")))


def tx_row(top, d, tid, product, instr, ccy, typ, oc, qty, price, conv, rpl, amount, costs, total):
    cells = [(28, d), (77, d), (122 if tid != "-" else 141, tid), (178, product)]
    if instr:
        cells.append((227, instr))
    cells.append((299, ccy))
    if typ:
        cells.append((339, typ))
    if oc:
        cells.append((404, oc))
    cells += [(462 if qty != "-" else 477, qty), (513, price), (556, conv), (646 if rpl == "-" else 620, rpl),
              (668, amount), (720, costs), (783, total)]
    return line(top, *cells)


def pages():
    p1 = (flow(20, "CH - 11111111 - 11111111") + flow(32, "Transaction and balance report")
          + flow(44, "Reporting period: 01-Oct-2026 - 31-Oct-2026"))
    p2 = (flow(20, "Account balance overview")
          + flow(60, "AccountID Account Ccy CashBalance Accruals Accountvalue CashBalance Accruals Accountvalue")
          + flow(80, "12345/100001 EUR 0.00 0.00 0.00 0.00 5,000.00 2.00 16,500.00 21,502.00 0.00")
          + flow(90, "12345/100002 USD 0.00 0.00 0.00 0.00 18,010.00 0.00 -6,000.00 12,010.00 -50,000.00")
          + flow(95, "12345/100003 GBP 0.00 0.00 0.00 0.00 0.00 0.00 3,000.00 3,000.00 0.00")
          + flow(100, "Total - EUR 0.00 0.00 0.00 0.00 21,568.40 2.00 10,180.00 31,750.40 -")
          + flow(130, "AccountID Account Ccy Income Cost RealizedP/L P/L")
          + flow(140, "12345/100001 EUR 100.00 10.00 0.00 500.00 0.00 20,502.00"))
    p3 = (flow(20, "Holdings - (12345/100001), EUR") + flow(32, "31-Oct-2026")
          + flow(50, "Instrument Symbol PositionID Opendate Quantity ConversionRate Openingprice Currentprice %Pricechange P/L MarketValue")
          + flow(56, "Exchangetradedproducts(ETF, ETC, ETN)")
          + flow(62, "iSharesCoreDAX")
          + flow(72, "UCITSETF(ISIN: EXS1:xetr 1234567890 EUR 01-Oct-2026 100 1.0000 150.1000 155.0000 3.26% 490.00 15,500.00")
          + flow(82, "DE0005933931)")
          + flow(88, "Stocks")
          + flow(92, "AcmeHoldings")
          + flow(102, "Inc.(ISIN: ACM:xetr 2223334445 EUR 01-Oct-2026 10 1.0000 100.0000 100.0000 0.00% 0.00 1,000.00")
          + flow(112, "DE000A1B2C34)")
          + flow(130, "Total - - - - - - - - - 490.00 16,500.00"))
    p4 = (flow(20, "Holdings - (12345/100002), USD") + flow(32, "31-Oct-2026")
          + flow(50, "Instrument Symbol PositionID Opendate Quantity ConversionRate Openingprice Currentprice %Pricechange P/L MarketValue")
          + flow(62, "S&P 500 Index SPX 18Dec26 P5000")
          + flow(72, "9876543210 USD 02-Oct-2026 -2 1.0000 40.0000 30.0000 25.00% 2,000.00 -6,000.00 18-Dec-2026 5000")
          + flow(82, "Put")
          + flow(100, "Total - - - - - - - - - 2,000.00 -6,000.00"))
    p5 = (flow(20, "Transactions - (12345/100001), EUR") + tx_header()
          + flow(95, "Deposit")
          + tx_row(105, "01-Oct-2026", "-", "Cash", "", "EUR", "Deposit", "", "-", "0.000", "1.0000", "-", "30,000.00", "0", "0")
          + flow(120, "iShares Core DAX Buy 100@150.00", x0=227)
          + tx_row(130, "01-Oct-2026", "5550001111", "ETF", "iShares", "EUR", "", "OPEN", "100", "150.000", "1.0000", "-", "-15,010.00", "-10.00", "-10.00")
          + tx_row(150, "05-Oct-2026", "-", "Cash", "", "EUR", "Withdrawal", "", "-", "0.000", "1.0000", "-", "-9,990.00", "0", "0"))
    p6 = (flow(20, "Transactions - (12345/100002), USD") + tx_header()
          + tx_row(105, "01-Oct-2026", "-", "Cash", "", "USD", "Deposit", "", "-", "0.000", "1.0000", "-", "10,000.00", "0", "0")
          + flow(120, "S&P 500 Sell -2@40.00", x0=227)
          + tx_row(130, "02-Oct-2026", "5550002222", "", "", "USD", "", "OPEN", "-2", "40.000", "1.0000", "-", "7,997.50", "-2.50", "-2.50")
          + flow(140, "Option SPX18DEC26P5000 USD", x0=173)
          + tx_row(160, "15-Oct-2026", "-", "Stock", "Apple", "USD", "", "", "-", "0.000", "1.0000", "-", "12.50", "0", "0")
          + flow(170, "Cash dividend", x0=227))
    p7 = flow(20, "Bookings statement - (12345/100002), USD") + flow(40, "Product Type Debit Credit Total")
    # London line: Saxo labels it GBP but quotes prices in pence (250p open, 300p now; value £3,000)
    p8 = (flow(20, "Holdings - (12345/100003), GBP") + flow(32, "31-Oct-2026")
          + flow(50, "Instrument Symbol PositionID Opendate Quantity ConversionRate Openingprice Currentprice %Pricechange P/L MarketValue")
          + flow(62, "Some London Plc")
          + flow(72, "(ISIN: LSE1:xlon 1112223334 GBP 01-Oct-2026 1,000 1.0000 250.0000 300.0000 20.00% 500.00 3,000.00")
          + flow(82, "GB00BH4HKS39)")
          + flow(100, "Total - - - - - - - - - 500.00 3,000.00"))
    return [p1, p2, p3, p4, p5, p6, p7, p8]
