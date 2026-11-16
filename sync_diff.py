# -*- coding: utf-8 -*-
"""对比桌面 Excel 与数据库 意向客户总表 的差异（只读，不写库）"""
import re
import sys
from datetime import datetime, date

import openpyxl
import pymysql

XLSX = r"D:\Users\chengliang.xia\Desktop\意向客户总表.xlsx"
DB_CONF = dict(host="172.16.9.94", port=33061, user="xiachengliang",
               password="xcl_dba_1234", database="db_xcl", charset="utf8mb4")

# (数据库列名, 类型) type: s=str, i=int, t=text
COLS = [
    ("客户名称", "s"), ("客户等级", "i"), ("部署方式", "s"), ("商机状态", "s"),
    ("销售跟进人", "s"), ("FAE跟进人", "s"), ("寄样", "s"), ("样机", "i"),
    ("首单", "i"), ("返单", "i"), ("潜在需求", "s"), ("客户培训阶段", "s"),
    ("转化失败原因", "s"), ("下一节点", "s"), ("节点时间", "s"), ("客户使用情况", "t"),
]
# 已改为跟进记录管理：不参与 Excel 同步，避免覆盖结构化数据
READONLY_FIELDS = {"客户使用情况"}
# Excel 表头（去换行/空格）-> 数据库列名
HDR_MAP = {
    "客户名称": "客户名称", "客户等级": "客户等级", "部署方式": "部署方式", "商机状态": "商机状态",
    "销售跟进人": "销售跟进人", "FAE跟进人": "FAE跟进人", "寄样": "寄样", "样机": "样机",
    "首单": "首单", "返单": "返单", "潜在需求": "潜在需求", "客户培训阶段": "客户培训阶段",
    "转化失败原因": "转化失败原因", "下一节点": "下一节点", "节点时间": "节点时间",
    "客户使用情况": "客户使用情况",
}


def norm(v, typ):
    """把 Excel/DB 值规范化到可比较形式"""
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if v == "":
            return None
    if typ == "i":
        if isinstance(v, (int, float)):
            return int(v)
        s = str(v).strip()
        if s == "":
            return None
        try:
            return int(float(s))
        except ValueError:
            return None
    if isinstance(v, (datetime, date)):
        # Excel 里的日期 -> 与库里字符串口径对齐（先原样保留，diff 时单独看）
        if isinstance(v, datetime):
            return v.strftime("%Y-%m-%d") if (v.hour == 0 and v.minute == 0) else v.strftime("%Y-%m-%d %H:%M")
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def load_excel():
    wb = openpyxl.load_workbook(XLSX, data_only=True)
    ws = wb.worksheets[0]
    header = [norm(c.value, "s") for c in ws[1]]
    header = [re.sub(r"\s+", "", h) if h else None for h in header]
    # 建立列索引
    idx = {}
    for i, h in enumerate(header):
        if h and h in HDR_MAP and HDR_MAP[h] not in idx:
            idx[HDR_MAP[h]] = i
    missing = [c for c, _ in COLS if c not in idx]
    if missing:
        print("!! Excel 缺少列:", missing)
    rows = []
    for r in range(2, ws.max_row + 1):
        vals = list(ws[r])
        rec = {}
        for col, typ in COLS:
            if col not in idx:
                rec[col] = None
                continue
            cell = vals[idx[col]] if idx[col] < len(vals) else None
            raw = cell.value if cell is not None else None
            rec[col] = norm(raw, typ)
        if not rec.get("客户名称"):
            continue
        rows.append(rec)
    return rows, header


def load_db():
    conn = pymysql.connect(**DB_CONF)
    cur = conn.cursor(pymysql.cursors.DictCursor)
    cur.execute("SELECT id, " + ", ".join(f"`{c}`" for c, _ in COLS) + " FROM 意向客户总表 ORDER BY id")
    data = cur.fetchall()
    conn.close()
    out = []
    for r in data:
        rec = {"_id": r["id"]}
        for col, typ in COLS:
            rec[col] = norm(r[col], typ)
        out.append(rec)
    return out


def main():
    xl, header = load_excel()
    db = load_db()
    xl_map = {}
    dup = []
    for r in xl:
        k = r["客户名称"]
        if k in xl_map:
            dup.append(k)
        xl_map[k] = r
    db_map = {r["客户名称"]: r for r in db}

    print(f"Excel 数据行: {len(xl)}  唯一客户: {len(xl_map)}  表头: {[h for h in header if h]}")
    print(f"数据库行数: {len(db)}")
    if dup:
        print(f"!! Excel 内重复客户名 {len(dup)} 个: {dup}")

    add = [k for k in xl_map if k not in db_map]
    dele = [k for k in db_map if k not in xl_map]
    common = [k for k in xl_map if k in db_map]

    changed = []
    for k in common:
        x, d = xl_map[k], db_map[k]
        diffs = {}
        for col, _ in COLS:
            if col == "客户名称" or col in READONLY_FIELDS:
                continue
            if x.get(col) != d.get(col):
                diffs[col] = (d.get(col), x.get(col))
        if diffs:
            changed.append((k, d["_id"], diffs))

    print(f"\n新增 {len(add)} 条:")
    for k in add:
        print("  +", k)
    print(f"\nExcel 中缺失(库中有) {len(dele)} 条:")
    for k in dele:
        print("  -", k, "id=", db_map[k]["_id"])
    print(f"\n字段有变更 {len(changed)} 条:")
    for k, i, diffs in changed:
        print(f"  ~ {k} (id={i})")
        for col, (o, n) in diffs.items():
            os_ = (str(o)[:60] + "…") if o and len(str(o)) > 60 else o
            ns_ = (str(n)[:60] + "…") if n and len(str(n)) > 60 else n
            print(f"      {col}: {os_!r} -> {ns_!r}")


if __name__ == "__main__":
    main()
