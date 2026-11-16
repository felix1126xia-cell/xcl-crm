import time, pymysql

conf = dict(host="172.16.9.94", port=33061, user="xiachengliang",
            password="xcl_dba_1234", database="db_xcl", charset="utf8mb4",
            autocommit=True)

for i in range(3):
    t0 = time.time()
    c = pymysql.connect(**conf)
    t1 = time.time()
    cur = c.cursor()
    cur.execute("SELECT 1")
    cur.fetchall()
    t2 = time.time()
    print("第%d次: connect=%.3fs  ping=%.3fs  合计=%.3fs" % (i + 1, t1 - t0, t2 - t1, t2 - t0))
    c.close()
