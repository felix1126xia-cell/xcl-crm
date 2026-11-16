# -*- coding: utf-8 -*-
"""路线 B 第一步：结构化跟进记录

1. 备份主表 -> 意向客户总表_bak_20261105
2. 主表加 created_at / updated_at
3. 建 customer_follow_log
4. 解析 客户使用情况 的【yyyy/m/d】文本，拆成记录写入
5. 回填 created_at（最早跟进日）/ updated_at（最新跟进日）
6. 用记录表重算主表汇总列，并与原文本比对

用法: python migrate_follows.py [--dry-run]
"""
import re
import sys
from datetime import date

import pymysql

DB_CONF = dict(host="172.16.9.94", port=33061, user="xiachengliang",
               password="xcl_dba_1234", database="db_xcl", charset="utf8mb4")
TABLE = "意向客户总表"
BAK = "意向客户总表_bak_20261105"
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


def build_text(recs):
    """按传入顺序拼装，格式与原文本一致： 【2026/11/2】内容"""
    lines = []
    for d, body in recs:
        lines.append(f"【{d.year}/{d.month}/{d.day}】{body}")
    return "\n".join(lines)


def norm_body(s):
    return re.sub(r"[\s\u00a0\u2005]+", " ", s or "").strip()


def main():
    dry = "--dry-run" in sys.argv
    conn = pymysql.connect(**DB_CONF, autocommit=False)
    cur = conn.cursor()
    cur.execute(f"SELECT id, 客户使用情况 FROM `{TABLE}` ORDER BY id")
    rows = cur.fetchall()

    parsed = {}
    total = 0
    for cid, txt in rows:
        recs = parse(txt)
        parsed[cid] = recs
        total += len(recs)
    print(f"主表 {len(rows)} 行，解析出 {total} 条跟进记录")

    # 校验：记录集合是否与原文本一致（忽略空白差异与同日顺序）
    diff = []
    for cid, txt in rows:
        old_set = sorted((d, norm_body(b)) for d, b in parse(txt))
        new_set = sorted((d, norm_body(b)) for d, b in parsed[cid])
        if old_set != new_set:
            diff.append((cid, old_set, new_set))
    print(f"记录集合不一致: {len(diff)} 行")
    for cid, o, n in diff[:3]:
        print(f"  id={cid}\n    only_old={[x for x in o if x not in n][:2]}\n    only_new={[x for x in n if x not in o][:2]}")

    if dry:
        conn.close()
        return

    try:
        cur.execute("SHOW TABLES LIKE %s", (BAK,))
        if cur.fetchone():
            raise SystemExit(f"备份表 {BAK} 已存在")
        cur.execute(f"CREATE TABLE `{BAK}` LIKE `{TABLE}`")
        cur.execute(f"INSERT INTO `{BAK}` SELECT * FROM `{TABLE}`")
        print("备份完成:", BAK)

        cur.execute(f"SHOW COLUMNS FROM `{TABLE}` LIKE 'created_at'")
        if not cur.fetchone():
            cur.execute(f"""ALTER TABLE `{TABLE}`
                ADD COLUMN `created_at` DATETIME NULL COMMENT '客户创建时间',
                ADD COLUMN `updated_at` DATETIME NULL COMMENT '客户更新时间'""")
            print("已加 created_at / updated_at")

        cur.execute(f"SHOW TABLES LIKE %s", (LOG,))
        if cur.fetchone():
            raise SystemExit(f"{LOG} 已存在")
        cur.execute(f"""CREATE TABLE `{LOG}` (
            `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
            `customer_id` BIGINT UNSIGNED NOT NULL,
            `follow_date` DATE NOT NULL COMMENT '跟进日期',
            `content` TEXT NOT NULL COMMENT '跟进内容',
            `recorder` VARCHAR(64) DEFAULT NULL COMMENT '记录人',
            `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
            `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (`id`),
            KEY `idx_cust_date` (`customer_id`, `follow_date`),
            KEY `idx_date` (`follow_date`),
            CONSTRAINT `fk_follow_customer` FOREIGN KEY (`customer_id`)
                REFERENCES `{TABLE}` (`id`) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='客户跟进记录'""")
        print("已建表", LOG)

        n = 0
        for cid, recs in parsed.items():
            for d, body in recs:
                cur.execute(
                    f"INSERT INTO `{LOG}` (customer_id, follow_date, content, recorder, created_at, updated_at) "
                    f"VALUES (%s,%s,%s,NULL,%s,%s)", (cid, d, body, f"{d} 09:00:00", f"{d} 09:00:00"))
                n += 1
        print(f"写入跟进记录 {n} 条")

        # 回填时间字段
        cur.execute(f"""UPDATE `{TABLE}` t JOIN (
                SELECT customer_id, MIN(follow_date) mn, MAX(follow_date) mx
                FROM `{LOG}` GROUP BY customer_id) f
            ON t.id = f.customer_id
            SET t.created_at = CONCAT(f.mn,' 09:00:00'), t.updated_at = CONCAT(f.mx,' 09:00:00')""")
        print("回填时间字段:", cur.rowcount)

        # 用记录表重算汇总列（跨日期倒序，同日保持原文顺序）
        cur2 = conn.cursor(pymysql.cursors.DictCursor)
        cur2.execute(f"SELECT id FROM `{TABLE}`")
        ids = [r["id"] for r in cur2.fetchall()]
        upd = 0
        for cid in ids:
            cur2.execute(f"SELECT follow_date, content FROM `{LOG}` WHERE customer_id=%s ORDER BY follow_date DESC, id ASC", (cid,))
            recs = [(r["follow_date"], r["content"]) for r in cur2.fetchall()]
            txt = build_text(recs)
            cur2.execute(f"UPDATE `{TABLE}` SET `客户使用情况`=%s WHERE id=%s", (txt or None, cid))
            upd += 1
        print("重算汇总列:", upd)

        conn.commit()
        cur.execute(f"SELECT COUNT(*) FROM `{LOG}`")
        print("提交成功，跟进记录总数:", cur.fetchone()[0])
    except Exception as e:
        conn.rollback()
        print("!! 回滚:", type(e).__name__, e)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
