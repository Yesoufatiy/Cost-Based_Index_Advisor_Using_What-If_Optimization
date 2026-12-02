import csv
import math
from collections import defaultdict

import psycopg2

MIN_PAGES = 100          # skip tables smaller than this
MIN_DISTINCT = 10        # a filter column needs at least this many distinct values
MAX_COLUMNS = 3          # longest multi-column index
MAX_SELECTIVITY = 0.20   # skip filters that match more than 20% of the table

# 1. read the stats from column_stats.py
stats = {}
table_rows = {}
with open("output/column_stats.csv") as f:
    for row in csv.DictReader(f):
        stats[(row["table"], row["column"])] = {
            "pages": int(row["table_pages"]),
            "distinct": int(float(row["n_distinct"] or 0)),
        }
        table_rows[row["table"]] = int(row["table_rows"])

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

# 4b. join + filter candidates, e.g. lineitem (l_suppkey, l_shipdate) for Q7.
#     A nested-loop join looks up rows by the join column (an equality), so the join column
#     goes first, then the query's equality filters on the same table (most distinct first),
#     then ONE range filter. The filter is then applied inside the index instead of after
#     fetching every row of the join key. Join columns that are already unique (e.g. p_partkey)
#     are skipped: the extra columns add nothing. No selectivity threshold here, because the
#     join column narrows the lookup first; the HypoPG cost check decides.
joins = defaultdict(set)   # (query, table) -> join columns
for query, table, col, clause, pred, sel in usage:
    if (clause == "join" and big_enough(table, col)
            and distinct(table, col) < 0.99 * table_rows[table]):
        joins[(query, table)].add(col)

for (query, table), jcols in joins.items():
    f = filters.get((query, table))
    if not f:
        continue
    eq = sorted(f["eq"] - jcols, key=lambda c: -distinct(table, c))
    rng = sorted(f["range"] - f["eq"] - jcols, key=lambda c: -distinct(table, c))
    fcols = eq + rng[:1]
    if not fcols:
        continue
    for j in sorted(jcols):
        cols = tuple(([j] + fcols)[:MAX_COLUMNS])
        candidates[(table, cols)].add(query)

# 5. multi-column join candidates, e.g. lineitem (l_partkey, l_suppkey) for Q9 and Q20.
#    Most distinct column first. Skipped if the first column is already unique
#    (then the extra columns add nothing).
with open("output/join_groups.csv") as f:
    for row in csv.DictReader(f):
        table, cols = row["table"], row["columns"].split()
        if not all((table, c) in stats for c in cols) or not big_enough(table, cols[0]):
            continue
        cols = sorted(cols, key=lambda c: -distinct(table, c))[:MAX_COLUMNS]
        if distinct(table, cols[0]) >= 0.99 * table_rows[table]:
            continue
        candidates[(table, tuple(cols))].add(row["query"])

# 6. drop candidates that an existing index already covers.
#    An index on (a, b) already works for "a" alone (leftmost prefix rule),
#    so a candidate is covered if an existing index on the same table starts with its columns.
conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                        user="postgres", password="postgres")
cur = conn.cursor()
cur.execute("""
    SELECT t.relname, array_agg(a.attname ORDER BY k.pos)
    FROM pg_index i
    JOIN pg_class t ON t.oid = i.indrelid
    CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, pos)
    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
    WHERE t.relnamespace = 'public'::regnamespace
    GROUP BY i.indexrelid, t.relname
""")
existing = cur.fetchall()        # e.g. [("lineitem", ["l_orderkey", "l_linenumber"]), ...]
conn.close()

covered = []
for (table, cols) in list(candidates):
    for ex_table, ex_cols in existing:
        if ex_table == table and tuple(ex_cols[:len(cols)]) == cols:
            covered.append((table, cols, ex_cols))
            del candidates[(table, cols)]
            break

print("Already covered by existing indexes (skipped):")
for table, cols, ex_cols in covered:
    print(f"  {table} ({', '.join(cols)})  <- existing index on ({', '.join(ex_cols)})")
print()

# 7. save, most useful first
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