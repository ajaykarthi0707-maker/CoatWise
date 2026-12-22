from dotenv import dotenv_values
import pymysql

d = dotenv_values(".env.tidb")

c = pymysql.connect(
    host=d["DB_HOST"],
    port=int(d["DB_PORT"]),
    user=d["DB_USER"],
    password=d["DB_PASSWORD"],
    database=d["DB_NAME"],
    ssl={"ca": d["DB_SSL_CA"]}
)

cur = c.cursor()
cur.execute("""
    SELECT TABLE_NAME, COLUMN_NAME, EXTRA
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND EXTRA LIKE '%GENERATED%'
    ORDER BY TABLE_NAME, ORDINAL_POSITION
""")

print("Generated columns in TiDB:")
for row in cur.fetchall():
    print(row)

c.close()
