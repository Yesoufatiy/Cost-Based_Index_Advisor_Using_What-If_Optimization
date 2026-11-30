# Cost-Based Index Advisor Using What-If Optimization

CS 257 (Database Management Systems), San José State University
Team: Hemangi Vij, Yusuf Amer, Aakash Negi

Given a SQL workload, this tool recommends indexes. It finds the columns each
query uses, turns them into candidate indexes, and (in later steps) uses
PostgreSQL's optimizer with HypoPG hypothetical indexes to estimate which
candidates lower the workload cost, without building them.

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
output/             CSV files written by the scripts
```

## How to run (step 1: candidate generation)

Run the scripts in this order:

```
python3 find_columns.py
python3 column_stats.py
python3 candidates.py
```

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

Current result: 21 candidates (16 single-column, 5 multi-column) from 22 queries.

## Next steps

- Step 2: estimate each candidate's benefit with HypoPG (`hypopg_create_index`)
- Step 3: greedy selection of the final index set
- Step 4: build the recommended indexes and compare measured run times
