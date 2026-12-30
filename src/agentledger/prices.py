"""API list prices and the cost of a call (DESIGN section 6)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import config, store

_PRICES_FILE = Path(__file__).with_name("prices.json")
_COLUMNS = ("pattern",) + config.PRICE_KEYS + ("source", "as_of")
_REQUIRED = ("input", "output")
_LABELS = {"cache_read": "cache read", "cache_write": "cache write", "cache_write_1h": "1-hour cache write",
           "fast_mult": "fast mode"}

# A model id with this part is sold on another price list than the model without it. It takes only a price
# whose pattern names that list too, so that it is shown as a model with no price and not at a wrong one.
TIER_MARK = "-tiered"

# True when a pattern can give the price of a model id: it is a prefix of the id, and it names the other price list
# when the id does. ``{model}`` and ``{pattern}`` are SQL expressions, never values.
FITS_SQL = ("(substr({model}, 1, length({pattern})) = {pattern} "
            "AND (instr({model}, '" + TIER_MARK + "') = 0 OR instr({pattern}, '" + TIER_MARK + "') > 0))")

# The longest pattern that fits a model id.
MATCH_SQL = ("(SELECT pattern FROM main.prices WHERE " + FITS_SQL.format(model="{model}", pattern="pattern")
             + " ORDER BY length(pattern) DESC LIMIT 1)")


def _built_in() -> Dict[str, Dict[str, Any]]:
    return {row["pattern"]: row for row in json.loads(_PRICES_FILE.read_text(encoding="utf-8"))}


def load_prices(conn: sqlite3.Connection, overrides: Optional[Mapping[str, Mapping[str, float]]] = None) -> None:
    """Replace the ``prices`` table with the built-in table plus ``overrides`` (pattern -> price keys).

    Raises ValueError, and leaves the table as it was, when an override cannot be used.
    """
    table = _table(overrides)
    rows = [tuple(table[pattern].get(column) for column in _COLUMNS) for pattern in sorted(table)]
    digest = hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()
    stored = conn.execute("SELECT value FROM meta WHERE key = 'prices_hash'").fetchone()
    if stored is not None and stored[0] == digest:
        if conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == len(rows):
            return
    with store.transaction(conn):
        conn.execute("DELETE FROM prices")
        conn.executemany("INSERT INTO prices ({}) VALUES ({})".format(
            ", ".join(_COLUMNS), ", ".join("?" * len(_COLUMNS))), rows)
        conn.execute("INSERT INTO meta (key, value) VALUES ('prices_hash', ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (digest,))


def check(overrides: Optional[Mapping[str, Mapping[str, float]]]) -> None:
    """Raise ValueError when ``load_prices`` could not use ``overrides``. The store is not needed for this."""
    _table(overrides)


def _table(overrides: Optional[Mapping[str, Mapping[str, float]]]) -> Dict[str, Dict[str, Any]]:
    table = _built_in()
    for pattern, values in (overrides or {}).items():
        table[pattern] = _overridden(pattern, values, table.get(pattern))
    return table


def _overridden(pattern: str, values: Mapping[str, float], base: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    name = "price override for {!r}: ".format(pattern)
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError(name + "the model id prefix is empty")
    if not isinstance(values, Mapping):
        raise ValueError(name + "expected a set of price keys")
    for key, value in values.items():
        if key not in config.PRICE_KEYS:
            raise ValueError(name + "unknown key {!r}".format(key))
        try:
            config.check_price_value(key, value)
        except ValueError as error:
            raise ValueError(name + str(error))
    row = dict(base or {}, pattern=pattern, source="config", as_of=None)
    row.update({key: float(value) for key, value in values.items()})
    missing = [key for key in _REQUIRED if row.get(key) is None]
    if missing:
        raise ValueError(name + "a new model needs " + " and ".join(missing))
    # No discount and no surcharge is taken for granted: a cache rate that is not given is the input rate.
    row.setdefault("cache_read", row["input"])
    row.setdefault("cache_write", row["input"])
    if row.get("long_over") is not None:
        row["long_over"] = int(row["long_over"])
    return row


def complete(pattern: str, values: Mapping[str, float]) -> Tuple[Dict[str, float], List[str]]:
    """Give the rates that ``values`` leaves out a stated meaning. ``values`` must have the input rate.

    Return the values to write to the config and one phrase per rate that was not given. A pattern of the built-in
    table keeps its built-in rates. For any other pattern a cache read and a cache write cost the input rate: no
    discount is taken for granted.
    """
    result, base = dict(values), _built_in().get(pattern, {})
    notes = []
    for key in ("cache_read", "cache_write", "cache_write_1h", "fast_mult"):
        if key in values:
            continue
        label = _LABELS[key]
        if base.get(key) is not None:
            notes.append("{} {}{:g} (built-in)".format(label, "x" if key == "fast_mult" else "", base[key]))
        elif key in ("cache_read", "cache_write"):
            result[key] = values["input"]
            notes.append("{} {:g} (the input rate)".format(label, values["input"]))
        else:
            notes.append("{} at the {} rate".format(label, "cache write" if key == "cache_write_1h" else "normal"))
    if "long_over" not in values:
        if base.get("long_over") is not None:
            notes.append("long context over {:,} tokens in x{:g}, out x{:g} (built-in)".format(
                base["long_over"], _factor(base["long_in_mult"]), _factor(base["long_out_mult"])))
        else:
            notes.append("long context at the normal rate")
    return result, notes


def price_for(conn: sqlite3.Connection, model: Optional[str]) -> Optional[sqlite3.Row]:
    """Return the price row whose pattern is the longest prefix of ``model``, or None."""
    return conn.execute("SELECT * FROM main.prices WHERE pattern = " + MATCH_SQL.format(model=":model"),
                        {"model": model}).fetchone()


def cost(price: Mapping[str, Any], in_tok: int, cr_tok: int, cw_tok: int, cw1h_tok: int, out_tok: int,
         speed: Optional[str] = None) -> float:
    """Return the list price in USD of one call. ``derive`` has the same formula in SQL."""
    write_1h = price["cache_write"] if price["cache_write_1h"] is None else price["cache_write_1h"]
    input_side = (in_tok * price["input"] + cr_tok * price["cache_read"]
                  + cw_tok * price["cache_write"] + cw1h_tok * write_1h)
    output_side = out_tok * price["output"]
    if price["long_over"] is not None and in_tok + cr_tok + cw_tok + cw1h_tok > price["long_over"]:
        input_side *= _factor(price["long_in_mult"])
        output_side *= _factor(price["long_out_mult"])
    total = (input_side + output_side) / 1e6
    return total * _factor(price["fast_mult"]) if speed == "fast" else total


def _factor(value: Optional[float]) -> float:
    return 1.0 if value is None else value
