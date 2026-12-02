import csv
import glob
import os
import statistics
import time

import psycopg2

from reset_indexes import reset

# Extra experiments for the report (compare with the literature, e.g. Kossmann et al. 2020):
#   1. two greedy strategies:
#        "benefit"     - pick the index that lowers the workload score the most (our greedy.py)
#        "benefit/MB"  - pick the index with the best benefit per MB of storage (as in Extend)
#   2. four storage budgets: 100, 200, 500, 1000 MB (HypoPG size estimates)
#   3. baseline: all useful candidates from step 2 at once (no selection)
#   4. advisor cost: number of what-if EXPLAIN calls, cache hits and runtime
# Then every distinct index set is built for real and all 22 queries are timed.
# Workload score = average of (query cost / baseline cost), as in greedy.py.

BUDGETS_MB = [100, 200, 500, 1000]
STRATEGIES = ["benefit", "benefit/MB"]
MIN_GAIN = 0.005       # same stopping rule as greedy.py
RUNS = 3               # timed runs per query (after 1 warm-up), median kept
TIMEOUT_S = 60

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
conn.autocommit = True
cur = conn.cursor()

queries = {}
for path in sorted(glob.glob("queries/q*.sql")):
    with open(path) as f:
        queries[os.path.basename(path).replace(".sql", "")] = f.read()

with open("output/candidate_benefits.csv") as f:
    candidates = [r for r in csv.DictReader(f) if int(r["num_queries_helped"]) > 0]
for c in candidates:
    c["size_mb"] = float(c["size_mb"])
    c["label"] = f"{c['table']} ({c['columns'].replace(' ', ', ')})"

# baseline "before" times measured by the final benchmark (timeouts counted as 300 s)
with open("output/benchmark_final.csv") as f:
    before_ms = {r["query"]: float(r["time_before_ms"]) if r["time_before_ms"] else 300000.0
                 for r in csv.DictReader(f)}

print("Resetting to baseline (primary keys only)...")
reset()
cur.execute("CREATE EXTENSION IF NOT EXISTS hypopg")
cur.execute("SELECT hypopg_reset()")


def get_cost(sql):
    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    return cur.fetchone()[0][0]["Plan"]["Total Cost"]


baseline = {q: get_cost(sql) for q, sql in queries.items()}

stats = {"calls": 0, "hits": 0}
cache = {}            # frozenset of indexes -> {query: cost}


def evaluate(index_set):
    """Hypothetical costs of all queries with these indexes (cached)."""
    key = frozenset(c["create_sql"] for c in index_set)
    if key in cache:
        stats["hits"] += 1
        return cache[key]
    cur.execute("SELECT hypopg_reset()")
    for c in index_set:
        cur.execute("SELECT * FROM hypopg_create_index(%s)", (c["create_sql"],))
    costs = {q: get_cost(sql) for q, sql in queries.items()}
    stats["calls"] += len(queries)
    cur.execute("SELECT hypopg_reset()")
    cache[key] = costs
    return costs


def score(costs):
    return sum(costs[q] / baseline[q] for q in queries) / len(queries)


def greedy(strategy, budget_mb):
    chosen, used, current = [], 0.0, 1.0
    remaining = list(candidates)
    while remaining:
        best = None
        for c in remaining:
            if used + c["size_mb"] > budget_mb:
                continue
            s = score(evaluate(chosen + [c]))
            gain = current - s
            if gain < MIN_GAIN:
                continue
            value = gain if strategy == "benefit" else gain / max(c["size_mb"], 0.1)
            if best is None or value > best[0]:
                best = (value, c, s)
        if best is None:
            break
        _, c, current = best
        chosen.append(c)
        remaining.remove(c)
        used += c["size_mb"]
    return chosen, current


# 1. selection experiments (estimated, HypoPG)
results = []          # one row per strategy x budget, plus the all-candidates baseline
for strategy in STRATEGIES:
    for budget in BUDGETS_MB:
        cache.clear()
        stats["calls"] = stats["hits"] = 0
        start = time.time()
        chosen, s = greedy(strategy, budget)
        seconds = time.time() - start
        results.append({"strategy": strategy, "budget_mb": budget, "indexes": chosen,
                        "score": s, "calls": stats["calls"], "hits": stats["hits"],
                        "seconds": seconds})
        print(f"{strategy:10} budget {budget:5} MB: {len(chosen)} indexes, "
              f"{sum(c['size_mb'] for c in chosen):6.1f} MB (HypoPG), "
              f"est. avg cost {100 * (1 - s):5.1f}% lower, "
              f"{stats['calls']} what-if EXPLAINs ({stats['hits']} cache hits), {seconds:.1f} s",
              flush=True)

s_all = score(evaluate(candidates))
results.append({"strategy": "all candidates", "budget_mb": "", "indexes": list(candidates),
                "score": s_all, "calls": len(queries), "hits": 0, "seconds": 0.0})
print(f"all {len(candidates)} useful candidates: "
      f"{sum(c['size_mb'] for c in candidates):6.1f} MB (HypoPG), "
      f"est. avg cost {100 * (1 - s_all):5.1f}% lower", flush=True)
cur.execute("SELECT hypopg_reset()")

# 2. build each distinct index set for real and time all 22 queries
measured = {}         # frozenset of create_sql -> (total_ms, faster, slower, size_mb_on_disk, per_query)


def time_ms(sql):
    cur.execute(f"SET statement_timeout = '{TIMEOUT_S}s'")
    try:
        runs = []
        for i in range(RUNS + 1):
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
            if i > 0:
                runs.append(cur.fetchone()[0][0]["Execution Time"])
        return statistics.median(runs)
    except psycopg2.extensions.QueryCanceledError:
        return TIMEOUT_S * 1000.0
    finally:
        cur.execute("SET statement_timeout = 0")


def drop_exp_indexes():
    cur.execute("SELECT indexname FROM pg_indexes WHERE indexname LIKE 'exp_idx_%'")
    for (name,) in cur.fetchall():
        cur.execute(f"DROP INDEX {name}")


for r in results:
    key = frozenset(c["create_sql"] for c in r["indexes"])
    if key in measured:
        continue
    print(f"\nMeasuring {r['strategy']} {r['budget_mb']} ({len(r['indexes'])} indexes)...", flush=True)
    drop_exp_indexes()
    for i, c in enumerate(r["indexes"], 1):
        cur.execute(f"CREATE INDEX exp_idx_{i} ON {c['table']} ({c['columns'].replace(' ', ', ')})")
    for table in sorted({c["table"] for c in r["indexes"]}):
        cur.execute(f"ANALYZE {table}")
    cur.execute("SELECT coalesce(sum(pg_relation_size(indexname::regclass)), 0) FROM pg_indexes "
                "WHERE indexname LIKE 'exp_idx_%'")
    disk_mb = cur.fetchone()[0] / (1024 * 1024)
    per_query = {q: time_ms(sql) for q, sql in queries.items()}
    faster = sum(1 for q in queries if before_ms[q] / per_query[q] > 1.1)
    slower = sum(1 for q in queries if per_query[q] / before_ms[q] > 1.1)
    measured[key] = (sum(per_query.values()), faster, slower, disk_mb, per_query)
    print(f"  total {sum(per_query.values()) / 1000:.2f} s, {faster} faster, {slower} slower, "
          f"{disk_mb:.1f} MB on disk", flush=True)
drop_exp_indexes()
conn.close()

# 3. save
with open("output/experiments.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["strategy", "budget_mb", "num_indexes", "size_mb_hypopg", "size_mb_disk",
                "est_avg_cost_lower_pct", "measured_total_s", "faster", "slower",
                "whatif_explains", "cache_hits", "selection_seconds", "indexes"])
    for r in results:
        total, faster, slower, disk, _ = measured[frozenset(c["create_sql"] for c in r["indexes"])]
        w.writerow([r["strategy"], r["budget_mb"], len(r["indexes"]),
                    round(sum(c["size_mb"] for c in r["indexes"]), 1), round(disk, 1),
                    round(100 * (1 - r["score"]), 1), round(total / 1000, 2), faster, slower,
                    r["calls"], r["hits"], round(r["seconds"], 1),
                    "; ".join(c["label"] for c in r["indexes"])])

print(f"\n{'strategy':15} {'budget':>6} {'#idx':>4} {'disk MB':>8} {'est. lower':>10} "
      f"{'measured':>9} {'faster/slower':>13} {'EXPLAINs':>8} {'sec':>6}")
for r in results:
    total, faster, slower, disk, _ = measured[frozenset(c["create_sql"] for c in r["indexes"])]
    print(f"{r['strategy']:15} {str(r['budget_mb']):>6} {len(r['indexes']):>4} {disk:>8.1f} "
          f"{100 * (1 - r['score']):>9.1f}% {total / 1000:>8.2f}s {faster:>6}/{slower:<6} "
          f"{r['calls']:>8} {r['seconds']:>6.1f}")
print("\nMeasured total = all 22 queries (60 s timeout); baseline total is over 608 s.")
print("Saved output/experiments.csv. All experiment indexes were dropped (database is at baseline).")
