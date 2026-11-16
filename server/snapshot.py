#!/usr/bin/env python3
"""意向客户总表 MySQL 快照脚本：daily / weekly，幂等（INSERT IGNORE）。"""
import sys
from datetime import date
import pymysql

DB = dict(host="172.16.9.94", port=33061, user="xiachengliang",
          password="xcl_dba_1234", database="db_xcl", charset="utf8mb4",
          init_command="SET time_zone = '+08:00'")

COLS = ["客户名称", "客户等级", "部署方式", "商机状态", "销售跟进人", "FAE跟进人",
        "寄样", "样机", "首单", "返单", "潜在需求",
        "客户培训阶段", "转化失败原因", "下一节点", "节点时间", "客户使用情况"]


def take_snapshot(snapshot_type: str):
    assert snapshot_type in ("daily", "weekly")
    conn = pymysql.connect(**DB, autocommit=True)
    cur = conn.cursor()
    today = date.today().isoformat()
    col_list = ",".join(f"`{c}`" for c in COLS)
    cur.execute(
        f"""INSERT IGNORE INTO `意向客户总表_快照`
            (snapshot_type, snapshot_date, customer_id, {col_list})
            SELECT %s, %s, id, {col_list} FROM `意向客户总表`""",
        (snapshot_type, today))
    inserted = cur.rowcount
    cur.execute("SELECT COUNT(*) FROM `意向客户总表`")
    total = cur.fetchone()[0]
    cur.execute(
        """SELECT snapshot_date, COUNT(*) FROM `意向客户总表_快照`
           WHERE snapshot_type=%s GROUP BY 1 ORDER BY 1 DESC LIMIT 3""",
        (snapshot_type,))
    recent = cur.fetchall()
    conn.close()
    return dict(type=snapshot_type, date=today, inserted=inserted, total=total, recent=recent)


if __name__ == "__main__":
    t = sys.argv[1] if len(sys.argv) > 1 else "daily"
    r = take_snapshot(t)
    print(f"{r['type']} 快照 {r['date']}: 本次写入 {r['inserted']} 行，主表共 {r['total']} 行")
    for d, n in r["recent"]:
        print(f"  - {d}: {n} 行")
