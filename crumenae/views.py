"""Read-only data for the UI. No network calls here: pages load from the database."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional

from . import assets as assets_mod
from . import check as check_mod
from . import yearend
from .adapters import ADAPTERS
from .classify import CATEGORIES
from .icons import icon_for
from .prices import PriceService
from .util import D, ZERO, dstr


def _wallet_public(ctx, w: Dict[str, Any]) -> Dict[str, Any]:
    from .exports import default_platform
    out = dict(w)
    out["platform_display"] = default_platform(ctx, w)
    for k in ("last_error", "last_warning"):   # stored before a key was saved, or by an older version
        if out.get(k):
            out[k] = ctx.redact(out[k])
    out["bollo_applied"] = bool(w["bollo_applied"])
    out["active"] = bool(w["active"])
    out["lost"] = bool(w["lost"])
    out["check"] = check_mod.public(w)
    out.pop("check_status", None)
    out.pop("check_detail", None)
    out.pop("check_at", None)
    try:
        net = ctx.networks.get(w["network"])
        out["network_name"] = net.name
        out["address_url"] = (net.address_url or "").format(address=w["address"]) if w["address"] else ""
        cls = ADAPTERS.get(net.adapter)
        out["credentials"] = {c: bool(ctx.secrets.get(f"wallet:{w['id']}:{c}")) for c in (cls.credentials if cls else [])}
    except KeyError:
        out["network_name"] = w["network"] + " (unknown)"
    return out


def dashboard(ctx, portfolio: Optional[str] = None) -> Dict[str, Any]:
    prices = PriceService(ctx)
    all_assets = assets_mod.all_assets(ctx)
    in_scope = ctx.wallets(portfolio=portfolio)
    # Lost wallets (keys or access lost) stay in the year-end values but not on the Dashboard.
    wallets = [w for w in in_scope if not w["lost"]]
    lost_count = len(in_scope) - len(wallets)
    ids = {w["id"] for w in wallets}
    rows = [r for r in ctx.db.query("SELECT * FROM current_balances") if r["wallet_id"] in ids]

    holdings: Dict[str, Dict[str, Any]] = {}
    per_wallet: Dict[int, Dict[str, Any]] = defaultdict(lambda: {"value": ZERO, "unpriced": 0})
    unpriced: List[Dict[str, Any]] = []
    price_time = None
    ghosts, likely_spam = set(), set()
    for r in rows:
        amount = D(r["amount"])
        if amount == 0:
            continue
        a = all_assets.get(r["asset_key"]) or {"key": r["asset_key"], "symbol": r["asset_key"], "status": "unmapped"}
        if assets_mod.is_hidden(a):
            continue
        if a.get("status") == "ghost":   # no longer traded: kept for year-end, left off the dashboard
            ghosts.add(assets_mod.group_key(a))
            continue
        if a.get("status") == "unmapped" and assets_mod.looks_like_spam(a.get("symbol"), a.get("name")):
            likely_spam.add(r["asset_key"])   # not marked yet, but its name advertises a website
            continue
        pr = prices.latest(a) if assets_mod.is_priced(a) else None
        g = assets_mod.group_key(a)
        h = holdings.setdefault(g, {"symbol": a["symbol"], "name": a.get("name") or a["symbol"], "icon": icon_for(a),
                                    "amount": ZERO,
                                    "value": ZERO, "price": None, "price_source": None, "price_ts": None,
                                    "wallets": [], "priced": True})
        h["amount"] += amount
        h["wallets"].append({"wallet_id": r["wallet_id"], "asset_key": r["asset_key"], "amount": dstr(amount)})
        if pr and pr.price is not None:
            value = amount * pr.price
            h["value"] += value
            h["price"], h["price_source"], h["price_ts"] = dstr(pr.price), pr.source, pr.price_ts
            per_wallet[r["wallet_id"]]["value"] += value
            price_time = max(price_time or 0, pr.price_ts or 0)
        else:
            h["priced"] = False
            per_wallet[r["wallet_id"]]["unpriced"] += 1
            unpriced.append({"asset_key": r["asset_key"], "symbol": a["symbol"], "amount": dstr(amount),
                             "status": a.get("status")})
    total = sum((h["value"] for h in holdings.values()), ZERO)
    holding_list = sorted(holdings.values(), key=lambda h: h["value"], reverse=True)
    for h in holding_list:
        h["share"] = float(h["value"] / total) if total else 0.0
        h["amount"], h["value"] = dstr(h["amount"]), dstr(h["value"])

    lost_ids = {w["id"] for w in in_scope if w["lost"]}   # year-end totals still include them
    years = sorted({r["fiscal_year"] for r in ctx.db.query("SELECT DISTINCT fiscal_year FROM year_end")})
    series = []
    year_values: Dict[int, Dict[int, Dict[str, Any]]] = {}
    for y in years:
        totals = yearend.wallet_totals(ctx, y)
        year_values[y] = totals
        vals = [t for wid, t in totals.items() if wid in ids or wid in lost_ids]
        series.append({"year": y, "value": dstr(sum((t["value"] for t in vals), ZERO)),
                       "complete": all(t["complete"] for t in vals)})
    last_year = years[-1] if years else None

    wallet_list = []
    for w in wallets:
        pw = per_wallet.get(w["id"], {"value": ZERO, "unpriced": 0})
        ye = year_values.get(last_year, {}).get(w["id"]) if last_year else None
        item = _wallet_public(ctx, w)
        item.update(value_now=dstr(pw["value"]), unpriced=pw["unpriced"],
                    value_last_year_end=dstr(ye["value"]) if ye else None,
                    last_year_complete=ye["complete"] if ye else None,
                    last_year_flags=ye["flags"] if ye else [])
        wallet_list.append(item)

    flags = []
    if wallets and not years:
        flags.append({"level": "warn", "text": "Year-end values not computed yet: press \"Recompute year-end\""})
    elif ctx.yearend_stale():
        flags.append({"level": "warn", "text": f"Year-end values out of date ({ctx.yearend_stale()}): "
                                               "press \"Recompute year-end\""})
    for w in wallets:
        if not w["active"]:
            continue
        if w["last_error"]:
            flags.append({"level": "error", "text": ctx.redact(f"{w['label']}: {w['last_error']}")})
        elif not w["last_sync_at"] and w["network"] != "manual":
            flags.append({"level": "warn", "text": f"{w['label']}: not synced yet"})
        elif w.get("check_status") == "diff":
            n = check_mod.public(w).get("count") or 0
            flags.append({"level": "warn", "text": f"{w['label']}: {n} asset(s) differ from the transactions: "
                                                   "the history is incomplete (Wallets → Check)"})
        elif w.get("check_status") == "partial":
            flags.append({"level": "warn", "text": f"{w['label']}: live balance incomplete at the last sync "
                                                   "(Wallets → Check)"})
    if unpriced:
        flags.append({"level": "warn", "text": f"{len(unpriced)} held asset(s) without a price: map them on the Assets page"})
    for item in wallet_list:
        for f in item["last_year_flags"]:
            flags.append({"level": "error" if "⛔" in f else "warn",
                          "text": f"{item['label']} {last_year}: {f}"})
    return {
        "total_now": dstr(total), "price_time": price_time, "holdings": holding_list,
        "wallets": wallet_list, "series": series, "last_year": last_year, "flags": flags[:50],
        "unpriced": unpriced, "ghost_hidden": len(ghosts), "spam_hidden": len(likely_spam),
        "lost_hidden": lost_count, "portfolios": portfolios(ctx),
        "last_sync": ctx.db.scalar("SELECT MAX(last_sync_at) FROM wallets"),
        "demo": ctx.db.get_meta("demo") == "1",
    }


def portfolios(ctx) -> List[str]:
    return [r["portfolio"] for r in ctx.db.query("SELECT DISTINCT portfolio FROM wallets ORDER BY portfolio")]


def wallets(ctx) -> List[Dict[str, Any]]:
    return [_wallet_public(ctx, w) for w in ctx.wallets()]


def year_detail(ctx, year: int, portfolio: Optional[str] = None) -> Dict[str, Any]:
    ids = {w["id"]: w for w in ctx.wallets(portfolio=portfolio)}
    all_assets = assets_mod.all_assets(ctx)
    by_wallet: Dict[int, Dict[str, Any]] = {}
    for r in yearend.rows_for_year(ctx, year):
        if r["wallet_id"] not in ids:
            continue
        w = by_wallet.setdefault(r["wallet_id"], {"wallet": _wallet_public(ctx, ids[r["wallet_id"]]),
                                                  "assets": [], "source": "", "flags": []})
        if r["asset_key"] == "*":
            w["source"] = r["balance_source"]
            w["source_label"] = yearend.SOURCE_LABELS.get(r["balance_source"], r["balance_source"])
            w["flags"] = r["flags"]
            continue
        row = {k: r[k] for k in ("asset_key", "symbol", "name", "amount", "price_eur", "price_source",
                                 "price_ts", "value_eur", "flags", "asset_status")}
        row["icon"] = icon_for(all_assets.get(r["asset_key"]))
        w["assets"].append(row)
    for w in by_wallet.values():
        w["value"] = dstr(sum((D(a["value_eur"]) for a in w["assets"] if a["value_eur"]), ZERO))
        w["complete"] = (w["source"] != "missing" and all(a["value_eur"] is not None for a in w["assets"])
                         and not any(f.startswith("⛔") for a in w["assets"] for f in a["flags"] or []))
    cal = ctx.calendar
    return {"year": year, "cutoff": cal.cutoff(year), "cutoff_local": cal.iso_local(cal.cutoff(year)),
            "timezone": cal.tz_name, "wallets": list(by_wallet.values()),
            "years": [r["fiscal_year"] for r in ctx.db.query(
                "SELECT DISTINCT fiscal_year FROM year_end ORDER BY fiscal_year")]}


def transactions(ctx, wallet_id: Optional[int] = None, year: Optional[int] = None,
                 category: Optional[str] = None, q: Optional[str] = None, portfolio: Optional[str] = None,
                 limit: int = 200, offset: int = 0, lost: bool = False) -> Dict[str, Any]:
    sql = (" FROM movements m JOIN wallets w ON w.id=m.wallet_id LEFT JOIN assets a ON a.key=m.asset_key"
           " WHERE 1=1")
    params: List[Any] = []
    if wallet_id:
        sql += " AND m.wallet_id=?"
        params.append(wallet_id)
    elif lost:
        sql += " AND w.lost=1"          # the "Lost wallets" choice
    else:
        sql += " AND w.lost=0"          # lost wallets hidden unless chosen
    if portfolio:
        sql += " AND w.portfolio=?"
        params.append(portfolio)
    if year:
        cal = ctx.calendar
        sql += " AND m.ts BETWEEN ? AND ?"
        params += [cal.start(year), cal.cutoff(year)]
    if category == "all":
        pass                                   # everything, spam included
    elif category:
        sql += " AND m.category=?"
        params.append(category)
    else:
        sql += " AND COALESCE(m.category,'') <> 'spam'"   # spam hidden by default
    if q:
        # % and _ typed in the search are literal characters, not wildcards
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        sql += (" AND (m.tx_hash LIKE ? ESCAPE '\\' OR m.counterparty LIKE ? ESCAPE '\\'"
                " OR a.symbol LIKE ? ESCAPE '\\' OR m.note LIKE ? ESCAPE '\\')")
        params += [like] * 4
    total = ctx.db.scalar("SELECT COUNT(*)" + sql, params)
    rows = ctx.db.query(
        "SELECT m.*, w.label AS wallet_label, w.network, a.symbol, a.status AS asset_status,"
        " a.coingecko_id AS asset_cg, a.binance_symbol AS asset_ticker, a.fiat AS asset_fiat" + sql +
        " ORDER BY m.ts DESC, m.id DESC LIMIT ? OFFSET ?", params + [min(limit, 1000), offset])
    cal = ctx.calendar
    for r in rows:
        r["icon"] = icon_for({"status": r["asset_status"], "coingecko_id": r.pop("asset_cg"),
                              "binance_symbol": r.pop("asset_ticker"), "fiat": r.pop("asset_fiat")})
        r["time_local"] = cal.iso_local(r["ts"])
        try:
            r["tx_url"] = (ctx.networks.get(r["network"]).tx_url or "").format(tx=r["tx_hash"]) if r["tx_hash"] else ""
        except KeyError:
            r["tx_url"] = ""
    return {"total": total, "rows": rows, "categories": CATEGORIES}


def asset_list(ctx) -> List[Dict[str, Any]]:
    rows = ctx.db.query(
        "SELECT a.*, (SELECT COUNT(*) FROM movements m WHERE m.asset_key=a.key) AS movements,"
        " (SELECT GROUP_CONCAT(c.amount) FROM current_balances c WHERE c.asset_key=a.key) AS held"
        " FROM assets a ORDER BY (a.status='unmapped') DESC, a.network, a.symbol")
    # Wallets linked to each asset: those holding it now first, then those that moved it or
    # have it in a snapshot / manual entry.
    labels = {w["id"]: w["label"] for w in ctx.wallets()}
    lost = {w["id"] for w in ctx.wallets() if w["lost"]}
    holding: Dict[str, set] = defaultdict(set)
    held_lost: Dict[str, Any] = defaultdict(lambda: ZERO)
    for c in ctx.db.query("SELECT wallet_id, asset_key, amount FROM current_balances"):
        if D(c["amount"]) != 0:
            holding[c["asset_key"]].add(c["wallet_id"])
            if c["wallet_id"] in lost:
                held_lost[c["asset_key"]] += D(c["amount"])
    linked: Dict[str, set] = defaultdict(set)
    for c in ctx.db.query("SELECT DISTINCT wallet_id, asset_key FROM movements"
                          " UNION SELECT DISTINCT wallet_id, asset_key FROM snapshots"
                          " UNION SELECT wallet_id, asset_key FROM current_balances"):
        linked[c["asset_key"]].add(c["wallet_id"])
    for r in rows:
        r["icon"] = icon_for(r)
        # "held" counts the wallets you can use; what lost wallets hold is apart ("held_lost").
        r["held"] = dstr(sum((D(x) for x in (r["held"] or "").split(",") if x), ZERO) - held_lost[r["key"]])
        r["held_lost"] = dstr(held_lost[r["key"]])
        now = holding.get(r["key"], set())
        r["wallets"] = [{"id": wid, "label": labels[wid], "held": True, "lost": wid in lost}
                        for wid in sorted(now, key=lambda i: labels.get(i, "")) if wid in labels] + \
            [{"id": wid, "label": labels[wid], "held": False, "lost": wid in lost}
             for wid in sorted(linked.get(r["key"], set()) - now, key=lambda i: labels.get(i, "")) if wid in labels]
        # Linked only to lost wallets: listed under Assets → Lost, not "Held & to map".
        r["lost_only"] = bool(r["wallets"]) and all(w["lost"] for w in r["wallets"])
    return rows
