# scd2-builder

Keeps a slowly changing dimension (type 2) up to date from snapshots of a source table. Give
it the source as it stands today and it closes the rows that changed, opens new ones, and
leaves everything else alone, so the dimension remembers what every key looked like on any day.

It runs against SQLite or DuckDB. It can also print the same load as T-SQL for a Microsoft
Fabric warehouse. I have not run that T-SQL on a Fabric warehouse; see Limits.

## Use it

Needs Python 3.11 or newer and nothing else. From a copy of this repo:

```
pip install .
```

Or skip the install and run it from the repo folder as `python -m scd2_builder`.

Load the source as it stands on one day:

```
scd2 apply --db wh.db --source stg_customer --dim dim_customer --key customer_id --as-of 2026-03-02
```

The dimension is made on the first run. It gets a surrogate key (`dim_customer_sk`), every
column of the source, and `valid_from`, `valid_to` and `is_current`. A row that is still
current has a `valid_to` of 9999-12-31.

If you have a table holding every snapshot with a date on each row, build the whole
dimension from it in one go. There is a made-up week of customers under `examples/`:

```
$ python examples/make_shop.py
$ scd2 rebuild --db examples/shop.db --history customer_history --dim dim_customer --key customer_id
2026-03-01  4 new, 0 changed, 0 gone, 0 back, 0 unchanged  -> 4 rows
2026-03-02  0 new, 1 changed, 0 gone, 0 back, 2 unchanged  -> 5 rows
2026-03-03  1 new, 0 changed, 0 gone, 0 back, 3 unchanged  -> 6 rows
2026-03-04  0 new, 0 changed, 1 gone, 0 back, 3 unchanged  -> 6 rows
2026-03-05  0 new, 1 changed, 0 gone, 0 back, 3 unchanged  -> 7 rows
2026-03-06  0 new, 0 changed, 0 gone, 0 back, 4 unchanged  -> 7 rows
2026-03-07  0 new, 0 changed, 0 gone, 1 back, 4 unchanged  -> 8 rows
```

Then ask what the dimension looked like on any day:

```
$ scd2 as-of --db examples/shop.db --dim dim_customer --date 2026-03-04 --order customer_id
dim_customer_sk  customer_id  name   city    tier    valid_from  valid_to    is_current
1                1            Ada    Athens  gold    2026-03-01  9999-12-31  1
5                2            Bram   Athens  silver  2026-03-02  9999-12-31  1
4                4            Dora   Athens  null    2026-03-01  2026-03-05  0
6                5            Eleni  Sparta  gold    2026-03-03  9999-12-31  1
```

Chidi was deleted that day, so he is not there. Dora's row is the one that stood on the 4th;
`is_current` is 0 because it has been replaced since.

Options for `apply` and `rebuild`:

- `--key a,b` the business key. More than one column is fine.
- `--track city,tier` the columns whose changes open a new row. The default is every column
  that is not a key. Columns you leave out are still kept, but a change in one only
  overwrites the current row (type 1).
- `--deletes keep` leaves the row of a key that has gone from the source open. The default,
  `close`, closes it. If the key comes back it gets a fresh row either way.
- `--sk name` the name of the surrogate key column.
- `rebuild` also takes `--date-column` (default `snapshot_date`) and `--replace`.

`scd2 sql` prints the statements a load runs, with the same options as `apply`. For Fabric:

```
scd2 sql --db wh.db --source stg_customer --dim dim_customer --key customer_id \
    --dialect fabric --target-source dbo.stg_customer --target-dim dbo.dim_customer
```

The column names and types are read from the local table. The script has the dimension's
`CREATE TABLE`, the load as plain `UPDATE` and `INSERT` statements, and the same load with a
`MERGE`. A type 2 load cannot be one `MERGE`, because a changed key has to be closed and
opened again and a `MERGE` touches each row once, so an `INSERT` follows it.

## How it works

One load is a handful of statements in one transaction:

1. Close the current row of every key whose tracked columns differ from the source.
2. Close the current row of every key that is no longer in the source.
3. Open a row for every key in the source that has no current row. That covers new keys,
   changed keys and keys that came back, which is why step 3 needs no cases.

"Differs" is spelled out so that null is handled: null to a value and a value to null are
changes, null to null is not. I wrote it out in full, with no hashing and no `IS DISTINCT
FROM`, so that the same text means the same thing in SQLite, DuckDB and T-SQL.

Running the same day twice changes nothing. Running it again with a corrected source fixes
that day's rows where they stand, so no row is left with the same start and end date.

A row covers the days from `valid_from` up to but not including `valid_to`.

Names given on the command line are checked before they go into any SQL: letters, digits
and underscores only, and always quoted.

## Limits

- The Fabric T-SQL has not been run on a Fabric warehouse. I wrote it against Microsoft's
  documentation as of December 2026 (MERGE is supported, an identity column must be a bigint
  with no seed, no nvarchar or datetime) and the tests only check its shape. The varchar
  lengths are a guess, because SQLite does not know them. Read it before you run it.
- Days have to arrive in order. A snapshot older than the newest one already loaded is
  refused. Late data is not handled.
- One snapshot a day. `valid_from` and `valid_to` are dates, not times.
- No row hash column. Changes are found by comparing the tracked columns one by one.
- If the source gains a column later, the load stops and says so. It does not alter the
  dimension for you.
- A day on which the source was completely empty leaves no rows in a history table, so
  `rebuild` cannot see it. `apply` with an empty source does close everything.
- The surrogate key is the next number after the highest one. That is fine for one loader
  at a time and wrong for two at once.

## Tests

```
python -m unittest discover -s tests
```

The one that matters most builds a made-up fortnight where rows change, vanish and come
back at random, rebuilds the dimension, and checks that asking for any day gives back
exactly that day's snapshot. The DuckDB tests are skipped if DuckDB is not installed.

## Licence

MIT
