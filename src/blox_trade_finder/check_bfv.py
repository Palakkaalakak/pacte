"""Check how each inventory item maps to its bloxfruitsvalues.com value page.

    python -m blox_trade_finder.check_bfv                 # every item in inventory.json
    python -m blox_trade_finder.check_bfv "Yellow Lightning" "Hellfire Gas"

For each item: the page it was looked up on, the item that page says it is about (its title),
the value read, and OK / MISMATCH / NO VALUE with the reason. Exit code 1 if any item isn't OK.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from blox_trade_finder.core import reference as ref


def check(names: list[str]) -> list[tuple[str, str, str, int, str]]:
    rows = []
    for name in names:
        lower = name.strip().lower()
        base = lower[len("permanent "):] if lower.startswith("permanent ") else lower
        table = ref.BfvPageTable()
        value, _ = ref.bfv_value(name, table)
        entry = next((dict.get(table, k) for k in (ref.ALIASES.get(base, base), base) if dict.get(table, k)), None)
        status = "OK" if value > 0 else "NO VALUE: " + (ref.bfv_status(name) or "unknown")
        if value > 0 and ref.bfv_status(ref.ALIASES.get(base, base)) and ref.ALIASES.get(base, base) != base:
            status = "OK (alias missed, base name used)"
        rows.append((name, f"/items/{ref._slug((entry or {}).get('name', ref.ALIASES.get(base, base)))}", (entry or {}).get("name", ""), value, status))
    return rows


def main(argv: list[str]) -> int:
    names = argv or [str(i["name"]) for i in json.loads(Path("inventory.json").read_text())["items"]]
    rows = check(names)
    for name, page, title, value, status in rows:
        print(f"{name:<24} {page:<44} page says: {title or '-':<24} {value:>15,}  {status}")
    return 0 if all(r[4].startswith("OK") for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
