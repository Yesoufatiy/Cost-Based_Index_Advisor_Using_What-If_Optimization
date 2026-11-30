import csv
import glob
import os

import psycopg2

# Step 2: what-if cost evaluation with HypoPG.
# For each candidate: create it as a hypothetical index (nothing is built on disk),
# ask the optimizer for the new cost of every query, then remove it.

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
conn.autocommit = True
cur = conn.cursor()

cur.execute("CREATE EXTENSION IF NOT EXISTS hypopg")
cur.execute("SELECT hypopg_reset()")        # start with no hypothetical indexes

# 1. read the queries
queries = {}
for path in sorted(glob.glob("queries/q*.sql")):
    with open(path) as f:
        queries[os.path.basename(path).replace(".sql", "")] = f.read()


def get_plan(sql):
    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    return cur.fetchone()[0][0]["Plan"]


def index_names(node):
    """Every index the plan uses (Index Scan, Index Only Scan, Bitmap Index Scan)."""
    names = {node["Index Name"]} if "Index Name" in node else set()
    for child in node.get("Plans", []):
        names |= index_names(child)
    return names


# 2. baseline cost of every query, measured in this same session
baseline = {q: get_plan(sql)["Total Cost"] for q, sql in queries.items()}
total_baseline = sum(baseline.values())
print(f"Baseline workload cost: {total_baseline:,.2f}\n")

# 3. read the candidates from candidates.py
with open("output/candidates.csv") as f:
    candidates = list(csv.DictReader(f))

matrix = []      # one row per (candidate, query)
benefits = []    # one row per candidate

for c in candidates:
    name = f"{c['table']} ({c['columns'].replace(' ', ', ')})"

    cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)", (c["create_sql"],))
    oid, hypo_name = cur.fetchone()
    cur.execute("SELECT hypopg_relation_size(%s)", (oid,))
    size_mb = cur.fetchone()[0] / (1024 * 1024)       # estimated size if it were built

    helped = []
    total_saving = 0.0
    for q, sql in queries.items():
        plan = get_plan(sql)
        cost = plan["Total Cost"]
        used = hypo_name in index_names(plan)
        saving = baseline[q] - cost if used else 0.0
        if used and saving > 0:
            helped.append(q)
            total_saving += saving
        matrix.append([name, q, round(baseline[q], 2), round(cost, 2),
                       round(saving, 2), used])

    cur.execute("SELECT hypopg_reset()")               # remove it before the next candidate

    benefits.append([c["table"], c["columns"], round(size_mb, 1), len(helped),
                     " ".join(helped), round(total_saving, 2),
                     round(100 * total_saving / total_baseline, 2), c["create_sql"]])
    print(f"{name:50} {size_mb:7.1f} MB   helps {len(helped):>2} queries   "
          f"saves {total_saving:>18,.2f}")

conn.close()

# 4. save, biggest saving first
benefits.sort(key=lambda r: -r[5])

with open("output/cost_matrix.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["candidate", "query", "baseline_cost", "hypo_cost", "saving", "uses_index"])
    w.writerows(matrix)

with open("output/candidate_benefits.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["table", "columns", "size_mb", "num_queries_helped", "queries_helped",
                "total_saving", "saving_pct", "create_sql"])
    w.writerows(benefits)

useful = sum(1 for r in benefits if r[3] > 0)
print(f"\n{useful} of {len(benefits)} candidates are used by the optimizer for at least one query")
print("Saved output/cost_matrix.csv and output/candidate_benefits.csv")
