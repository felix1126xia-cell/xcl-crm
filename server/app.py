# -*- coding: utf-8 -*-
"""意向客户总表 Web 编辑器（yxkh-web 基底 + 变更流水/看板/快照）
后端：Flask，直连 MySQL (172.16.9.94:33061 / db_xcl.意向客户总表)，端口 3090
前端：同目录 index.html（编辑器）/ log.html（流水）/ dashboard.html（看板）
"""
import io
import os
import queue
import re
import threading
import time
from datetime import datetime, timedelta

import pymysql
from flask import Flask, g, jsonify, request, send_file, send_from_directory

from snapshot import take_snapshot, COLS as SNAPSHOT_COLS
from weekly_change import compute as weekly_compute, norm_name as wc_norm
import sample_fail

DB_CONF = dict(
    host="172.16.9.94",
    port=33061,
    user="xiachengliang",
    password="xcl_dba_1234",
    database="db_xcl",
    charset="utf8mb4",
    # MySQL 服务器系统时区为 EDT（UTC-4），必须固定为北京时间，否则流水/看板的当天口径错 12 小时
    init_command="SET time_zone = '+08:00'",
    # 网络层面兜底：跨网段防火墙会掐断空闲 TCP 会话，没有超时的话线程会在死连接上永久挂起
    connect_timeout=5,
    read_timeout=15,
    write_timeout=15,
)

# 列定义：(数据库列名, 是否整数列)
COLUMNS = [
    ("客户名称", False),
    ("客户等级", False),
    ("潜在需求", False),
    ("部署方式", False),
    ("商机状态", False),
    ("销售跟进人", False),
    ("FAE跟进人", False),
    ("寄样", False),
    ("样机", True),
    ("首单", True),
    ("返单", True),
    ("客户培训阶段", False),
    ("客户使用情况", False),
    ("转化失败原因", False),
    ("下一节点", False),
    ("节点时间", False),
]
COL_NAMES = [c[0] for c in COLUMNS]
INT_COLS = {c[0] for c in COLUMNS if c[1]}
COL_SQL = ",".join(f"`{c}`" for c in COL_NAMES)

# 固定下拉选项（列名 -> 选项列表），编辑时只能从中选择
OPTIONS = {
    "客户培训阶段": [
        "01. 样机试用中",
        "02. 样机试用进度慢，需销售推动",
        "03. 样机试用有问题，需开发解决",
        "04. 样机试用结束（销售谈单）",
        "05. 样机试用结束（转化失败）",
        "06. 已发货，待客户安装",
        "07. 培训中，待试运营",
        "08. 使用有问题，待开发解决",
        "09. 使用进度慢，需销售推动",
        "10. 试运营中，待验收",
        "11. 已验收，待沟通返单",
        "12. 已验收，稳定运行",
        "13. 暂不需要支持",
        "14. 需求关闭，结束跟进",
    ],
    "部署方式": ["私有化部署", "云服务", "硬件", "纯软件"],
    "FAE跟进人": ["夏承樑", "田海生", "郝然"],
    "客户等级": ["S", "A", "B", "C"],
    "销售跟进人": ["邓帅", "胡霄童", "夏承樑"],
    "寄样": ["是", "否"],
    "商机状态": ["潜在需求", "寄样", "合同", "待付款", "首单成交", "返单", "需求重挖掘", "需求关闭", "首单交付成功"],
}

app = Flask(__name__, static_folder=None)

# 中文不再转义成 \uXXXX（响应体积直接减半以上，前端 JSON.parse 无感知）
app.json.ensure_ascii = False

import gzip as _gzip_mod


@app.after_request
def _gzip_resp(resp):
    """JSON 响应超过 1KB 时 gzip 压缩（浏览器自动解压）"""
    try:
        if (resp.status_code == 200
                and resp.mimetype == "application/json"
                and "gzip" in request.headers.get("Accept-Encoding", "").lower()
                and not resp.direct_passthrough):
            data = resp.get_data()
            if len(data) > 1024:
                compressed = _gzip_mod.compress(data, 5)
                if len(compressed) < len(data):
                    resp.set_data(compressed)
                    resp.headers["Content-Encoding"] = "gzip"
                    resp.headers["Content-Length"] = str(len(compressed))
                    resp.headers.add("Vary", "Accept-Encoding")
    except Exception:
        pass
    return resp

# ── 连接池：MySQL 在另一网段（RTT~50ms），新建连接要 0.3~0.4s，
#    Flask 每请求一线程会导致线程本地连接失效，改为进程级连接池 ──
POOL_SIZE = 8
_pool = queue.LifoQueue(maxsize=POOL_SIZE)
_pool_dict = queue.LifoQueue(maxsize=POOL_SIZE)
# 归还后闲置超过该秒数的连接直接废弃重建：防火墙掐断空闲跨网段会话后，
# 复用这种"半死"连接会在 ping/查询上永久等待（超时只兜底，不省这 15 秒）
CONN_IDLE_MAX = 240


def _new_conn(dictcur=False):
    conf = dict(DB_CONF, autocommit=True)
    if dictcur:
        conf["cursorclass"] = pymysql.cursors.DictCursor
    return pymysql.connect(**conf)


def _pool_checkout(pool, dictcur=False):
    """取出可用连接；闲置过久或 ping 失败的一律废弃，池空则新建"""
    while True:
        try:
            conn, last_used = pool.get_nowait()
        except queue.Empty:
            break
        if time.time() - last_used > CONN_IDLE_MAX:
            try:
                conn.close()
            except Exception:
                pass
            continue
        try:
            conn.ping(reconnect=True)
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            continue
    return _new_conn(dictcur)


def _pool_checkin(pool, conn):
    if conn is None:
        return
    try:
        if pool.full():
            conn.close()
        else:
            pool.put((conn, time.time()))
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def db():
    """从连接池取普通游标连接；同一请求内复用，请求结束归还"""
    conn = getattr(g, "_conn", None)
    if conn is None:
        conn = _pool_checkout(_pool)
        g._conn = conn
    else:
        conn.ping(reconnect=True)
    return conn


def db_dict():
    """字典游标连接（流水/看板接口用）"""
    conn = getattr(g, "_conn_dict", None)
    if conn is None:
        conn = _pool_checkout(_pool_dict, dictcur=True)
        g._conn_dict = conn
    else:
        conn.ping(reconnect=True)
    return conn


@app.teardown_appcontext
def _return_conn(exc):
    """请求结束时把连接归还连接池（出错则直接丢弃）"""
    for attr, pool in (("_conn", _pool), ("_conn_dict", _pool_dict)):
        conn = getattr(g, attr, None)
        if conn is not None:
            if exc is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                _pool_checkin(pool, conn)


def coerce(col, value):
    """按列类型清洗前端传入的值；空串 / None 一律存 NULL"""
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    if col in INT_COLS:
        if value is None:
            return None
        s = str(value).strip()
        try:
            n = int(float(s))
        except ValueError:
            raise ValueError(f"列「{col}」需要数字，收到: {value!r}")
        # 样机数量填 0 视为「无样机」，统一存 NULL
        if col == "样机" and n == 0:
            return None
        return n
    return str(value).replace("\x0b", "\n").strip()


FAIL_STAGE_PREFIX = "05"
FAIL_REASON_COL = "转化失败原因"


def is_fail_stage(v):
    """客户培训阶段是否为「05. 样机试用结束（转化失败）」"""
    return str(v or "").strip().startswith(FAIL_STAGE_PREFIX)


def row_to_dict(row):
    d = {"id": row[0]}
    for i, c in enumerate(COL_NAMES):
        d[c] = row[i + 1]
    return d


def operator():
    """操作人：前端通过 X-Operator 请求头传入（URL 编码，避免中文按 latin-1 解码变乱码）"""
    from urllib.parse import unquote
    return (unquote(request.headers.get("X-Operator") or "")).strip() or "未知"


def log_op(cur, cid, cname, op, field, old, new, who, note=""):
    cur.execute(
        """INSERT INTO customer_change_log
           (changed_at, customer_id, customer_name, operation, field_name,
            old_value, new_value, operator, note)
           VALUES (NOW(), %s, %s, %s, %s, %s, %s, %s, %s)""",
        (cid, cname, op, field,
         None if old is None else str(old),
         None if new is None else str(new),
         who, note or ""))


@app.get("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.get("/log")
def page_log():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "log.html")


@app.get("/dashboard")
def page_dashboard():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")


@app.get("/api/columns")
def api_columns():
    return jsonify({"columns": COL_NAMES, "int_cols": sorted(INT_COLS), "options": OPTIONS})


# 可筛选维度：URL 参数名 -> (列名, 选项表 key)
FACETS = [
    ("status", "商机状态"),
    ("deploy", "部署方式"),
    ("stage", "客户培训阶段"),
    ("fae", "FAE跟进人"),
    ("grade", "客户等级"),
    ("machine", "样机"),
]

# 客户等级筛选的特殊值：代表「未分级」（NULL 或空串），仅用于筛选/分面，不能写入
GRADE_NONE = "__none__"

# 样机为数量列，按真实数量逐值筛选：NULL/0 显示为「无样机」，其余按数值升序列出
MACHINE_NONE = "无样机"


def machine_label(v):
    """样机数量 → 筛选值标签；None/0 归入「无样机」"""
    try:
        n = int(v) if v is not None else 0
    except (TypeError, ValueError):
        n = 0
    return MACHINE_NONE if n <= 0 else str(n)


def name_pinyin(name):
    """客户名称 → "全拼 首字母"（小写、仅字母数字），供拼音搜索；非汉字字符保留"""
    if not name:
        return None
    s = str(name)
    try:
        from pypinyin import lazy_pinyin, Style
        full = "".join(lazy_pinyin(s, style=Style.NORMAL))
        abbr = "".join(lazy_pinyin(s, style=Style.FIRST_LETTER))
    except Exception:
        return None
    full = re.sub(r"[^a-z0-9]", "", full.lower())
    abbr = re.sub(r"[^a-z0-9]", "", abbr.lower())
    return f"{full} {abbr}".strip() or None


def _cond(sel, search, skip=None):
    """拼 WHERE 片段；skip 指定跳过的维度（用于分面计数：算某维度时不受自身筛选影响）"""
    where, params = ["1=1"], []
    if search:
        # 客户名称 / 全拼 / 首字母，任一命中即可
        where.append("(`客户名称` LIKE %s OR `名称拼音` LIKE %s OR `名称拼音` LIKE %s)")
        params.extend([f"%{search}%", f"%{search.lower()}%", f"%{search.lower()}%"])
    for key, col in FACETS:
        if key == skip:
            continue
        vs = sel.get(key) or []
        if not vs:
            continue
        if key == "machine":
            conds, nums = [], []
            for label in vs:
                if label == MACHINE_NONE:
                    conds.append("(`样机` IS NULL OR `样机`=0)")
                elif label.isdigit():
                    nums.append(int(label))
            if nums:
                conds.append("`样机` IN (" + ",".join(["%s"] * len(nums)) + ")")
                params.extend(nums)
            if conds:
                where.append("(" + " OR ".join(conds) + ")")
        elif GRADE_NONE in vs:
            rest = [v for v in vs if v != GRADE_NONE]
            if rest:
                where.append(f"(`{col}` IN ({','.join(['%s'] * len(rest))})"
                             f" OR `{col}` IS NULL OR `{col}`='')")
                params.extend(rest)
            else:
                where.append(f"(`{col}` IS NULL OR `{col}`='')")
        else:
            where.append(f"`{col}` IN ({','.join(['%s'] * len(vs))})")
            params.extend(vs)
    return " AND ".join(where), params


@app.get("/api/customers")
def api_list():
    search = (request.args.get("search") or "").strip()
    # 多选：参数值用英文逗号分隔，如 status=寄样,首单成交
    sel = {key: [v for v in (request.args.get(key) or "").split(",") if v.strip()]
           for key, _ in FACETS}
    # 更新时间筛选：updated=w7（7 天内有更新）/ s30（30 天以上未更新）
    upd = (request.args.get("updated") or "").strip().lower()
    upd_days = 0
    upd_mode = None  # None=不限 'w'=有更新 's'=未更新
    if len(upd) > 1 and upd[0] in ("w", "s") and upd[1:].isdigit():
        upd_days = min(int(upd[1:]), 3650)
        upd_mode = upd[0]

    where, params = _cond(sel, search)
    if upd_mode == "w":
        where += " AND `t`.`updated_at` >= NOW() - INTERVAL %s DAY"
        params.append(upd_days)
    elif upd_mode == "s":
        where += " AND `t`.`updated_at` < NOW() - INTERVAL %s DAY"
        params.append(upd_days)
    # 未更新筛选时最久未更新排前，有更新筛选时最新排前
    order = {"s": "`t`.`updated_at` ASC, `t`.`id` ASC",
             "w": "`t`.`updated_at` DESC, `t`.`id` DESC"}.get(upd_mode, "`t`.`id`")
    # 不查「客户使用情况」大文本（前端已改用跟进统计角标）；跟进统计用一次性 JOIN 代替每行相关子查询
    list_cols = [c for c in COL_NAMES if c != "客户使用情况"]
    list_sql = ",".join(f"`t`.`{c}`" for c in list_cols)
    sql = f"""SELECT `t`.`id`,{list_sql},`t`.`created_at`,`t`.`updated_at`,
        `s`.`cnt`,`s`.`lfd`,`l`.`content`,`dp`.`cnt`
        FROM `意向客户总表` t
        LEFT JOIN (SELECT customer_id, COUNT(*) cnt, MAX(follow_date) lfd
                   FROM `customer_follow_log` GROUP BY customer_id) s
               ON `s`.`customer_id`=`t`.`id`
        LEFT JOIN (SELECT customer_id, content,
                          ROW_NUMBER() OVER (PARTITION BY customer_id
                                             ORDER BY follow_date DESC, id DESC) rn
                   FROM `customer_follow_log`) l
               ON `l`.`customer_id`=`t`.`id` AND `l`.`rn`=1
        LEFT JOIN (SELECT customer_id, COUNT(*) cnt
                   FROM `customer_deployments` GROUP BY customer_id) dp
               ON `dp`.`customer_id`=`t`.`id`
        WHERE {where} ORDER BY {order}"""
    with db().cursor() as cur:
        cur.execute(sql, params)
        rows = []
        n = len(list_cols)
        for r in cur.fetchall():
            d = {"id": r[0]}
            for i, c in enumerate(list_cols):
                d[c] = r[i + 1]
            d["客户使用情况"] = None  # 兼容旧字段：列表不再返回大文本
            d["created_at"] = r[n + 1].strftime("%Y-%m-%d") if r[n + 1] else None
            d["updated_at"] = r[n + 2].strftime("%Y-%m-%d %H:%M") if r[n + 2] else None
            d["follow_count"] = r[n + 3] or 0
            d["last_follow_date"] = r[n + 4].strftime("%Y-%m-%d") if r[n + 4] else None
            d["last_follow"] = r[n + 5]
            d["deploy_count"] = r[n + 6] or 0
            rows.append(d)
        # 分面计数：一次取回全量维度列，在应用层过滤计算（省 3 趟数据库往返）
        fcols = [col for _, col in FACETS]
        cur.execute(f"SELECT `客户名称`,{','.join('`'+c+'`' for c in fcols)},`updated_at` FROM `意向客户总表`")
        allrows = cur.fetchall()
        upd_col_idx = len(FACETS) + 1

        def match(r, skip=None):
            if search and search not in (r[0] or ""):
                return False
            for i, (key, col) in enumerate(FACETS, start=1):
                if key == skip:
                    continue
                vs = sel.get(key) or []
                if not vs:
                    continue
                v = r[i]
                if key == "machine":
                    if machine_label(v) in vs:
                        continue
                elif v in vs:
                    continue
                if GRADE_NONE in vs and (v is None or v == ""):
                    continue
                return False
            if upd_mode and skip != "__upd__":
                u = r[upd_col_idx]
                if u is None:
                    return False
                if upd_mode == "w" and u < datetime.now() - timedelta(days=upd_days):
                    return False
                if upd_mode == "s" and u >= datetime.now() - timedelta(days=upd_days):
                    return False
            return True

        facets = {}
        for idx, (key, col) in enumerate(FACETS, start=1):
            cnt = {}
            for r in allrows:
                if match(r, skip=key):
                    v = machine_label(r[idx]) if key == "machine" else r[idx]
                    cnt[v] = cnt.get(v, 0) + 1
            if key == "machine":
                # 无样机排最前，其余按数量升序
                nums = sorted(int(k) for k in cnt if k != MACHINE_NONE)
                items = [{"value": MACHINE_NONE, "count": cnt.get(MACHINE_NONE, 0)}]
                items += [{"value": str(n), "count": cnt[str(n)]} for n in nums if cnt[str(n)]]
            else:
                items = [{"value": o, "count": cnt.get(o, 0)} for o in OPTIONS[col]]
            if key == "grade":
                items.append({"value": GRADE_NONE,
                              "count": cnt.get(None, 0) + cnt.get("", 0)})
            facets[key] = items

        # 更新时间各档位计数（与其他筛选一致：不受自身档位影响，但受其他条件影响）
        UPD_BUCKETS = [("w", 7), ("w", 30), ("w", 90),
                       ("s", 7), ("s", 14), ("s", 30), ("s", 60), ("s", 90)]
        now = datetime.now()
        base = [r for r in allrows if match(r, skip="__upd__")]
        upd_facets = {"all": len(base)}

        def in_bucket(u, mode, days):
            if u is None:
                return False
            return (u >= now - timedelta(days=days)) if mode == "w" else (u < now - timedelta(days=days))

        for mode, days in UPD_BUCKETS:
            upd_facets[f"{mode}{days}"] = sum(
                1 for r in base if in_bucket(r[upd_col_idx], mode, days))
    return jsonify({"rows": rows, "facets": facets, "upd_facets": upd_facets})


@app.patch("/api/customers/<int:rid>")
def api_update(rid):
    data = request.get_json(force=True)
    col, value = data.get("col"), data.get("value")
    if col not in COL_NAMES:
        return jsonify({"error": f"非法列名: {col}"}), 400
    if col == "客户使用情况":
        return jsonify({"error": "「客户使用情况」已改为跟进记录管理，请调用跟进记录接口修改"}), 400
    try:
        value = coerce(col, value)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if col in OPTIONS and value is not None and value not in OPTIONS[col]:
        return jsonify({"error": f"「{value}」不是「{col}」的有效选项"}), 400
    with db().cursor() as cur:
        cur.execute(f"SELECT `id`,`客户名称`,`{col}`,`客户培训阶段`,`{FAIL_REASON_COL}` "
                    f"FROM `意向客户总表` WHERE `id`=%s", (rid,))
        old_row = cur.fetchone()
        if not old_row:
            return jsonify({"error": f"未找到 id={rid} 的记录"}), 404
        old_value = old_row[2]
        # 状态切到「样机转化失败」、或清空失败原因时，校验必填（不改这两列的历史数据不受影响）
        if col in ("客户培训阶段", FAIL_REASON_COL):
            new_stage = value if col == "客户培训阶段" else old_row[3]
            new_reason = value if col == FAIL_REASON_COL else old_row[4]
            if is_fail_stage(new_stage) and not str(new_reason or "").strip():
                return jsonify({"error": "状态为「样机转化失败（05）」时，转化失败原因必填"}), 400
        if old_value == value:
            cur.execute(f"SELECT `id`,{COL_SQL} FROM `意向客户总表` WHERE `id`=%s", (rid,))
            return jsonify({"row": row_to_dict(cur.fetchone())})
        try:
            if col == "客户名称":
                cur.execute(f"UPDATE `意向客户总表` SET `{col}`=%s, `名称拼音`=%s, "
                            f"`updated_at`=NOW() WHERE `id`=%s",
                            (value, name_pinyin(value), rid))
            else:
                cur.execute(f"UPDATE `意向客户总表` SET `{col}`=%s, `updated_at`=NOW() WHERE `id`=%s",
                            (value, rid))
        except pymysql.err.IntegrityError:
            return jsonify({"error": f"「{value}」已存在，请换一个名称"}), 400
        log_op(cur, rid, old_row[1], "修改", col, old_value, value, operator())
        cur.execute(f"SELECT `id`,{COL_SQL} FROM `意向客户总表` WHERE `id`=%s", (rid,))
        return jsonify({"row": row_to_dict(cur.fetchone())})


@app.post("/api/customers")
def api_create():
    data = request.get_json(force=True)
    name = coerce("客户名称", data.get("客户名称"))
    if not name:
        return jsonify({"error": "客户名称不能为空"}), 400
    vals = {}
    for col in COL_NAMES[1:]:
        if col == "客户使用情况":
            continue  # 已改为跟进记录管理，新增时不接受
        if col in data:
            try:
                v = coerce(col, data.get(col))
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            if col in OPTIONS and v is not None and v not in OPTIONS[col]:
                return jsonify({"error": f"「{v}」不是「{col}」的有效选项"}), 400
            if v is not None:
                vals[col] = v
    if is_fail_stage(vals.get("客户培训阶段")) and not str(vals.get(FAIL_REASON_COL) or "").strip():
        return jsonify({"error": "状态为「样机转化失败（05）」时，转化失败原因必填"}), 400
    with db().cursor() as cur:
        cur.execute("SELECT `id` FROM `意向客户总表` WHERE `客户名称`=%s", (name,))
        if cur.fetchone():
            return jsonify({"error": f"客户「{name}」已存在"}), 400
        cols = ["客户名称", "名称拼音"] + list(vals.keys())
        params = [name, name_pinyin(name)] + list(vals.values())
        collist = ",".join(f"`{c}`" for c in cols) + ",`created_at`,`updated_at`"
        ph = ",".join(["%s"] * len(cols)) + ",NOW(),NOW()"
        cur.execute(f"INSERT INTO `意向客户总表` ({collist}) VALUES ({ph})", params)
        rid = cur.lastrowid
        detail = "；".join(f"{c}={vals[c]}" for c in vals) or "仅新建记录"
        log_op(cur, rid, name, "新增", "客户名称", None, name, operator(), detail)
        cur.execute(f"SELECT `id`,{COL_SQL} FROM `意向客户总表` WHERE `id`=%s", (rid,))
        row = row_to_dict(cur.fetchone())
        cur.execute("SELECT CAST(`created_at` AS CHAR), CAST(`updated_at` AS CHAR) "
                    "FROM `意向客户总表` WHERE `id`=%s", (rid,))
        t = cur.fetchone()
        row["created_at"] = (t[0] or "")[:10] or None
        row["updated_at"] = (t[1] or "")[:16] or None
        return jsonify({"row": row})


@app.delete("/api/customers/<int:rid>")
def api_delete(rid):
    who = operator()
    with db().cursor() as cur:
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (rid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到 id={rid}"}), 404
        cur.execute("DELETE FROM `意向客户总表` WHERE `id`=%s", (rid,))
        log_op(cur, rid, row[0], "删除", "客户名称", row[0], None, who, "删除客户记录")
    return jsonify({"ok": True, "deleted": row[0]})


# ---------- 跟进记录 ----------
FOLLOW_FIELDS = ("id", "customer_id", "follow_date", "content", "recorder", "created_at", "updated_at")


def follow_to_dict(r):
    return {
        "id": r["id"],
        "customer_id": r["customer_id"],
        "follow_date": r["follow_date"].strftime("%Y-%m-%d") if r["follow_date"] else None,
        "content": r["content"],
        "recorder": r["recorder"],
        "created_at": r["created_at"].strftime("%Y-%m-%d %H:%M") if r["created_at"] else None,
        "updated_at": r["updated_at"].strftime("%Y-%m-%d %H:%M") if r["updated_at"] else None,
    }


def rebuild_summary(cur, cid):
    """按记录表重算主表「客户使用情况」汇总文案（跨日期倒序，同日按录入顺序）"""
    cur.execute("SELECT follow_date, content FROM `customer_follow_log` "
                "WHERE customer_id=%s ORDER BY follow_date DESC, id ASC", (cid,))
    rows = cur.fetchall()
    txt = "\n".join(f"【{d.year}/{d.month}/{d.day}】{c}" for d, c in rows) or None
    cur.execute("UPDATE `意向客户总表` SET `客户使用情况`=%s, `updated_at`=NOW() WHERE `id`=%s",
                (txt, cid))
    return txt


def parse_follow_date(s):
    from datetime import datetime as _dt
    if s in (None, ""):
        return _dt.now().date()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return _dt.strptime(str(s).strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError(f"日期格式应为 YYYY-MM-DD，收到: {s!r}")


@app.get("/api/customers/<int:rid>/follows")
def api_follow_list(rid):
    with db_dict().cursor() as cur:
        cur.execute("SELECT " + ",".join(f"`{c}`" for c in FOLLOW_FIELDS) +
                    " FROM `customer_follow_log` WHERE customer_id=%s "
                    "ORDER BY follow_date DESC, id ASC", (rid,))
        rows = [follow_to_dict(r) for r in cur.fetchall()]
    return jsonify({"rows": rows, "count": len(rows)})


@app.post("/api/customers/<int:rid>/follows")
def api_follow_create(rid):
    data = request.get_json(force=True) or {}
    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"error": "跟进内容不能为空"}), 400
    try:
        d = parse_follow_date(data.get("follow_date"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    who = operator()
    recorder = (data.get("recorder") or "").strip() or (who if who != "未知" else None)
    with db().cursor() as cur:
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (rid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到 id={rid} 的记录"}), 404
        cur.execute("INSERT INTO `customer_follow_log` "
                    "(customer_id, follow_date, content, recorder) VALUES (%s,%s,%s,%s)",
                    (rid, d, content, recorder))
        fid = cur.lastrowid
        rebuild_summary(cur, rid)
        log_op(cur, rid, row[0], "新增", "跟进记录", None, content[:200], who, f"跟进日期 {d}")
    return jsonify({"ok": True, "id": fid})


@app.patch("/api/follows/<int:fid>")
def api_follow_update(fid):
    data = request.get_json(force=True) or {}
    who = operator()
    with db().cursor() as cur:
        cur.execute("SELECT customer_id, follow_date, content, recorder "
                    "FROM `customer_follow_log` WHERE `id`=%s", (fid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到跟进记录 id={fid}"}), 404
        cid, old_d, old_c, old_r = row
        new_d, new_c, new_r = old_d, old_c, old_r
        if "content" in data:
            v = (data.get("content") or "").strip()
            if not v:
                return jsonify({"error": "跟进内容不能为空"}), 400
            new_c = v
        if "follow_date" in data:
            try:
                new_d = parse_follow_date(data.get("follow_date"))
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
        if "recorder" in data:
            new_r = (data.get("recorder") or "").strip() or None
        cur.execute("UPDATE `customer_follow_log` SET follow_date=%s, content=%s, recorder=%s, "
                    "updated_at=NOW() WHERE id=%s", (new_d, new_c, new_r, fid))
        rebuild_summary(cur, cid)
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (cid,))
        name = cur.fetchone()[0]
        log_op(cur, cid, name, "修改", "跟进记录", old_c[:200], new_c[:200], who,
               f"跟进日期 {old_d} → {new_d}" if old_d != new_d else f"跟进日期 {new_d}")
    return jsonify({"ok": True})


@app.delete("/api/follows/<int:fid>")
def api_follow_delete(fid):
    who = operator()
    with db().cursor() as cur:
        cur.execute("SELECT customer_id, follow_date, content FROM `customer_follow_log` WHERE `id`=%s", (fid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到跟进记录 id={fid}"}), 404
        cid, d, content = row
        cur.execute("DELETE FROM `customer_follow_log` WHERE `id`=%s", (fid,))
        rebuild_summary(cur, cid)
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (cid,))
        name = cur.fetchone()[0]
        log_op(cur, cid, name, "删除", "跟进记录", content[:200], None, who, f"跟进日期 {d}")
    return jsonify({"ok": True})


@app.get("/api/follows/stats")
def api_follow_stats():
    """跟进统计：记录总数、近 N 天记录数、超期未跟进客户数、按记录人分布"""
    days = int(request.args.get("days") or 30)
    out = {"recent_days": days}
    with db_dict().cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM `customer_follow_log`")
        out["total"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) n FROM `意向客户总表`")
        out["customers"] = cur.fetchone()["n"]
        cur.execute("""SELECT COUNT(*) n FROM `意向客户总表` t
                       LEFT JOIN (SELECT customer_id, MAX(follow_date) d
                                  FROM `customer_follow_log` GROUP BY customer_id) f
                         ON f.customer_id = t.id
                       WHERE f.d IS NULL""")
        out["never_followed"] = cur.fetchone()["n"]
        cur.execute("""SELECT COUNT(*) n FROM `意向客户总表` t
                       LEFT JOIN (SELECT customer_id, MAX(follow_date) d
                                  FROM `customer_follow_log` GROUP BY customer_id) f
                         ON f.customer_id = t.id
                       WHERE f.d IS NULL OR f.d < CURDATE() - INTERVAL %s DAY""", (days,))
        out["stale"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) n FROM `customer_follow_log` "
                    "WHERE follow_date >= CURDATE() - INTERVAL %s DAY", (days,))
        out["recent_count"] = cur.fetchone()["n"]
        cur.execute("SELECT COALESCE(recorder,'（未指定）') k, COUNT(*) n "
                    "FROM `customer_follow_log` WHERE follow_date >= CURDATE() - INTERVAL %s DAY "
                    "GROUP BY k ORDER BY n DESC", (days,))
        out["by_recorder"] = cur.fetchall()
    return jsonify(out)


# ─────────────────── 私有化部署记录 ───────────────────
DEPLOY_FIELDS = ["machine_type", "server1_os", "server2_os", "backend_url",
                 "deploy_date", "test_status", "remark", "remote_code",
                 "verify_code", "customization"]
DEPLOY_LABELS = {"machine_type": "物理/虚拟机", "server1_os": "服务器1系统",
                 "server2_os": "服务器2系统", "backend_url": "后台地址",
                 "deploy_date": "部署完成时间", "test_status": "测试",
                 "remark": "备注", "remote_code": "远程码",
                 "verify_code": "验证码", "customization": "定制"}


def deploy_to_dict(r):
    """r 的列顺序 = id, customer_id, DEPLOY_FIELDS..., created_at, updated_at"""
    d = {"id": r[0], "customer_id": r[1]}
    for i, f in enumerate(DEPLOY_FIELDS):
        v = r[2 + i]
        d[f] = v.strftime("%Y-%m-%d") if f == "deploy_date" and v else v
    d["created_at"] = r[-2].strftime("%Y-%m-%d %H:%M") if r[-2] else None
    d["updated_at"] = r[-1].strftime("%Y-%m-%d %H:%M") if r[-1] else None
    return d


def parse_deploy_date(s):
    """部署日期：支持 2026-01-31 / 2026/1/31 / 2026.1.31 / 2026年1月31日，空为 NULL"""
    if s is None or not str(s).strip():
        return None
    t = str(s).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y-%m", "%Y年%m月%d日"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"日期格式不对：{t}（示例 2026-01-31）")


def _deploy_clean(data):
    """提取并清洗部署字段，返回 (values dict, error or None)；'/' 和空白视为空"""
    vals = {}
    for f in DEPLOY_FIELDS:
        if f not in data:
            continue
        v = data.get(f)
        if v is None:
            vals[f] = None
            continue
        s = str(v).strip()
        if f == "deploy_date":
            try:
                vals[f] = parse_deploy_date(s)
            except ValueError as e:
                return None, str(e)
        else:
            vals[f] = None if s in ("", "/", "-") else s
    return vals, None


@app.get("/api/customers/<int:rid>/deploys")
def api_deploy_list(rid):
    with db().cursor() as cur:
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (rid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到 id={rid} 的记录"}), 404
        cur.execute("""SELECT id, customer_id, {cols}, created_at, updated_at
                       FROM `customer_deployments` WHERE customer_id=%s
                       ORDER BY deploy_date DESC, id DESC""".format(
            cols=",".join(f"`{f}`" for f in DEPLOY_FIELDS)), (rid,))
        rows = [deploy_to_dict(r) for r in cur.fetchall()]
    return jsonify({"rows": rows, "count": len(rows), "customer": row[0]})


@app.post("/api/customers/<int:rid>/deploys")
def api_deploy_create(rid):
    data = request.get_json(force=True) or {}
    vals, err = _deploy_clean(data)
    if err:
        return jsonify({"error": err}), 400
    who = operator()
    with db().cursor() as cur:
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (rid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到 id={rid} 的记录"}), 404
        cols = ",".join(f"`{f}`" for f in DEPLOY_FIELDS)
        ph = ",".join(["%s"] * len(DEPLOY_FIELDS))
        cur.execute(f"INSERT INTO `customer_deployments` "
                    f"(customer_id, {cols}) VALUES (%s, {ph})",
                    [rid] + [vals.get(f) for f in DEPLOY_FIELDS])
        did = cur.lastrowid
        log_op(cur, rid, row[0], "新增", "部署信息", None,
               vals.get("backend_url") or vals.get("deploy_date") or "", who,
               note=f"部署记录 id={did}")
    return jsonify({"ok": True, "id": did})


@app.patch("/api/deploys/<int:did>")
def api_deploy_update(did):
    data = request.get_json(force=True) or {}
    vals, err = _deploy_clean(data)
    if err:
        return jsonify({"error": err}), 400
    if not vals:
        return jsonify({"error": "没有要修改的字段"}), 400
    who = operator()
    with db().cursor() as cur:
        cur.execute("""SELECT customer_id, {cols} FROM `customer_deployments` WHERE `id`=%s""".format(
            cols=",".join(DEPLOY_FIELDS)), (did,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到部署记录 id={did}"}), 404
        cid = row[0]
        old = dict(zip(DEPLOY_FIELDS, row[1:]))
        old_d = old["deploy_date"]
        sets = ",".join(f"`{f}`=%s" for f in DEPLOY_FIELDS)
        cur.execute(f"UPDATE `customer_deployments` SET {sets}, updated_at=NOW() WHERE id=%s",
                    [vals.get(f, old[f]) for f in DEPLOY_FIELDS] + [did])
        new = {f: vals.get(f, old[f]) for f in DEPLOY_FIELDS}
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (cid,))
        name = cur.fetchone()[0]

        def _fmt(v):
            return v.strftime("%Y-%m-%d") if isinstance(v, datetime) else (v or "")

        changed = [DEPLOY_LABELS[f] for f in DEPLOY_FIELDS
                   if _fmt(old[f]) != _fmt(new[f])]
        log_op(cur, cid, name, "修改", "部署信息",
               old.get("backend_url") or "", new.get("backend_url") or "", who,
               note=f"部署记录 id={did}，改动：{'、'.join(changed) or '无'}")
    return jsonify({"ok": True})


@app.delete("/api/deploys/<int:did>")
def api_deploy_delete(did):
    who = operator()
    with db().cursor() as cur:
        cur.execute("SELECT customer_id, backend_url, deploy_date FROM `customer_deployments` WHERE `id`=%s", (did,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": f"未找到部署记录 id={did}"}), 404
        cid, url, d = row
        cur.execute("DELETE FROM `customer_deployments` WHERE `id`=%s", (did,))
        cur.execute("SELECT `客户名称` FROM `意向客户总表` WHERE `id`=%s", (cid,))
        name = cur.fetchone()[0]
        log_op(cur, cid, name, "删除", "部署信息", url or "", None, who,
               note=f"部署记录 id={did}，部署日期 {d}")
    return jsonify({"ok": True})


# ─────────────────── 手动同步客户等级/潜在需求 ───────────────────
_sync_lock = threading.Lock()


@app.post("/api/sync-grade")
def api_sync_grade():
    """手动触发一次沟通记录库（db_dshuai）→ CRM 的客户等级/潜在需求同步"""
    from sync_grade import run_sync
    if not _sync_lock.acquire(blocking=False):
        return jsonify({"error": "同步正在进行中，请稍后再试"}), 409
    try:
        r = run_sync(dry_run=False, operator_label=f"{operator()}（手动同步）")
    except Exception as e:
        app.logger.exception("手动同步客户等级失败")
        return jsonify({"error": f"同步失败：{e}"}), 500
    finally:
        _sync_lock.release()
    r["updated"] = r["updated"][:30]
    r["unmatched"] = r["unmatched"][:20]
    return jsonify({"ok": True, "report": r})


@app.get("/api/export")
def api_export():
    """把数据库当前数据导出为 xlsx（供存回桌面覆盖源表）"""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "意向客户统计表"
    ws.append(COL_NAMES)
    with db().cursor() as cur:
        cur.execute(f"SELECT {COL_SQL} FROM `意向客户总表` ORDER BY `id`")
        for row in cur.fetchall():
            ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"意向客户总表_导出_{datetime.now():%Y%m%d_%H%M}.xlsx"
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---------- 变更流水 ----------
def range_clause(rng):
    if rng == "today":
        return "changed_at >= CURDATE()"
    if rng == "week":
        return "changed_at >= CURDATE() - INTERVAL WEEKDAY(CURDATE()) DAY"
    return "1=1"


@app.get("/api/log")
def api_log():
    rng = request.args.get("range", "all")
    limit = min(int(request.args.get("limit", 500)), 2000)
    with db_dict().cursor() as cur:
        cur.execute(f"""SELECT * FROM customer_change_log WHERE {range_clause(rng)}
                        ORDER BY changed_at DESC, id DESC LIMIT %s""", (limit,))
        rows = cur.fetchall()
        for r in rows:
            r["changed_at"] = r["changed_at"].strftime("%m-%d %H:%M:%S")
    return jsonify(rows)


# ---------- 看板 ----------
@app.get("/api/stats")
def api_stats():
    out = {}
    with db_dict().cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM `意向客户总表`"); out["total"] = cur.fetchone()["n"]
        cur.execute("SELECT COALESCE(SUM(`样机`),0) a, COALESCE(SUM(`首单`),0) b, COALESCE(SUM(`返单`),0) c FROM `意向客户总表`")
        r = cur.fetchone(); out["sum_yangji"], out["sum_shoudan"], out["sum_fandan"] = r["a"], r["b"], r["c"]
        for key, col in [("by_status", "商机状态"), ("by_level", "客户等级"),
                         ("by_deploy", "部署方式"), ("by_sales", "销售跟进人"),
                         ("by_stage", "客户培训阶段")]:
            cur.execute(f"""SELECT COALESCE(CAST(`{col}` AS CHAR),'（未填）') k, COUNT(*) n
                            FROM `意向客户总表` GROUP BY k ORDER BY n DESC LIMIT 20""")
            out[key] = cur.fetchall()
    return jsonify(out)


@app.get("/api/sample-fail")
def api_sample_fail():
    """样机转化失败分析：寄样客户去向、失败原因归类、FAE/等级失败率、失败明细。"""
    with db_dict().cursor() as cur:
        cur.execute("""SELECT `id`,`客户名称`,`客户等级`,`商机状态`,`销售跟进人`,`FAE跟进人`,
                              `寄样`,`样机`,`客户培训阶段`,`转化失败原因`,`客户使用情况`
                       FROM `意向客户总表`""")
        rows = cur.fetchall()
    return jsonify(sample_fail.compute(rows))


@app.get("/api/stats/changes")
def api_changes():
    rng = request.args.get("range", "today")
    out = {"range": rng}
    with db_dict().cursor() as cur:
        cur.execute(f"SELECT COUNT(*) n FROM customer_change_log WHERE {range_clause(rng)}")
        out["total_ops"] = cur.fetchone()["n"]
        cur.execute(f"""SELECT operation, COUNT(*) n FROM customer_change_log
                        WHERE {range_clause(rng)} GROUP BY operation""")
        out["by_operation"] = cur.fetchall()
        cur.execute(f"""SELECT customer_name, COUNT(*) n FROM customer_change_log
                        WHERE {range_clause(rng)}
                        GROUP BY customer_name ORDER BY n DESC LIMIT 30""")
        out["by_customer"] = cur.fetchall()
        cur.execute(f"""SELECT field_name, COUNT(*) n FROM customer_change_log
                        WHERE {range_clause(rng)} GROUP BY field_name ORDER BY n DESC LIMIT 15""")
        out["by_field"] = cur.fetchall()
        cur.execute(f"""SELECT changed_at, customer_name, operation, field_name, old_value, new_value, operator
                        FROM customer_change_log WHERE {range_clause(rng)}
                        ORDER BY changed_at DESC LIMIT 200""")
        rows = cur.fetchall()
        for r in rows:
            r["changed_at"] = r["changed_at"].strftime("%m-%d %H:%M")
        out["entries"] = rows
    return jsonify(out)


# ---------- 快照 ----------
@app.get("/api/snapshots")
def api_snapshots():
    with db_dict().cursor() as cur:
        cur.execute("""SELECT snapshot_type, snapshot_date, COUNT(*) n, MAX(snapshotted_at) t
                       FROM `意向客户总表_快照` GROUP BY 1,2 ORDER BY 2 DESC, 1 LIMIT 90""")
        rows = cur.fetchall()
        for r in rows:
            r["snapshot_date"] = r["snapshot_date"].isoformat()
            r["t"] = r["t"].strftime("%m-%d %H:%M")
    return jsonify(rows)


@app.post("/api/snapshot")
def api_snapshot():
    t = (request.get_json(force=True) or {}).get("type", "daily")
    if t not in ("daily", "weekly"):
        return jsonify(error="type 必须是 daily 或 weekly"), 400
    return jsonify(take_snapshot(t))


# ---------- 周变化（周报口径） ----------
@app.get("/api/weekly-change")
def api_weekly_change():
    """最近一期快照 vs 当前主表，按《意向客户周报》12 条口径计算周变化。

    基准选择：周一取上周一及之前最近的周快照（当天周快照尚未覆盖完整一周）；
              周二~周日取本周一（含当天）最近的周快照；无周快照则回退任意类型快照；
              仍无则取最早的可用快照。
    """
    import datetime as _dt

    today = _dt.date.today()
    monday = today - _dt.timedelta(days=today.weekday())
    # 周一：本周刚开局，沿用上周一快照；周二~周日：用本周一快照
    base_limit = monday - _dt.timedelta(days=7) if today.weekday() == 0 else monday
    with db_dict().cursor() as cur:
        cur.execute("SHOW COLUMNS FROM `意向客户总表`")
        live_cols = {r["Field"] for r in cur.fetchall()}
        cur.execute("SHOW COLUMNS FROM `意向客户总表_快照`")
        snap_all = {r["Field"] for r in cur.fetchall()}
        common = [c for c in SNAPSHOT_COLS if c in live_cols and c in snap_all]
        col_sql = ",".join(f"`{c}`" for c in common)

        cur.execute("""SELECT MAX(snapshot_date) d FROM `意向客户总表_快照`
                       WHERE snapshot_type='weekly' AND snapshot_date <= %s""", (base_limit,))
        base, used_type = cur.fetchone()["d"], "weekly"
        if not base:
            # 回退：取截止日之前最近的一份任意类型快照，须同时取回其真实类型
            cur.execute("""SELECT snapshot_type t, snapshot_date d FROM `意向客户总表_快照`
                           WHERE snapshot_date <= %s
                           ORDER BY snapshot_date DESC, (snapshot_type='weekly') DESC LIMIT 1""",
                        (base_limit,))
            r = cur.fetchone()
            if r:
                base, used_type = r["d"], r["t"]
        if not base:
            cur.execute("""SELECT snapshot_type t, snapshot_date d FROM `意向客户总表_快照`
                           ORDER BY snapshot_date ASC, (snapshot_type='weekly') DESC LIMIT 1""")
            r = cur.fetchone()
            if r:
                base, used_type = r["d"], r["t"]
        if not base:
            return jsonify(error="快照表为空，无法计算周变化。请先点击「手动每周快照」。")

        cur.execute(f"""SELECT `customer_id`,{col_sql} FROM `意向客户总表_快照`
                        WHERE snapshot_type=%s AND snapshot_date=%s""", (used_type, base))
        base_rows = cur.fetchall()
        cur.execute(f"SELECT `id` AS customer_id,{col_sql} FROM `意向客户总表`")
        cur_rows = cur.fetchall()

        # 基准快照以来全部跟进记录（与差异比对同一区间），按客户归集，供表格展示"本期跟进记录"
        cur.execute("""SELECT t.`客户名称` nm, f.follow_date d, f.content c, f.recorder r
                       FROM `customer_follow_log` f
                       JOIN `意向客户总表` t ON t.id = f.customer_id
                       WHERE f.follow_date BETWEEN %s AND %s
                       ORDER BY f.follow_date DESC, f.id DESC""", (base, today))
        week_records = {}
        for r in cur.fetchall():
            lst = week_records.setdefault(wc_norm(r["nm"]), [])
            if len(lst) < 10:  # 单客户最多展示 10 条，防止单行过高
                lst.append({"d": r["d"].strftime("%m-%d"),
                            "t": (r["c"] or "").strip()[:160],
                            "r": r["r"] or ""})

    data = weekly_compute(base_rows, cur_rows, week_records)
    data["baseline_date"] = base.isoformat()
    data["baseline_type"] = used_type
    data["week_range"] = f"{base:%m-%d} ~ {today:%m-%d}"
    return jsonify(data)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3090, debug=False)
