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

def indexes(conn):
    cur = conn.cursor()
    cur.execute("""
        SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE,
               SEQ_IN_INDEX, COLUMN_NAME
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
        ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
    """)
    return {
    (
        str(row[0]),
        str(row[1]),
        int(row[2]),
        int(row[3]),
        str(row[4]) if row[4] is not None else None
    )
    for row in cur.fetchall()
}

x = indexes(a)
y = indexes(b)

print("MySQL index entries:", len(x))
print("TiDB index entries:", len(y))
print("Matching:", x == y)

if x != y:
    print("Only in MySQL:", x-y)
    print("Only in TiDB:", y-x)

a.close()
b.close()
