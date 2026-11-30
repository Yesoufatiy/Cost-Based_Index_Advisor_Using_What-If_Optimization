import csv
import math
from collections import defaultdict

MIN_PAGES = 100          # skip tables smaller than this
MIN_DISTINCT = 10        # a filter column needs at least this many distinct values
MAX_COLUMNS = 3          # longest multi-column index
MAX_SELECTIVITY = 0.20   # skip filters that match more than 20% of the table

# 1. read the stats from column_stats.py
stats = {}
with open("output/column_stats.csv") as f:
    for row in csv.DictReader(f):
        stats[(row["table"], row["column"])] = {
            "pages": int(row["table_pages"]),
            "distinct": int(float(row["n_distinct"] or 0)),
        }

# 2. read the columns each query uses from find_columns.py
usage = []
with open("output/workload_columns.csv") as f:
    for row in csv.DictReader(f):
        sel = float(row["selectivity"]) if row["selectivity"] else None   # None = unknown
        usage.append((row["query"], row["table"], row["column"], row["clause"],
                      row["predicate"], sel))

candidates = defaultdict(set)   # (table, (col1, col2, ...)) -> set of queries


def big_enough(table, col):
    return stats[(table, col)]["pages"] >= MIN_PAGES


def distinct(table, col):
    return stats[(table, col)]["distinct"]


def selective_enough(sel):
    """Unknown selectivity is kept: the HypoPG cost check in step 2 decides."""
    return sel is None or sel <= MAX_SELECTIVITY


# 3. single-column candidates
for query, table, col, clause, pred, sel in usage:
    if not big_enough(table, col):
        continue
    if clause == "join":
        candidates[(table, (col,))].add(query)
    elif (clause == "filter" and distinct(table, col) >= MIN_DISTINCT
          and selective_enough(sel)):
        candidates[(table, (col,))].add(query)

# 4. multi-column candidates: filter columns of the same table in the same query.
#    B-tree rule: equality columns first (most distinct first), then ONE range column,
#    because the index can only use the columns after a range column as a filter.
filters = defaultdict(lambda: {"eq": set(), "range": set()})   # (query, table) -> columns
col_sel = {}                                                   # (query, table, col) -> selectivity
for query, table, col, clause, pred, sel in usage:
    if clause == "filter" and big_enough(table, col):
        filters[(query, table)][pred].add(col)
        col_sel[(query, table, col)] = sel

for (query, table), cols in filters.items():
    eq = sorted(cols["eq"], key=lambda c: -distinct(table, c))
    rng = sorted(cols["range"] - cols["eq"], key=lambda c: -distinct(table, c))
    ordered = (eq + rng[:1])[:MAX_COLUMNS]
    if len(ordered) < 2:
        continue
    # combined selectivity = product of each column's selectivity (independence, as in class)
    sels = [col_sel[(query, table, c)] for c in ordered]
    combined = None if None in sels else math.prod(sels)
    if selective_enough(combined):
        candidates[(table, tuple(ordered))].add(query)

# 5. save, most useful first
result = sorted(candidates.items(), key=lambda item: (-len(item[1]), item[0]))

with open("output/candidates.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["table", "columns", "num_queries", "queries", "create_sql"])
    for (table, cols), queries in result:
        sql = f"CREATE INDEX ON {table} ({', '.join(cols)})"
        w.writerow([table, " ".join(cols), len(queries), " ".join(sorted(queries)), sql])

single = sum(1 for (t, cols), q in result if len(cols) == 1)
print(f"Candidates: {len(result)} ({single} single-column, {len(result) - single} multi-column)\n")
for (table, cols), queries in result:
    sql = f"CREATE INDEX ON {table} ({', '.join(cols)})"
    print(f"{sql:60} {len(queries):>2} queries")
print("\nSaved to output/candidates.csv")