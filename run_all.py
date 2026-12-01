import argparse
import csv
import os
import subprocess
import sys
import time

import psycopg2

from reset_indexes import reset

# One command for the whole advisor.
#
#   python3 run_all.py                       full run: advisor + validation + full benchmark (~30 min)
#   python3 run_all.py --demo                advisor + validation + short benchmark of a few queries
#   python3 run_all.py --demo --skip-advisor short benchmark only, using the existing final index set
#                                            (output/final_recommendation.csv; fastest, for a live demo)
#
# Every mode starts by dropping the advisor's own indexes, so the advisor and the
# "before" times always start from the baseline (primary keys only).

ADVISOR_STEPS = [
    ("Step 1a: columns used by each query", "find_columns.py"),
    ("Step 1b: catalog statistics", "column_stats.py"),
    ("Step 1c: candidate indexes", "candidates.py"),
    ("Step 2: what-if cost with HypoPG", "evaluate_candidates.py"),
    ("Step 3: greedy selection", "greedy.py"),
]

DEMO_QUERIES = ["q14", "q17", "q19", "q20", "q07"]   # q07: slowed by greedy's set, fixed by validation
DEMO_TIMEOUT_S = 30


def run_script(title, script):
    print(f"\n{'=' * 70}\n{title}   ({script})\n{'=' * 70}", flush=True)
    start = time.time()
    result = subprocess.run([sys.executable, script])
    if result.returncode != 0:
        sys.exit(f"\n{script} failed, stopping here.")
    print(f"[{script} done in {time.time() - start:.0f} s]", flush=True)


def demo_benchmark():
    print(f"\n{'=' * 70}\nStep 4 (demo): build the recommended indexes and time "
          f"{len(DEMO_QUERIES)} queries\n{'=' * 70}", flush=True)

    rec_file = ("output/final_recommendation.csv" if os.path.exists("output/final_recommendation.csv")
                else "output/recommendation.csv")
    with open(rec_file) as f:
        recommended = list(csv.DictReader(f))
    print(f"Index set: {rec_file} ({len(recommended)} indexes)", flush=True)
    queries = {}
    for q in DEMO_QUERIES:
        with open(f"queries/{q}.sql") as f:
            queries[q] = f.read()

    conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                            user="postgres", password="postgres")
    conn.autocommit = True
    cur = conn.cursor()

    def time_ms(sql):
        """1 warm-up run, then 1 timed run. None = hit the timeout."""
        cur.execute(f"SET statement_timeout = '{DEMO_TIMEOUT_S}s'")
        try:
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)      # warm-up
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
            return cur.fetchone()[0][0]["Execution Time"]
        except psycopg2.extensions.QueryCanceledError:
            return None
        finally:
            cur.execute("SET statement_timeout = 0")

    def show(ms):
        return f"> {DEMO_TIMEOUT_S} s (timeout)" if ms is None else f"{ms:,.1f} ms"

    print(f"\nBEFORE (primary keys only, timeout {DEMO_TIMEOUT_S} s):", flush=True)
    before = {}
    for q, sql in queries.items():
        before[q] = time_ms(sql)
        print(f"  {q}: {show(before[q])}", flush=True)

    print("\nBuilding the recommended indexes:", flush=True)
    for r in recommended:
        sql = f"CREATE INDEX advisor_idx_{r['order']} ON {r['table']} ({r['columns'].replace(' ', ', ')})"
        start = time.time()
        cur.execute(sql)
        print(f"  {sql}   ({time.time() - start:.0f} s)", flush=True)
    for table in sorted({r["table"] for r in recommended}):
        cur.execute(f"ANALYZE {table}")

    print("\nAFTER (recommended indexes built):", flush=True)
    after = {}
    for q, sql in queries.items():
        after[q] = time_ms(sql)
        print(f"  {q}: {show(after[q])}", flush=True)
    conn.close()

    print(f"\n{'Query':6} {'Before':>22} {'After':>14}   Result")
    for q in queries:
        b, a = before[q], after[q]
        if b is None and a is not None:
            result = f"more than {DEMO_TIMEOUT_S * 1000 / a:,.0f}x faster"
        elif b is not None and a is not None:
            result = f"{b / a:.2f}x " + ("faster" if b > a else "(slower)")
        else:
            result = "timed out"
        print(f"{q:6} {show(b):>22} {show(a):>14}   {result}")
    print("\nThe indexes are left in place. Run  python3 reset_indexes.py  to remove them.")


def main():
    parser = argparse.ArgumentParser(description="Run the cost-based index advisor.")
    parser.add_argument("--demo", action="store_true",
                        help="short benchmark of a few queries instead of the full one")
    parser.add_argument("--skip-advisor", action="store_true",
                        help="skip steps 1-3b and use the existing final index set")
    args = parser.parse_args()

    start = time.time()
    print("Resetting to baseline (primary keys only)...")
    reset()

    if not args.skip_advisor:
        for title, script in ADVISOR_STEPS:
            run_script(title, script)
        run_script("Step 3b: measured validation of the greedy set", "validate.py")

    if args.demo:
        reset()                     # validation leaves the final indexes built; time "before" without them
        demo_benchmark()
    else:
        print(f"\n{'=' * 70}\nStep 4: full benchmark of the final set (about 15 min)\n{'=' * 70}", flush=True)
        result = subprocess.run([sys.executable, "benchmark.py", "output/final_recommendation.csv"])
        if result.returncode != 0:
            sys.exit("\nbenchmark.py failed.")

    print(f"\nAll done in {(time.time() - start) / 60:.1f} min")


if __name__ == "__main__":
    main()
