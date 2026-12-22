from dotenv import dotenv_values
import pymysql

t = dotenv_values(".env.tidb")

c = pymysql.connect(
    host=t["DB_HOST"],
    port=int(t["DB_PORT"]),
    user=t["DB_USER"],
    password=t["DB_PASSWORD"],
    database=t["DB_NAME"],
    ssl={"ca": t["DB_SSL_CA"]}
)

cur = c.cursor()
cur.execute("SHOW TABLES")
tables = [r[0] for r in cur.fetchall()]

print("Checking TiDB destination...")
for table in tables:
    cur.execute(f"SELECT COUNT(*) FROM `{table}`")
    count = cur.fetchone()[0]
    if count:
        print(f"{table}: {count} records")

print("Destination check completed.")
c.close()
