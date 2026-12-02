"""Small helpers shared by every module: decimals, JSON, time."""
from __future__ import annotations

import csv
import decimal
import io
import json
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, List, Optional

# Token amounts can have 18 decimals and 10+ integer digits: keep plenty of precision.
decimal.DefaultContext.prec = 60
decimal.setcontext(decimal.Context(prec=60))

ZERO = Decimal(0)


def D(value: Any) -> Decimal:
    """Convert to Decimal without going through binary floats when avoidable."""
    if value is None or value == "":
        return ZERO
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(str(value))


def dstr(value: Optional[Decimal]) -> Optional[str]:
    """Plain (non-scientific) string without trailing zeros, or None."""
    if value is None:
        return None
    s = format(value, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("", "-0", "-"):
        s = "0"
    return s


def scaled(raw: Any, decimals: int) -> Decimal:
    """Integer base units (wei, lamports, sun, satoshi...) to a token amount."""
    return D(int(raw)) / (Decimal(10) ** int(decimals))


def now() -> int:
    return int(time.time())


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=_json_default, ensure_ascii=False)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return dstr(obj)
    if hasattr(obj, "__dict__"):
        return obj.__dict__
    raise TypeError(f"not JSON serializable: {type(obj).__name__}")


def round_eur(value: Optional[Decimal]) -> Optional[Decimal]:
    if value is None:
        return None
    return value.quantize(Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)


INT64_MAX = 2 ** 63 - 1   # SQLite INTEGER
TRUE_WORDS, FALSE_WORDS = ("1", "true", "yes", "on"), ("0", "false", "no", "off", "")


def as_whole(value: Any, what: str, lo: int = 0, hi: int = INT64_MAX) -> int:
    """A whole number from JSON or text, else ValueError. ASCII digits only (str.isdigit() accepts
    "²", which int() refuses); true/false and 18.7 are not numbers here (int() would take them)."""
    if isinstance(value, int) and not isinstance(value, bool):
        n = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value.strip()):
        n = int(value.strip())
    else:
        raise ValueError(f"{what} must be a whole number")
    if not lo <= n <= hi:
        raise ValueError(f"{what} must be between {lo} and {hi}")
    return n


def as_flag(value: Any, what: str) -> bool:
    """A yes/no field: JSON true/false, 1/0 or the words "true"/"false" ("false" is never true,
    as bool("false") would be), else ValueError."""
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in TRUE_WORDS + FALSE_WORDS:
        return value.strip().lower() in TRUE_WORDS
    raise ValueError(f"{what} must be true or false")


def as_text(value: Any, what: str, limit: Optional[int] = None) -> str:
    """A text field: a string (stripped, cut to `limit`) or "" for null, else ValueError: str() would
    store a number or an object as "{'a': 1}"."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    value = value.strip()
    return value[:limit] if limit else value


MAX_AMOUNT_EXP, MIN_AMOUNT_EXP, MAX_AMOUNT_DIGITS = 30, -36, 60


def valid_amount(value: Any) -> Optional[Decimal]:
    """A quantity typed by the user as a Decimal, or None if it is not a number ≥ 0 a wallet can
    hold. Beyond 10^30 units, below 10^-36 or past 60 significant digits it is a typo, and it
    would break the EUR arithmetic (Decimal overflow) or store a megabyte-long string ("1e999999")."""
    try:
        amount = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    if amount == 0:
        return Decimal(0)
    if not MIN_AMOUNT_EXP <= amount.adjusted() <= MAX_AMOUNT_EXP or len(amount.as_tuple().digits) > MAX_AMOUNT_DIGITS:
        return None
    return amount


def valid_ic_rate(value: Any) -> Optional[Decimal]:
    """The IC rate as a Decimal if it is a finite number between 0 and 0.1 (0.002 = 0.2%), else None.
    A comma decimal ("0,002") is accepted."""
    try:
        rate = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    return rate if rate.is_finite() and Decimal(0) <= rate <= Decimal("0.1") else None


_PLAIN_NUMBER = re.compile(r"^[+-]?\d+(\.\d+)?([eE][+-]?\d+)?$")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> Any:
    """A CSV cell that a spreadsheet will not run as a formula: text starting with = + - @ (or a
    tab/CR) gets a leading apostrophe, as OWASP recommends. Plain numbers ("-1.5") are left as they
    are, so amounts keep their sign and stay numbers."""
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_START) and not _PLAIN_NUMBER.match(value):
        return "'" + value
    return value


def csv_text(header: List[str], rows: Iterable[List[Any]]) -> str:
    """CSV text for exports and reports, every cell through csv_cell()."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([csv_cell(h) for h in header])
    for r in rows:
        writer.writerow([csv_cell(v) for v in r])
    return buf.getvalue()
