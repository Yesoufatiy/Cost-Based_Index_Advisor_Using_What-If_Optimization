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

CONDITION_KEYS = {"Filter": "filter", "Index Cond": "filter", "Recheck Cond": "filter",
                  "Hash Cond": "join", "Merge Cond": "join", "Join Filter": "join"}
ORDER_KEYS = {"Sort Key": "sort", "Group Key": "group"}

# operators as PostgreSQL prints them:  ~~ is LIKE,  !~~ is NOT LIKE
OP = r"(<=|>=|<>|=|<|>|!~~|~~)"
# between a column and its operator there can be ")" and a cast like "::text"
GAP = r"[\s()]*(?:::[a-z ]+(?:\[\])?)?[\s()]*"


def column_refs(text):
    """Find every real column in a condition, with where it sits in the text."""
    refs = []
    for m in re.finditer(r"\b(?:(\w+)\.)?(\w+)\b", text):
        alias, col = m.group(1), m.group(2)
        inside_quotes = text[:m.start()].count("'") % 2 == 1
        if col in COLUMN_TABLE and not inside_quotes:
            refs.append({"col": col,
                         "alias": alias or COLUMN_TABLE[col],   # l1, l2, n1 ... or the table name
                         "start": m.start(), "end": m.end()})
    return refs


def inside_function(text, pos):
    """True if position pos is inside a function call like sum(...) or substring(...)."""
    depth = 0
    for i in range(pos - 1, -1, -1):
        if text[i] == ")":
            depth += 1
        elif text[i] == "(":
            if depth == 0:
                if re.search(r"\w$", text[:i]):   # a name right before "(" = function call
                    return True
            else:
                depth -= 1
    return False


def analyze_condition(text):
    """Return (column, kind, predicate) for each column.
    kind is 'filter', 'join', or None (an index can't help).
    predicate is 'eq' (=, IN) or 'range' (<, >, <=, >=) for filters."""
    refs = column_refs(text)
    kinds = [None] * len(refs)
    preds = [""] * len(refs)
    decided = [False] * len(refs)

    # a) column compared with another column:  colA <op> colB
    for i in range(len(refs) - 1):
        a, b = refs[i], refs[i + 1]
        m = re.fullmatch(GAP + OP + GAP, text[a["end"]:b["start"]])
        if m:
            same_row = a["alias"] == b["alias"]     # e.g. l_commitdate < l_receiptdate
            kind = "join" if (m.group(1) == "=" and not same_row) else None
            kinds[i] = kinds[i + 1] = kind
            decided[i] = decided[i + 1] = True

    # b) column compared with a value or a subquery:  col <op> something
    for i, r in enumerate(refs):
        if decided[i]:
            continue
        m = re.match(GAP + OP + r"\s*", text[r["end"]:])
        if inside_function(text, r["start"]):
            kinds[i] = None        # e.g. sum(l_quantity) > 300 in a HAVING clause
        elif m is None:
            kinds[i] = None        # column used in arithmetic, e.g. ps_supplycost * ...
        elif m.group(1) in ("<>", "~~", "!~~"):
            kinds[i] = None        # <>, LIKE, NOT LIKE: a normal index can't help
        elif m.group(1) == "=" and re.match(r"\w+\.\w+", text[r["end"] + m.end():]):
            kinds[i] = "join"      # joined with a WITH-query column, e.g. s_suppkey = revenue0.supplier_no
        else:
            kinds[i] = "filter"    # =, <, >, <=, >=, = ANY (IN list)
            preds[i] = "eq" if m.group(1) == "=" else "range"

    return [(r["col"], k, p) for r, k, p in zip(refs, kinds, preds)]


def walk(node, found):
    for key in CONDITION_KEYS:
        if key in node:
            for col, kind, pred in analyze_condition(node[key]):
                if kind is not None:
                    found.add((COLUMN_TABLE[col], col, kind, pred))
    for key, clause in ORDER_KEYS.items():
        for item in node.get(key, []):
            # keep only plain columns like "orders.o_orderdate", skip sum(...)
            if re.fullmatch(r"(\w+\.)?\w+( DESC| ASC)?", item):
                col = item.split()[0].split(".")[-1]
                if col in COLUMN_TABLE:
                    found.add((COLUMN_TABLE[col], col, clause, ""))
    for child in node.get("Plans", []):
        walk(child, found)


# 2. run every query and collect the columns
rows = []        # (query, table, column, clause, predicate)
costs = []       # (query, baseline cost)

for path in sorted(glob.glob("queries/q*.sql")):
    qname = os.path.basename(path).replace(".sql", "")   # "q01"
    with open(path) as f:
        sql = f.read()

    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    plan = cur.fetchone()[0][0]["Plan"]

    found = set()
    walk(plan, found)
    for table, col, clause, pred in sorted(found):
        rows.append((qname, table, col, clause, pred))
    costs.append((qname, plan["Total Cost"]))

    print(f"{qname}: cost {plan['Total Cost']:>16,.2f}   columns: {len(found)}")

# 3. save the results
os.makedirs("output", exist_ok=True)

with open("output/workload_columns.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "table", "column", "clause", "predicate"])
    w.writerows(rows)

with open("output/baseline_costs.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "baseline_cost"])
    w.writerows(costs)

print(f"\nSaved {len(rows)} rows to output/workload_columns.csv")
print("Saved baseline costs to output/baseline_costs.csv")

conn.close()