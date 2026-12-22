from dotenv import dotenv_values
import pymysql

d = dotenv_values(".env")
c = pymysql.connect(
    host=d["DB_HOST"],
    port=int(d["DB_PORT"]),
    user=d["DB_USER"],
    password=d.get("DB_PASSWORD", ""),
    database=d["DB_NAME"]
)

cur = c.cursor()
cur.execute("""
    SELECT TABLE_NAME, REFERENCED_TABLE_NAME
    FROM information_schema.KEY_COLUMN_USAGE
    WHERE TABLE_SCHEMA = DATABASE()
      AND REFERENCED_TABLE_NAME IS NOT NULL
""")

edges = cur.fetchall()
tables = set()

for child, parent in edges:
    tables.add(child)
    tables.add(parent)

dependencies = {table: set() for table in tables}

for child, parent in edges:
    dependencies[child].add(parent)

order = []

while dependencies:
    ready = sorted(
        table for table, parents in dependencies.items()
        if not parents.intersection(dependencies)
    )

    if not ready:
        print("Circular dependencies detected:")
        for table, parents in dependencies.items():
            print(table, "->", sorted(parents))
        break

    for table in ready:
        order.append(table)
        del dependencies[table]

print("\nSuggested migration order:")
for i, table in enumerate(order, 1):
    print(f"{i}. {table}")

c.close()
