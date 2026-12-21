from dotenv import dotenv_values
import pymysql

def connect(file, ssl=None):
    d = dotenv_values(file)
    return pymysql.connect(
        host=d["DB_HOST"],
        port=int(d["DB_PORT"]),
        user=d["DB_USER"],
        password=d.get("DB_PASSWORD", ""),
        database=d["DB_NAME"],
        ssl=ssl
    )

a = connect(".env")
t = dotenv_values(".env.tidb")
b = connect(".env.tidb", {"ca": t["DB_SSL_CA"]})

def counts(conn):
    cur = conn.cursor()
    cur.execute("SHOW TABLES")
    tables = [r[0] for r in cur.fetchall()]
    result = {}
    for table in tables:
        cur.execute(f"SELECT COUNT(*) FROM `{table}`")
        result[table] = cur.fetchone()[0]
    return result

source = counts(a)
destination = counts(b)

print("TABLE                    MYSQL       TIDB")
print("-" * 45)

for table in sorted(source):
    if source[table] or destination[table]:
        print(f"{table:<25} {source[table]:<11} {destination[table]}")

print("-" * 45)
print("Total MySQL records:", sum(source.values()))
print("Total TiDB records:", sum(destination.values()))

a.close()
b.close()
