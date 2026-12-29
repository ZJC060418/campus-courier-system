# -*- coding: utf-8 -*-
"""推荐机制：基于历史接单站点做轻量匹配打分（可解释）

score = 站点匹配×3 + 履约率×2 + 时间新鲜度×1 - 当前负载×1
排序  = 紧急单置顶 → 同站点高分优先 → 同区域次优先 → 普通订单（按时间）
"""
from config import CONFIG
from db import query_one, query, now_ts


def courier_top_stations(conn, courier_id, days=30, limit=3):
    cutoff = now_ts() - days * 86400
    rows = query(conn,
        "SELECT station_id FROM courier_station_stats "
        "WHERE courier_id=? AND last_taken_at>=? "
        "GROUP BY station_id ORDER BY SUM(order_count) DESC LIMIT ?",
        (courier_id, cutoff, limit))
    return {r["station_id"] for r in rows}


def courier_fulfill_rate(conn, courier_id):
    done = query_one(conn, "SELECT COUNT(*) c FROM orders WHERE courier_id=? AND status='completed'",
                     (courier_id,))["c"]
    bad = query_one(conn,
        "SELECT COUNT(*) c FROM orders WHERE courier_id=? AND (released_count>0 OR status IN ('cancelled','expired'))",
        (courier_id,))["c"]
    total = done + bad
    return done / total if total else 0.5


def active_orders(conn, courier_id):
    return query_one(conn,
        "SELECT COUNT(*) c FROM orders WHERE courier_id=? AND status IN ('assigned','picked')",
        (courier_id,))["c"]


def _score(order, top, fulfill, load, now):
    w = CONFIG
    station_match = 1 if order["station_id"] in top else 0
    age_h = (now - order["created_at"]) / 3600.0
    freshness = max(0.0, 1.0 - age_h / 24.0)
    return station_match * w["w_station"] + fulfill * w["w_fulfill"] \
        + freshness * w["w_fresh"] - load * w["w_load"]


def rank_orders(conn, courier_id, orders):
    """orders: list[dict]，返回按推荐规则排序后的 list[dict]（附 score）"""
    top = courier_top_stations(conn, courier_id)
    fulfill = courier_fulfill_rate(conn, courier_id)
    load = active_orders(conn, courier_id)
    now = now_ts()
    scored = []
    for o in orders:
        o = dict(o)
        o["score"] = round(_score(o, top, fulfill, load, now), 1)
        o["matched"] = o["station_id"] in top
        scored.append(o)
    scored.sort(key=lambda o: (-o["urgent"], -o["score"], o["created_at"]))
    return scored
