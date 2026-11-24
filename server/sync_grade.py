# -*- coding: utf-8 -*-
"""
客户等级 / 潜在需求数量 定时同步
源：db_dshuai.沟通记录（公司名 → 客户等级 / 需求数量）
目标：db_xcl.意向客户总表（客户等级 / 潜在需求）

规则：
- 源表同一公司多行时：等级取最高（S>A>B>C），需求数量求和（沿用 2026-11 Excel 回填规则）
- 匹配：全角/半角括号+空白归一后精确匹配；CRM 名称含换行别名时逐个别名匹配；
        再 difflib 模糊匹配（cutoff 0.85）
- 只更新有变化的行，变更写入 customer_change_log（操作人=定时同步/手动同步）
- 源表有但 CRM 没有的公司：跳过并在报告里列出；CRM 有但源表没有的：保持不动

用法：
    python sync_grade.py            # 实际同步
    python sync_grade.py --dry-run  # 只看报告不写库
"""
import re
import sys
import unicodedata
from difflib import SequenceMatcher

import pymysql

SRC_CONF = dict(host="172.16.9.94", port=33061, user="dshuai",
                password="dshuai_dba_1234", database="db_dshuai",
                charset="utf8mb4", connect_timeout=5,
                init_command="SET time_zone = '+08:00'")
DST_CONF = dict(host="172.16.9.94", port=33061, user="xiachengliang",
                password="xcl_dba_1234", database="db_xcl",
                charset="utf8mb4", connect_timeout=5,
                init_command="SET time_zone = '+08:00'")

GRADE_RANK = {"S": 4, "A": 3, "B": 2, "C": 1}


def norm(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = re.sub(r"\s+", "", s)
    return s.replace("（", "(").replace("）", ")").upper()


def parse_demand(v):
    """需求数量文本 → int 或 None"""
    if v is None:
        return None
    m = re.search(r"\d+", str(v).replace(",", ""))
    return int(m.group()) if m else None


def load_source():
    conn = pymysql.connect(**SRC_CONF)
    cur = conn.cursor()
    cur.execute("SELECT 公司名, 客户等级, 需求数量 FROM 沟通记录")
    rows = cur.fetchall()
    conn.close()

    agg = {}  # norm_key -> {"name":原始名, "grades":[], "demands":[int]}
    for name, grade, demand in rows:
        k = norm(name)
        if not k:
            continue
        a = agg.setdefault(k, {"name": name, "grades": [], "demands": []})
        if grade and str(grade).strip().upper() in GRADE_RANK:
            a["grades"].append(str(grade).strip().upper())
        d = parse_demand(demand)
        if d is not None:
            a["demands"].append(d)
    out = {}
    for k, a in agg.items():
        grade = max(a["grades"], key=lambda g: GRADE_RANK[g]) if a["grades"] else None
        demand = sum(a["demands"]) if a["demands"] else None
        out[k] = {"name": a["name"], "grade": grade, "demand": demand}
    return out


def load_target():
    conn = pymysql.connect(**DST_CONF)
    cur = conn.cursor()
    cur.execute("SELECT id, 客户名称, 客户等级, 潜在需求 FROM 意向客户总表")
    rows = cur.fetchall()
    conn.close()
    return rows


def build_match(src, tgt_rows):
    """返回 {src_key: (cid, cname, match_type)}，以及未命中列表"""
    exact = {}
    alias = {}  # CRM 名称按换行拆别名（如"重庆翰骅…（川仪…"）
    for cid, name, _, _ in tgt_rows:
        if not name:
            continue
        exact.setdefault(norm(name), (cid, name))
        for part in re.split(r"[\n/]", str(name)):
            p = norm(part)
            if p:
                alias.setdefault(p, (cid, name))
            # 去掉括号片段后再留一个别名：杰克科技股份有限公司(临海市) → 杰克科技股份有限公司
            bare = re.sub(r"\([^)]*\)", "", p)
            if bare and bare != p:
                alias.setdefault(bare, (cid, name))

    matched, unmatched = {}, []
    for k, info in src.items():
        if k in exact:
            matched[k] = (*exact[k], "精确")
            continue
        if k in alias:
            matched[k] = (*alias[k], "别名")
            continue
        # 模糊：difflib
        best, best_ratio = None, 0.0
        for kk, v in exact.items():
            r = SequenceMatcher(None, k, kk).ratio()
            if r > best_ratio:
                best, best_ratio = v, r
        if best and best_ratio >= 0.85:
            matched[k] = (*best, f"模糊{best_ratio:.2f}")
        else:
            unmatched.append(info["name"])
    return matched, unmatched


def run_sync(dry_run=False, operator_label="定时同步"):
    """执行一次同步，返回报告 dict（不打印）。dry_run=True 只比对不写库。
    变更写入 customer_change_log（operator=operator_label，用于追溯）。"""
    src = load_source()
    tgt = load_target()
    matched, unmatched = build_match(src, tgt)

    conn = pymysql.connect(**DST_CONF, autocommit=False)
    cur = conn.cursor()
    updated, same, no_src = [], 0, 0
    tgt_keys = set()
    for cid, name, cur_grade, cur_demand in tgt:
        if not name:
            continue
        k = norm(name)
        # 与源表对齐（同一归一规则下 CRM 名称可能带别名，逐一尝试）
        hit = None
        for sk, mv in matched.items():
            if mv[0] == cid:
                hit = (sk, mv)
                break
        if hit is None:
            # 反查：CRM 名是否命中过（含别名/模糊）
            hit = next(((sk, mv) for sk, mv in matched.items()
                        if mv[1] == name), None)
        tgt_keys.add(k)
        if hit is None:
            no_src += 1
            continue
        sk, (cid2, cname, mtype) = hit
        info = src[sk]
        new_grade, new_demand = info["grade"], info["demand"]
        old_demand = int(cur_demand) if cur_demand not in (None, "") else None
        if cur_grade == new_grade and old_demand == new_demand:
            same += 1
            continue
        if not dry_run:
            cur.execute("UPDATE 意向客户总表 SET 客户等级=%s, 潜在需求=%s, "
                        "updated_at=updated_at WHERE id=%s",
                        (new_grade, new_demand, cid))
            if str(cur_grade or "") != str(new_grade or ""):
                cur.execute("""INSERT INTO customer_change_log
                    (changed_at, customer_id, customer_name, operation, field_name,
                     old_value, new_value, operator, note)
                    VALUES (NOW(), %s, %s, '修改', '客户等级', %s, %s, %s, %s)""",
                    (cid, cname, cur_grade, new_grade, operator_label,
                     f"来源 db_dshuai.沟通记录（{mtype}）"))
            if str(old_demand if old_demand is not None else "") != str(new_demand if new_demand is not None else ""):
                cur.execute("""INSERT INTO customer_change_log
                    (changed_at, customer_id, customer_name, operation, field_name,
                     old_value, new_value, operator, note)
                    VALUES (NOW(), %s, %s, '修改', '潜在需求', %s, %s, %s, %s)""",
                    (cid, cname, old_demand, new_demand, operator_label,
                     f"来源 db_dshuai.沟通记录（{mtype}）"))
        updated.append({"cid": cid, "name": cname, "match": mtype,
                        "grade": f"{cur_grade}→{new_grade}",
                        "demand": f"{old_demand}→{new_demand}"})
    if not dry_run:
        conn.commit()
    conn.close()

    return {
        "src_count": len(src),
        "matched": len(matched),
        "exact_alias": sum(1 for v in matched.values() if not v[2].startswith("模糊")),
        "fuzzy": sum(1 for v in matched.values() if v[2].startswith("模糊")),
        "updated_count": len(updated),
        "same": same,
        "no_src": no_src,
        "updated": updated,
        "unmatched": unmatched,
        "dry_run": dry_run,
    }


def main():
    DRY_RUN = "--dry-run" in sys.argv
    r = run_sync(dry_run=DRY_RUN)
    print(f"[同步报告] 源表公司 {r['src_count']} | 匹配 {r['matched']} "
          f"(精确/别名 {r['exact_alias']} + 模糊 {r['fuzzy']})")
    print(f"  有变化待更新: {r['updated_count']}   无变化: {r['same']}   CRM无源数据保持不动: {r['no_src']}")
    if DRY_RUN:
        print("  *** DRY RUN，未写库 ***")
    if r["updated"]:
        print("  变更明细（前 30 条）:")
        for u in r["updated"][:30]:
            print(f"    {u['name']} [{u['match']}] 等级 {u['grade']} 需求 {u['demand']}")
    if r["unmatched"]:
        print(f"  源表未匹配 {len(r['unmatched'])} 家: {r['unmatched'][:20]}")


if __name__ == "__main__":
    main()
