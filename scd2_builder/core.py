import sqlite3
from datetime import date
from pathlib import Path

from .sql import OPEN, OURS, Plan, Scd2Error, quote

SNAPSHOT = "scd2_snapshot"  # the temp table a rebuild loads one day into


class Db:
    """The little that differs between SQLite and DuckDB."""

    def __init__(self, path, dialect=None):
        self.dialect = dialect or ("duckdb" if Path(str(path)).suffix.lower() in (".duckdb", ".ddb") else "sqlite")
        if self.dialect == "duckdb":
            try:
                import duckdb
            except ImportError:
                raise Scd2Error(f"{path} is a DuckDB file: pip install duckdb to use it") from None
            self.con = duckdb.connect(str(path))
        else:
            self.con = sqlite3.connect(str(path), isolation_level=None)  # transactions are begun by hand

    def run(self, sql, params=()):
        try:
            cur = self.con.execute(sql, list(params))
            return cur.fetchall() if cur.description else []
        except Exception as e:  # sqlite3.Error or duckdb.Error
            raise Scd2Error(" ".join(str(e).split())) from None

    def columns(self, table):
        name = table.split(".")[-1]
        if self.dialect == "duckdb":
            rows = self.run("SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position", [name])
        else:
            rows = self.run("SELECT name, type FROM pragma_table_info(?)", [name])
        return {n: t for n, t in rows}

    # DuckDB wants a real date to compare with a DATE column; SQLite keeps dates as text.
    def day(self, text):
        return date.fromisoformat(text) if self.dialect == "duckdb" else text

    def close(self):
        self.con.close()


def connect(path, dialect=None):
    return Db(path, dialect)


def iso(text):
    try:
        return date.fromisoformat(str(text)).isoformat()
    except ValueError:
        raise Scd2Error(f"{text!r} is not a date like 2026-03-02") from None


def make_plan(db, source, dim, key, track=None, deletes="close", sk=None, types_from=None):
    types = db.columns(types_from or source)
    if not types:
        raise Scd2Error(f"there is no table called {types_from or source}")
    cols = list(db.columns(source)) or list(types)
    missing = [c for c in [*key, *(track or [])] if c not in cols]
    if missing:
        raise Scd2Error(f"{source} has no column called {missing[0]}")
    tracked = list(track) if track is not None else [c for c in cols if c not in key]
    carry = [c for c in cols if c not in key and c not in tracked]
    return Plan(source, dim, list(key), tracked, carry, deletes, db.dialect, sk), types


def apply(db, source, dim, key, as_of, track=None, deletes="close", sk=None, types_from=None):
    """Bring the dimension up to date with the source as it stands on as_of. Returns the counts."""
    day = iso(as_of)
    plan, types = make_plan(db, source, dim, key, track, deletes, sk, types_from)

    keys = ", ".join(plan.K)
    if db.run(f"SELECT 1 FROM {plan.S} WHERE {' OR '.join(k + ' IS NULL' for k in plan.K)} LIMIT 1"):
        raise Scd2Error(f"{source} has a row with an empty key")
    if db.run(f"SELECT 1 FROM {plan.S} GROUP BY {keys} HAVING COUNT(*) > 1 LIMIT 1"):
        raise Scd2Error(f"{source} has the same key more than once")

    have = db.columns(dim)
    if not have:
        db.run(plan.create(types))
    else:
        lacking = [c for c in [*plan.key, *plan.track, *plan.carry, plan.sk, *OURS] if c not in have]
        if lacking:
            raise Scd2Error(f"{dim} has no column called {lacking[0]}: it does not match {source}")
        newest = db.run(f"SELECT MAX(valid_from), MAX(CASE WHEN is_current = 0 THEN valid_to END) FROM {plan.D}")[0]
        newest = max((str(d) for d in newest if d is not None), default=None)
        if newest and day < newest:
            raise Scd2Error(f"{dim} already holds {newest}. {day} is earlier, and late snapshots are not handled")

    counts = {name: db.run(sql)[0][0] for name, sql in plan.counts().items()}
    # Counted by taking away: "differs" is unknown, not false, for two nulls, so NOT of it would lose rows.
    counts["unchanged"] = counts.pop("matched") - counts["changed"]
    if deletes == "keep":
        counts["gone"] = 0
    db.run("BEGIN")
    try:
        for _, sql in plan.steps():
            db.run(sql.replace("{D}", "?"), [db.day(day)] * sql.count("{D}"))
        db.run("COMMIT")
    except Scd2Error:
        db.run("ROLLBACK")
        raise
    counts["rows"] = db.run(f"SELECT COUNT(*) FROM {plan.D}")[0][0]
    return counts


def rebuild(db, history, dim, key, date_column="snapshot_date", track=None, deletes="close", sk=None, replace=False):
    """Build the dimension from a table holding every snapshot, oldest first. Yields (day, counts)."""
    H, when = quote(history, db.dialect, 2), quote(date_column, db.dialect)
    cols = [c for c in db.columns(history) if c != date_column]
    if not cols:
        raise Scd2Error(f"there is no table called {history}")
    if date_column not in db.columns(history):
        raise Scd2Error(f"{history} has no column called {date_column}")
    if db.columns(dim):
        if not replace:
            raise Scd2Error(f"{dim} is already there. Pass --replace to build it again from nothing")
        db.run(f"DROP TABLE {quote(dim, db.dialect, 2)}")
    picked = ", ".join(quote(c, db.dialect) for c in cols)
    for (day,) in db.run(f"SELECT DISTINCT {when} FROM {H} WHERE {when} IS NOT NULL ORDER BY 1"):
        db.run(f"DROP TABLE IF EXISTS {SNAPSHOT}")
        db.run(f"CREATE TEMP TABLE {SNAPSHOT} AS SELECT {picked} FROM {H} WHERE {when} = ?", [day])
        try:
            yield iso(day), apply(db, SNAPSHOT, dim, key, iso(day), track, deletes, sk, types_from=history)
        finally:
            db.run(f"DROP TABLE IF EXISTS {SNAPSHOT}")


def as_of(db, dim, day, order=None):
    """The dimension as it stood on a day: (column names, rows)."""
    D, day = quote(dim, db.dialect, 2), iso(day)
    cols = list(db.columns(dim))
    if not cols:
        raise Scd2Error(f"there is no table called {dim}")
    by = ", ".join(quote(c, db.dialect) for c in order) if order else "1"
    rows = db.run(f"SELECT * FROM {D} WHERE valid_from <= ? AND ? < valid_to ORDER BY {by}", [db.day(day)] * 2)
    return cols, [tuple(r) for r in rows]
