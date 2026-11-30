# Generates TPC-H data (scale factor 1) with DuckDB's built-in dbgen
# and copies the 8 tables into the PostgreSQL database "tpch".
import duckdb

con = duckdb.connect()
con.execute("INSTALL tpch; LOAD tpch;")
print("Generating TPC-H data (SF 1)...")
con.execute("CALL dbgen(sf=1);")
con.execute("INSTALL postgres; LOAD postgres;")
con.execute("ATTACH 'host=127.0.0.1 port=5432 dbname=tpch user=postgres password=postgres' "
            "AS pg (TYPE postgres);")
for t in ["region", "nation", "supplier", "customer", "part", "partsupp", "orders", "lineitem"]:
    print("Loading", t)
    con.execute(f"CREATE TABLE pg.public.{t} AS SELECT * FROM {t};")
print("Done")
