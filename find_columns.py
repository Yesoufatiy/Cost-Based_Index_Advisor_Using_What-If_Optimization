import csv
import glob
import os
import re

import psycopg2

conn = psycopg2.connect(
    host="localhost", port=5432, dbname="tpch",
    user="postgres", password="postgres",
)
cur = conn.cursor()

# 1. every column in the database: {column_name: table_name}
cur.execute("""
    SELECT column_name, table_name
    FROM information_schema.columns
    WHERE table_schema = 'public'
""")
COLUMN_TABLE = {col: table for col, table in cur.fetchall()}

CLAUSE = {"Filter": "filter", "Index Cond": "filter", "Recheck Cond": "filter",
          "Hash Cond": "join", "Merge Cond": "join", "Join Filter": "join",
          "Sort Key": "sort", "Group Key": "group"}


def columns_in(text):
    """Return the real column names that appear in a condition string."""
    words = re.findall(r"\w+", text)
    return [w for w in words if w in COLUMN_TABLE]


def walk(node, found):
    for key, clause in CLAUSE.items():
        if key not in node:
            continue
        value = node[key]
        if isinstance(value, list):            # Sort Key / Group Key
            for item in value:
                if re.fullmatch(r"(\w+\.)?\w+( DESC| ASC)?", item):
                    for col in columns_in(item):
                        found.add((COLUMN_TABLE[col], col, clause))
        else:                                  # Filter / Hash Cond / ...
            for col in columns_in(value):
                found.add((COLUMN_TABLE[col], col, clause))
    for child in node.get("Plans", []):
        walk(child, found)


# 2. run every query and collect the columns
rows = []        # (query, table, column, clause)
costs = []       # (query, baseline cost)

for path in sorted(glob.glob("queries/q*.sql")):
    qname = os.path.basename(path).replace(".sql", "")   # "q01"
    with open(path) as f:
        sql = f.read()

    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    plan = cur.fetchone()[0][0]["Plan"]

    found = set()
    walk(plan, found)
    for table, col, clause in sorted(found):
        rows.append((qname, table, col, clause))
    costs.append((qname, plan["Total Cost"]))

    print(f"{qname}: cost {plan['Total Cost']:>16,.2f}   columns: {len(found)}")

# 3. save the results
os.makedirs("output", exist_ok=True)

with open("output/workload_columns.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "table", "column", "clause"])
    w.writerows(rows)

with open("output/baseline_costs.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "baseline_cost"])
    w.writerows(costs)

print(f"\nSaved {len(rows)} rows to output/workload_columns.csv")
print("Saved baseline costs to output/baseline_costs.csv")

conn.close()