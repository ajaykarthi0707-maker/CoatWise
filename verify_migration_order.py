import subprocess
import re
from dotenv import dotenv_values
import pymysql

result = subprocess.check_output(
    ["python", "migration_order_check.py"],
    text=True
)

ordered = re.findall(r"^\d+\.\s+(.+)$", result, re.MULTILINE)

d = dotenv_values(".env")
conn = pymysql.connect(
    host=d["DB_HOST"],
    port=int(d["DB_PORT"]),
    user=d["DB_USER"],
    password=d["DB_PASSWORD"],
    database=d["DB_NAME"]
)

cur = conn.cursor()
cur.execute("SHOW TABLES")
all_tables = {row[0] for row in cur.fetchall()}
conn.close()

required = all_tables - {"login_attempts"}
ordered_set = set(ordered)

print("Tables required:", len(required))
print("Tables in migration order:", len(ordered_set))
print("Missing tables:", required - ordered_set)
print("Unexpected tables:", ordered_set - required)
print("Migration order complete:", required == ordered_set)
