"""Open the DuckDB UI for this project's database, read-only."""

from pathlib import Path

import duckdb

DATABASE = Path(__file__).parent / "fantasy.duckdb"


def main():
    if not DATABASE.exists():
        raise SystemExit(f"Error: {DATABASE.name} not found. Run load_data.py first.")

    path = str(DATABASE).replace("'", "''")
    with duckdb.connect(":memory:") as connection:
        connection.execute(f"ATTACH '{path}' AS fantasy (READ_ONLY)")
        print(connection.execute("CALL start_ui()").fetchone()[0])
        input("Press Enter to stop the UI.")


if __name__ == "__main__":
    main()
