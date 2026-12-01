import csv

import psycopg2

# Why did some queries get slower after building the recommended indexes?
# For each slow query: time it with all advisor indexes, with none, and with each index
# removed one at a time. The index whose removal brings the time back down is the cause.
# Indexes are removed inside a transaction and restored with ROLLBACK, so nothing changes.
# Also saves the full EXPLAIN ANALYZE plans (with BUFFERS) for the report.

QUERIES = ["q07", "q05"]

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
cur = conn.cursor()                    # not autocommit: DROP INDEX ... ROLLBACK needs a transaction

with open("output/recommendation.csv") as f:
    indexes = {f"advisor_idx_{r['order']}": f"{r['table']} ({r['columns'].replace(' ', ', ')})"
               for r in csv.DictReader(f)}

cur.execute("SELECT indexname FROM pg_indexes WHERE indexname LIKE 'advisor_idx_%'")
existing = {n for (n,) in cur.fetchall()}
conn.rollback()
missing = set(indexes) - existing
if missing:
    raise SystemExit(f"Indexes not built: {', '.join(sorted(missing))}. "
                     "Run  python3 run_all.py --demo --skip-advisor  first.")


def run(sql, drop=()):
    """Median of 3 runs (after 1 warm-up) with the given indexes removed, then ROLLBACK.
    Returns (ms, text plan of the last run)."""
    try:
        for name in drop:
            cur.execute(f"DROP INDEX {name}")
        times = []
        for i in range(4):
            cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql)
            if i > 0:
                times.append(cur.fetchone()[0][0]["Execution Time"])
        cur.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql)
        plan = "\n".join(row[0] for row in cur.fetchall())
    finally:
        conn.rollback()                # puts every dropped index back
    return sorted(times)[1], plan


report = []
for q in QUERIES:
    with open(f"queries/{q}.sql") as f:
        sql = f.read()

    with_all, plan_after = run(sql)
    without_all, plan_before = run(sql, drop=indexes)

    lines = [f"\n=== {q} ===",
             f"no advisor indexes : {without_all:8.1f} ms",
             f"all 7 indexes      : {with_all:8.1f} ms",
             "remove one index at a time:"]
    for name, desc in indexes.items():
        ms, _ = run(sql, drop=[name])
        mark = "   <-- back to normal without this one" if ms < (with_all + without_all) / 2 else ""
        lines.append(f"  without {name} {desc:40} {ms:8.1f} ms{mark}")
    print("\n".join(lines), flush=True)
    report += lines

    for label, plan in (("before", plan_before), ("after", plan_after)):
        with open(f"output/plan_{q}_{label}.txt", "w") as f:
            f.write(plan + "\n")

conn.close()
with open("output/regressions.txt", "w") as f:
    f.write("\n".join(report).strip() + "\n")
print("\nSaved output/regressions.txt and output/plan_<query>_before.txt / _after.txt")
