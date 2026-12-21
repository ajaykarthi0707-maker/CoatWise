import json
from datetime import date, datetime
from decimal import Decimal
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
cur.execute("SHOW CREATE TABLE login_attempts")
schema = cur.fetchone()[1]

cur.execute("SELECT * FROM login_attempts")
columns = [desc[0] for desc in cur.description]
rows = cur.fetchall()

backup = {
    "table": "login_attempts",
    "schema": schema,
    "columns": columns,
    "records": rows
}

def convert(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    raise TypeError(str(type(value)))

with open("tidb_login_attempts_backup.json", "w", encoding="utf-8") as f:
    json.dump(backup, f, indent=4, default=convert)

print("Backup created successfully.")
print("Records backed up:", len(rows))
print("File: tidb_login_attempts_backup.json")

conn.close()
