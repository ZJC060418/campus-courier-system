# -*- coding: utf-8 -*-
"""自然语言交互助手：把「点按钮」变成「说句话」

面向普通用户。规则式解析中文指令，复用系统现有业务逻辑（接单/发布/信用/推荐/评价/举报/报备）。
核心是把 session 里的 `draft` 扩展成「流程状态机」：
  kind = publish / confirm / review / report
  publish  ：引导填单（站点→物品→取件码→报酬）
  confirm  ：危险/提交型操作二次确认（接单、撤回、取消接单、报备延误）
  review   ：补齐星级与评语后提交评价
  report   ：补齐举报原因后提交
无需外部 AI 接口，离线可用、演示稳定。
"""
import re
import time
import random

from config import CONFIG
from db import query, query_one, now_ts
from logic import (log_order, adjust_credit, notify, notify_couriers, can_accept,
                   can_publish, credit_level, LEVEL_CN, accept_limit_for)
from recommend import rank_orders, active_orders, courier_top_stations, courier_fulfill_rate


STATUS_CN = {"pending": "待接单", "assigned": "已接单", "picked": "已取件",
             "delivered": "已送达", "completed": "已完成", "cancelled": "已取消",
             "expired": "已失效"}

HELP = """我听得懂这些话，直接输入就行：
· 发单 —— 发布代取需求（可一句话说完，或一步步问我）
· 接单 —— 帮你找最合适的一单（会先跟你确认）
· 大厅 —— 看待接订单；「大厅 9号楼」或「只看紧急单」可筛选
· 确认收货 —— 代取方取件后，由你确认完成
· 报备延误 —— 「报备延误 20 分钟，上课中」
· 撤回 / 取消接单 —— 撤回你的单 / 放弃已接的单
· 评价 —— 「给李四 5 星，取件很快」
· 举报 —— 「举报订单 KD…，信息不实」
· 我的订单 / 我接的单 / 信用分 / 订单 KD…
· 帮助 —— 显示本菜单

一句话发单示例：
「帮我发个单，9号楼后菜鸟驿站，取两件衣服，取件码 8-3-1010，3 元，送到 3 号楼」"""


# ---------- 站点 ----------
def _stations(conn):
    return query(conn, "SELECT * FROM stations ORDER BY id")


def _station_name(conn, sid):
    if not sid:
        return "未指定"
    r = query_one(conn, "SELECT name FROM stations WHERE id=?", (sid,))
    return r["name"] if r else "未指定"


def _station_aliases(name):
    """返回站点可被识别的别名/关键词，用于模糊匹配"""
    aliases = [name]
    core = re.sub(r"(快递|驿站)$", "", name)
    if core:
        aliases.append(core)
    for kw in ["菜鸟", "顺丰", "京东", "妈妈驿站", "星巴克"]:
        if kw in name:
            aliases.append(kw)
    m = re.search(r"\d+\s*号楼", name)
    if m:
        aliases.append(m.group(0))
    return aliases


def _match_station(conn, text):
    """站点匹配：先精确、后按别名/品牌/楼号模糊"""
    for s in _stations(conn):
        if s["name"] in text:
            return s
    for s in _stations(conn):
        for a in _station_aliases(s["name"]):
            if a and a in text:
                return s
    return None


# ---------- 数字 / 金额 ----------
_CN_MAP = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(s):
    """中文数字 → int（支持 0~99，如 三 / 十 / 十二 / 二十）"""
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if all(c in _CN_MAP for c in s):
        if s == "十":
            return 10
        if len(s) == 1:
            return _CN_MAP[s]
        if len(s) == 2:
            if s[0] == "十":
                return 10 + _CN_MAP[s[1]]
            if s[1] == "十":
                return _CN_MAP[s[0]] * 10
            return _CN_MAP[s[0]] * 10 + _CN_MAP[s[1]]
        if len(s) == 3 and s[1] == "十":
            return _CN_MAP[s[0]] * 10 + _CN_MAP[s[2]]
    return None


def _parse_money(text):
    """提取报酬金额（float），支持 ¥3 / 3元 / 3块 / 3块5 / 三块 / 三块五 / 5毛"""
    m = re.search(r"[¥￥]\s*(\d+(?:\.\d+)?)", text)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+)\s*块\s*(\d)(?:毛|钱)?", text)          # 3块5
    if m:
        return float(m.group(1)) + int(m.group(2)) / 10.0
    m = re.search(r"([零一二两三四五六七八九十]+)\s*块\s*([零一二两三四五六七八九])(?:毛|钱)?", text)  # 三块五
    if m:
        a, b = _cn_to_int(m.group(1)), _CN_MAP.get(m.group(2))
        if a is not None and b is not None:
            return a + b / 10.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:元|块钱|块)", text)       # 3元 / 3块钱
    if m:
        return float(m.group(1))
    m = re.search(r"([零一二两三四五六七八九十]+)\s*(?:元|块钱|块)", text)  # 三块
    if m:
        a = _cn_to_int(m.group(1))
        if a is not None:
            return float(a)
    m = re.search(r"(\d+(?:\.\d+)?)\s*毛", text)                  # 5毛
    if m:
        return float(m.group(1)) / 10.0
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", text)              # 纯数字「5」「3.5」
    if m:
        return float(m.group(1))
    m = re.fullmatch(r"\s*([零一二两三四五六七八九十]+)\s*", text)  # 纯中文数字「五」
    if m:
        a = _cn_to_int(m.group(1))
        if a is not None:
            return float(a)
    return None


def _extract_item(text):
    """从「拿/代取/帮拿/帮取/取/带 XX」里提取物品，提取不到返回 None"""
    m = re.search(r"(?:拿|代取|帮拿|帮取|取(?!件|货)|带)\s*[个件箱份袋盒本只台瓶]?\s*(.{1,20}?)(?=，|,|。|送|到|取件码|取货码|码|¥|￥|\d|$)", text)
    if not m:
        return None
    item = m.group(1).strip("，,。;； ")
    item = re.sub(r"^(?:一下|一些)", "", item).strip("，,。;； ")
    return item or None


def _is_urgent(text):
    return any(k in text for k in ["紧急", "加急", "急单", "快点", "尽快", "马上", "着急", "很急", "急用"])


def _parse_publish(conn, text):
    """从一句话里抽取发单信息（缺啥后续引导）"""
    draft = {}
    st = _match_station(conn, text)
    if st:
        draft["station_id"] = st["id"]
    item = _extract_item(text)
    if item:
        draft["item"] = item
    m = re.search(r"(?:取件码|取货码|取件|码)\s*[:：]?\s*([0-9A-Za-z\-]{3,})", text)
    if m:
        draft["pickup_code"] = m.group(1)
    money = _parse_money(text)
    if money is not None:
        draft["reward"] = money
    if _is_urgent(text):
        draft["urgent"] = 1
    m = re.search(r"(?:送到|送|备注|说明)\s*[:：]?\s*(.+)", text)
    if m:
        draft["description"] = m.group(1).strip("，,。;； ")
    return draft


def _missing(draft):
    for f in ("station_id", "item", "pickup_code", "reward"):
        if f not in draft:
            return f
    return None


def _next_question(conn, draft):
    missing = _missing(draft)
    if missing == "station_id":
        names = "、".join(s["name"] for s in _stations(conn))
        return f"在哪个站点取件？可选：{names}"
    if missing == "item":
        return "要取的是什么物品？（例如：两件衣服 / 一个键盘）"
    if missing == "pickup_code":
        return "取件码是多少？（例如 8-3-1010）"
    if missing == "reward":
        return "报酬给多少元？（例如 3 或 三块）"
    return None


# ---------- 记忆偏好（轻量：记住上次站点/送达地，用于默认值） ----------
def _set_last_publish(conn, uid, station_id, description):
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"pref_{uid}_station", str(station_id)))
    if description:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"pref_{uid}_desc", description))


def _last_station(conn, uid):
    r = query_one(conn, "SELECT value FROM settings WHERE key=?", (f"pref_{uid}_station",))
    if r and r["value"].isdigit():
        return int(r["value"])
    return None


# ---------- 格式化 ----------
def _fmt_order(o):
    return (f"{o['order_no']} · {o.get('station_name') or '未指定'} · "
            f"{o.get('item') or '未写物品'} · ¥{o['reward']}"
            f"{' · 🔥紧急' if o.get('urgent') else ''} · "
            f"{STATUS_CN.get(o['status'], o['status'])}")


def _explain_order(conn, user, o):
    top = courier_top_stations(conn, user["id"])
    fulfill = courier_fulfill_rate(conn, user["id"])
    parts = []
    if o["station_id"] in top:
        parts.append("你常去「" + (o.get("station_name") or _station_name(conn, o["station_id"])) + "」")
    else:
        parts.append("按新鲜度/报酬综合排序")
    parts.append(f"你的履约率 {round(fulfill * 100)}%")
    if o.get("urgent"):
        parts.append("紧急单优先")
    return "推荐理由：" + "、".join(parts) + "。"


# ---------- 意图识别 ----------
def _is_publish(text):
    return any(k in text for k in ["发单", "发布", "下单", "代取", "帮取", "发个", "发一单", "我要发", "帮我发"])


def _is_accept(text):
    if any(k in text for k in ["取消", "放弃", "不接", "撤回"]):
        return False
    return any(k in text for k in ["接单", "抢单", "接一单", "帮我接", "抢一单"])


def _is_hall(text):
    return any(k in text for k in ["大厅", "有什么单", "待接", "看看单", "有啥单", "看看有什么", "有没有", "只看"])


def _is_my_orders(text):
    return any(k in text for k in ["我发布的", "我发的", "我的订单", "我发的单"])


def _is_my_tasks(text):
    return any(k in text for k in ["我接的单", "我的任务", "我接的", "我的接单"])


def _is_credit(text):
    return any(k in text for k in ["信用", "我的分", "分数"])


def _is_confirm_receipt(text):
    return any(k in text for k in ["确认收货", "确认收到", "收货", "已收到"])


def _is_report_delay(text):
    return any(k in text for k in ["报备", "延误", "迟到", "晚点"])


def _is_courier_cancel(text):
    return any(k in text for k in ["取消接单", "放弃接单", "不接了"])


def _is_cancel_order(text):
    return any(k in text for k in ["撤回", "撤销", "取消订单", "撤单", "不发了"])


def _is_review(text):
    return any(k in text for k in ["评价", "好评", "差评", "评个", "评分"]) or re.search(r"给[一-鿿]{2,4}\s*[1-5一二三四五]?\s*星", text)


def _is_report(text):
    return any(k in text for k in ["举报", "投诉"])


def _is_help(text):
    return any(k in text for k in ["帮助", "菜单", "能做什么", "怎么用", "功能", "你好", "hello", "hi"]) or text.strip() == "?"


def _is_cancel(text):
    return any(k in text for k in ["取消", "算了", "不发了", "不弄了", "退出"])


_YES = ("是", "好", "对", "行", "可以", "确认", "确定", "嗯", "ok", "OK", "yes", "YES", "y", "Y", "接")
_NO = ("否", "不", "别", "不用", "不要", "no", "NO", "n", "N")


def _is_yes(text):
    t = text.strip()
    return t in _YES or t.startswith(("好的", "好呀", "是的", "确认", "行吧", "可以", "嗯"))


def _is_no(text):
    t = text.strip()
    return t in _NO or t.startswith(("不接", "不用", "不要", "算了", "不了"))


# ---------- 提交型操作（复用按钮同一套业务逻辑） ----------
def _latest_order(conn, uid, field, statuses):
    ph = ",".join("?" * len(statuses))
    return query_one(conn, f"SELECT * FROM orders WHERE {field}=? AND status IN ({ph}) "
                           "ORDER BY created_at DESC LIMIT 1", (uid, *statuses))


def _execute_accept(conn, user, oid):
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["status"] != "pending":
        return "这单已经不在待接列表里了，再说一次「接单」试试。"
    ok, msg = can_accept(user)
    if not ok:
        return msg
    if o["publisher_id"] == user["id"]:
        return "不能接自己发的单。"
    if active_orders(conn, user["id"]) >= accept_limit_for(user):
        return f"你已有进行中订单达到上限（{accept_limit_for(user)} 单），先完成再抢单。"
    cur = conn.execute(
        "UPDATE orders SET status='assigned', courier_id=?, accepted_at=?, "
        "extend_seconds=0, report_count=0, timeout_processed=0 WHERE id=? AND status='pending'",
        (user["id"], now_ts(), oid))
    if cur.rowcount == 0:
        return "手慢了，订单刚被别人抢走，再试一次～"
    log_order(conn, oid, "accepted", "接单（语音）", user["id"])
    notify(conn, o["publisher_id"], "订单被接单",
           f"{user['name']} 接了你发布的订单 {o['order_no']}", f"/order/{oid}")
    if o["station_id"]:
        conn.execute(
            "INSERT INTO courier_station_stats(courier_id,station_id,order_count,last_taken_at)"
            " VALUES(?,?,1,?) ON CONFLICT(courier_id,station_id) DO UPDATE SET "
            "order_count=order_count+1, last_taken_at=excluded.last_taken_at",
            (user["id"], o["station_id"], now_ts()))
    conn.commit()
    return (f"✅ 已帮你接单：{o['order_no']}\n"
            f"站点：{_station_name(conn, o['station_id'])} · 物品：{o.get('item') or ''} · ¥{o['reward']}\n"
            f"取件码：{o['pickup_code']}（仅你可见）")


def _execute_confirm_receipt(conn, user, oid):
    o = query_one(conn, "SELECT * FROM orders WHERE id=? AND publisher_id=? AND status='picked'",
                  (oid, user["id"]))
    if not o:
        return "这单当前不能确认收货（可能还没取件，或不是你的单）。"
    cur = conn.execute(
        "UPDATE orders SET status='completed', completed_at=? "
        "WHERE id=? AND publisher_id=? AND status='picked'", (now_ts(), oid, user["id"]))
    if cur.rowcount:
        log_order(conn, oid, "completed", "收件人确认收货（语音）", user["id"])
        if o["courier_id"]:
            notify(conn, o["courier_id"], "订单已完成",
                   f"{user['name']} 已确认收货：{o['order_no']}，可互评", f"/order/{oid}")
        conn.commit()
        return "✅ 已确认收货，订单完成，双方可互评（说「评价」即可）"
    return "这单当前不能确认收货（可能还没取件，或不是你的单）。"


def _execute_cancel_order(conn, user, oid):
    cur = conn.execute(
        "UPDATE orders SET status='cancelled', close_reason='publisher_cancel' "
        "WHERE id=? AND publisher_id=? AND status='pending'", (oid, user["id"]))
    if cur.rowcount:
        log_order(conn, oid, "cancelled", "发布者撤回（语音）", user["id"])
        conn.commit()
        return "✅ 已撤回该需求。"
    return "这单已不能撤回（可能已被接单）。"


def _execute_courier_cancel(conn, user, oid):
    o = query_one(conn, "SELECT * FROM orders WHERE id=? AND courier_id=? AND status='assigned'",
                  (oid, user["id"]))
    if not o:
        return "这单已不能取消接单（可能已取件，或不是你接的）。"
    cur = conn.execute(
        "UPDATE orders SET status='pending', courier_id=NULL, accepted_at=NULL, "
        "extend_seconds=0, report_count=0 WHERE id=? AND courier_id=? AND status='assigned'",
        (oid, user["id"]))
    if cur.rowcount:
        adjust_credit(conn, user["id"], CONFIG["credit_cancel"], "接单后取消", oid)
        log_order(conn, oid, "courier_cancel", "代取方取消接单（语音）", user["id"])
        notify(conn, o["publisher_id"], "代取方取消接单",
               f"{user['name']} 取消接单：{o['order_no']}，订单回到大厅", f"/order/{oid}")
        conn.commit()
        return f"✅ 已取消接单，扣除 {CONFIG['credit_cancel']} 信用分。"
    return "这单已不能取消接单（可能已取件，或不是你接的）。"


def _execute_report_delay(conn, user, oid, minutes, reason):
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["courier_id"] != user["id"] or o["status"] != "assigned":
        return "当前状态不能报备延误（需要是你已接、未取件的单）。"
    if o["report_count"] >= CONFIG["report_max_times"]:
        return "该订单报备次数已用完。"
    minutes = max(1, min(int(minutes or CONFIG["report_grace_min"]), 120))
    conn.execute("UPDATE orders SET extend_seconds=extend_seconds+?, report_count=report_count+1 "
                 "WHERE id=?", (minutes * 60, oid))
    log_order(conn, oid, "reported_delay",
              f"报备延误：{reason or '未填原因'}（顺延 {minutes} 分钟，语音）", user["id"])
    notify(conn, o["publisher_id"], "代取方报备延误",
           f"{user['name']} 报备延误：{o['order_no']}（顺延 {minutes} 分钟）", f"/order/{oid}")
    conn.commit()
    return f"✅ 已报备，取件时间顺延 {minutes} 分钟，期间不提醒、不扣分。"


def _execute_review(conn, user, oid, rating, comment):
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["status"] != "completed":
        return "订单未完成，不能评价。"
    if user["id"] == o["publisher_id"]:
        reviewee = o["courier_id"]
    elif user["id"] == o["courier_id"]:
        reviewee = o["publisher_id"]
    else:
        return "你不是该订单参与方。"
    if query_one(conn, "SELECT id FROM reviews WHERE order_id=? AND reviewer_id=?", (oid, user["id"])):
        return "你已经评价过这单了。"
    conn.execute(
        "INSERT INTO reviews(order_id,reviewer_id,reviewee_id,rating,comment,created_at)"
        " VALUES(?,?,?,?,?,?)", (oid, user["id"], reviewee, rating, comment or "", now_ts()))
    if rating >= 4:
        adjust_credit(conn, reviewee, CONFIG["credit_good_review"], "完成且好评", oid)
    elif rating <= 2:
        adjust_credit(conn, reviewee, CONFIG["credit_bad_review"], "差评", oid)
    log_order(conn, oid, "reviewed", f"{rating} 星评价（语音）", user["id"])
    notify(conn, reviewee, "收到新评价", f"{user['name']} 给你 {rating} 星评价", f"/order/{oid}")
    conn.commit()
    return f"✅ 已评价 {rating} 星，谢谢反馈！对方可在其公开主页看到。"


def _execute_report(conn, user, oid, reason):
    conn.execute(
        "INSERT INTO reports(order_id,reporter_id,reason,status,created_at)"
        " VALUES(?,?,?,?,?)", (oid, user["id"], reason, "pending", now_ts()))
    log_order(conn, oid, "reported", "用户举报：" + reason, user["id"])
    admin = query_one(conn, "SELECT id FROM users WHERE role='admin'")
    if admin:
        notify(conn, admin["id"], "收到新举报",
               f"{user['name']} 举报了一个订单", "/admin/reports")
    conn.commit()
    return "✅ 举报已提交，等待管理员审核。"


# ---------- 动作入口（返回 (回复, 新状态)） ----------
def _start_accept(conn, user):
    ok, msg = can_accept(user)
    if not ok:
        return msg, None
    if active_orders(conn, user["id"]) >= accept_limit_for(user):
        return (f"你已有 {active_orders(conn, user['id'])} 个进行中订单，"
                f"达到上限（{accept_limit_for(user)} 单），先完成再抢单。", None)
    pending = [o for o in query(conn, "SELECT * FROM orders WHERE status='pending'")
               if o["publisher_id"] != user["id"]]
    if not pending:
        return "当前没有待接订单，去「大厅」看看或等新单吧。", None
    best = rank_orders(conn, user["id"], pending)[0]
    best["station_name"] = _station_name(conn, best["station_id"])
    msg = (f"帮你找到最合适的一单：\n{_fmt_order(best)}\n"
           f"{_explain_order(conn, user, best)}\n"
           f"确认接单吗？回复「是」或「否」")
    return msg, {"kind": "confirm", "action": "accept", "order_id": best["id"]}


def _start_confirm_receipt(conn, user, text):
    m = re.search(r"(KD\d{8,})", text)
    if m:
        o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
        oid = o["id"] if o else None
    else:
        oid = (_latest_order(conn, user["id"], "publisher_id", ("picked",)) or {}).get("id")
    if not oid:
        return "你现在没有待确认收货的订单（代取方取件后，由你确认完成）。", None
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    return (f"确认收货订单 {o['order_no']}（{o.get('item') or '未写物品'}）吗？确认后订单完成、可互评。回复「是」确认。",
            {"kind": "confirm", "action": "confirm_receipt", "order_id": oid})


def _start_cancel_order(conn, user, text):
    m = re.search(r"(KD\d{8,})", text)
    if m:
        o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
        oid = o["id"] if o else None
    else:
        oid = (_latest_order(conn, user["id"], "publisher_id", ("pending",)) or {}).get("id")
    if not oid:
        return "你现在没有待撤回的订单。", None
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    return (f"确认撤回订单 {o['order_no']}（{o.get('item') or '未写物品'} · ¥{o['reward']}）吗？回复「是」确认。",
            {"kind": "confirm", "action": "cancel_order", "order_id": oid})


def _start_courier_cancel(conn, user, text):
    m = re.search(r"(KD\d{8,})", text)
    if m:
        o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
        oid = o["id"] if o else None
    else:
        oid = (_latest_order(conn, user["id"], "courier_id", ("assigned",)) or {}).get("id")
    if not oid:
        return "你现在没有进行中的接单。", None
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    return (f"取消接单会扣 {CONFIG['credit_cancel']} 信用分。确认取消订单 {o['order_no']}？回复「是」确认。",
            {"kind": "confirm", "action": "courier_cancel", "order_id": oid})


def _start_delay(conn, user, text):
    m = re.search(r"(KD\d{8,})", text)
    if m:
        o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
        oid = o["id"] if o else None
    else:
        oid = (_latest_order(conn, user["id"], "courier_id", ("assigned",)) or {}).get("id")
    if not oid:
        return "你现在没有可报备延误的订单（需要是你已接、未取件的单）。", None
    o = query_one(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    if o["courier_id"] != user["id"] or o["status"] != "assigned":
        return "这单当前不能报备延误。", None
    if o["report_count"] >= CONFIG["report_max_times"]:
        return "这单报备次数已用完。", None
    m2 = re.search(r"(\d{1,3})\s*(?:分钟|分)", text)
    minutes = int(m2.group(1)) if m2 else CONFIG["report_grace_min"]
    m3 = re.search(r"(?:，|,)\s*(.+)", text)
    reason = m3.group(1).strip() if m3 else None
    return (f"确认对订单 {o['order_no']} 报备延误、顺延 {minutes} 分钟吗？回复「是」确认。",
            {"kind": "confirm", "action": "report_delay", "order_id": oid,
             "minutes": minutes, "reason": reason})


def _start_review(conn, user, text):
    oid = reviewee_id = reviewee_name = None
    m = re.search(r"(KD\d{8,})", text)
    if m:
        o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
        if not o:
            return "没找到订单 " + m.group(1), None
        if o["status"] != "completed":
            return "这单还没完成，不能评价。", None
        if user["id"] == o["publisher_id"]:
            reviewee_id = o["courier_id"]
        elif user["id"] == o["courier_id"]:
            reviewee_id = o["publisher_id"]
        else:
            return "你不是这单的参与方。", None
        oid = o["id"]
        rv = query_one(conn, "SELECT name FROM users WHERE id=?", (reviewee_id,))
        reviewee_name = rv["name"] if rv else ""
    else:
        m = re.search(r"(?:给|评|评价)\s*([一-鿿]{2,4})", text)
        if not m:
            return "给谁评价？（说「给 李四 5 星」或「评价订单 KD…」）", None
        rv = query_one(conn, "SELECT id,name FROM users WHERE name=? AND role='user'", (m.group(1),))
        if not rv:
            return f"没找到用户「{m.group(1)}」。", None
        o = query_one(conn,
            "SELECT * FROM orders WHERE status='completed' AND "
            "((publisher_id=? AND courier_id=?) OR (publisher_id=? AND courier_id=?)) "
            "AND NOT EXISTS (SELECT 1 FROM reviews WHERE order_id=orders.id AND reviewer_id=?) "
            "ORDER BY completed_at DESC LIMIT 1",
            (user["id"], rv["id"], rv["id"], user["id"], user["id"]))
        if not o:
            return f"你和「{rv['name']}」没有待评价的已完成订单。", None
        oid = o["id"]
        reviewee_id = rv["id"]
        reviewee_name = rv["name"]

    rating = None
    m = re.search(r"([1-5一二三四五])\s*星", text)
    if m:
        rating = _CN_MAP.get(m.group(1), int(m.group(1)) if m.group(1).isdigit() else None)
    comment = None
    m = re.search(r"(?:，|,|。)\s*(.+)", text)
    if m:
        comment = m.group(1).strip()

    state = {"kind": "review", "order_id": oid, "reviewee_id": reviewee_id,
             "reviewee_name": reviewee_name, "rating": rating, "comment": comment}
    if rating is None:
        return f"给「{reviewee_name}」评几星？（1~5，例如「5」）", state
    if comment is None:
        return "留一句评语吧（回复「跳过」可不填）", state
    return _execute_review(conn, user, oid, rating, comment), None


def _start_report(conn, user, text):
    m = re.search(r"(KD\d{8,})", text)
    if not m:
        return "举报哪一单？请带上订单号，如「举报订单 KD…」。", None
    o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
    if not o:
        return "没找到订单 " + m.group(1), None
    after = re.sub(r"(举报|投诉)?\s*订单?\s*KD\d{8,}\s*[，,]?\s*[:：]?\s*", "", text).strip()
    if not after:
        return "举报原因是什么？（例如：信息不实）", {"kind": "report", "order_id": o["id"], "reason": None}
    return (f"确认举报订单 {o['order_no']}？原因：{after}。回复「是」提交。",
            {"kind": "report", "order_id": o["id"], "reason": after})


# ---------- 信息查询 ----------
def _do_hall(conn, user, text):
    pending = [o for o in query(conn, "SELECT * FROM orders WHERE status='pending'")
               if o["publisher_id"] != user["id"]]
    st = _match_station(conn, text)
    if st:
        pending = [o for o in pending if o["station_id"] == st["id"]]
    only_urgent = any(k in text for k in ["紧急", "加急", "急单", "急"])
    if only_urgent:
        pending = [o for o in pending if o["urgent"]]
    if not pending:
        tag = ("紧急" if only_urgent else "") + (st["name"] if st else "")
        return ("当前没有符合条件的待接订单。" + (f"（筛选：{tag}）" if tag else ""))
    ranked = rank_orders(conn, user["id"], pending)
    smap = {s["id"]: s["name"] for s in _stations(conn)}
    lines = [f"📋 待接订单（共 {len(ranked)} 单）："]
    for o in ranked[:5]:
        o["station_name"] = smap.get(o["station_id"], "未指定")
        lines.append("· " + _fmt_order(o))
    if len(ranked) > 5:
        lines.append(f"… 还有 {len(ranked) - 5} 单")
    lines.append("💡 " + _explain_order(conn, user, ranked[0]))
    return "\n".join(lines)


def _do_my_orders(conn, user):
    rows = query(conn, "SELECT * FROM orders WHERE publisher_id=? ORDER BY created_at DESC LIMIT 5", (user["id"],))
    if not rows:
        return "你还没有发布过订单，试试说「发单」。"
    smap = {s["id"]: s["name"] for s in _stations(conn)}
    lines = ["📦 你发布的订单："]
    for o in rows:
        o["station_name"] = smap.get(o["station_id"], "未指定")
        lines.append("· " + _fmt_order(o))
    return "\n".join(lines)


def _do_my_tasks(conn, user):
    rows = query(conn, "SELECT * FROM orders WHERE courier_id=? ORDER BY created_at DESC LIMIT 5", (user["id"],))
    if not rows:
        return "你还没有接过单，试试说「接单」。"
    smap = {s["id"]: s["name"] for s in _stations(conn)}
    lines = ["🛵 你接的订单："]
    for o in rows:
        o["station_name"] = smap.get(o["station_id"], "未指定")
        lines.append("· " + _fmt_order(o))
    return "\n".join(lines)


def _do_credit(conn, user):
    lv = credit_level(user["credit_score"])
    lines = [f"💳 当前信用分：{user['credit_score']} 分（{LEVEL_CN[lv]}）"]
    logs = query(conn, "SELECT * FROM credit_logs WHERE user_id=? ORDER BY created_at DESC LIMIT 5", (user["id"],))
    if logs:
        lines.append("最近记录：")
        for l in logs:
            lines.append(f"· {l['change']:+d} 分（{l['reason']}）")
    return "\n".join(lines)


def _do_order_status(conn, text):
    m = re.search(r"(KD\d{8,})", text)
    if not m:
        return "没找到订单号，请带上订单号，如「订单 KD…」。"
    o = query_one(conn, "SELECT * FROM orders WHERE order_no=?", (m.group(1),))
    if not o:
        return f"没有找到订单 {m.group(1)}。"
    o["station_name"] = _station_name(conn, o["station_id"])
    lines = [f"订单 {o['order_no']}", f"状态：{STATUS_CN.get(o['status'], o['status'])}",
             f"站点：{o['station_name']} · 物品：{o.get('item') or '未填写'} · ¥{o['reward']}"]
    logs = query(conn, "SELECT * FROM order_logs WHERE order_id=? ORDER BY created_at DESC LIMIT 4", (o["id"],))
    if logs:
        lines.append("动态：")
        for l in logs:
            lines.append(f"· {l['detail']}")
    return "\n".join(lines)


# ---------- 状态机处理 ----------
def _execute(conn, user, state):
    action = state.get("action")
    oid = state.get("order_id")
    if action == "accept":
        return _execute_accept(conn, user, oid)
    if action == "confirm_receipt":
        return _execute_confirm_receipt(conn, user, oid)
    if action == "cancel_order":
        return _execute_cancel_order(conn, user, oid)
    if action == "courier_cancel":
        return _execute_courier_cancel(conn, user, oid)
    if action == "report_delay":
        return _execute_report_delay(conn, user, oid, state.get("minutes"), state.get("reason"))
    return "这个操作已经失效，说「帮助」看看我能做什么～"


def _handle_confirm(conn, user, text, state):
    if _is_yes(text):
        return _execute(conn, user, state), None
    if _is_no(text):
        return "好的，已取消。", None
    return "请回复「是」确认，或「否」取消。", state


def _handle_review(conn, user, text, state):
    if state.get("rating") is None:
        m = re.search(r"([1-5一二三四五])", text)
        if m:
            state["rating"] = _CN_MAP.get(m.group(1), int(m.group(1)) if m.group(1).isdigit() else None)
        if state.get("rating") is None:
            return "评几星？（1~5，例如「5」）", state
        if state.get("comment") is None:
            return "留一句评语吧（回复「跳过」可不填）", state
    if state.get("comment") is None:
        state["comment"] = "" if text.strip() in ("跳过", "不用", "算了") else text.strip()
    return _execute_review(conn, user, state["order_id"],
                           state["rating"], state["comment"]), None


def _handle_report(conn, user, text, state):
    if state.get("reason") is None:
        state["reason"] = text.strip()
        if not state["reason"]:
            return "举报原因是什么？", state
        o = query_one(conn, "SELECT * FROM orders WHERE id=?", (state["order_id"],))
        return (f"确认举报订单 {o['order_no']}？原因：{state['reason']}。回复「是」提交，或「否」取消。", state)
    if _is_yes(text):
        return _execute_report(conn, user, state["order_id"], state["reason"]), None
    if _is_no(text):
        return "好的，已取消举报。", None
    return "请回复「是」提交举报，或「否」取消。", state


def _handle_publish(conn, user, text, state):
    merged = dict(state)
    cur = _missing(merged)
    merged.update(_parse_publish(conn, text))
    if cur == "station_id" and "station_id" not in merged:
        sts = _stations(conn)
        m = re.fullmatch(r"\s*(\d+)\s*", text)
        if m and 1 <= int(m.group(1)) <= len(sts):
            merged["station_id"] = sts[int(m.group(1)) - 1]["id"]
        elif _last_station(conn, user["id"]) and "上次" in text:
            merged["station_id"] = _last_station(conn, user["id"])
        else:
            return "没听清是哪个站点，" + _next_question(conn, merged), merged
    if cur == "item" and "item" not in merged:
        merged["item"] = text.strip()
    if cur == "pickup_code" and "pickup_code" not in merged:
        merged["pickup_code"] = text.strip()
    if cur == "reward" and "reward" not in merged:
        money = _parse_money(text)
        if money is None:
            return "报酬是多少元？（例如 3 或 三块）", merged
        merged["reward"] = money
    if _missing(merged) is None:
        return _do_publish(conn, user, merged), None
    return _next_question(conn, merged), merged


def _do_publish(conn, user, draft):
    ok, msg = can_publish(user)
    if not ok:
        return msg
    order_no = "KD" + time.strftime("%m%d%H%M%S") + str(random.randint(10, 99))
    conn.execute(
        "INSERT INTO orders(order_no,publisher_id,station_id,pickup_code,item,reward,"
        "description,urgent,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (order_no, user["id"], draft["station_id"], draft["pickup_code"],
         draft.get("item", ""), draft.get("reward", 0), draft.get("description", ""),
         int(draft.get("urgent", 0)), "pending", now_ts()))
    oid = conn.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    log_order(conn, oid, "created", "发布需求（语音）")
    _set_last_publish(conn, user["id"], draft["station_id"], draft.get("description", ""))
    notify_couriers(conn, user["id"], "有新订单待接",
                    f"{user['name']} 发布了新需求「{draft.get('item', '')}」，"
                    f"协商酬劳 ¥{draft.get('reward', 0)}，快来抢单",
                    f"/order/{oid}", f"new_order_{oid}")
    conn.commit()
    return (f"✅ 发布成功！订单号 {order_no}\n"
            f"站点：{_station_name(conn, draft['station_id'])} · 物品：{draft.get('item', '')} · ¥{draft.get('reward', 0)}\n"
            f"取件码：{draft['pickup_code']}\n现在到「大厅」就能看到它，随时说「撤回」可取消。")


# ---------- 主动提醒 ----------
def proactive(conn, user):
    """打开聊天时的主动提醒，无则返回 None"""
    msgs = []
    picked = query(conn, "SELECT * FROM orders WHERE publisher_id=? AND status='picked'", (user["id"],))
    if picked:
        msgs.append(f"你有 {len(picked)} 单已取件，记得说「确认收货」完成订单")
    assigned = query(conn, "SELECT * FROM orders WHERE courier_id=? AND status='assigned'", (user["id"],))
    now = now_ts()
    for o in assigned:
        age = now - (o["accepted_at"] or now) - (o["extend_seconds"] or 0)
        if age >= (CONFIG["remind_min"] - 15) * 60:
            msgs.append(f"订单 {o['order_no']} 取件快超时了，抓紧去取（或说「报备延误」）")
            break
    if msgs:
        return "👋 提醒你：\n" + "\n".join("· " + m for m in msgs) + "\n\n"
    return None


# ---------- 主入口 ----------
def _dispatch(conn, user, text):
    if _is_publish(text):
        d = _parse_publish(conn, text)
        if "station_id" not in d and d:
            last = _last_station(conn, user["id"])
            if last:
                d["station_id"] = last
        if _missing(d) is None:
            return _do_publish(conn, user, d), None
        return "好的，我来帮你发单～\n" + _next_question(conn, d), {"kind": "publish", **d}
    if _is_accept(text):
        return _start_accept(conn, user)
    if _is_hall(text):
        return _do_hall(conn, user, text), None
    if _is_my_orders(text):
        return _do_my_orders(conn, user), None
    if _is_my_tasks(text):
        return _do_my_tasks(conn, user), None
    if _is_credit(text):
        return _do_credit(conn, user), None
    if _is_confirm_receipt(text):
        return _start_confirm_receipt(conn, user, text)
    if _is_report_delay(text):
        return _start_delay(conn, user, text)
    if _is_courier_cancel(text):
        return _start_courier_cancel(conn, user, text)
    if _is_cancel_order(text):
        return _start_cancel_order(conn, user, text)
    if _is_review(text):
        return _start_review(conn, user, text)
    if _is_report(text):
        return _start_report(conn, user, text)
    if re.search(r"KD\d{8,}", text) or ("订单" in text and "我的" not in text):
        return _do_order_status(conn, text), None
    if _is_help(text):
        return HELP, None
    return ("这个我还没听懂😅 你可以：\n"
            "· 发单 / 接单 / 大厅\n"
            "· 确认收货 / 报备延误 / 撤回 / 取消接单\n"
            "· 评价 / 举报 / 我的订单 / 信用分\n"
            "输入「帮助」看完整菜单～"), None


def handle_message(conn, user, text, state):
    """处理一条用户消息，返回 (回复, 新状态)。state=None 表示无进行中流程。"""
    text = text.strip()
    if not text:
        return "想说点什么？输入「帮助」看看～", state

    if state is not None:
        kind = state.get("kind")
        if _is_cancel(text):
            return "好的，已取消当前操作。", None
        if _is_help(text):
            return HELP, state
        if kind == "confirm":
            return _handle_confirm(conn, user, text, state)
        if kind == "review":
            return _handle_review(conn, user, text, state)
        if kind == "report":
            return _handle_report(conn, user, text, state)
        if kind == "publish":
            return _handle_publish(conn, user, text, state)
        return _dispatch(conn, user, text)

    return _dispatch(conn, user, text)
