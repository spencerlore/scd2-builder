import argparse
import sys

from .core import Scd2Error, apply, as_of, connect, make_plan, rebuild
from .sql import script


def names(text):
    return [n.strip() for n in text.split(",") if n.strip()]


def summary(day, c):
    return (f"{day}  {c['new']} new, {c['changed']} changed, {c['gone']} gone, {c['back']} back, "
            f"{c['unchanged']} unchanged  -> {c['rows']} rows")


def table(cols, rows):
    cells = [[str(c) for c in cols]] + [["null" if v is None else str(v) for v in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(cols))]
    return "\n".join("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip() for r in cells)


def main(argv=None):
    p = argparse.ArgumentParser(prog="scd2", description="Keep a type 2 dimension up to date from snapshots of a source table.")
    sub = p.add_subparsers(dest="command", required=True)

    def common(s, source="--source"):
        s.add_argument("--db", required=True, help="a SQLite file, or a .duckdb one")
        s.add_argument(source, required=True)
        s.add_argument("--dim", required=True, help="the dimension table; made on the first run")
        s.add_argument("--key", required=True, type=names, help="business key column, or several with commas")
        s.add_argument("--track", type=names, help="columns whose changes open a new row (default: every other column)")
        s.add_argument("--deletes", choices=("close", "keep"), default="close", help="what to do with a key that has gone (default: close)")
        s.add_argument("--sk", help="name of the surrogate key column (default: <dim>_sk)")

    a = sub.add_parser("apply", help="apply the source as it stands on one day")
    common(a)
    a.add_argument("--as-of", required=True, help="the day of the snapshot, like 2026-03-02")

    r = sub.add_parser("rebuild", help="build the dimension from a table of every snapshot")
    common(r, "--history")
    r.add_argument("--date-column", default="snapshot_date")
    r.add_argument("--replace", action="store_true", help="drop the dimension first if it is there")

    q = sub.add_parser("as-of", help="print the dimension as it stood on a day")
    q.add_argument("--db", required=True)
    q.add_argument("--dim", required=True)
    q.add_argument("--date", required=True)
    q.add_argument("--order", type=names, help="columns to sort by (default: the first column)")

    s = sub.add_parser("sql", help="print the statements a load runs")
    common(s)
    s.add_argument("--as-of")
    s.add_argument("--dialect", choices=("sqlite", "duckdb", "fabric"), help="default: the dialect of --db")
    s.add_argument("--target-source", help="what the source is called in the warehouse, if not --source")
    s.add_argument("--target-dim", help="what the dimension is called in the warehouse, if not --dim")

    args = p.parse_args(argv)
    try:
        db = connect(args.db)
        try:
            if args.command == "apply":
                print(summary(args.as_of, apply(db, args.source, args.dim, args.key, args.as_of, args.track, args.deletes, args.sk)))
            elif args.command == "rebuild":
                for day, counts in rebuild(db, args.history, args.dim, args.key, args.date_column, args.track, args.deletes, args.sk, args.replace):
                    print(summary(day, counts))
            elif args.command == "as-of":
                print(table(*as_of(db, args.dim, args.date, args.order)))
            else:
                # The column names and types are read from the local table; the names in the
                # printed script can be the warehouse's own.
                plan, types = make_plan(db, args.source, args.dim, args.key, args.track, args.deletes, args.sk)
                plan = type(plan)(args.target_source or args.source, args.target_dim or args.dim, plan.key, plan.track,
                                  plan.carry, plan.deletes, args.dialect or db.dialect, args.sk)
                print(script(plan, types, args.as_of), end="")
        finally:
            db.close()
    except Scd2Error as e:
        print(f"scd2: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
