"""Link existing synced catalog medications to active ingredients (one-off backfill).

The weekly catalog sync now does this itself; run this once so medications synced before the
fix get their links without waiting for the next sync. Also refreshes the
`user_medications.has_interaction_data` snapshot for medications that just got a link.

Run from backend/ (uses DATABASE_URL like the app). Default is a dry run that rolls back:
    python scripts/map_catalog_ingredients.py            # report only
    python scripts/map_catalog_ingredients.py --apply    # write
Prints only catalog text (ingredient strings), never user data.
"""

import argparse
import sys
from collections import Counter

from sqlalchemy import text

from drugtime.modules.catalog.domain.ingredient_matching import build_index, match_ingredients
from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.shared.db import SqlUnitOfWork, get_engine

SOURCE = "dav_drugbank"
TOP_UNMATCHED = 30


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="commit instead of rolling back")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    with get_engine().connect() as conn, conn.begin() as tx:
        uow = SqlUnitOfWork(conn)
        linked, unlinked = CatalogSyncRepository().map_ingredients(uow, SOURCE)
        refreshed = conn.execute(
            text(
                "UPDATE user_medications um SET has_interaction_data = true "
                "WHERE NOT um.has_interaction_data AND EXISTS (SELECT 1 FROM "
                "medication_active_ingredients mai WHERE mai.medication_id = um.medication_id)"
            )
        ).rowcount
        print(f"{SOURCE}: linked={linked} unlinked={unlinked} refreshed={refreshed}")
        _print_top_unmatched(conn)
        if args.apply:
            tx.commit()
            print("committed")
        else:
            tx.rollback()
            print("dry run: rolled back (use --apply to write)")
    return 0


def _print_top_unmatched(conn) -> None:
    index = build_index(
        conn.execute(
            text(
                "SELECT id, standard_name FROM active_ingredients "
                "UNION ALL SELECT active_ingredient_id, alias_text FROM ingredient_aliases"
            )
        ).tuples()
    )
    raws = conn.execute(
        text("SELECT raw_active_ingredient FROM medications WHERE source=:s"), {"s": SOURCE}
    ).scalars()
    unmatched = Counter(r for r in raws if r and match_ingredients(r, index) is None)
    print(f"top {TOP_UNMATCHED} unmatched ingredient strings (add aliases to cover them):")
    for raw, count in unmatched.most_common(TOP_UNMATCHED):
        print(f"  {count:6d}  {raw}")


if __name__ == "__main__":
    raise SystemExit(main())
