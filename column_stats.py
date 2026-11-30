import csv

import psycopg2

conn = psycopg2.connect(
    host="localhost", port=5432, dbname="tpch",
    user="postgres", password="postgres",
)
cur = conn.cursor()

# 1. table size: pages on disk and estimated row count
cur.execute("""
    SELECT relname, relpages, reltuples
    FROM pg_class
    WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace
""")
TABLES = {name: {"pages": pages, "rows": rows} for name, pages, rows in cur.fetchall()}

# 2. column statistics
cur.execute("""
    SELECT tablename, attname, n_distinct, null_frac
    FROM pg_stats
    WHERE schemaname = 'public'
""")
STATS = {}
for table, col, n_distinct, null_frac in cur.fetchall():
    rows = TABLES[table]["rows"]
    # a negative n_distinct is a fraction of the rows, e.g. -1 means "every row is different"
    distinct = n_distinct if n_distinct >= 0 else -n_distinct * rows
    STATS[(table, col)] = (round(distinct), null_frac)

# 3. the columns our queries use (from Piece 5)
used = set()
with open("output/workload_columns.csv") as f:
    for row in csv.DictReader(f):
        used.add((row["table"], row["column"]))

# 4. save the stats for those columns
with open("output/column_stats.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["table", "column", "table_rows", "table_pages", "n_distinct", "null_frac"])
    for table, col in sorted(used):
        distinct, null_frac = STATS.get((table, col), (None, None))
        w.writerow([table, col, int(TABLES[table]["rows"]), TABLES[table]["pages"],
                    distinct, null_frac])
        print(f"{table:10} {col:18} rows {int(TABLES[table]['rows']):>10,}  "
              f"pages {TABLES[table]['pages']:>8,}  distinct {distinct:>10,}")

print(f"\nSaved stats for {len(used)} columns to output/column_stats.csv")
conn.close()