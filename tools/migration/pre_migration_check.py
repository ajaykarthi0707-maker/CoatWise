from dotenv import dotenv_values
import pymysql

d = dotenv_values(".env.tidb")

conn = pymysql.connect(
    host=d["DB_HOST"],
    port=int(d["DB_PORT"]),
    user=d["DB_USER"],
    password=d["DB_PASSWORD"],
    database=d["DB_NAME"],
    ssl={"ca": d["DB_SSL_CA"]}
)

cur = conn.cursor()
cur.execute("SHOW TABLES")
tables = [row[0] for row in cur.fetchall()]

print("Checking TiDB destination tables...")
print("-" * 45)

total = 0
non_empty = []

for table in sorted(tables):
    if table == "login_attempts":
        continue

    cur.execute(f"SELECT COUNT(*) FROM `{table}`")
    count = cur.fetchone()[0]
    total += count

    if count > 0:
        non_empty.append((table, count))

print("Tables checked:", len(tables) - 1)
print("Total existing records:", total)
print("Non-empty tables:", non_empty)

cur.execute("SELECT COUNT(*) FROM login_attempts")
print("Preserved login_attempts records:", cur.fetchone()[0])

if total == 0:
    print("\nRESULT: SAFE TO PREPARE MIGRATION")
else:
    print("\nRESULT: STOP - DESTINATION CONTAINS DATA")

conn.close()
