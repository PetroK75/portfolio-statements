"""Batch import: read many statement files in memory, check each one's structure and
totals, merge files of the same account where the bank's export needs it (HL), and work
out what's new versus already saved across the whole batch. Nothing is saved here."""
from __future__ import annotations

import hashlib
from typing import List, Tuple

import pandas as pd

from core import db
from core.parsers import SUPPORTED, detect


def analyse(eng, files: List[Tuple[str, bytes]]):
    """Read every file in memory: format, account, period, checks, and what's new vs saved,
    across the whole batch (same account in several files is saved once)."""
    import json
    done = set()
    with eng.connect() as conn:
        for sha_, tj in conn.execute(db.select(db.imports.c.file_sha256, db.imports.c.totals_json)):
            done.add(sha_)
            try:      # files merged into one import (e.g. HL years) are remembered one by one
                done.update(json.loads(tj or "{}").get("file_shas", []))
            except ValueError:
                pass
    items, skipped, batch_sha = [], [], set()
    groups, pending = {}, []
    for fname, raw in files:
        sha = hashlib.sha256(raw).hexdigest()
        if sha in batch_sha:
            skipped.append((fname, "same file twice in this batch"))
            continue
        batch_sha.add(sha)
        if sha in done:
            skipped.append((fname, "already imported (exact same file)"))
            continue
        parser = detect(raw, fname)
        if parser is None:
            skipped.append((fname, f"format not recognised — supported: {SUPPORTED}"))
            continue
        try:
            if hasattr(parser, "merge"):
                one = parser.parse_one(raw, fname)
                pending.append((parser, one, sha, fname))
                continue
            ps = parser.parse(raw, fname)
        except Exception as e:  # never echo file contents
            skipped.append((fname, f"couldn't be read ({type(e).__name__}: {e})"))
            continue
        items.append({"names": [fname], "parser": parser, "st": ps, "sha": sha})
    # files that need merging (e.g. HL): place each in its account, then merge per account
    saved = db.all_transactions(eng) if pending else pd.DataFrame()

    def saved_txs(bank, acct):
        from core.models import Transaction
        if saved.empty:
            return []
        mine = saved[(saved["bank"] == bank) & (saved["account_ref"] == acct)]
        return [Transaction(pd.Timestamp(r.trade_date).date(), r.tx_type, r.currency, r.amount or 0.0,
                            instrument_key=r.instrument_key, symbol=r.symbol, description=r.description or "",
                            quantity=r.quantity if pd.notna(r.quantity) else None,
                            price=r.price if pd.notna(r.price) else None) for r in mine.itertuples()]

    for parser in {id(pp): pp for pp, *_ in pending}.values():
        mine = [x for x in pending if x[0] is parser]
        if hasattr(parser, "resolve"):
            accts = set(saved.loc[saved["bank"] == parser.BANK, "account_ref"]) if not saved.empty else set()
            parser.resolve([one for _, one, _, _ in mine], {a: saved_txs(parser.BANK, a) for a in accts})
        for _, one, sha, fname in mine:
            if hasattr(parser, "resolve") and getattr(one, "product", "x") is None:
                skipped.append((fname, "can't tell which HL account this is (ISA, SIPP…): it has no product "
                                       "clue and isn't linked to another file. Upload it together with the same "
                                       "year's files of that account."))
                continue
            g = groups.setdefault((parser.NAME, one.account_ref), {"parser": parser, "parts": [], "shas": [],
                                                                   "names": []})
            g["parts"].append(one); g["shas"].append(sha); g["names"].append(fname)
    for (pname, acct), g in groups.items():
        ctx = saved_txs(g["parts"][0].bank, acct)
        ps = g["parser"].merge(g["parts"], context=ctx)
        ps.file_shas = g["shas"]
        items.append({"names": g["names"], "parser": g["parser"], "st": ps,
                      "sha": hashlib.sha256("".join(sorted(g["shas"])).encode()).hexdigest()})
    items.sort(key=lambda it: (it["st"].bank, it["st"].account_ref, it["st"].period_end or pd.Timestamp.min.date()))
    # what's new, counting rows that an earlier file of this batch already brings
    claimed, hist = {}, db.list_imports(eng)
    for it in items:
        ps = it["st"]
        pv = db.preview_transactions(eng, ps)
        acc = (ps.bank, ps.account_ref)
        fps = [fp for _, fp in db.statement_fingerprints(ps)]
        in_batch = sum(1 for fp in fps if fp in claimed.get(acc, set()))
        claimed.setdefault(acc, set()).update(fps)
        pv["new"] = max(0, pv["new"] - in_batch)
        pv["duplicates"] += in_batch
        it["pv"] = pv
        # overlaps: other files of this batch, and statements already imported, for the same account
        notes = []
        for o in items:
            if o is not it and (o["st"].bank, o["st"].account_ref) == acc and o["st"].period_start and ps.period_start \
                    and o["st"].period_start <= ps.period_end and ps.period_start <= o["st"].period_end:
                notes.append(f"overlaps {', '.join(o['names'])[:40]} in this batch")
        if not hist.empty:
            h = hist[(hist["bank"] == ps.bank) & (hist["account_ref"] == ps.account_ref)]
            for r in h.itertuples():
                if r.period_start and ps.period_start and pd.Timestamp(r.period_start).date() <= ps.period_end \
                        and ps.period_start <= pd.Timestamp(r.period_end).date():
                    notes.append(f"overlaps saved {r.file_name[:30]} ({r.period_start} → {r.period_end})")
        it["overlaps"] = notes
        # nothing new and the period is already covered by a saved statement: skip it
        covered = not hist.empty and any(
            r.period_start and pd.Timestamp(r.period_start).date() <= (ps.period_start or ps.period_end)
            and pd.Timestamp(r.period_end).date() >= ps.period_end
            for r in hist[(hist["bank"] == ps.bank) & (hist["account_ref"] == ps.account_ref)].itertuples())
        it["skip"] = covered and pv["new"] == 0 and not pv.get("notes_to_labels")
    for it in [i for i in items if i["skip"]]:
        skipped.append((", ".join(it["names"])[:80], "nothing new — every transaction is already saved and the "
                                                     "period is covered by an earlier import"))
    return [i for i in items if not i["skip"]], skipped


