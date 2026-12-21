from dotenv import dotenv_values
import pymysql
import sys

ORDER = [
    "users",
    "activity_log",
    "notifications",
    "operating_expense_entries",
    "operating_expenses",
    "orders",
    "products",
    "raw_materials",
    "support_tickets",
    "dispatches",
    "formulations",
    "order_items",
    "order_status_history",
    "payments",
    "product_reviews",
    "quality_parameters",
    "receivables",
    "support_messages",
    "dispatch_items",
    "formulation_items",
    "production_batches",
    "receivable_payments",
    "return_requests",
    "review_reports",
    "finished_goods_inventory",
    "packaging_runs",
    "production_consumption",
    "production_costs",
    "production_events",
    "production_expenses",
    "quality_tests",
    "refunds",
    "return_request_events",
    "digital_product_passports",
    "distributor_stock",
    "inventory_transactions",
    "packaging_run_items",
    "quality_test_results",
    "refund_events",
    "distributor_stock_movements",
    "order_allocations",
]

EXPECTED_SOURCE_TOTAL = 731


def connect(env_file, use_ssl=False):
    d = dotenv_values(env_file)

    options = {
        "host": d["DB_HOST"],
        "port": int(d["DB_PORT"]),
        "user": d["DB_USER"],
        "password": d["DB_PASSWORD"],
        "database": d["DB_NAME"],
        "charset": "utf8mb4",
        "autocommit": False,
    }

    if use_ssl:
        options["ssl"] = {"ca": d["DB_SSL_CA"]}

    return pymysql.connect(**options)


def get_tables(conn):
    cur = conn.cursor()
    cur.execute("SHOW TABLES")
    return {row[0] for row in cur.fetchall()}


def get_columns(conn, table):
    cur = conn.cursor()
    cur.execute(f"SELECT * FROM `{table}` LIMIT 0")
    return [item[0] for item in cur.description]


def count_rows(conn, table):
    cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) FROM `{table}`")
    return cur.fetchone()[0]


def main():
    source = connect(".env")
    target = connect(".env.tidb", use_ssl=True)

    try:
        print("Checking source and destination...")

        source_tables = get_tables(source)
        target_tables = get_tables(target)

        expected_tables = set(ORDER) | {"login_attempts"}

        if source_tables != expected_tables:
            raise RuntimeError("Original MySQL table list has changed.")

        if target_tables != expected_tables:
            raise RuntimeError("TiDB table list does not match.")

        if len(ORDER) != len(set(ORDER)):
            raise RuntimeError("Duplicate table in migration order.")

        for table in ORDER:
            if count_rows(target, table) != 0:
                raise RuntimeError(
                    f"STOP: TiDB table {table} is not empty."
                )

            if get_columns(source, table) != get_columns(target, table):
                raise RuntimeError(
                    f"STOP: Column mismatch in {table}."
                )

        source_total = sum(
            count_rows(source, table) for table in ORDER
        )

        if source_total != EXPECTED_SOURCE_TOTAL:
            raise RuntimeError(
                f"Expected {EXPECTED_SOURCE_TOTAL} source records, "
                f"but found {source_total}."
            )

        if count_rows(source, "login_attempts") != 0:
            raise RuntimeError(
                "Original login_attempts is no longer empty."
            )

        preserved_login_attempts = count_rows(
            target, "login_attempts"
        )

        print("Pre-migration checks passed.")
        print("Original records:", source_total)
        print("Tables to migrate:", len(ORDER))
        print(
            "Existing TiDB login_attempts:",
            preserved_login_attempts
        )

        print("\nStarting migration...")

        target.begin()
        migrated_total = 0

        for index, table in enumerate(ORDER, start=1):
            src_cur = source.cursor()
            dst_cur = target.cursor()

            src_cur.execute(f"SELECT * FROM `{table}`")
            rows = src_cur.fetchall()

            src_columns = [item[0] for item in src_cur.description]

            dst_cur.execute(f"SHOW COLUMNS FROM `{table}`")
            generated_columns = {
                row[0]
                for row in dst_cur.fetchall()
                if "GENERATED" in str(row[5]).upper()
                and "DEFAULT_GENERATED" not in str(row[5]).upper()
            }

            columns = [
                column for column in src_columns
                if column not in generated_columns
            ]
            column_indexes = [
                index for index, column in enumerate(src_columns)
                if column in columns
            ]

            rows = [
                tuple(row[index] for index in column_indexes)
                for row in rows
            ]

            if rows:
                column_sql = ", ".join(
                    f"`{column}`" for column in columns
                )
                placeholders = ", ".join(
                    ["%s"] * len(columns)
                )

                query = (
                    f"INSERT INTO `{table}` "
                    f"({column_sql}) VALUES ({placeholders})"
                )

                dst_cur.executemany(query, rows)

            expected = len(rows)
            actual = count_rows(target, table)

            if actual != expected:
                raise RuntimeError(
                    f"Verification failed for {table}: "
                    f"expected {expected}, found {actual}"
                )

            migrated_total += expected

            print(
                f"{index}/41  {table}: "
                f"{expected} records transferred"
            )

            src_cur.close()
            dst_cur.close()

        if migrated_total != EXPECTED_SOURCE_TOTAL:
            raise RuntimeError("Total migrated record count mismatch.")

        if count_rows(target, "login_attempts") != preserved_login_attempts:
            raise RuntimeError(
                "Existing login_attempts count changed."
            )

        target.commit()

        print("\nMIGRATION COMPLETED SUCCESSFULLY")
        print("Tables migrated:", len(ORDER))
        print("Records migrated:", migrated_total)
        print(
            "Preserved login_attempts:",
            preserved_login_attempts
        )

    except Exception as error:
        target.rollback()
        print("\nMIGRATION FAILED")
        print("Error:", error)
        print("TiDB transaction rollback requested.")
        sys.exit(1)

    finally:
        source.close()
        target.close()


if __name__ == "__main__":
    main()