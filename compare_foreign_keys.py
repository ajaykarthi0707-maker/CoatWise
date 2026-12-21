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

def foreign_keys(conn):
    cur = conn.cursor()
    cur.execute("""
        SELECT TABLE_NAME, COLUMN_NAME,
               REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = DATABASE()
          AND REFERENCED_TABLE_NAME IS NOT NULL
        ORDER BY TABLE_NAME, COLUMN_NAME
    """)
    return cur.fetchall()

x = foreign_keys(a)
y = foreign_keys(b)

print("MySQL foreign keys:", len(x))
print("TiDB foreign keys:", len(y))
print("Matching:", set(x) == set(y))

if set(x) != set(y):
    print("Only in MySQL:", set(x) - set(y))
    print("Only in TiDB:", set(y) - set(x))

a.close()
b.close()
