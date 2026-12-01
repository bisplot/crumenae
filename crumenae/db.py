"""SQLite storage. One file (data/crumenae.db) holds everything personal."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- User preferences (JSON values). Defaults live in settings.py.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Networks added from the UI (Etherscan-compatible EVM chains etc.).
CREATE TABLE IF NOT EXISTS custom_networks (
    id     TEXT PRIMARY KEY,
    config TEXT NOT NULL
);

-- Your addresses / accounts. `address` is empty for exchange and manual accounts.
CREATE TABLE IF NOT EXISTS wallets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT NOT NULL,
    network       TEXT NOT NULL,
    address       TEXT NOT NULL DEFAULT '',
    portfolio     TEXT NOT NULL DEFAULT 'Personal',
    platform      TEXT NOT NULL DEFAULT '',   -- MetaMask, Ledger, Binance... (wallets.csv)
    rw_slot       INTEGER,
    bollo_applied INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    notes         TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    last_sync_at  INTEGER,
    last_error    TEXT,
    staking       INTEGER NOT NULL DEFAULT 0,  -- unused (old Staking page), kept for old databases
    lost          INTEGER NOT NULL DEFAULT 0   -- keys/access lost: off the Dashboard, still in year-end values
);
CREATE UNIQUE INDEX IF NOT EXISTS wallets_uniq ON wallets(network, address, label);

-- Adapter cursors (last block, last signature...), JSON per wallet.
CREATE TABLE IF NOT EXISTS sync_state (
    wallet_id INTEGER PRIMARY KEY REFERENCES wallets(id) ON DELETE CASCADE,
    state     TEXT NOT NULL
);

-- Every asset seen. Price mapping is editable from the Assets page.
CREATE TABLE IF NOT EXISTS assets (
    key            TEXT PRIMARY KEY,      -- e.g. ethereum:native, ethereum:0xa0b8..., binance:BTC
    network        TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    name           TEXT NOT NULL DEFAULT '',
    decimals       INTEGER,
    contract       TEXT,
    coingecko_id   TEXT,
    binance_symbol TEXT,
    fiat           TEXT,                  -- 'EUR', 'USD'... for fiat balances on exchanges
    status         TEXT NOT NULL DEFAULT 'unmapped',  -- known | mapped | unmapped | spam | ignored | ghost
    updated_at     INTEGER
);

-- Normalized ledger: one row per balance change of one asset in one wallet.
CREATE TABLE IF NOT EXISTS movements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet_id       INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    uid             TEXT NOT NULL,          -- adapter-made unique id, makes sync idempotent
    tx_hash         TEXT NOT NULL DEFAULT '',
    ts              INTEGER NOT NULL,       -- unix seconds, UTC
    asset_key       TEXT NOT NULL,
    amount          TEXT NOT NULL,          -- signed decimal: + received, - sent
    kind            TEXT NOT NULL,          -- in | out | fee
    counterparty    TEXT NOT NULL DEFAULT '',
    from_address    TEXT NOT NULL DEFAULT '',   -- sender of this leg, when the source tells
    to_address      TEXT NOT NULL DEFAULT '',   -- recipient of this leg
    failed          INTEGER NOT NULL DEFAULT 0,
    balance_after   TEXT,                   -- absolute balance after the tx, when the chain says it
    info            TEXT NOT NULL DEFAULT '',
    category        TEXT,
    category_source TEXT NOT NULL DEFAULT 'auto',   -- auto | user
    note            TEXT NOT NULL DEFAULT '',
    price_eur       TEXT,
    value_eur       TEXT,
    price_source    TEXT,
    UNIQUE (wallet_id, uid)
);
CREATE INDEX IF NOT EXISTS movements_wallet_ts ON movements(wallet_id, ts);
CREATE INDEX IF NOT EXISTS movements_hash ON movements(tx_hash);

-- Latest live balances per wallet.
CREATE TABLE IF NOT EXISTS current_balances (
    wallet_id  INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    asset_key  TEXT NOT NULL,
    amount     TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (wallet_id, asset_key)
);

-- Point-in-time balances: live sync results, scheduled year-end snapshots,
-- exchange daily snapshots, archive-node reads, manual entries.
CREATE TABLE IF NOT EXISTS snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet_id INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    taken_at  INTEGER NOT NULL,
    asset_key TEXT NOT NULL,
    amount    TEXT NOT NULL,
    source    TEXT NOT NULL,     -- live | scheduled | exchange_daily | chain_state | manual
    note      TEXT NOT NULL DEFAULT '',
    UNIQUE (wallet_id, taken_at, asset_key, source)
);
CREATE INDEX IF NOT EXISTS snapshots_wallet_time ON snapshots(wallet_id, taken_at);

-- Computed balances and EUR values at each fiscal-year cutoff.
CREATE TABLE IF NOT EXISTS year_end (
    fiscal_year    INTEGER NOT NULL,
    wallet_id      INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    asset_key      TEXT NOT NULL,
    cutoff_ts      INTEGER NOT NULL,
    amount         TEXT NOT NULL,
    balance_source TEXT NOT NULL,
    price_eur      TEXT,
    price_source   TEXT,
    price_ts       INTEGER,
    value_eur      TEXT,
    flags          TEXT NOT NULL DEFAULT '[]',
    computed_at    INTEGER NOT NULL,
    PRIMARY KEY (fiscal_year, wallet_id, asset_key)
);

-- Price cache, keyed by price identity (cg:<id>, bn:<SYMBOL>, fiat:<CUR>).
CREATE TABLE IF NOT EXISTS prices (
    price_key  TEXT NOT NULL,
    ts         INTEGER NOT NULL,
    price_eur  TEXT NOT NULL,
    source     TEXT NOT NULL,
    price_ts   INTEGER,
    note       TEXT NOT NULL DEFAULT '',
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (price_key, ts)
);

-- EUR value of each wallet at the end of every day (history.py), for the Dashboard chart.
CREATE TABLE IF NOT EXISTS value_history (
    wallet_id INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    day       TEXT NOT NULL,
    value_eur TEXT NOT NULL,
    unpriced  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (wallet_id, day)
);

-- ECB reference rates: units of `currency` per 1 EUR.
CREATE TABLE IF NOT EXISTS fx_rates (
    currency TEXT NOT NULL,
    day      TEXT NOT NULL,
    rate     TEXT NOT NULL,
    PRIMARY KEY (currency, day)
);

-- API calls made per service and UTC day (daily caps, Settings → Blockchain APIs or Price sources).
CREATE TABLE IF NOT EXISTS api_usage (
    service TEXT NOT NULL,
    day     TEXT NOT NULL,
    calls   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (service, day)
);

CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER NOT NULL,
    wallet_id INTEGER,
    level     TEXT NOT NULL,
    message   TEXT NOT NULL
);
"""


class Database:
    """Thread-safe wrapper around one SQLite connection."""

    def __init__(self, path: str):
        self.path = str(path)
        self._lock = threading.RLock()
        self._depth = 0
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        renamed = self._rename_duplicate_wallets()
        self.conn.executescript(SCHEMA)
        self._migrate()
        if renamed:
            old = self.get_meta("settings_repaired")
            note = f"{renamed} duplicate wallet(s) renamed \"… (duplicate N)\": delete the extra one on Wallets"
            self.set_meta("settings_repaired", f"{old}; {note}" if old else note)

    def _rename_duplicate_wallets(self) -> int:
        """Databases made before the unique index on wallets(network, address, label) can hold the
        same wallet twice, and creating the index would then stop the app from starting. The 2nd
        and later copies get " (duplicate 2)", " (duplicate 3)"… in the label; nothing is deleted."""
        has_table = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wallets'").fetchone()
        has_index = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='wallets_uniq'").fetchone()
        if not has_table or has_index:
            return 0
        rows = self.conn.execute("SELECT id, network, address, label FROM wallets ORDER BY id").fetchall()
        taken = {(r["network"], r["address"], r["label"]) for r in rows}
        seen, renamed = set(), 0
        for r in rows:
            key = (r["network"], r["address"], r["label"])
            if key not in seen:
                seen.add(key)
                continue
            n = 2
            while (r["network"], r["address"], f"{r['label']} (duplicate {n})") in taken:
                n += 1
            label = f"{r['label']} (duplicate {n})"
            self.conn.execute("UPDATE wallets SET label=? WHERE id=?", (label, r["id"]))
            taken.add((r["network"], r["address"], label))
            renamed += 1
        return renamed

    # Columns added after the first release: (table, column, definition).
    ADDED_COLUMNS = (
        ("wallets", "platform", "TEXT NOT NULL DEFAULT ''"),
        ("wallets", "staking", "INTEGER NOT NULL DEFAULT 0"),
        ("wallets", "lost", "INTEGER NOT NULL DEFAULT 0"),
        ("wallets", "last_warning", "TEXT"),           # warnings of the last sync (it still completed)
        ("wallets", "check_status", "TEXT"),           # live balance vs history: ok | diff | partial | n/a
        ("wallets", "check_detail", "TEXT"),           # JSON: the assets that differ, or what was not read
        ("wallets", "check_at", "INTEGER"),
        ("movements", "from_address", "TEXT NOT NULL DEFAULT ''"),
        ("movements", "to_address", "TEXT NOT NULL DEFAULT ''"),
    )

    def _migrate(self) -> None:
        """Bring a database created by an older version up to SCHEMA_VERSION."""
        for table, column, definition in self.ADDED_COLUMNS:
            existing = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        if self.get_meta("cleanup_staking_v1") is None:
            self._remove_staking()
        if self.get_meta("blockchair_default_v1") is None:
            self._leave_trezor()
        self._repair_settings()
        self.set_meta("schema_version", str(SCHEMA_VERSION))

    def _repair_settings(self) -> None:
        """Values that older versions let in but that break the app (Settings page, year-end,
        report): an IC rate that is not a finite number in [0, 0.1], providers that are not valid,
        rate limits with non-finite numbers, manual balances that are not finite numbers. Removed on
        every open (cheap, idempotent); what was repaired is noted in meta "settings_repaired"."""
        import json
        import math
        from . import providers as providers_mod
        from .util import valid_ic_rate
        fixed = []

        def load(key):
            row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if not row:
                return None, False
            try:
                return json.loads(row[0]), True
            except ValueError:
                return None, True

        with self.tx():
            value, present = load("ic_rate")
            if present and valid_ic_rate(value) is None:
                self.conn.execute("DELETE FROM settings WHERE key='ic_rate'")
                fixed.append(f"IC rate {value!r} reset to the default")
            value, present = load("providers")
            if present:
                good = [p for p in value if isinstance(p, dict) and p.get("type") in providers_mod.TYPES
                        and p.get("id") and p.get("name") and str(p.get("base_url") or "").startswith(("https://", "http://"))
                        ] if isinstance(value, list) else []
                if not isinstance(value, list) or len(good) != len(value):
                    self.conn.execute("UPDATE settings SET value=? WHERE key='providers'", (json.dumps(good),))
                    fixed.append(f"{(len(value) if isinstance(value, list) else 1) - len(good)} invalid provider(s) removed")
            value, present = load("rate_limits")
            if present:
                def finite(lim):
                    return isinstance(lim, dict) and all(
                        lim.get(k) is None or (isinstance(lim.get(k), (int, float)) and math.isfinite(lim[k]) and lim[k] > 0)
                        for k in ("rate", "per_day"))
                good = {k: v for k, v in value.items() if finite(v)} if isinstance(value, dict) else {}
                if not isinstance(value, dict) or len(good) != len(value):
                    self.conn.execute("UPDATE settings SET value=? WHERE key='rate_limits'", (json.dumps(good),))
                    fixed.append("invalid call limits removed")
            # Manual balances that are not numbers stay (the year-end flags them "⛔ Invalid amount" and
            # the wallet is incomplete until corrected: never dropped silently); only the live balance
            # derived from them is cleared, so the Dashboard total is not NaN.
            self.conn.execute("DELETE FROM current_balances WHERE lower(amount) LIKE '%nan%' OR lower(amount) LIKE '%inf%'")
            bad = self.conn.execute("SELECT COUNT(*) FROM snapshots WHERE source='manual' AND "
                                    "(lower(amount) LIKE '%nan%' OR lower(amount) LIKE '%inf%')").fetchone()[0]
            if bad and self.get_meta("invalid_manual_noted") != str(bad):
                self.set_meta("invalid_manual_noted", str(bad))
                fixed.append(f"{bad} manual balance(s) are not numbers: correct them (Year-end, ⛔ Invalid amount)")
            if fixed:
                self.set_meta("settings_repaired", "; ".join(fixed))
                self.set_meta("yearend_stale", "invalid values repaired: recompute the year-end")

    TREZOR_PROVIDERS = ("blockbook_doge", "blockbook_bch")

    def _leave_trezor(self) -> None:
        """Trezor's public Blockbook servers refuse every app but Trezor Suite: networks pinned to
        them (or to a trezor.io URL) in Settings go back to their default, Blockchair. Once."""
        import json
        with self.tx():
            row = self.conn.execute("SELECT value FROM settings WHERE key='network_overrides'").fetchone()
            try:
                overrides = json.loads(row[0]) if row else {}
            except ValueError:
                overrides = {}
            if isinstance(overrides, dict):
                changed = False
                for ov in overrides.values():
                    if not isinstance(ov, dict):
                        continue
                    if ov.get("provider") in self.TREZOR_PROVIDERS:
                        ov.pop("provider")
                        changed = True
                    if "trezor.io" in str(ov.get("explorer_api") or ""):
                        ov.pop("explorer_api")
                        changed = True
                if changed:
                    self.conn.execute("UPDATE settings SET value=? WHERE key='network_overrides'",
                                      (json.dumps({k: v for k, v in overrides.items() if v}),))
            self.set_meta("blockchair_default_v1", "1")

    # Keys a staking version of the app kept in each wallet's sync state.
    STAKING_STATE_KEYS = ("staking", "stake_accounts", "stake_epochs", "reward_epoch")

    def _remove_staking(self) -> None:
        """Staking was removed: delete what a version with staking stored (stake-account and
        staking-contract assets with their movements and balances, staking positions, the staking
        tick), once. Coins counted in a wallet's own balance (Terra delegations, frozen TRX, Binance
        Earn) and rewards received as transactions are kept."""
        import json
        stake = "%:stake:%"
        with self.tx():
            had = self.conn.execute("SELECT COUNT(*) FROM assets WHERE key LIKE ?", (stake,)).fetchone()[0]
            for table, column in (("movements", "asset_key"), ("current_balances", "asset_key"),
                                  ("snapshots", "asset_key"), ("year_end", "asset_key"), ("assets", "key")):
                self.conn.execute(f"DELETE FROM {table} WHERE {column} LIKE ?", (stake,))
            self.conn.execute("DROP TABLE IF EXISTS staking_positions")
            self.conn.execute("DELETE FROM meta WHERE key LIKE 'earn_positions:%' OR key LIKE 'validator:%'")
            self.conn.execute("UPDATE wallets SET staking=0 WHERE staking<>0")
            for row in self.conn.execute("SELECT wallet_id, state FROM sync_state").fetchall():
                try:
                    state = json.loads(row[1] or "{}")
                except ValueError:
                    continue
                if not isinstance(state, dict) or not any(k in state for k in self.STAKING_STATE_KEYS):
                    continue
                for acct in state.get("stake_accounts") or []:
                    (state.get("until") or {}).pop(acct, None)   # Solana: stake accounts' cursors
                for k in self.STAKING_STATE_KEYS:
                    state.pop(k, None)
                self.conn.execute("UPDATE sync_state SET state=? WHERE wallet_id=?", (json.dumps(state), row[0]))
            if had:
                self.set_meta("yearend_stale", "staking removed: recompute the year-end")
            self.set_meta("cleanup_staking_v1", "1")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            outer = self._depth == 0
            if outer:
                self.conn.execute("BEGIN")
            self._depth += 1
            try:
                yield self.conn
            except BaseException:
                self._depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self.conn.execute("COMMIT")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        with self._lock:
            self.conn.executemany(sql, rows)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        with self._lock:
            row = self.conn.execute(sql, params).fetchone()
            return row[0] if row else None

    def get_meta(self, key: str) -> Optional[str]:
        return self.scalar("SELECT value FROM meta WHERE key=?", (key,))

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta(key, value) VALUES(?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def close(self) -> None:
        with self._lock:
            self.conn.close()
