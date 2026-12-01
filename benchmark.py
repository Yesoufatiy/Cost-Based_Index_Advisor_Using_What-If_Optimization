import csv
import glob
import os
import statistics
import sys

import psycopg2

# Step 4: build the recommended indexes for real and compare measured run times.
# Each query: 1 warm-up run (not counted), then RUNS timed runs, median kept.
# Times come from EXPLAIN ANALYZE ("Execution Time"), so sending rows to Python isn't counted.
# Queries slower than TIMEOUT_S are stopped and marked as timeouts.
#
#   python3 benchmark.py                                   greedy's set  -> output/benchmark.csv
#   python3 benchmark.py output/final_recommendation.csv   validated set -> output/benchmark_final.csv

RUNS = 3
TIMEOUT_S = 300

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
conn.autocommit = True
cur = conn.cursor()

queries = {}
for path in sorted(glob.glob("queries/q*.sql")):
    with open(path) as f:
        queries[os.path.basename(path).replace(".sql", "")] = f.read()

REC_FILE = sys.argv[1] if len(sys.argv) > 1 else "output/recommendation.csv"
GREEDY_SET = REC_FILE == "output/recommendation.csv"
OUT_FILE = "output/benchmark.csv" if GREEDY_SET else "output/benchmark_final.csv"

with open(REC_FILE) as f:
    recommended = list(csv.DictReader(f))
hypo_cost = {}       # HypoPG estimate of the greedy set (not meaningful for another set)
if GREEDY_SET:
    with open("output/recommended_costs.csv") as f:
        hypo_cost = {r["query"]: float(r["hypo_cost"]) for r in csv.DictReader(f)}
print(f"Index set: {REC_FILE} ({len(recommended)} indexes)")


def drop_advisor_indexes():
    cur.execute("SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' AND indexname LIKE 'advisor_idx_%'")
    for (name,) in cur.fetchall():
        cur.execute(f"DROP INDEX {name}")


def estimated_cost(sql):
    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    return cur.fetchone()[0][0]["Plan"]["Total Cost"]


def run_time_ms(sql):
    """Median execution time in ms, or None if the query hits the timeout."""
    times = []
    for i in range(RUNS + 1):
        try:
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
        except psycopg2.extensions.QueryCanceledError:
            return None
        if i > 0:                                  # run 0 is the warm-up
            times.append(cur.fetchone()[0][0]["Execution Time"])
    return statistics.median(times)


def measure(label):
    print(f"\n--- {label} ---")
    result = {}
    for q, sql in queries.items():
        est = estimated_cost(sql)
        ms = run_time_ms(sql)
        result[q] = (est, ms)
        shown = f"{ms:12,.1f} ms" if ms is not None else f"  > {TIMEOUT_S} s (timeout)"
        print(f"{q}: estimated cost {est:>18,.2f}   time {shown}")
    return result


cur.execute(f"SET statement_timeout = '{TIMEOUT_S}s'")

# 1. before: no advisor indexes (only the primary keys)
drop_advisor_indexes()
before = measure("BEFORE (primary keys only)")

# 2. build the recommended indexes for real
print("\nBuilding recommended indexes...")
cur.execute("SET statement_timeout = 0")           # index builds can take a while
for r in recommended:
    cols = r["columns"].replace(" ", ", ")
    sql = f"CREATE INDEX advisor_idx_{r['order']} ON {r['table']} ({cols})"
    print(" ", sql)
    cur.execute(sql)
for table in sorted({r["table"] for r in recommended}):
    cur.execute(f"ANALYZE {table}")
cur.execute(f"SET statement_timeout = '{TIMEOUT_S}s'")

cur.execute("SELECT indexname, pg_relation_size(indexname::regclass) FROM pg_indexes "
            "WHERE schemaname = 'public' AND indexname LIKE 'advisor_idx_%' ORDER BY indexname")
for name, size in cur.fetchall():
    print(f"  {name}: {size / (1024 * 1024):.1f} MB on disk")

# 3. after
after = measure("AFTER (recommended indexes built)")
conn.close()


def fmt(ms):
    return "" if ms is None else round(ms, 1)


with open(OUT_FILE, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "est_cost_before", "hypo_cost", "est_cost_after_real",
                "time_before_ms", "time_after_ms", "speedup"])
    for q in queries:
        (eb, tb), (ea, ta) = before[q], after[q]
        speedup = round(tb / ta, 2) if tb is not None and ta else ""
        w.writerow([q, round(eb, 2), round(hypo_cost[q], 2) if q in hypo_cost else "", round(ea, 2),
                    fmt(tb), fmt(ta), speedup])

done = [q for q in queries if before[q][1] is not None and after[q][1] is not None]
tb = sum(before[q][1] for q in done)
ta = sum(after[q][1] for q in done)
print(f"\nTotal time of the {len(done)} queries that finished both times: "
      f"{tb / 1000:,.1f} s -> {ta / 1000:,.1f} s")
timeouts = [q for q in queries if before[q][1] is None or after[q][1] is None]
if timeouts:
    print("Timed out (left out of the total):", " ".join(timeouts))
print(f"Saved {OUT_FILE}  (recommended indexes are left in place)")
