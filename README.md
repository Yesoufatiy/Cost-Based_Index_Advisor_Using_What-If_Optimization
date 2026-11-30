# Cost-Based Index Advisor Using What-If Optimization

CS 257 (Database Management Systems), San José State University
Team: Hemangi Vij, Yusuf Amer, Aakash Negi

Given a SQL workload, this tool recommends indexes. It finds the columns each
query uses, turns them into candidate indexes, uses PostgreSQL's optimizer with
HypoPG hypothetical indexes to estimate which candidates lower the workload cost
(without building them), picks a final set with a greedy algorithm, and then
builds that set for real to compare measured run times.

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
greedy.py           step 3: greedy selection of the final index set
benchmark.py        step 4: build the recommended indexes, measure run times
output/             CSV files written by the scripts
```

## How to run

Run the scripts in this order:

```
python3 find_columns.py
python3 column_stats.py
python3 candidates.py
python3 evaluate_candidates.py
python3 greedy.py
caffeinate -i python3 benchmark.py     # Mac: keeps the laptop awake (about 15 min)
```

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

## Outputs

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

## Step 4: measured performance (benchmark.py)

Each query: 1 warm-up run, then 3 timed runs (`EXPLAIN ANALYZE`, median kept),
5-minute timeout. Measured with only the primary keys, then again after building
the 7 recommended indexes (`advisor_idx_1` ... `advisor_idx_7`).

| Query | Before (ms) | After (ms) | Speedup |
|---|---|---|---|
| q01 | 1,084.7 | 1,075.2 | 1.01 |
| q02 | 127.5 | 93.7 | 1.36 |
| q03 | 172.2 | 164.9 | 1.04 |
| q04 | 83.0 | 61.6 | 1.35 |
| q05 | 109.2 | 148.4 | 0.74 |
| q06 | 166.9 | 123.7 | 1.35 |
| q07 | 172.3 | 456.1 | 0.38 |
| q08 | 149.0 | 77.8 | 1.92 |
| q09 | 730.6 | 538.8 | 1.36 |
| q10 | 298.9 | 289.2 | 1.03 |
| q11 | 81.6 | 38.8 | 2.10 |
| q12 | 290.6 | 136.2 | 2.13 |
| q13 | 563.1 | 584.5 | 0.96 |
| q14 | 175.3 | 67.4 | 2.60 |
| q15 | 183.0 | 125.5 | 1.46 |
| q16 | 144.2 | 147.9 | 0.97 |
| q17 | > 300,000 (timeout) | 613.8 | > 489 |
| q18 | 2,658.0 | 2,584.0 | 1.03 |
| q19 | 250.7 | 22.1 | 11.34 |
| q20 | > 300,000 (timeout) | 63.6 | > 4,700 |
| q21 | 340.5 | 330.9 | 1.03 |
| q22 | 83.9 | 31.3 | 2.68 |

- 13 queries faster (more than 10%), 7 about the same, 2 slower.
- Whole workload: more than 608 s -> 8.4 s (counting the two timeouts as 300 s).
- **Estimate vs. reality:** q07 and q05 got slower even though their estimated
  costs went down (q07: cost 34% lower, time 2.6x higher). The optimizer's
  cost model does not always match real run time.
- **Index size:** the 7 indexes take 216 MB on disk, versus 803 MB estimated by
  HypoPG. PostgreSQL 13+ deduplicates repeated keys in B-tree indexes, which
  HypoPG's size estimate does not model, so the storage budget was conservative.

## Outputs of steps 2-4

| File | Contents |
|---|---|
| `output/cost_matrix.csv` | cost of every query with every candidate, and whether it was used |
| `output/candidate_benefits.csv` | per candidate: size, queries helped, total saving |
| `output/recommendation.csv` | the indexes chosen by the greedy algorithm |
| `output/recommended_costs.csv` | per query: baseline cost and cost with the chosen set (HypoPG) |
| `output/benchmark.csv` | estimated costs and measured times, before and after |

`benchmark.py` leaves the recommended indexes in place. It drops its own
`advisor_idx_*` indexes at the start of every run, so results stay comparable.
