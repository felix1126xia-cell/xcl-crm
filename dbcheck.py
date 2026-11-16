# -*- coding: utf-8 -*-
import pymysql

c = pymysql.connect(host="172.16.9.94", port=33061, user="xiachengliang",
                    password="xcl_dba_1234", database="db_xcl", charset="utf8mb4")
cur = c.cursor()
cur.execute("SHOW GLOBAL STATUS LIKE 'Aborted_connects'")
print("Aborted_connects(累计被拒/失败的连接):", cur.fetchone()[1])
cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
print("当前连接数:", cur.fetchone()[1])
cur.execute("SHOW GLOBAL VARIABLES LIKE 'max_connections'")
print("max_connections:", cur.fetchone()[1])
cur.execute("SHOW GLOBAL VARIABLES LIKE 'max_connect_errors'")
print("max_connect_errors(超限则拉黑主机):", cur.fetchone()[1])
cur.execute("SHOW VARIABLES LIKE 'wait_timeout'")
print("wait_timeout(空闲断开秒数):", cur.fetchone()[1])
c.close()
