"""Find stored rows whose price came from a multi-item [售價] list.

    python -m src.scripts.revalidate_prices            # dry run, reports only
    python -m src.scripts.revalidate_prices --apply    # clear the price

`[售價] 13000、56000、25900` is a post selling several items; the old extractor
kept the first number and scored an M5 MacBook at the price of the iMac beside
it. Re-reads each stored body with the current rule and, with --apply, sets the
price to None so the row stops being scored. Goes through update_parsed, so
last_seen does not move.
"""

import argparse
import json
import sys

from dotenv import load_dotenv

load_dotenv()

from src.database.db_manager import DBManager, Deal
from src.parser.text_extractor import has_multiple_prices


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = ap.parse_args()

    db = DBManager()
    with db.Session() as session:
        rows = session.query(Deal).filter(Deal.parsed_json.isnot(None)).all()
        hits = []
        for row in rows:
            try:
                parsed = json.loads(row.parsed_json)
            except (TypeError, ValueError):
                continue
            if parsed.get("price") and has_multiple_prices(row.body_content or ""):
                hits.append((row.url, row.title, row.status, parsed))

    print(f"checked {len(rows)} parsed rows — {len(hits)} carry a price from a multi-price post\n")
    for url, title, status, parsed in hits:
        print(f"  [{status}] {(title or '')[:50]:<50}  price={parsed['price']}  {url}")

    if not hits:
        return 0
    if args.apply:
        for url, _, _, parsed in hits:
            db.update_parsed(url, {**parsed, "price": None})
        print(f"\ncleared price on {len(hits)} row(s)")
    else:
        print("\ndry run — re-run with --apply to clear them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
