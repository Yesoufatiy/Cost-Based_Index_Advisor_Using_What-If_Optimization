import psycopg2

# Tests a fix for the Q7 slowdown: replace lineitem (l_suppkey) [advisor_idx_5]
# with lineitem (l_suppkey, l_shipdate), so the date filter is applied inside the index.
# Also times the other queries that join on l_suppkey, to check nothing else gets worse.
# Everything runs inside transactions and is undone with ROLLBACK: no permanent change.

QUERIES = ["q07", "q05", "q08", "q09", "q20", "q21"]

SETUPS = {
    "current 7 indexes":            [],
    "without l_suppkey index":      ["DROP INDEX advisor_idx_5"],
    "l_suppkey -> (l_suppkey, l_shipdate)": [
        "DROP INDEX advisor_idx_5",
        "CREATE INDEX fix_idx ON lineitem (l_suppkey, l_shipdate)",
        "ANALYZE lineitem",
    ],
}

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
cur = conn.cursor()                    # not autocommit, so ROLLBACK undoes the changes

cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'advisor_idx_5'")
if cur.fetchone() is None:
    raise SystemExit("advisor_idx_5 not found. Run  python3 run_all.py --demo --skip-advisor  first.")
conn.rollback()

sqls = {}
for q in QUERIES:
    with open(f"queries/{q}.sql") as f:
        sqls[q] = f.read()


def lineitem_access(node):
    """How the plan reads lineitem: the index name, or 'Seq Scan'."""
    if node.get("Relation Name") == "lineitem":
        return [node.get("Index Name", node["Node Type"])]
    found = []
    for child in node.get("Plans", []):
        found += lineitem_access(child)
    return found


results = {}       # setup -> {query: (ms, lineitem access)}
for name, statements in SETUPS.items():
    print(f"\n--- {name} ---", flush=True)
    results[name] = {}
    try:
        for s in statements:
            cur.execute(s)
        for q, sql in sqls.items():
            times = []
            for i in range(4):                       # 1 warm-up + 3 timed, median kept
                cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
                out = cur.fetchone()[0][0]
                if i > 0:
                    times.append(out["Execution Time"])
            ms = sorted(times)[1]
            access = ", ".join(sorted(set(lineitem_access(out["Plan"]))))
            results[name][q] = (ms, access)
            print(f"  {q}: {ms:8.1f} ms   lineitem read via: {access}", flush=True)
    finally:
        conn.rollback()                              # undo DROP / CREATE
conn.close()

names = list(SETUPS)
lines = ["", f"{'Query':6}" + "".join(f"{n:>40}" for n in names)]
for q in QUERIES:
    lines.append(f"{q:6}" + "".join(f"{results[n][q][0]:>37.1f} ms" for n in names))
totals = [sum(results[n][q][0] for q in QUERIES) for n in names]
lines.append(f"{'total':6}" + "".join(f"{t:>37.1f} ms" for t in totals))
print("\n".join(lines))

with open("output/fix_test.txt", "w") as f:
    for n in names:
        f.write(f"--- {n} ---\n")
        for q in QUERIES:
            ms, access = results[n][q]
            f.write(f"  {q}: {ms:.1f} ms   lineitem read via: {access}\n")
    f.write("\n".join(lines) + "\n")
print("\nSaved output/fix_test.txt  (no indexes were changed)")
