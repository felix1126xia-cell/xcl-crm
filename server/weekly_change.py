# -*- coding: utf-8 -*-
"""周变化计算：与《意向客户周报》同一套 12 条口径，供看板 /api/weekly-change 使用。

口径要点：
- 主键 = 客户名称（去空格、全半角括号统一）；同一客户多行取"客户使用情况"最近【日期】最新的一行。
- 支持状态 = 客户培训阶段列的两位编号；三分类：试用中 01/02/04，失败 05，成交 06/07/09/10/11/12。
- "13. 暂不需要支持 → 14. 需求关闭，结束跟进" 不计入支持状态变化。
- 转化失败原因列只在最新状态 = 05 时填写。
- 名称相似度 >= 0.84 且长度差 <= 4 视为同一客户的写法变化（别名合并），不算新增/移除。
- 按客户"当前 FAE 归属"分组统计；周间调整归属的客户计入新归属人，不产生假的新增/移除。
- 排除项：越南雅晶源科技有限公司（拆分主体，不重复计数）。
"""
import re
from datetime import date, datetime
from difflib import SequenceMatcher

TRIAL = {"01", "02", "04"}
FAIL = {"05"}
DEAL = {"06", "07", "09", "10", "11", "12"}
ALIAS_RATIO = 0.82
ALIAS_MAX_LEN_DIFF = 4


def norm_name(v):
    if v is None:
        return ""
    s = str(v)
    s = s.replace("（", "(").replace("）", ")").replace("［", "[").replace("］", "]")
    s = s.replace("\u00a0", " ").replace("\u3000", " ")
    s = re.sub(r"\s+", "", s)
    return s


IGNORE_KEYS = {norm_name("越南雅晶源科技有限公司")}
IGNORE_NOTE = "越南雅晶源科技有限公司系深圳市雅晶源科技有限公司拆分出的主体，未重复计入客户数与新增客户。"


def cell(v):
    return "" if v is None else str(v).strip()


def status_code(stage):
    m = re.match(r"\s*(\d{1,2})", cell(stage))
    return m.group(1).zfill(2) if m else ""


def parse_usage(text):
    """返回 (最近日期|None, 最近一条文字)。日期取【yyyy/m/d】开头的行。"""
    s = cell(text)
    entries = [e.strip() for e in s.split("\n") if e.strip()]
    dated = []
    for e in entries:
        m = re.match(r"【(\d{4})[/\-年](\d{1,2})[/\-月](\d{1,2})日?】(.*)", e)
        if m:
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                dated.append((d, m.group(4).strip()))
            except ValueError:
                pass
    if dated:
        dated.sort(key=lambda x: x[0])
        return dated[-1][0], dated[-1][1]
    return None, (entries[0] if entries else "")


def _rec(row):
    name = cell(row.get("客户名称"))
    ld, lt = parse_usage(row.get("客户使用情况"))
    rid = row.get("customer_id")
    return {
        "id": rid,
        "name": name,
        "key": norm_name(name),
        "fae": cell(row.get("FAE跟进人")) or "未分配",
        "sales": cell(row.get("销售跟进人")).replace("\n", ""),
        "sample": "是" if cell(row.get("寄样")).lower() in ("是", "y", "yes", "已寄") else "否",
        "stage_raw": cell(row.get("客户培训阶段")),
        "code": status_code(row.get("客户培训阶段")),
        "fail": cell(row.get("转化失败原因")),
        "ldate": ld,
        "ltext": lt,
    }


def _best(rows):
    """同一客户多行：取最近记录日期最新的一行；并列取 id 靠后的行。"""
    best = {}
    for r in rows:
        if not r["key"] or r["key"] in IGNORE_KEYS:
            continue
        k = r["key"]
        rank = (r["ldate"] or date.min, r["id"] or 0)
        if k not in best or rank > (best[k]["ldate"] or date.min, best[k]["id"] or 0):
            best[k] = r
    return best


def _dstr(d):
    return d.isoformat() if d else ""


def _item(r):
    return {"name": r["name"], "sales": r["sales"], "fae": r["fae"],
            "sample": r["sample"], "stage": r["stage_raw"],
            "ldate": _dstr(r["ldate"]), "ltext": r["ltext"][:80],
            "wrecs": r.get("wrecs") or []}


def _cat(code):
    if code in TRIAL:
        return "试用中"
    if code in FAIL:
        return "失败"
    if code in DEAL:
        return "成交"
    return "其他"


def compute(base_rows, cur_rows, week_records=None):
    """base_rows / cur_rows：字典列表（含意向客户总表各列）。返回可直接 jsonify 的 dict。

    week_records：{规范客户名: [{"d","t","r"}, ...]}，基准快照以来的跟进记录，
    按日期倒序；用于行内展示"本期全部跟进记录"而非仅最近一条，与差异比对同区间。
    """
    week_records = week_records or {}
    cur_cur = _best([_rec(r) for r in cur_rows])
    base_cur = _best([_rec(r) for r in base_rows])
    for k, r in cur_cur.items():
        r["wrecs"] = week_records.get(k, [])

    added_raw = [k for k in cur_cur if k not in base_cur]
    removed_raw = [k for k in base_cur if k not in cur_cur]

    # 规则11：别名合并（名称写法变化不算新增客户）
    aliases = []
    for nk in list(added_raw):
        best, bs = None, 0.0
        for ok in removed_raw:
            ratio = SequenceMatcher(None, nk, ok).ratio()
            if ratio > bs:
                best, bs = ok, ratio
        if best and bs >= ALIAS_RATIO and abs(len(nk) - len(best)) <= ALIAS_MAX_LEN_DIFF:
            aliases.append({"new": cur_cur[nk]["name"], "old": base_cur[best]["name"],
                            "ratio": round(bs, 2)})
            base_cur[nk] = base_cur[best]
            del base_cur[best]
            added_raw.remove(nk)
            removed_raw.remove(best)

    added = sorted(added_raw, key=lambda k: (cur_cur[k]["ldate"] or date.min), reverse=True)
    removed = sorted(removed_raw, key=lambda k: (base_cur[k]["ldate"] or date.min), reverse=True)

    # 状态变化 / 新增失败 / 新增成交 / 寄样变化
    status_changes = []   # {"key","path","item"}
    new_fails, new_deals, sample_changes = [], [], []
    for k, n in cur_cur.items():
        o = base_cur.get(k)
        if not o:
            continue
        if o["code"] != n["code"] and not (o["code"] == "13" and n["code"] == "14"):
            path = f"{o['stage_raw'] or '（未填）'} → {n['stage_raw'] or '（未填）'}"
            item = _item(n)
            item["fail"] = n["fail"] if n["code"] == "05" else ""
            status_changes.append({"key": k, "path": path, "item": item})
            if n["code"] == "05" and o["code"] != "05":
                new_fails.append({"key": k, "name": n["name"], "stage_old": o["stage_raw"],
                                  "stage_new": n["stage_raw"], "fail": n["fail"]})
            if _cat(n["code"]) == "成交" and _cat(o["code"]) != "成交":
                new_deals.append({"key": k, "name": n["name"], "stage_old": o["stage_raw"],
                                  "stage_new": n["stage_raw"], "ldate": _dstr(n["ldate"])})
        if o["sample"] != n["sample"]:
            sample_changes.append({"key": k, "name": n["name"], "old": o["sample"], "new": n["sample"]})

    # 按路径合并（人数倒序）
    merged_path = {}
    for sc in status_changes:
        merged_path.setdefault(sc["path"], []).append(sc)
    status_groups = sorted(
        ({"path": p, "items": items} for p, items in merged_path.items()),
        key=lambda x: -len(x["items"]))

    # FAE 分组：按"当前归属"；已移除客户按其上周 FAE 归属
    faes = sorted({r["fae"] for r in cur_cur.values() if r["fae"] != "未分配"},
                  key=lambda f: -sum(1 for r in cur_cur.values() if r["fae"] == f))
    reassigned = sum(1 for k, r in cur_cur.items()
                     if k in base_cur and base_cur[k]["fae"] != r["fae"])

    def attr_fae(k, from_cur=True):
        """客户的分组归属：当前表优先取本周 FAE，不在本周表则取上周 FAE。"""
        if from_cur and k in cur_cur:
            return cur_cur[k]["fae"]
        if k in base_cur:
            return base_cur[k]["fae"]
        return None

    groups = {}
    for g in ["全部"] + faes:
        def in_group(k, from_cur=True):
            f = attr_fae(k, from_cur)
            return g == "全部" or f == g

        g_added = [_item(cur_cur[k]) for k in added if in_group(k, "cur")]
        g_removed = [{"name": base_cur[k]["name"], "stage": base_cur[k]["stage_raw"],
                      "ldate": _dstr(base_cur[k]["ldate"])}
                     for k in removed if in_group(k, "base")]
        g_sc = []
        for sg in status_groups:
            items = [sc["item"] for sc in sg["items"] if in_group(sc["key"], "cur")]
            if items:
                g_sc.append({"path": sg["path"], "n": len(items), "items": items})
        g_fails = [x for x in new_fails if in_group(x["key"], "cur")]
        g_deals = [x for x in new_deals if in_group(x["key"], "cur")]
        g_sample = [x for x in sample_changes if in_group(x["key"], "cur")]
        g_old = sum(1 for k in base_cur if in_group(k, "cur"))
        g_new = sum(1 for k in cur_cur if in_group(k, "cur"))
        groups[g] = {
            "kpi": {"old_total": g_old, "new_total": g_new, "added": len(g_added),
                    "removed": len(g_removed),
                    "status_changes": sum(x["n"] for x in g_sc),
                    "new_fail": len(g_fails), "new_deal": len(g_deals),
                    "sample_changes": len(g_sample)},
            "added": g_added,
            "removed": g_removed,
            "status_changes": g_sc,
            "new_fails": g_fails,
            "new_deals": g_deals,
            "sample_changes": g_sample,
        }

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "faes": ["全部"] + faes,
        "reassigned": reassigned,
        "aliases": aliases,
        "ignore_note": IGNORE_NOTE if any(
            norm_name(r.get("客户名称")) in IGNORE_KEYS for r in list(base_rows) + list(cur_rows)) else "",
        "groups": groups,
    }
