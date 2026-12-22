import os
import pymysql

password = os.environ.get("TIDB_PASSWORD")

if not password:
    print("Password was not received.")
    exit()

try:
    connection = pymysql.connect(
        host="gateway01.ap-southeast-1.prod.aws.tidbcloud.com",
        port=4000,
        user="5vg2FXQsrDKhuAd.root",
        password=password,
        database="coatwise_demo",
        ssl_verify_cert=True,
        ssl_verify_identity=True,
        ssl_ca="certs/ca.pem",
        connect_timeout=15
    )

    print("CONNECTION SUCCESS!")
    print("Connected to CoatWise TiDB database.")

    connection.close()

except Exception as e:
    print("CONNECTION FAILED:")
    print(e)