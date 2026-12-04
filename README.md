# Cost-Based Index Advisor Using What-If Optimization

CS 257 (Database Management Systems), San José State University
Team: Aakash Negi, Hemangi Vij, Yusuf Amer

Given a SQL workload, this tool recommends indexes. It finds the columns each
query uses, turns them into candidate indexes, uses PostgreSQL's optimizer with
HypoPG hypothetical indexes to estimate which candidates lower the workload cost
(without building them), picks a set with a greedy algorithm, checks that set
against measured run times (dropping indexes that don't actually help), and
benchmarks the final set against the baseline.

## Team contributions

- **Aakash Negi** (workload loader and catalog lead): loading the 22 TPC-H queries into
  the pipeline and extracting PostgreSQL catalog statistics (`pg_class`, `pg_stats`: table
  cardinalities, distinct values, selectivity) used by candidate generation.
- **Hemangi Vij** (algorithm and benchmark lead): candidate generation (plan analysis,
  candidate rules, join + filter candidates), greedy selection under a storage budget,
  measured validation, TPC-H benchmarking, the Q7 regression analysis and the
  strategy/budget experiments.
- **Yusuf Amer** (cost and what-if lead): PostgreSQL and HypoPG setup, the
  hypothetical-index interface for capturing `EXPLAIN` plans, and the baseline vs.
  hypothetical cost evaluation.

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
   python3 -m venv .venv
   source .venv/bin/activate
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
queries/                the 22 TPC-H queries (q01.sql ... q22.sql), PostgreSQL syntax
setup/                  load_tpch.py (data loader), primary_keys.sql
find_columns.py         step 1a: columns used by each query + baseline costs
column_stats.py         step 1b: table and column statistics from the catalog
candidates.py           step 1c: candidate index generation
evaluate_candidates.py  step 2: what-if cost of each candidate with HypoPG
greedy.py               step 3: greedy selection with HypoPG
validate.py             step 3b: measured validation, drops indexes that don't help
benchmark.py            step 4: build an index set for real, measure run times
experiments.py          strategies x budgets comparison, advisor cost
run_all.py              runs everything with one command (also a short demo mode)
reset_indexes.py        drops the advisor's indexes (back to primary keys only)
analyze_regressions.py, test_fix.py   analysis of the queries that got slower
output/                 CSV and text files written by the scripts
```

## How to run

One command (resets to the baseline first):

```
python3 run_all.py                        # advisor + validation + benchmark, ~17 min
python3 run_all.py --demo --skip-advisor  # live demo, ~1.2 min
python3 experiments.py                    # extra experiments, ~25 min (run after run_all.py)
python3 reset_indexes.py                  # drop the advisor's indexes
```

Or step by step:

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
For filters it asks PostgreSQL for the estimated selectivity.

Columns are ignored when a normal B+ tree index cannot help: `<>`, `LIKE`,
`NOT LIKE`, columns inside functions or aggregates (e.g. `sum(l_quantity)` in
`HAVING`), arithmetic, and comparisons between two columns of the same row.

### column_stats.py

Reads `pg_class` (rows, pages) and `pg_stats` (distinct values, null fraction)
for every column found above.

### candidates.py

Builds candidate indexes with these rules:

| Rule                                       | Value                | Why                                      |
| ------------------------------------------ | -------------------- | ---------------------------------------- |
| Skip small tables                          | fewer than 100 pages | a sequential scan is already cheap       |
| Filter columns need enough distinct values | at least 10          | low-distinct columns match too many rows |
| Filter must be selective                   | at most 20% of rows  | otherwise a sequential scan wins         |
| Longest index                              | 3 columns            | keeps candidates practical               |

- **Single-column**: join columns, and selective filter columns.
- **Multi-column filters** (same table, same query): equality columns first
  (most distinct first), then one range column, following the B+ tree
  leftmost-prefix rule. Combined selectivity is the product of the
  single-column selectivities.
- **Multi-column joins**: e.g. `lineitem (l_partkey, l_suppkey)` for Q9 and Q20.
- **Join + filter** (same table, same query): the join column first (each nested-loop
  lookup is an equality on it), then the query's equality filters, then one range
  filter, e.g. `lineitem (l_suppkey, l_shipdate)` for Q7 and `orders (o_custkey, o_orderdate)`.
  The filter is then applied inside the index instead of after fetching every row of
  the join key. Join columns that are already unique (e.g. `p_partkey`) are skipped.
- **Already covered**: a candidate is dropped if an existing index starts
  with the same columns (e.g. the primary key on `partsupp (ps_partkey, ps_suppkey)`).

Unknown selectivities (e.g. a filter compared to a subquery result) are kept;
the HypoPG cost check decides.

Result: 31 candidates (16 single-column, 15 multi-column, of which 10 are join + filter)
from 22 queries; 7 more were skipped as already covered by the primary keys.

## Step 2: what-if cost evaluation (evaluate_candidates.py)

For each candidate: create it as a hypothetical index with `hypopg_create_index`,
run `EXPLAIN` on all 22 queries, record the new cost and whether the plan
actually uses the index, then `hypopg_reset`. A candidate only gets credit for a
query if the optimizer uses it there.

Result: 28 of 31 candidates help at least one query. The 3 unused ones
(`l_quantity`, `c_acctbal`, `ps_availqty`) all came from filters compared with a
subquery result, whose selectivity could not be estimated in step 1.

## Step 3: greedy selection (greedy.py)

Each round tries adding every remaining candidate to the indexes already chosen
(all created together in HypoPG) and keeps the one that lowers the workload cost
the most. Workload cost = average of (query cost / baseline cost), so every query
counts equally; with plain total cost, Q20 (baseline cost 1.86 billion) would
decide everything (Kossmann et al. excluded Q2, Q17 and Q20 for this reason).
Stops when the next index improves the workload by less than 0.5% or the 1000 MB
budget (HypoPG size estimates) is used up.

| Round | Index                                              | HypoPG size |
| ----- | -------------------------------------------------- | ----------- |
| 1     | `lineitem (l_partkey, l_shipmode, l_shipinstruct)` | 307.3 MB    |
| 2     | `orders (o_custkey, o_orderdate)`                  | 49.8 MB     |
| 3     | `partsupp (ps_suppkey)`                            | 22.1 MB     |
| 4     | `lineitem (l_orderkey, l_shipdate)`                | 199.3 MB    |
| 5     | `lineitem (l_shipdate)`                            | 132.9 MB    |
| 6     | `lineitem (l_suppkey)`                             | 166.1 MB    |
| 7     | `orders (o_orderdate)`                             | 33.2 MB     |

Estimated result: average query cost 37.8% lower; total workload cost
1,868,665,584 -> 2,540,451. Three of the seven are multi-column (all three from the join + filter rule).

## Step 3b: measured validation (validate.py)

The cost model can be wrong (see the Q7 analysis below), so every index greedy
picked is checked against real run times. With all of them built, each index is
removed in turn (last-added first, inside a rolled-back transaction) and all 22
queries are timed. An index is kept only if removing it makes some query clearly
slower: at least 20% and at least 20 ms slower, or a timeout. Otherwise it is
dropped and the next test runs without it.

| Index                                              | Decision | Query clearly slower without it          |
| -------------------------------------------------- | -------- | ---------------------------------------- |
| `orders (o_orderdate)`                             | drop     | none                                     |
| `lineitem (l_suppkey)`                             | drop     | none                                     |
| `lineitem (l_shipdate)`                            | keep     | q06, q14 (68 -> 179 ms), q15             |
| `lineitem (l_orderkey, l_shipdate)`                | keep     | q03 (134 -> 166 ms), q07 (150 -> 182 ms) |
| `partsupp (ps_suppkey)`                            | keep     | q02, q11 (40 -> 84 ms)                   |
| `orders (o_custkey, o_orderdate)`                  | keep     | q13 (568 -> 688 ms), q22 (34 -> 84 ms)   |
| `lineitem (l_partkey, l_shipmode, l_shipinstruct)` | keep     | q08, q09, q19, q17 and q20 (time out)    |

Final set: 5 indexes (`output/final_recommendation.csv`).

## Step 4: measured performance (benchmark.py)

Each query: 1 warm-up run, then 3 timed runs (`EXPLAIN ANALYZE`, median kept),
5-minute timeout, warm cache. Measured with only the primary keys, then after
building the final 5 indexes. Times in ms.

| Query | Before              | After   | Speedup |
| ----- | ------------------- | ------- | ------- |
| q01   | 1,086.4             | 1,103.0 | 0.98    |
| q02   | 131.1               | 87.7    | 1.49    |
| q03   | 166.7               | 135.8   | 1.23    |
| q04   | 70.8                | 76.2    | 0.93    |
| q05   | 109.5               | 111.8   | 0.98    |
| q06   | 168.1               | 122.8   | 1.37    |
| q07   | 170.6               | 149.6   | 1.14    |
| q08   | 150.1               | 78.4    | 1.91    |
| q09   | 737.7               | 580.0   | 1.27    |
| q10   | 300.7               | 304.2   | 0.99    |
| q11   | 83.8                | 39.5    | 2.12    |
| q12   | 301.5               | 298.6   | 1.01    |
| q13   | 639.6               | 610.8   | 1.05    |
| q14   | 177.1               | 68.5    | 2.59    |
| q15   | 189.0               | 121.2   | 1.56    |
| q16   | 146.2               | 147.0   | 0.99    |
| q17   | > 300,000 (timeout) | 675.8   | > 443   |
| q18   | 2,552.3             | 2,541.0 | 1.00    |
| q19   | 250.1               | 15.3    | 16.35   |
| q20   | > 300,000 (timeout) | 206.3   | > 1,450 |
| q21   | 325.1               | 340.3   | 0.96    |
| q22   | 83.8                | 33.7    | 2.49    |

- 13 queries faster (more than 10%), 9 about the same, **0 slower**.
- Whole workload: more than 600 s -> 7.8 s (timeouts counted as 300 s).
- q17 and q20 speedups are lower bounds (the "before" runs were stopped at 300 s).
- The 5 indexes take 469 MB on disk (HypoPG estimated 711 MB for them).

### Comparison with the first version (before the join + filter rule)

The first version had 21 candidates. Its validated set was `lineitem (l_partkey, l_suppkey)`,
`orders (o_custkey)`, `partsupp (ps_suppkey)`, `lineitem (l_shipdate)` and
`lineitem (l_shipmode, l_receiptdate)` (results in the earlier commit; greedy's
unvalidated 7 are still in `output/benchmark.csv`).

|                                | First version (validated 5) | Final version (validated 5)  |
| ------------------------------ | --------------------------- | ---------------------------- |
| Candidates                     | 21                          | 31                           |
| Faster / same / slower (> 10%) | 12 / 9 / 1 (q05)            | 13 / 9 / **0**               |
| Q7                             | 168 -> 180 ms               | 171 -> 150 ms (1.14x faster) |
| Q19                            | 11.5x faster                | 16.4x faster                 |
| Q12                            | 2.15x faster                | no change                    |
| Q20                            | > 4,900x faster             | > 1,450x faster              |
| Index size on disk             | 165 MB                      | 469 MB                       |
| Whole workload                 | > 600 s -> 7.7 s            | > 600 s -> 7.8 s             |

The join + filter candidates removed the last regression and sped up Q3, Q7 and
Q19, at the cost of 2.8x more storage. Q12 lost its gain because the 1000 MB budget
is counted in HypoPG's (overestimated) sizes: after 7 picks there was no room for
`lineitem (l_shipmode, l_receiptdate)`. Q20 is slower than in the first version
because the chosen index starts with `l_partkey` but does not contain `l_suppkey`.

## Experiments (experiments.py)

`experiments.py` reads the "before" times from `output/benchmark_final.csv`, which `run_all.py` (or `benchmark.py output/final_recommendation.csv`) writes. On a fresh setup, run `run_all.py` first.

Two greedy strategies, four storage budgets (HypoPG sizes), and a baseline that
builds all 28 useful candidates. "benefit" is our greedy (largest improvement);
"benefit/MB" picks the largest improvement per MB, as in Extend (Schlosser et al.).
Each set was then built for real and all 22 queries were timed (60 s timeout,
before validation). Baseline total: more than 600 s.

| Strategy       | Budget  | Indexes | On disk  | Est. avg cost lower | Measured total | Faster / slower | What-if EXPLAINs | Selection time |
| -------------- | ------- | ------- | -------- | ------------------- | -------------- | --------------- | ---------------- | -------------- |
| benefit        | 100 MB  | 2       | 50 MB    | 10.9%               | 127.5 s        | 6 / 1           | 770              | 0.7 s          |
| benefit        | 200 MB  | 2       | 48 MB    | 21.8%               | 8.31 s         | 8 / 0           | 946              | 0.9 s          |
| benefit        | 500 MB  | 4       | 260 MB   | 28.6%               | 8.36 s         | 9 / 1           | 1,892            | 1.6 s          |
| benefit        | 1000 MB | 7       | 521 MB   | 37.8%               | 8.18 s         | 13 / 0          | 3,872            | 3.3 s          |
| benefit/MB     | 100 MB  | 3       | 28 MB    | 11.2%               | 128.0 s        | 6 / 3           | 858              | 0.8 s          |
| benefit/MB     | 200 MB  | 3       | 58 MB    | 15.2%               | 127.7 s        | 9 / 2           | 1,254            | 1.2 s          |
| benefit/MB     | 500 MB  | 5       | 111 MB   | 30.9%               | 7.79 s         | 13 / 1          | 2,816            | 2.5 s          |
| benefit/MB     | 1000 MB | 8       | 373 MB   | 38.1%               | 7.85 s         | 15 / 1          | 4,488            | 3.9 s          |
| all candidates | none    | 28      | 1,885 MB | 39.8%               | 6.97 s         | 15 / 1          | 22               | -              |

- **Small budgets miss the critical index.** At 100 MB (both strategies) and 200 MB
  (benefit/MB), no `l_partkey` index fits, so Q17 and Q20 still hit the 60 s timeout
  (about 120 s of the total). The estimate barely shows this, because each query
  counts only 1/22 of the workload score.
- **benefit/MB is the most storage-efficient once the budget is large enough:** at
  500 MB it reaches 7.79 s with 111 MB on disk, faster than our greedy's 1000 MB set
  (8.18 s, 521 MB). This matches Kossmann et al., who found Extend among the best
  algorithms. At small budgets it prefers several cheap indexes and misses the big
  one Q17 and Q20 need.
- **Building every candidate is only slightly faster** (6.97 s) but needs 1.9 GB,
  4-39x the storage of the greedy sets that reach about 8 s (48-521 MB).
- **Advisor cost is small for this workload:** 770-4,488 what-if EXPLAINs and under
  4 s per greedy run (22 queries). The literature reports that optimizer calls
  dominate tuning time on large workloads.

## Why Q7 got slower in the first version (analyze_regressions.py, test_fix.py)

Removing greedy's indexes one at a time showed a single cause per slowed query:
`lineitem (l_suppkey)` for Q7 (415 ms with it, 184 ms without it) and `orders (o_custkey)` for Q5.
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

The Q7 numbers in this README come from separate runs with different index sets, so they differ slightly: 172 -> 456 ms is the baseline vs. greedy's seven indexes (first version), 184 -> 415 ms is greedy's set without vs. with `lineitem (l_suppkey)`, and 168 -> 180 ms is the baseline vs. the first version's validated five. The slowdown from that one index was 2.3x to 2.6x depending on the configuration.

## Limitations

- Read-only workload: index maintenance cost for INSERT/UPDATE/DELETE is not modeled.
- Warm cache only; differences under about 10% are noise.
- The storage budget uses HypoPG size estimates, which differ from real sizes
  (first version: 803 MB estimated vs 216 MB on disk, likely B-tree deduplication),
  so the budget can bind too early (Q12 in the final version).
- Only plain B-tree indexes (no partial or covering indexes).
- Validation keeps an index that helps one query even if it slows another.
- Direct measurement in validation is practical for 22 queries but would not scale
  to large workloads.
- Thresholds (20% selectivity, 0.5% greedy gain, 1000 MB, 20% / 20 ms) are design choices.

## Outputs

| File                                                                         | Contents                                                                   |
| ---------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `output/workload_columns.csv`                                                | query, table, column, clause, predicate, selectivity                       |
| `output/baseline_costs.csv`                                                  | optimizer cost of each query with no extra indexes                         |
| `output/join_groups.csv`                                                     | multi-column joins on one table                                            |
| `output/column_stats.csv`                                                    | rows, pages, distinct values, null fraction                                |
| `output/candidates.csv`                                                      | candidate indexes, the queries they help, and the `CREATE INDEX` statement |
| `output/cost_matrix.csv`                                                     | cost of every query with every candidate, and whether it was used          |
| `output/candidate_benefits.csv`                                              | per candidate: size, queries helped, total saving                          |
| `output/recommendation.csv`                                                  | greedy's 7 indexes                                                         |
| `output/recommended_costs.csv`                                               | per query: baseline cost and cost with greedy's set (HypoPG)               |
| `output/validation.csv`                                                      | keep/drop decision for each index and why                                  |
| `output/final_recommendation.csv`                                            | the 5 indexes that passed validation                                       |
| `output/benchmark_final.csv`                                                 | before/after times with the final 5                                        |
| `output/benchmark.csv`                                                       | first version: before/after times with greedy's 7                          |
| `output/experiments.csv`                                                     | strategies x budgets experiment                                            |
| `output/regressions.txt`, `plan_q07_*.txt`, `plan_q05_*.txt`, `fix_test.txt` | first-version Q7/Q5 analysis                                               |
| `output/overnight_log.txt`                                                   | full console output of the final run                                       |
