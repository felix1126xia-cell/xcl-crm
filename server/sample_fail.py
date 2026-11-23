# -*- coding: utf-8 -*-
"""样机转化失败分析：以"寄样过样机的客户"为分母，看当前去向、失败原因归类、FAE/等级失败率。

口径：
- 样机客户 = 寄样为「是」或样机数量 > 0；同一客户多行取「客户使用情况」最近日期最新的一行。
- 转化失败 = 客户培训阶段编号 05。
- 去向分桶：失败 05 / 试用中 01,02,04,09 / 已推进 06,07,10,11,12 / 需求关闭 14 / 其他。
- 失败原因按关键词归类（优先级从上到下），未命中归入「其他/未说明」。
"""
import re
from datetime import date

from weekly_change import _best, _rec, cell, norm_name

TRIAL_CODES = {"01", "02", "04", "09"}
DEAL_CODES = {"06", "07", "10", "11", "12"}
CLOSED_CODES = {"14"}

# 失败原因归类：按顺序匹配，先命中先归类
REASON_RULES = [
    ("价格/商务", ["价格", "太贵", "贵", "费用", "成本", "回扣", "账期", "没钱",
                   "预算", "报价", "商务"]),
    ("竞品/已采购", ["其他家", "别家", "已采购", "采购了其他", "买了", "未中标",
                     "竞品", "ipad", "pda"]),
    ("客户无需求/意向低", ["无需求", "暂无需求", "无意向", "没有意向", "不需要",
                            "不打算推进", "结束跟进", "关闭", "不推进", "暂不跟进",
                            "暂时不考虑", "维持使用纸档", "减人"]),
    ("客户内部/项目变化", ["mes", "计划", "延后", "延迟", "暂停", "离职", "装修",
                            "调整", "初创", "临床", "产能", "暂不采购", "决策",
                            "内部", "导入", "产线", "没好", "取消", "暂无人力"]),
    ("硬件/尺寸/系统", ["windows", "win10", "安卓", "尺寸", "大屏", "18.5", "21.5",
                        "15.6", "太小", "嫌小", "屏幕", "卡", "离线", "没网络",
                        "没有网络", "硬件", "烧录"]),
    ("功能/场景不适配", ["功能", "不适配", "不适用", "不太适用", "场景", "实现不了",
                         "不支持", "冲突", "用不了", "不好分辨", "适配", "非标",
                         "痛点", "节拍", "3d", "aiqc", "不流畅", "不方便操作",
                         "松散"]),
    ("试用无进度/不积极", ["无进度", "无进展", "无试用进度", "未开始试用", "未试用", "未使用",
                            "不使用", "一直不", "不积极", "不回复", "试用时间已到",
                            "没时间", "拖延", "未推进", "没人用", "不愿意用",
                            "不愿用", "不太懂", "搞不懂", "培训"]),
]
OTHER_CAT = "其他/未说明"


def reason_cat(text):
    s = cell(text).lower()
    if not s:
        return OTHER_CAT
    for name, kws in REASON_RULES:
        for kw in kws:
            if kw.lower() in s:
                return name
    return OTHER_CAT


def _has_sample(r):
    return r["sample"] == "是" or (r.get("machine") or 0) > 0


def compute(rows):
    """rows：意向客户总表行（含 customer_id / 客户名称 / 客户培训阶段 等列）。返回可直接 jsonify 的 dict。"""
    recs = []
    for r in rows:
        rec = _rec(r)
        try:
            rec["machine"] = int(r.get("样机") or 0)
        except (TypeError, ValueError):
            rec["machine"] = 0
        rec["grade"] = cell(r.get("客户等级")) or "未分级"
        recs.append(rec)
    cur = _best(recs)

    samples = [r for r in cur.values() if _has_sample(r)]
    fails = [r for r in samples if r["code"] == "05"]

    def bucket(r):
        if r["code"] == "05":
            return "转化失败（05）"
        if r["code"] in TRIAL_CODES:
            return "试用中"
        if r["code"] in DEAL_CODES:
            return "已推进/成交"
        if r["code"] in CLOSED_CODES:
            return "需求关闭"
        return "其他"

    order = ["转化失败（05）", "试用中", "已推进/成交", "需求关闭", "其他"]
    cnt = {k: 0 for k in order}
    for r in samples:
        rec = bucket(r)
        r["outcome"] = rec
        cnt[rec] += 1

    # 失败原因归类
    rc = {}
    for r in fails:
        c = reason_cat(r["fail"])
        rc[c] = rc.get(c, 0) + 1
    reason_cats = sorted(({"k": k, "n": v} for k, v in rc.items()), key=lambda x: -x["n"])

    # 按 FAE
    fae = {}
    for r in samples:
        f = r["fae"] or "未分配"
        d = fae.setdefault(f, {"fae": f, "samples": 0, "fails": 0})
        d["samples"] += 1
        if r["code"] == "05":
            d["fails"] += 1
    faes = sorted(fae.values(), key=lambda d: (-d["fails"], -d["samples"]))
    for d in faes:
        d["rate"] = round(d["fails"] / d["samples"] * 100, 1) if d["samples"] else 0.0

    # 按客户等级
    grade = {}
    for r in samples:
        g = r["grade"]
        d = grade.setdefault(g, {"k": g, "samples": 0, "fails": 0})
        d["samples"] += 1
        if r["code"] == "05":
            d["fails"] += 1
    grades = sorted(grade.values(), key=lambda d: (-d["fails"], -d["samples"]))
    for d in grades:
        d["rate"] = round(d["fails"] / d["samples"] * 100, 1) if d["samples"] else 0.0

    details = sorted(
        ({"name": r["name"], "fae": r["fae"], "sales": r["sales"], "grade": r["grade"],
          "machine": r["machine"], "reason": r["fail"], "cat": reason_cat(r["fail"]),
          "ldate": r["ldate"].isoformat() if r["ldate"] else ""} for r in fails),
        key=lambda x: (x["ldate"] or ""), reverse=True)

    return {
        "sample_total": len(samples),
        "fail_total": len(fails),
        "fail_rate": round(len(fails) / len(samples) * 100, 1) if samples else 0.0,
        "outcomes": [{"k": k, "n": cnt[k]} for k in order if cnt[k]],
        "reason_cats": reason_cats,
        "by_fae": faes,
        "by_grade": grades,
        "details": details,
    }
