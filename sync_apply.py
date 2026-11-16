# -*- coding: utf-8 -*-
"""把桌面 Excel 全量同步到 db_xcl.意向客户总表（备份 -> 事务内 增/改/删）

用法:
    python sync_apply.py --dry-run    # 只打印将要执行的动作
    python sync_apply.py             # 实际执行
"""
import re
import sys
from datetime import datetime, date, timedelta

import openpyxl
import pymysql

XLSX = r"D:\Users\chengliang.xia\Desktop\意向客户总表.xlsx"
DB_CONF = dict(host="172.16.9.94", port=33061, user="xiachengliang",
               password="xcl_dba_1234", database="db_xcl", charset="utf8mb4")
TABLE = "意向客户总表"
# 已改为跟进记录管理：不参与 Excel 同步，避免覆盖结构化数据
READONLY_FIELDS = {"客户使用情况"}
BAK = "意向客户总表_bak_20261104"

COLS = [
    ("客户名称", "s"), ("客户等级", "i"), ("部署方式", "s"), ("商机状态", "s"),
    ("销售跟进人", "s"), ("FAE跟进人", "s"), ("寄样", "s"), ("样机", "i"),
    ("首单", "i"), ("返单", "i"), ("潜在需求", "s"), ("客户培训阶段", "s"),
    ("转化失败原因", "s"), ("下一节点", "s"), ("节点时间", "s"), ("客户使用情况", "t"),
]
HDR_MAP = {c: c for c, _ in COLS}


def serial_to_date(n):
    """Excel 日期序列号 -> YYYY-MM-DD"""
    return (date(1899, 12, 30) + timedelta(days=int(n))).strftime("%Y-%m-%d")


def norm(v, typ, col=None):
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if v == "":
            return None
    if typ == "i":
        if isinstance(v, (int, float)):
            return int(v)
        try:
            return int(float(str(v).strip()))
        except ValueError:
            return None
    if isinstance(v, (datetime, date)):
        if isinstance(v, datetime):
            return v.strftime("%Y-%m-%d") if (v.hour == 0 and v.minute == 0) else v.strftime("%Y-%m-%d %H:%M")
        return v.strftime("%Y-%m-%d")
    # 节点时间列里的裸数字是 Excel 日期序列号
    if col == "节点时间" and isinstance(v, (int, float)) and 40000 <= float(v) <= 60000:
        return serial_to_date(v)
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def load_excel():
    wb = openpyxl.load_workbook(XLSX, data_only=True)
    ws = wb.worksheets[0]
    header = [re.sub(r"\s+", "", str(c.value)) if c.value else None for c in ws[1]]
    idx = {}
    for i, h in enumerate(header):
        if h and h in HDR_MAP and h not in idx:
            idx[h] = i
    missing = [c for c, _ in COLS if c not in idx]
    if missing:
        raise SystemExit(f"Excel 缺少列: {missing}")
    rows = []
    for r in range(2, ws.max_row + 1):
        cells = ws[r]
        rec = {"_row": r}
        for col, typ in COLS:
            i = idx[col]
            raw = cells[i].value if i < len(cells) else None
            rec[col] = norm(raw, typ, col)
        if rec.get("客户名称"):
            rows.append(rec)
    return rows


def main():
    dry = "--dry-run" in sys.argv
    xl = load_excel()
    xl_map = {}
    for r in xl:
        k = r["客户名称"]
        if k in xl_map:
            raise SystemExit(f"Excel 内客户名重复: {k}")
        xl_map[k] = r

    conn = pymysql.connect(**DB_CONF, autocommit=False)
    cur = conn.cursor(pymysql.cursors.DictCursor)
    cur.execute(f"SELECT id, " + ", ".join(f"`{c}`" for c, _ in COLS) + f" FROM {TABLE} ORDER BY id")
    db = cur.fetchall()
    db_map = {}
    for r in db:
        rec = {"_id": r["id"]}
        for col, typ in COLS:
            rec[col] = norm(r[col], typ, col)
        db_map[rec["客户名称"]] = rec

    adds = [xl_map[k] for k in xl_map if k not in db_map]
    dels = [db_map[k] for k in db_map if k not in xl_map]
    mods = []
    for k in xl_map:
        if k not in db_map:
            continue
        x, d = xl_map[k], db_map[k]
        diffs = {c: (d.get(c), x.get(c)) for c, _ in COLS
                 if c != "客户名称" and c not in READONLY_FIELDS and x.get(c) != d.get(c)}
        if diffs:
            mods.append((x, d, diffs))

    print(f"Excel {len(xl)} 行 / 库 {len(db)} 行 => 新增 {len(adds)} / 更新 {len(mods)} / 删除 {len(dels)}")

    if dry:
        for x in adds:
            print("  +", x["_row"], x["客户名称"])
        for x, d, diffs in mods:
            print("  ~", d["_id"], x["客户名称"], list(diffs))
        for d in dels:
            print("  -", d["_id"], d["客户名称"])
        conn.close()
        return

    try:
        # 1. 备份
        cur.execute("SHOW TABLES LIKE %s", (BAK,))
        if cur.fetchone():
            raise SystemExit(f"备份表 {BAK} 已存在，为避免覆盖请先确认")
        cur.execute(f"CREATE TABLE `{BAK}` LIKE `{TABLE}`")
        cur.execute(f"INSERT INTO `{BAK}` SELECT * FROM `{TABLE}`")
        cur.execute(f"SELECT COUNT(*) c FROM `{BAK}`")
        print("备份完成:", BAK, cur.fetchone()["c"], "行")

        # 2. 更新
        upd_cnt = 0
        for x, d, diffs in mods:
            sets = ", ".join(f"`{c}`=%s" for c in diffs)
            vals = [x[c] for c in diffs] + [d["_id"]]
            cur.execute(f"UPDATE `{TABLE}` SET {sets} WHERE id=%s", vals)
            upd_cnt += cur.rowcount
        print(f"更新 {upd_cnt} 行")

        # 3. 新增
        colnames = [c for c, _ in COLS if c not in READONLY_FIELDS]
        ph = ", ".join(["%s"] * len(colnames))
        collist = ", ".join(f"`{c}`" for c in colnames)
        add_cnt = 0
        for x in adds:
            cur.execute(f"INSERT INTO `{TABLE}` ({collist}) VALUES ({ph})", [x[c] for c in colnames])
            add_cnt += 1
        print(f"新增 {add_cnt} 行")

        # 4. 删除（Excel 中已不存在）
        del_cnt = 0
        for d in dels:
            cur.execute(f"DELETE FROM `{TABLE}` WHERE id=%s", (d["_id"],))
            del_cnt += cur.rowcount
            print("  已删除:", d["_id"], d["客户名称"])
        print(f"删除 {del_cnt} 行")

        conn.commit()
        cur.execute(f"SELECT COUNT(*) c FROM `{TABLE}`")
        print("提交成功，当前行数:", cur.fetchone()["c"])
    except Exception as e:
        conn.rollback()
        print("!! 回滚:", type(e).__name__, e)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
