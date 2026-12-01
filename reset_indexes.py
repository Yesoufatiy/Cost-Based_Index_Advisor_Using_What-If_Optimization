import psycopg2

# Drops the indexes that benchmark.py / run_all.py built (advisor_idx_1, advisor_idx_2, ...),
# so the database is back to "primary keys only".
# Run this before re-running the advisor or a demo: the advisor must start from the
# baseline, or it would treat its own earlier indexes as already existing.


def reset():
    conn = psycopg2.connect(host="localhost", port=5432, dbname="tpch",
                            user="postgres", password="postgres")
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' AND indexname LIKE 'advisor_idx_%' "
                "ORDER BY indexname")
    names = [name for (name,) in cur.fetchall()]
    for name in names:
        cur.execute(f"DROP INDEX {name}")
    conn.close()
    if names:
        print(f"Dropped {len(names)} advisor indexes: {', '.join(names)}")
    else:
        print("No advisor indexes found (already at baseline)")


if __name__ == "__main__":
    reset()
