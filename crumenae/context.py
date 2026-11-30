"""Application context: everything a module needs, created once per data directory."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .db import Database
from .http import HttpClient
from .networks import NetworkRegistry, load_json
from .paths import default_data_dir
from .secrets import SecretStore
from .settings import Settings
from .timeutil import FiscalCalendar
from .util import now


class Context:
    def __init__(self, data_dir: Optional[Path] = None, http: Any = None,
                 secrets_backend: str = "auto", offline: bool = False):
        self.data_dir = Path(data_dir or default_data_dir())
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _adopt_old_database(self.data_dir)
        self.db = Database(str(self.data_dir / "crumenae.db"))
        self.settings = Settings(self.db)
        self.secrets = SecretStore(self.data_dir, backend=secrets_backend)
        self.networks = NetworkRegistry(self.db, self.settings, self.secrets)
        self.http = http or HttpClient()
        from .ratelimit import RateLimiter
        self.limiter = RateLimiter(self.db, self.settings)
        if isinstance(self.http, HttpClient):
            self.http.limiter = self.limiter
        # offline: never call external APIs (demo mode, tests).
        self.offline = offline or self.db.get_meta("demo") == "1"
        self.tokens = load_json("tokens.json")
        symbols = load_json("symbols.json")
        self.fiat = set(symbols.get("fiat", []))
        self.symbol_coingecko: Dict[str, str] = symbols.get("coingecko", {})
        try:
            self._move_rpc_urls_to_secrets()
        except Exception as e:   # never block opening the app
            self.db.set_meta("rpc_to_secrets_error", str(e)[:200])

    @property
    def calendar(self) -> FiscalCalendar:
        return FiscalCalendar(self.settings.get("timezone"), self.settings.get("fiscal_year_end"))

    def wallets(self, active_only: bool = False, portfolio: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM wallets WHERE 1=1"
        params: List[Any] = []
        if active_only:
            sql += " AND active=1"
        if portfolio:
            sql += " AND portfolio=?"
            params.append(portfolio)
        return self.db.query(sql + " ORDER BY portfolio, COALESCE(rw_slot, 9999), label", params)

    def wallet(self, wallet_id: int) -> Dict[str, Any]:
        w = self.db.query_one("SELECT * FROM wallets WHERE id=?", (wallet_id,))
        if not w:
            raise KeyError(f"wallet {wallet_id} not found")
        return w

    # --- year-end values are computed only on request (Recompute year-end) -----------
    def mark_yearend_stale(self, reason: str) -> None:
        """Data that year-end values depend on changed since the last computation."""
        self.db.set_meta("yearend_stale", reason[:200])

    def yearend_stale(self) -> Optional[str]:
        return self.db.get_meta("yearend_stale") or None

    def _move_rpc_urls_to_secrets(self) -> None:
        """Once: RPC URLs that older versions stored in the settings or in custom networks (they may
        carry a key) move to the secret store "rpc_url:<network>"."""
        if self.db.get_meta("rpc_to_secrets_v1"):
            return
        overrides = dict(self.settings.get("network_overrides") or {})
        changed = False
        for nid, ov in list(overrides.items()):
            if isinstance(ov, dict) and "rpc_url" in ov:
                url = ov.pop("rpc_url")
                if url and not self.secrets.get(f"rpc_url:{nid}"):
                    self.secrets.set(f"rpc_url:{nid}", str(url))
                changed = True
                if not ov:
                    overrides.pop(nid)
        if changed:
            self.settings.set("network_overrides", overrides)
        for row in self.db.query("SELECT id, config FROM custom_networks"):
            cfg = json.loads(row["config"] or "{}")
            url = cfg.pop("rpc_url", None)
            if url is None:
                continue
            if url and not self.secrets.get(f"rpc_url:{row['id']}"):
                self.secrets.set(f"rpc_url:{row['id']}", str(url))
            cfg["rpc_url_set"] = bool(url or self.secrets.get(f"rpc_url:{row['id']}"))
            self.db.execute("UPDATE custom_networks SET config=? WHERE id=?", (json.dumps(cfg), row["id"]))
        self.db.set_meta("rpc_to_secrets_v1", "1")

    def log(self, message: str, level: str = "info", wallet_id: Optional[int] = None) -> None:
        self.db.execute("INSERT INTO sync_log(ts, wallet_id, level, message) VALUES(?,?,?,?)",
                        (now(), wallet_id, level, self.redact(message)))

    # --- masking of saved keys in any text that leaves the code (logs, errors, reports) -------
    _secret_values: Optional[List[str]] = None
    _secret_version: Any = None

    def _saved_secret_values(self) -> List[str]:
        """Every saved secret (API keys, provider keys, exchange credentials, RPC URLs), longest
        first, cached until a secret or the wallet list changes."""
        from .adapters import ADAPTERS
        from .providers import all_providers, secret_name
        from .secrets import KNOWN
        wallets = self.db.query("SELECT id, network FROM wallets")
        version = (getattr(self.secrets, "version", 0), tuple((w["id"], w["network"]) for w in wallets))
        if self._secret_values is not None and version == self._secret_version:
            return self._secret_values
        names = set(KNOWN) | {secret_name(p["id"]) for p in all_providers(self.settings)}
        try:
            nets = self.networks.all()
        except Exception:   # noqa: BLE001 - masking must never fail
            nets = []
        names |= {f"rpc_url:{n.id}" for n in nets}
        by_id = {n.id: n for n in nets}
        for w in wallets:
            net = by_id.get(w["network"])
            cls = ADAPTERS.get(net.adapter) if net else None
            names |= {f"wallet:{w['id']}:{c}" for c in getattr(cls, "credentials", []) or []}
        values = set()
        for name in names:
            try:
                v = self.secrets.get(name)
            except Exception:   # noqa: BLE001
                v = None
            if v and len(v.strip()) >= 8:
                values.add(v.strip())
                if "/" in v:   # an RPC URL: its key is the last path segment
                    last = v.rstrip("/").rsplit("/", 1)[-1]
                    if len(last) >= 8:
                        values.add(last)
        self._secret_values = sorted(values, key=len, reverse=True)
        self._secret_version = version
        return self._secret_values

    def redact(self, text: Any) -> str:
        """The text with every saved key replaced by ***."""
        out = "" if text is None else str(text)
        if not out:
            return out
        try:
            for v in self._saved_secret_values():
                out = out.replace(v, "***")
        except Exception:   # noqa: BLE001 - masking must never break logging
            pass
        return out

    def sync_state(self, wallet_id: int) -> Dict[str, Any]:
        raw = self.db.scalar("SELECT state FROM sync_state WHERE wallet_id=?", (wallet_id,))
        return json.loads(raw) if raw else {}

    def save_sync_state(self, wallet_id: int, state: Dict[str, Any]) -> None:
        self.db.execute("INSERT INTO sync_state(wallet_id, state) VALUES(?, ?) "
                        "ON CONFLICT(wallet_id) DO UPDATE SET state=excluded.state",
                        (wallet_id, json.dumps(state)))


Logger = Callable[[str], None]


def _adopt_old_database(data_dir: Path) -> None:
    """The app was called CryptoLedger: its database file (cryptoledger.db, with its WAL files)
    becomes crumenae.db the first time, so nothing is lost."""
    new, old = data_dir / "crumenae.db", data_dir / "cryptoledger.db"
    if new.exists() or not old.exists():
        return
    for suffix in ("", "-wal", "-shm"):
        src = data_dir / f"cryptoledger.db{suffix}"
        if src.exists():
            src.rename(data_dir / f"crumenae.db{suffix}")
