# Cost-Based Index Advisor Using What-If Optimization

CS 257 (Database Management Systems), San José State University
Team: Hemangi Vij, Yusuf Amer, Aakash Negi

Given a SQL workload, this tool recommends indexes. It finds the columns each
query uses, turns them into candidate indexes, uses PostgreSQL's optimizer with
HypoPG hypothetical indexes to estimate which candidates lower the workload cost
(without building them), picks a set with a greedy algorithm, checks that set
against measured run times (dropping indexes that don't actually help), and
benchmarks the final set against the baseline.

## Setup

Tested on a MacBook Air (Apple M3, 16 GB) with Docker Desktop, PostgreSQL 16.15,
HypoPG 1.4.5, and Python 3.

1. Start PostgreSQL 16 in Docker:

   ```
   docker run --name pg16 -e POSTGRES_PASSWORD=postgres -p 5432:5432 --shm-size=1g -d postgres:16 -c shared_buffers=2GB -c work_mem=64MB
   ```

2. Install HypoPG inside the container, create the database, and enable the extension:

   ```
   docker exec -it pg16 bash -c "apt-get update && apt-get install -y postgresql-16-hypopg"
   docker exec -it pg16 psql -U postgres -c "CREATE DATABASE tpch;"
   docker exec -it pg16 psql -U postgres -d tpch -c "CREATE EXTENSION hypopg;"
   ```

3. Install the Python packages:

   ```
   pip install -r requirements.txt
   ```

4. Generate the TPC-H data (scale factor 1) with DuckDB's `dbgen` and load it
   into PostgreSQL (takes a few minutes; `lineitem` has 6 million rows):

   ```
   python3 setup/load_tpch.py
   ```

5. Add the TPC-H primary keys and refresh the statistics:

   ```
   docker exec -i pg16 psql -U postgres -d tpch < setup/primary_keys.sql
   ```

Connection settings used by the scripts: `localhost:5432`, database `tpch`,
user `postgres`, password `postgres`.

## Project structure

```
queries/            the 22 TPC-H queries (q01.sql ... q22.sql), PostgreSQL syntax
setup/              load_tpch.py (data loader), primary_keys.sql
find_columns.py     step 1a: columns used by each query + baseline costs
column_stats.py     step 1b: table and column statistics from the catalog
candidates.py       step 1c: candidate index generation
evaluate_candidates.py  step 2: what-if cost of each candidate with HypoPG
greedy.py           step 3: greedy selection with HypoPG
validate.py         step 3b: measured validation, drops indexes that don't help
benchmark.py        step 4: build an index set for real, measure run times
run_all.py          runs everything with one command (also a short demo mode)
reset_indexes.py    drops the advisor's indexes (back to primary keys only)
analyze_regressions.py, test_fix.py   analysis of the queries that got slower
output/             CSV and text files written by the scripts
```

## How to run

One command (resets to the baseline first):

```
caffeinate -i python3 run_all.py                        # everything, about 30 min
caffeinate -i python3 run_all.py --demo --skip-advisor  # live demo, about 1.5 min
python3 reset_indexes.py                                # drop the advisor's indexes
```

`caffeinate -i` keeps a Mac awake. Or step by step:

```
python3 reset_indexes.py
python3 find_columns.py
python3 column_stats.py
python3 candidates.py
python3 evaluate_candidates.py
python3 greedy.py
python3 validate.py
python3 benchmark.py output/final_recommendation.csv
```

Always reset before re-running the advisor; otherwise it treats its own earlier
indexes as already existing.

## Step 1: candidate generation

### find_columns.py
Runs `EXPLAIN (FORMAT JSON)` on every query and walks the plan tree. PostgreSQL's
own parser does the SQL parsing, so we only read the plan. For each column it
records how the column is used: filter (`=` or range), join, sort, or group.
For filters it asks PostgreSQL for the estimated selectivity (matching rows
divided by total rows).

Columns are ignored when a normal B+ tree index cannot help: `<>`, `LIKE`,
`NOT LIKE`, columns inside functions or aggregates (e.g. `sum(l_quantity)` in
`HAVING`), arithmetic, and comparisons between two columns of the same row.

### column_stats.py
Reads `pg_class` (rows, pages) and `pg_stats` (distinct values, null fraction)
for every column found above.

### candidates.py
Builds candidate indexes with these rules:

| Rule | Value | Why |
|---|---|---|
| Skip small tables | fewer than 100 pages | a sequential scan is already cheap |
| Filter columns need enough distinct values | at least 10 | low-distinct columns match too many rows |
| Filter must be selective | at most 20% of rows | otherwise a sequential scan wins |
| Longest index | 3 columns | keeps candidates practical |

- **Single-column**: join columns, and selective filter columns.
- **Multi-column filters** (same table, same query): equality columns first
  (most distinct first), then one range column, following the B+ tree
  leftmost-prefix rule. Combined selectivity is the product of the
  single-column selectivities.
- **Multi-column joins**: e.g. `lineitem (l_partkey, l_suppkey)` for Q9 and Q20.
- **Already covered**: a candidate is dropped if an existing index starts
  with the same columns (e.g. the primary key on `partsupp (ps_partkey, ps_suppkey)`).

Unknown selectivities (e.g. a filter compared to a subquery result) are kept;
the HypoPG cost check decides.

## Outputs of step 1

| File | Contents |
|---|---|
| `output/workload_columns.csv` | query, table, column, clause, predicate, selectivity |
| `output/baseline_costs.csv` | optimizer cost of each query with no extra indexes |
| `output/join_groups.csv` | multi-column joins on one table |
| `output/column_stats.csv` | rows, pages, distinct values, null fraction |
| `output/candidates.csv` | candidate indexes, the queries they help, and the `CREATE INDEX` statement |

Result: 21 candidates (16 single-column, 5 multi-column) from 22 queries.

## Step 2: what-if cost evaluation (evaluate_candidates.py)

For each candidate: create it as a hypothetical index with `hypopg_create_index`,
run `EXPLAIN` on all 22 queries, record the new cost and whether the plan
actually uses the index, then `hypopg_reset`. A candidate only gets credit for a
query if the optimizer uses it there.

Result: 18 of 21 candidates help at least one query. The 3 unused ones
(`l_quantity`, `c_acctbal`, `ps_availqty`) all came from filters compared with a
subquery result, whose selectivity could not be estimated in step 1.

## Step 3: greedy selection (greedy.py)

Each round tries adding every remaining candidate to the indexes already chosen
(all created together in HypoPG) and keeps the one that lowers the workload cost
the most. Workload cost = average of (query cost / baseline cost), so every query
counts equally; with plain total cost, Q20 (baseline cost 1.86 billion) would
decide everything. Stops when the next index improves the workload by less than
0.5% or the 1000 MB budget (HypoPG size estimates) is used up. At the end, any
chosen index that no plan uses is removed.

| Round | Index | HypoPG size |
|---|---|---|
| 1 | `lineitem (l_partkey, l_suppkey)` | 232.6 MB |
| 2 | `orders (o_custkey)` | 41.5 MB |
| 3 | `partsupp (ps_suppkey)` | 22.1 MB |
| 4 | `lineitem (l_shipdate)` | 132.9 MB |
| 5 | `lineitem (l_suppkey)` | 166.1 MB |
| 6 | `lineitem (l_shipmode, l_receiptdate)` | 174.5 MB |
| 7 | `orders (o_orderdate)` | 33.2 MB |

Estimated result: average query cost 34.8% lower; total workload cost
1,868,886,403 -> 2,480,556.

## Step 3b: measured validation (validate.py)

The cost model can be wrong (see the Q7 analysis below), so every index greedy
picked is checked against real run times. With all of them built, each index is
removed in turn (last-added first, inside a rolled-back transaction) and all 22
queries are timed. An index is kept only if removing it makes some query clearly
slower: at least 20% and at least 20 ms slower, or a timeout. Otherwise it is
dropped and the next test runs without it.

| Index | Decision | Query clearly slower without it |
|---|---|---|
| `orders (o_orderdate)` | drop | none |
| `lineitem (l_shipmode, l_receiptdate)` | keep | q12 139 -> 298 ms |
| `lineitem (l_suppkey)` | drop | none |
| `lineitem (l_shipdate)` | keep | q06, q14 (69 -> 186 ms), q15, q21 |
| `partsupp (ps_suppkey)` | keep | q02, q11 (43 -> 85 ms) |
| `orders (o_custkey)` | keep | q22 32 -> 84 ms |
| `lineitem (l_partkey, l_suppkey)` | keep | q08, q09, q19, q17 and q20 (time out) |

Final set: 5 indexes (`output/final_recommendation.csv`).

## Step 4: measured performance (benchmark.py)

Each query: 1 warm-up run, then 3 timed runs (`EXPLAIN ANALYZE`, median kept),
5-minute timeout, warm cache. Measured with only the primary keys, then after
building the index set. Times in ms.

| Query | Before | Greedy's 7 | Validated 5 | Speedup (5) |
|---|---|---|---|---|
| q01 | 1,044.1 | 1,075.2 | 1,089.9 | 0.96 |
| q02 | 128.8 | 93.7 | 87.9 | 1.47 |
| q03 | 173.5 | 164.9 | 165.0 | 1.05 |
| q04 | 70.0 | 61.6 | 70.8 | 0.99 |
| q05 | 105.9 | 148.4 | 138.0 | 0.77 |
| q06 | 164.1 | 123.7 | 122.8 | 1.34 |
| q07 | 168.3 | 456.1 | 180.4 | 0.93 |
| q08 | 149.3 | 77.8 | 76.8 | 1.94 |
| q09 | 731.3 | 538.8 | 520.6 | 1.40 |
| q10 | 305.1 | 289.2 | 306.1 | 1.00 |
| q11 | 82.2 | 38.8 | 40.6 | 2.02 |
| q12 | 295.8 | 136.2 | 137.6 | 2.15 |
| q13 | 598.8 | 584.5 | 655.1 | 0.91 |
| q14 | 177.7 | 67.4 | 68.0 | 2.61 |
| q15 | 185.5 | 125.5 | 124.0 | 1.50 |
| q16 | 144.9 | 147.9 | 147.1 | 0.99 |
| q17 | > 300,000 (timeout) | 613.8 | 674.6 | > 444 |
| q18 | 2,715.4 | 2,584.0 | 2,656.8 | 1.02 |
| q19 | 259.6 | 22.1 | 22.5 | 11.54 |
| q20 | > 300,000 (timeout) | 63.6 | 60.3 | > 4,900 |
| q21 | 325.9 | 330.9 | 327.2 | 1.00 |
| q22 | 84.4 | 31.3 | 32.7 | 2.58 |

"Before" is from the final run; greedy's 7 were measured in an earlier run
with nearly identical "before" times (e.g. q09 730.6 vs 731.3 ms).

| | Greedy's 7 | Validated 5 |
|---|---|---|
| Faster (> 10%) / same / slower (> 10%) | 13 / 7 / 2 | 12 / 9 / 1 |
| Index size on disk | 216 MB | 165 MB |
| Whole workload (timeouts counted as 300 s) | > 608 s -> 7.8 s | > 608 s -> 7.7 s |

- q17 and q20 speedups are lower bounds (the "before" runs were stopped at 300 s).
- Differences under about 10% are within run-to-run noise (q13's plan and
  estimated cost are unchanged, so its 9% is noise).
- q05 is still 30% slower: `orders (o_custkey)` slows it but makes q22 2.6x
  faster, and validation keeps an index that clearly helps any query.
- Dropping `orders (o_orderdate)` gave up q04's small gain (about 10 ms, below
  the 20 ms threshold).
- Estimated vs. real index size: HypoPG estimated 803 MB for greedy's 7; on disk
  they take 216 MB. PostgreSQL 13+ deduplicates repeated keys in B-tree indexes,
  which HypoPG's estimate does not model.

## Why Q7 got slower with greedy's set (analyze_regressions.py, test_fix.py)

Removing greedy's indexes one at a time showed a single cause per slowed query:
`lineitem (l_suppkey)` for Q7 (169 -> 415 ms) and `orders (o_custkey)` for Q5.
With the `l_suppkey` index, the optimizer reached `lineitem` through `supplier`
by index lookups instead of through `orders` by the primary key. `lineitem` is
stored in `l_orderkey` order, so the primary-key path reads neighboring rows from
the same pages, while the `l_suppkey` index is unclustered: a supplier's rows are
scattered across the table. The plan fetched about 600 rows per supplier and
discarded 70% of them with the `l_shipdate` filter, raising buffer accesses on
`lineitem` from 0.49 million to 1.44 million. Row estimates were accurate
(148,898 estimated vs. 145,703 actual), so the error was in the cost of fetching
through an unclustered index, not in cardinality estimation.

Replacing the index with `lineitem (l_suppkey, l_shipdate)` (date filter inside
the index) cut Q7 from 410 to 210 ms; removing it entirely gave 184 ms, with no
measurable loss for the other queries that join on `l_suppkey`. Validation
removes it automatically. Plans: `output/plan_q07_before.txt`, `_after.txt`.

## Limitations

- Read-only workload: index maintenance cost for INSERT/UPDATE/DELETE is not modeled.
- Warm cache only; differences under about 10% are noise.
- Candidates combine filter columns with filter columns, never a join column
  with a filter column (e.g. `(l_suppkey, l_shipdate)`).
- Only plain B-tree indexes (no partial or covering indexes).
- Validation keeps an index that helps one query even if it slows another (q05).
- Thresholds (20% selectivity, 0.5% greedy gain, 1000 MB, 20% / 20 ms) are design choices.

## Outputs of steps 2-4

| File | Contents |
|---|---|
| `output/cost_matrix.csv` | cost of every query with every candidate, and whether it was used |
| `output/candidate_benefits.csv` | per candidate: size, queries helped, total saving |
| `output/recommendation.csv` | greedy's 7 indexes |
| `output/recommended_costs.csv` | per query: baseline cost and cost with greedy's set (HypoPG) |
| `output/validation.csv` | keep/drop decision for each index and why |
| `output/final_recommendation.csv` | the 5 indexes that passed validation |
| `output/benchmark.csv` | before/after times with greedy's 7 |
| `output/benchmark_final.csv` | before/after times with the validated 5 |
| `output/regressions.txt`, `plan_q07_*.txt`, `plan_q05_*.txt` | slowed-query analysis and plans |
| `output/fix_test.txt` | Q7 fix test |

`benchmark.py` and `run_all.py` leave the indexes in place; `reset_indexes.py` removes them.
