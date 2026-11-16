# -*- coding: utf-8 -*-
"""迁移第二步：批量写入跟进记录（DDL 已由 migrate_follows.py 完成）

- executemany 批量插入，避免逐条往返超时
- 一次性拉全表在内存拼装汇总文案，批量回写
"""
import re
from datetime import date

import pymysql

DB_CONF = dict(host="172.16.9.94", port=33061, user="xiachengliang",
               password="xcl_dba_1234", database="db_xcl", charset="utf8mb4")
TABLE = "意向客户总表"
LOG = "customer_follow_log"
PAT = re.compile(r"【\s*(\d{4})/(\d{1,2})/(\d{1,2})\s*】")


def parse(txt):
    txt = (txt or "").replace("\r\n", "\n").replace("\x0b", "\n")
    ms = list(PAT.finditer(txt))
    out = []
    for i, m in enumerate(ms):
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        end = ms[i + 1].start() if i + 1 < len(ms) else len(txt)
        body = txt[m.end():end].strip()
        out.append((d, body))
    return out


def main():
    conn = pymysql.connect(**DB_CONF, autocommit=False)
    cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) FROM `{LOG}`")
    if cur.fetchone()[0]:
        raise SystemExit("跟进表已有数据，终止以免重复")

    cur.execute(f"SELECT id, 客户使用情况 FROM `{TABLE}` ORDER BY id")
    rows = cur.fetchall()

    ins = []
    for cid, txt in rows:
        for d, body in parse(txt):
            ins.append((cid, d, body, f"{d} 09:00:00", f"{d} 09:00:00"))
    print(f"主表 {len(rows)} 行，待插入 {len(ins)} 条")

    cur.executemany(
        f"INSERT INTO `{LOG}` (customer_id, follow_date, content, recorder, created_at, updated_at) "
        f"VALUES (%s,%s,%s,NULL,%s,%s)", ins)
    print("批量插入完成")

    cur.execute(f"SELECT customer_id, follow_date, content FROM `{LOG}` "
                f"ORDER BY customer_id, follow_date DESC, id ASC")
    grouped = {}
    for cid, d, body in cur.fetchall():
        grouped.setdefault(cid, []).append((d, body))

    ups = []
    for cid in [r[0] for r in rows]:
        recs = grouped.get(cid, [])
        txt = "\n".join(f"【{d.year}/{d.month}/{d.day}】{b}" for d, b in recs) or None
        if recs:
            ups.append((txt, f"{min(r[0] for r in recs)} 09:00:00",
                        f"{max(r[0] for r in recs)} 09:00:00", cid))
        else:
            ups.append((txt, None, None, cid))
    cur.executemany(
        f"UPDATE `{TABLE}` SET `客户使用情况`=%s, created_at=%s, updated_at=%s WHERE id=%s", ups)
    print("回写汇总列:", cur.rowcount)

    conn.commit()
    cur.execute(f"SELECT COUNT(*) FROM `{LOG}`")
    print("跟进记录总数:", cur.fetchone()[0])
    cur.execute(f"SELECT COUNT(*) FROM `{TABLE}` WHERE created_at IS NOT NULL")
    print("已回填创建时间的客户:", cur.fetchone()[0])
    conn.close()


if __name__ == "__main__":
    main()
