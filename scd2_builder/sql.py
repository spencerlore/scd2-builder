# Writes the statements for one type 2 load. The same text runs on SQLite and DuckDB and is
# printed for a Fabric warehouse; only the quoting, the date marker and a few types differ.
import re
from dataclasses import dataclass, field

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
OPEN = "9999-12-31"  # valid_to of a row that is still current
OURS = ("valid_from", "valid_to", "is_current")
DIALECTS = ("sqlite", "duckdb", "fabric")


class Scd2Error(Exception):
    pass


# Names come from the command line and are pasted into SQL, so only plain ones get through.
def quote(name, dialect="sqlite", parts=1):
    bits = name.split(".") if isinstance(name, str) else []
    if not 1 <= len(bits) <= parts or not all(NAME.match(b) for b in bits):
        raise Scd2Error(f"{name!r} is not a plain {'table' if parts > 1 else 'column'} name")
    return ".".join(f"[{b}]" if dialect == "fabric" else f'"{b}"' for b in bits)


def fabric_type(declared):
    t = (declared or "").lower()
    if "int" in t:
        return "bigint"
    if any(w in t for w in ("real", "floa", "doub")):
        return "float"
    if re.match(r"(decimal|numeric)\s*\(\s*\d+\s*(,\s*\d+\s*)?\)\Z", t):
        return t.replace(" ", "")
    if "bool" in t or t == "bit":
        return "bit"
    if t == "date":
        return "date"
    if "time" in t:
        return "datetime2(6)"
    return "varchar(400)"  # a guess: the local database does not know the lengths


@dataclass
class Plan:
    source: str
    dim: str
    key: list
    track: list
    carry: list = field(default_factory=list)  # carried but not tracked: overwritten in place
    deletes: str = "close"
    dialect: str = "sqlite"
    sk: str | None = None

    def __post_init__(self):
        if self.dialect not in DIALECTS:
            raise Scd2Error(f"dialect is one of {', '.join(DIALECTS)}")
        if self.deletes not in ("close", "keep"):
            raise Scd2Error("deletes is close or keep")
        if not self.key:
            raise Scd2Error("at least one key column is needed")
        self.sk = self.sk or self.dim.split(".")[-1] + "_sk"
        cols = self.key + self.track + self.carry
        clash = sorted(set(cols) & {*OURS, self.sk})
        if clash:
            raise Scd2Error(f"the source has a column called {clash[0]}, which the dimension needs for itself")
        if len(set(cols)) != len(cols):
            raise Scd2Error("a column is listed twice")
        q = lambda n, parts=1: quote(n, self.dialect, parts)
        self.S, self.D = q(self.source, 2), q(self.dim, 2)
        self.K, self.T, self.C = [q(c) for c in self.key], [q(c) for c in self.track], [q(c) for c in self.carry]
        self.SK = q(self.sk)

    # {D} stands for the as-of date: a ? when it runs, a named marker when it is printed.
    def match(self, a, b):
        return " AND ".join(f"{a}.{k} = {b}.{k}" for k in self.K)

    # Null-safe "is different", spelled out so it means the same thing in every dialect.
    def differs(self, cols, a, b, pad="        "):
        return f"\n{pad}OR ".join(
            f"({a}.{c} <> {b}.{c} OR ({a}.{c} IS NULL AND {b}.{c} IS NOT NULL) OR ({a}.{c} IS NOT NULL AND {b}.{c} IS NULL))"
            for c in cols) or "1 = 0"

    def in_source(self, cols=None):
        where = f"WHERE {self.match('s', self.D)}"
        if cols is not None:
            where += f" AND (\n           {self.differs(cols, 's', self.D)})"
        return f"EXISTS (\n    SELECT 1 FROM {self.S} AS s\n    {where})"

    def create(self, types):
        fab = self.dialect == "fabric"
        date = {"sqlite": "TEXT", "duckdb": "DATE", "fabric": "date"}[self.dialect]
        col = lambda name, quoted: f"{quoted} {fabric_type(types.get(name)) if fab else types.get(name) or ''}".rstrip()
        lines = [f"{self.SK} bigint IDENTITY NOT NULL" if fab else f"{self.SK} BIGINT NOT NULL"]
        lines += [col(n, c) + " NOT NULL" for n, c in zip(self.key, self.K)]
        lines += [col(n, c) for n, c in zip(self.track + self.carry, self.T + self.C)]
        lines += [f"valid_from {date} NOT NULL", f"valid_to {date} NOT NULL", f"is_current {'bit' if fab else 'INTEGER'} NOT NULL"]
        return f"CREATE TABLE {self.D} (\n    " + ",\n    ".join(lines) + "\n)"

    def copy(self, cols):
        return ",\n    ".join(f"{c} = (SELECT s.{c} FROM {self.S} AS s WHERE {self.match('s', self.D)})" for c in cols)

    def overwrite(self):
        if not self.C:
            return None
        return f"UPDATE {self.D} SET\n    {self.copy(self.C)}\nWHERE is_current = 1 AND {self.in_source(self.C)}"

    def correct(self):
        if not self.T:
            return None
        return f"UPDATE {self.D} SET\n    {self.copy(self.T)}\nWHERE is_current = 1 AND valid_from = {{D}} AND {self.in_source(self.T)}"

    def retract(self):
        return f"DELETE FROM {self.D}\nWHERE is_current = 1 AND valid_from = {{D}} AND NOT {self.in_source()}"

    def close_changed(self):
        return f"UPDATE {self.D} SET valid_to = {{D}}, is_current = 0\nWHERE is_current = 1 AND {self.in_source(self.T)}"

    def close_gone(self):
        return f"UPDATE {self.D} SET valid_to = {{D}}, is_current = 0\nWHERE is_current = 1 AND NOT {self.in_source()}"

    def open(self):
        cols = self.K + self.T + self.C
        names, values = ", ".join(cols), ", ".join(f"s.{c}" for c in cols)
        if self.dialect == "fabric":  # the IDENTITY column numbers itself
            head, sk = f"INSERT INTO {self.D} ({names}, valid_from, valid_to, is_current)\nSELECT ", ""
        else:
            order = ", ".join(f"s.{k}" for k in self.K)
            head = f"INSERT INTO {self.D} ({self.SK}, {names}, valid_from, valid_to, is_current)\nSELECT "
            sk = f"(SELECT COALESCE(MAX({self.SK}), 0) FROM {self.D}) + ROW_NUMBER() OVER (ORDER BY {order}), "
        return (f"{head}{sk}{values}, {{D}}, '{OPEN}', 1\nFROM {self.S} AS s\n"
                f"WHERE NOT EXISTS (SELECT 1 FROM {self.D} AS d WHERE d.is_current = 1 AND {self.match('d', 's')})")

    # What one load runs, in order, each with a line saying why.
    def steps(self):
        out = [("Columns that are carried but not tracked are overwritten on the current row.", self.overwrite())]
        out.append(("A second run for the same day corrects that day's rows where they stand.", self.correct()))
        if self.deletes == "close":
            out.append(("A row opened today whose key has gone again never stood for a whole day.", self.retract()))
        out.append(("Close the current row of every key whose tracked columns changed.", self.close_changed()))
        if self.deletes == "close":
            out.append(("Close the current row of every key that has gone from the source.", self.close_gone()))
        out.append(("Open a row for every key that now has no current one: new, changed or back.", self.open()))
        return [(why, sql) for why, sql in out if sql]

    def merge(self):
        cols = self.K + self.T + self.C
        names, values = ", ".join(cols), ", ".join(f"s.{c}" for c in cols)
        gone = f"WHEN NOT MATCHED BY SOURCE AND d.is_current = 1 THEN\n    UPDATE SET valid_to = {{D}}, is_current = 0\n" if self.deletes == "close" else ""
        return (f"MERGE {self.D} AS d\nUSING {self.S} AS s\n    ON {self.match('d', 's')} AND d.is_current = 1\n"
                f"WHEN MATCHED AND (\n       {self.differs(self.T, 's', 'd', '    ')}) THEN\n    UPDATE SET valid_to = {{D}}, is_current = 0\n"
                f"WHEN NOT MATCHED BY TARGET THEN\n    INSERT ({names}, valid_from, valid_to, is_current)\n"
                f"    VALUES ({values}, {{D}}, '{OPEN}', 1)\n{gone}").rstrip()

    def counts(self):
        any_row = f"EXISTS (SELECT 1 FROM {self.D} AS d WHERE {self.match('d', 's')})"
        current = f"EXISTS (SELECT 1 FROM {self.D} AS d WHERE d.is_current = 1 AND {self.match('d', 's')})"
        both = f"FROM {self.D} AS d JOIN {self.S} AS s ON {self.match('d', 's')} WHERE d.is_current = 1"
        changed = self.differs(self.T, 's', 'd', ' ')
        return {
            "new": f"SELECT COUNT(*) FROM {self.S} AS s WHERE NOT {any_row}",
            "back": f"SELECT COUNT(*) FROM {self.S} AS s WHERE {any_row} AND NOT {current}",
            "changed": f"SELECT COUNT(*) {both} AND ({changed})",
            "gone": f"SELECT COUNT(*) FROM {self.D} WHERE is_current = 1 AND NOT {self.in_source()}",
            "unchanged": f"SELECT COUNT(*) {both} AND NOT ({changed})",
        }


def script(plan, types, as_of=None):
    """The whole load as text, for reading or for pasting into a warehouse."""
    fab = plan.dialect == "fabric"
    mark = "@as_of" if fab else ":as_of"
    show = lambda sql: sql.replace("{D}", mark) + ";"
    out = [f"-- scd2-builder: type 2 load of {plan.D} from {plan.S}"]
    if fab:
        out += ["-- Written for a Fabric warehouse. It has not been run on one:",
                "-- check the types and the varchar lengths before you use it.", "",
                f"DECLARE @as_of date = '{as_of or 'YYYY-MM-DD'}';"]
    else:
        out.append(f"-- {mark} is the date of the snapshot{f', here {as_of}' if as_of else ''}.")
    out += ["", "-- Once: the dimension.", show(plan.create(types))]
    if fab:
        out += ["", "-- Form A: plain UPDATE and INSERT statements. Run them in this order, in one transaction."]
    for why, sql in plan.steps():
        out += ["", f"-- {why}", show(sql)]
    if fab:
        last = plan.steps()[-1]
        out += ["", "-- Form B: the closing statements of form A, and the rows for brand new keys, as one MERGE.",
                "-- A MERGE can close a changed key or open a new one, but it cannot close and reopen the",
                "-- same key, so the last INSERT of form A still has to follow it.",
                show(plan.merge()), "", f"-- {last[0]}", show(last[1])]
    return "\n".join(out) + "\n"
