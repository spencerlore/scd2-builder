# Builds examples/shop.db: a week of daily snapshots of a small customer table, all made up.
import sqlite3
from pathlib import Path

here = Path(__file__).parent
(here / "shop.db").unlink(missing_ok=True)
con = sqlite3.connect(here / "shop.db")
con.execute("CREATE TABLE customer_history (snapshot_date TEXT, customer_id INTEGER, name TEXT, city TEXT, tier TEXT)")

people = {1: ["Ada", "Athens", "gold"], 2: ["Bram", "Corinth", "silver"], 3: ["Chidi", "Delphi", "silver"], 4: ["Dora", "Athens", None]}
days = {
    "2026-03-01": lambda: None,
    "2026-03-02": lambda: people[2].__setitem__(1, "Athens"),              # Bram moves
    "2026-03-03": lambda: people.__setitem__(5, ["Eleni", "Sparta", "gold"]),  # a new customer
    "2026-03-04": lambda: people.pop(3),                                   # Chidi is deleted
    "2026-03-05": lambda: people[4].__setitem__(2, "silver"),              # Dora gets a tier
    "2026-03-06": lambda: None,                                            # nothing happens
    "2026-03-07": lambda: people.__setitem__(3, ["Chidi", "Delphi", "gold"]),  # Chidi comes back
}
for day, change in days.items():
    change()
    con.executemany("INSERT INTO customer_history VALUES (?, ?, ?, ?, ?)", [(day, k, *v) for k, v in sorted(people.items())])
con.commit()
con.close()
print(f"wrote {here / 'shop.db'}")
