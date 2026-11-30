import csv
import glob
import os

import psycopg2

# Step 3: greedy index selection with HypoPG.
# Each round, try adding every remaining candidate to the indexes already chosen,
# and keep the one that lowers the workload cost the most. Stop when nothing helps
# enough or the storage budget is used up.
#
# Workload cost = average of (cost / baseline cost) over the 22 queries.
# Each query counts equally, so q20 (baseline 1.86 billion) can't drown out the rest.

BUDGET_MB = 1000      # total size allowed for the recommended indexes
MIN_GAIN = 0.005      # stop when the next index improves the workload by less than 0.5%

conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
conn.autocommit = True
cur = conn.cursor()
cur.execute("CREATE EXTENSION IF NOT EXISTS hypopg")
cur.execute("SELECT hypopg_reset()")

queries = {}
for path in sorted(glob.glob("queries/q*.sql")):
    with open(path) as f:
        queries[os.path.basename(path).replace(".sql", "")] = f.read()


def get_plan(sql):
    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    return cur.fetchone()[0][0]["Plan"]


def index_names(node):
    names = {node["Index Name"]} if "Index Name" in node else set()
    for child in node.get("Plans", []):
        names |= index_names(child)
    return names


def evaluate(index_set):
    """Create these hypothetical indexes together and return
    ({query: cost}, set of positions in index_set that some plan uses)."""
    cur.execute("SELECT hypopg_reset()")
    hypo_names = []
    for c in index_set:
        cur.execute("SELECT indexname FROM hypopg_create_index(%s)", (c["create_sql"],))
        hypo_names.append(cur.fetchone()[0])
    costs, used = {}, set()
    for q, sql in queries.items():
        plan = get_plan(sql)
        costs[q] = plan["Total Cost"]
        names = index_names(plan)
        used |= {i for i, n in enumerate(hypo_names) if n in names}
    cur.execute("SELECT hypopg_reset()")
    return costs, used


def score(costs):
    return sum(costs[q] / baseline[q] for q in queries) / len(queries)


baseline = {q: get_plan(sql)["Total Cost"] for q, sql in queries.items()}

# only candidates that helped at least one query in step 2
with open("output/candidate_benefits.csv") as f:
    remaining = [r for r in csv.DictReader(f) if int(r["num_queries_helped"]) > 0]
for r in remaining:
    r["size_mb"] = float(r["size_mb"])
print(f"{len(remaining)} useful candidates from step 2, budget {BUDGET_MB} MB\n")

chosen, used_mb, current = [], 0.0, 1.0
print(f"Round 0: no indexes                                       workload score 1.0000")

while remaining:
    best = None
    for c in remaining:
        if used_mb + c["size_mb"] > BUDGET_MB:
            continue
        costs, _ = evaluate(chosen + [c])
        s = score(costs)
        if best is None or s < best[1]:
            best = (c, s)
    if best is None or current - best[1] < MIN_GAIN:
        break
    c, current = best
    chosen.append(c)
    remaining.remove(c)
    used_mb += c["size_mb"]
    print(f"Round {len(chosen)}: add {c['create_sql']:50} {c['size_mb']:7.1f} MB   "
          f"workload score {current:.4f}")

# final check: drop any chosen index that no plan uses once all are together
final_costs, used = evaluate(chosen)
unused = [c for i, c in enumerate(chosen) if i not in used]
for c in unused:
    print(f"Removed (not used once the others exist): {c['create_sql']}")
chosen = [c for i, c in enumerate(chosen) if i in used]
final_costs, _ = evaluate(chosen)
conn.close()

total_base = sum(baseline.values())
total_final = sum(final_costs.values())
print(f"\nRecommended {len(chosen)} indexes, {sum(c['size_mb'] for c in chosen):.1f} MB")
print(f"Average query cost: {100 * (1 - score(final_costs)):.1f}% lower")
print(f"Total workload cost: {total_base:,.2f} -> {total_final:,.2f}")

with open("output/recommendation.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["order", "table", "columns", "size_mb", "create_sql"])
    for i, c in enumerate(chosen, 1):
        w.writerow([i, c["table"], c["columns"], c["size_mb"], c["create_sql"]])

with open("output/recommended_costs.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "baseline_cost", "hypo_cost", "saving_pct"])
    for q in queries:
        pct = 100 * (baseline[q] - final_costs[q]) / baseline[q]
        w.writerow([q, round(baseline[q], 2), round(final_costs[q], 2), round(pct, 2)])

print("Saved output/recommendation.csv and output/recommended_costs.csv")
