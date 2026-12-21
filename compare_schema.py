from dotenv import dotenv_values
import pymysql

d = dotenv_values(".env")
t = dotenv_values(".env.tidb")

def connect(cfg, ssl=None):
    return pymysql.connect(
        host=cfg["DB_HOST"],
        port=int(cfg["DB_PORT"]),
        user=cfg["DB_USER"],
        password=cfg.get("DB_PASSWORD", ""),
        database=cfg["DB_NAME"],
        ssl=ssl
    )

a = connect(d)
b = connect(t, {"ca": t["DB_SSL_CA"]})

def get_columns(conn):
    cur = conn.cursor()
    cur.execute("""
        SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
        ORDER BY TABLE_NAME, ORDINAL_POSITION
    """)
    return {(r[0], r[1]): r[2] for r in cur.fetchall()}

x = get_columns(a)
y = get_columns(b)

print("Original columns:", len(x))
print("TiDB columns:", len(y))

differences = []
for key in sorted(set(x) | set(y)):
    if x.get(key) != y.get(key):
        differences.append((key, x.get(key), y.get(key)))

print("Column differences:", len(differences))
for item in differences:
    print(item)

a.close()
b.close()
