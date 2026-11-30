import csv
import glob
import os
import re

import psycopg2

conn = psycopg2.connect(
    host="localhost", port=5432, dbname="tpch",
    user="postgres", password="postgres",
)
conn.autocommit = True        # a failed EXPLAIN won't block the next one
cur = conn.cursor()

# 1. every column in the database: {column_name: table_name}
cur.execute("""
    SELECT column_name, table_name
    FROM information_schema.columns
    WHERE table_schema = 'public'
""")
COLUMN_TABLE = {col: table for col, table in cur.fetchall()}

# row count of every table (for selectivity = matching rows / total rows)
cur.execute("""
    SELECT relname, reltuples FROM pg_class
    WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace
""")
TABLE_ROWS = {name: rows for name, rows in cur.fetchall()}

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


def split_and(text):
    """Split "((a = 1) AND (b < 2))" into ["(a = 1)", "(b < 2)"] at the top level."""
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):      # remove outer brackets
        depth = 0
        for i, ch in enumerate(text):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and i < len(text) - 1:
                break
        else:
            text = text[1:-1].strip()
            continue
        break
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and text.startswith(" AND ", i):
            parts.append(text[start:i])
            start = i + 5
    parts.append(text[start:])
    return [p.strip() for p in parts]


def selectivity(relation, alias, conditions):
    """Ask PostgreSQL how many rows match these conditions, divided by all rows.
    This is the reduction factor from class, estimated by PostgreSQL from pg_stats."""
    sql = (f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {relation} AS {alias} WHERE "
           + " AND ".join(conditions))
    cur.execute("SET max_parallel_workers_per_gather = 0")   # whole-table row estimate, not per worker
    try:
        cur.execute(sql)
        rows = cur.fetchone()[0][0]["Plan"]["Plan Rows"]
    except psycopg2.Error:
        rows = None      # e.g. compared with a subquery result, which can't be run alone
    cur.execute("RESET max_parallel_workers_per_gather")     # back to normal for the real queries
    return None if rows is None else round(rows / max(TABLE_ROWS[relation], 1), 6)


def filter_selectivities(node):
    """For a scan node with a Filter: {column: selectivity of that column's conditions}."""
    if "Relation Name" not in node or "Filter" not in node:
        return {}
    by_column = {}
    for part in split_and(node["Filter"]):
        cols = {c for c, kind, _ in analyze_condition(part) if kind == "filter"}
        if len(cols) == 1:                      # a condition on exactly one column
            by_column.setdefault(cols.pop(), []).append(part)
    return {col: selectivity(node["Relation Name"], node["Alias"], parts)
            for col, parts in by_column.items()}


def walk(node, found, join_groups):
    sel = filter_selectivities(node)
    # columns of one table (one alias) joined together in the same condition,
    # e.g. (l_partkey = ps_partkey) AND (l_suppkey = ps_suppkey) -> lineitem (l_partkey, l_suppkey)
    for key in CONDITION_KEYS:
        if key in node:
            by_alias = {}
            for part in split_and(node[key]):
                refs = column_refs(part)
                for (col, kind, _), ref in zip(analyze_condition(part), refs):
                    if kind == "join":
                        by_alias.setdefault((COLUMN_TABLE[col], ref["alias"]), set()).add(col)
            for (table, _), cols in by_alias.items():
                if len(cols) >= 2:
                    join_groups.add((table, tuple(sorted(cols))))
    for key in CONDITION_KEYS:
        if key in node:
            for col, kind, pred in analyze_condition(node[key]):
                if kind is not None:
                    s = sel.get(col) if kind == "filter" else None
                    found.add((COLUMN_TABLE[col], col, kind, pred, "" if s is None else s))
    for key, clause in ORDER_KEYS.items():
        for item in node.get(key, []):
            # keep only plain columns like "orders.o_orderdate", skip sum(...)
            if re.fullmatch(r"(\w+\.)?\w+( DESC| ASC)?", item):
                col = item.split()[0].split(".")[-1]
                if col in COLUMN_TABLE:
                    found.add((COLUMN_TABLE[col], col, clause, "", ""))
    for child in node.get("Plans", []):
        walk(child, found, join_groups)


# 2. run every query and collect the columns
rows = []        # (query, table, column, clause, predicate, selectivity)
costs = []       # (query, baseline cost)
groups = []      # (query, table, "col1 col2")  multi-column joins

for path in sorted(glob.glob("queries/q*.sql")):
    qname = os.path.basename(path).replace(".sql", "")   # "q01"
    with open(path) as f:
        sql = f.read()

    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
    plan = cur.fetchone()[0][0]["Plan"]

    found = set()
    join_groups = set()
    walk(plan, found, join_groups)
    for table, cols in sorted(join_groups):
        groups.append((qname, table, " ".join(cols)))

    # one row per (table, column, clause, predicate). If any use of the column has an
    # unknown selectivity, keep it unknown (""), otherwise keep the smallest one.
    merged = {}
    for table, col, clause, pred, sel in found:
        key = (table, col, clause, pred)
        if key not in merged:
            merged[key] = sel
        elif merged[key] == "" or sel == "":
            merged[key] = ""
        else:
            merged[key] = min(merged[key], sel)
    for key in sorted(merged):
        rows.append((qname,) + key + (merged[key],))
    costs.append((qname, plan["Total Cost"]))

    print(f"{qname}: cost {plan['Total Cost']:>16,.2f}   columns: {len(merged)}")

# 3. save the results
os.makedirs("output", exist_ok=True)

with open("output/workload_columns.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "table", "column", "clause", "predicate", "selectivity"])
    w.writerows(rows)

with open("output/baseline_costs.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "baseline_cost"])
    w.writerows(costs)

with open("output/join_groups.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["query", "table", "columns"])
    w.writerows(groups)

print(f"\nSaved {len(rows)} rows to output/workload_columns.csv")
print(f"Saved {len(groups)} multi-column joins to output/join_groups.csv")
print("Saved baseline costs to output/baseline_costs.csv")

conn.close()