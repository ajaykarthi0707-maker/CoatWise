from dotenv import dotenv_values
import pymysql

def connect(file, ssl=None):
    d = dotenv_values(file)
    return pymysql.connect(
        host=d["DB_HOST"],
        port=int(d["DB_PORT"]),
        user=d["DB_USER"],
        password=d["DB_PASSWORD"],
        database=d["DB_NAME"],
        ssl=ssl
    )

mysql = connect(".env")
d = dotenv_values(".env.tidb")
tidb = connect(".env.tidb", {"ca": d["DB_SSL_CA"]})

query = """
SELECT COLUMN_NAME, COLUMN_TYPE, EXTRA, GENERATION_EXPRESSION
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE()
AND TABLE_NAME = 'quality_parameters'
AND COLUMN_NAME = 'product_key'
"""

for name, conn in [("MySQL", mysql), ("TiDB", tidb)]:
    cur = conn.cursor()
    cur.execute(query)
    print("\n" + name + ":")
    for row in cur.fetchall():
        print(row)

mysql.close()
tidb.close()
