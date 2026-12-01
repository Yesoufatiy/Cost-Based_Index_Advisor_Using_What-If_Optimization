import csv
import glob
import os
import statistics

import psycopg2

# Step 3b: measured validation of the greedy recommendation.
# The what-if cost model can be wrong (e.g. lineitem (l_suppkey) made Q7 2.2x slower),
# so each recommended index is checked against real run times:
#   - build the recommended indexes (if not built yet)
#   - time all 22 queries with the current set
#   - remove one index (last-added first), time all 22 again
#   - keep the index only if removing it makes some query clearly slower
#     (at least 20% AND at least 20 ms slower, or a timeout); otherwise drop it for good
# Removals are tested inside a transaction and undone with ROLLBACK; only the indexes
# that fail validation are dropped at the end.

SLOWER_FACTOR = 1.2     # "clearly slower" = 20% slower ...
SLOWER_MS = 20          # ... and at least 20 ms slower (ignores run-to-run noise)
TIMEOUT_S = 30
RUNS = 3                # timed runs per query (after 1 warm-up), median kept

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
cur = conn.cursor()     # not autocommit: removals are rolled back

queries = {}
for path in sorted(glob.glob("queries/q*.sql")):
    with open(path) as f:
        queries[os.path.basename(path).replace(".sql", "")] = f.read()

with open("output/recommendation.csv") as f:
    recommended = list(csv.DictReader(f))
index_of = {f"advisor_idx_{r['order']}": r for r in recommended}


def describe(name):
    r = index_of[name]
    return f"{r['table']} ({r['columns'].replace(' ', ', ')})"


# 1. make sure the recommended indexes exist
cur.execute("SELECT indexname FROM pg_indexes WHERE indexname LIKE 'advisor_idx_%'")
existing = {n for (n,) in cur.fetchall()}
missing = [n for n in index_of if n not in existing]
for name in missing:
    print(f"Building {name}: {describe(name)}", flush=True)
    cur.execute(f"CREATE INDEX {name} ON {describe(name)}")
for table in sorted({index_of[n]["table"] for n in missing}):
    cur.execute(f"ANALYZE {table}")
conn.commit()


def measure(drop):
    """Median time of every query with the given indexes removed. None = timeout."""
    times = {}
    try:
        for name in drop:
            cur.execute(f"DROP INDEX {name}")
        cur.execute(f"SET LOCAL statement_timeout = '{TIMEOUT_S}s'")
        for q, sql in queries.items():
            runs = []
            for i in range(RUNS + 1):
                cur.execute("SAVEPOINT s")           # a timeout must not abort the transaction
                try:
                    cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
                    t = cur.fetchone()[0][0]["Execution Time"]
                    cur.execute("RELEASE SAVEPOINT s")
                except psycopg2.extensions.QueryCanceledError:
                    cur.execute("ROLLBACK TO SAVEPOINT s")
                    runs = None
                    break
                if i > 0:
                    runs.append(t)
            times[q] = None if runs is None else statistics.median(runs)
    finally:
        conn.rollback()                              # puts the removed indexes back
    return times


def clearly_slower(before, after):
    if before is None:                               # was already a timeout
        return False
    if after is None:                                # became a timeout
        return True
    return after >= before * SLOWER_FACTOR and after - before >= SLOWER_MS


def fmt(ms):
    return f"> {TIMEOUT_S} s" if ms is None else f"{ms:,.1f} ms"


def total(times):
    return sum(t for t in times.values() if t is not None)


# 2. validate, last-added index first
print(f"\nTiming all {len(queries)} queries with all {len(index_of)} indexes...", flush=True)
current = measure([])
print(f"  total: {total(current):,.1f} ms", flush=True)

removed, log = [], []
for name in reversed(list(index_of)):
    print(f"\nWithout {name} {describe(name)}:", flush=True)
    test = measure(removed + [name])
    hurt = [q for q in queries if clearly_slower(current[q], test[q])]
    if hurt:
        detail = ", ".join(f"{q} {fmt(current[q])} -> {fmt(test[q])}" for q in hurt)
        print(f"  KEEP  (without it: {detail})", flush=True)
        log.append([name, describe(name), "keep", detail])
    else:
        print(f"  DROP  (no query clearly slower without it; total "
              f"{total(current):,.1f} -> {total(test):,.1f} ms)", flush=True)
        log.append([name, describe(name), "drop", ""])
        removed.append(name)
        current = test                               # later tests run without it

# 3. drop the indexes that failed validation, save the final set
for name in removed:
    cur.execute(f"DROP INDEX {name}")
conn.commit()
conn.close()

final = [index_of[n] for n in index_of if n not in removed]
with open("output/final_recommendation.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["order", "table", "columns", "size_mb", "create_sql"])
    for i, r in enumerate(final, 1):
        w.writerow([i, r["table"], r["columns"], r["size_mb"], r["create_sql"]])

with open("output/validation.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["index", "definition", "decision", "queries_clearly_slower_without_it"])
    w.writerows(log)

print(f"\nFinal set: {len(final)} of {len(index_of)} indexes kept")
for r in final:
    print(f"  {r['table']} ({r['columns'].replace(' ', ', ')})")
if removed:
    print("Dropped by validation:", ", ".join(describe(n) for n in removed))
print("Saved output/final_recommendation.csv and output/validation.csv")
