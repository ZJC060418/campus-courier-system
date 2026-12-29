# -*- coding: utf-8 -*-
"""超时自动处理：定时扫描 + 页面访问懒检查（双保险）

- 待接单：超过 N 分钟无人接单 → 自动关闭（expired）
- 已接单：超过 T1 未取件 → 提醒 + 扣分（最多 remind_limit 次）；超过 T2 → 自动释放回抢单池 + 扣分
- 延误报备：代取方报备后顺延取件时间，顺延期内不提醒、不扣分、不释放
"""
import time
from config import CONFIG
from db import query, now_ts
from logic import adjust_credit, log_order, notify


def check_timeouts(conn):
    """扫描并处理超时订单，返回本次执行的动作列表。调用方负责 commit。

    去重说明：SQLite 不支持 SELECT ... FOR UPDATE，但同一时刻只有一个写事务，
    且下面的更新都带「条件 WHERE + 期望值」乐观锁 + timeout_processed 标记，
    配合通知 dedup_key，可保证同一超时事件不重复扣分、不重复发通知。
    """
    now = time.time()
    cfg = CONFIG
    acts = []

    # 1) 待接单超时 → 自动关闭（status 变更即天然幂等）
    for o in query(conn, "SELECT * FROM orders WHERE status='pending'"):
        if now - o["created_at"] > cfg["accept_timeout_min"] * 60:
            conn.execute(
                "UPDATE orders SET status='expired', close_reason='accept_timeout' "
                "WHERE id=? AND status='pending'", (o["id"],))
            log_order(conn, o["id"], "expired", "超时无人接单，自动关闭")
            notify(conn, o["publisher_id"], "订单超时关闭",
                   f"你的订单 {o['order_no']} 超时无人接单，已自动关闭",
                   f"/order/{o['id']}", f"order_{o['id']}_expired")
            acts.append(("expired", o["id"]))

    # 2) 已接单超时 → 提醒 / 释放（报备延误会顺延取件时间）
    for o in query(conn, "SELECT * FROM orders WHERE status='assigned'"):
        age = now - (o["accepted_at"] or now) - (o["extend_seconds"] or 0)
        if age > cfg["release_min"] * 60:
            cur = conn.execute(
                "UPDATE orders SET status='pending', courier_id=NULL, accepted_at=NULL, "
                "released_count=released_count+1, extend_seconds=0, report_count=0, "
                "timeout_processed=1 WHERE id=? AND status='assigned' AND timeout_processed=0",
                (o["id"],))
            if cur.rowcount:
                if o["courier_id"]:
                    adjust_credit(conn, o["courier_id"], cfg["credit_timeout_release"],
                                  "严重超时自动释放", o["id"])
                log_order(conn, o["id"], "released", "严重超时，自动释放回抢单池")
                notify(conn, o["courier_id"], "订单被自动释放",
                       f"你接的订单 {o['order_no']} 严重超时，已自动释放并扣分",
                       f"/order/{o['id']}", f"order_{o['id']}_released")
                notify(conn, o["publisher_id"], "订单回到大厅",
                       f"订单 {o['order_no']} 因代取方严重超时被释放，重新进入大厅",
                       f"/order/{o['id']}", f"order_{o['id']}_released")
                acts.append(("released", o["id"]))
        elif o["remind_count"] < cfg["remind_limit"]:
            next_remind = cfg["remind_min"] * 60 + o["remind_count"] * cfg["remind_interval_min"] * 60
            if age >= next_remind:
                cur = conn.execute(
                    "UPDATE orders SET remind_count=remind_count+1 "
                    "WHERE id=? AND remind_count=? AND status='assigned'",
                    (o["id"], o["remind_count"]))
                if cur.rowcount:
                    if o["courier_id"]:
                        adjust_credit(conn, o["courier_id"], cfg["credit_timeout_remind"],
                                      "接单后超时未取件", o["id"])
                    log_order(conn, o["id"], "reminded", "超时提醒")
                    notify(conn, o["courier_id"], "取件快超时",
                           f"你接的订单 {o['order_no']} 取件快超时了，抓紧去取",
                           f"/order/{o['id']}", f"order_{o['id']}_remind")
                    acts.append(("reminded", o["id"]))

    conn.commit()
    return acts


def cleanup_notifications(conn):
    """清理堆积的通知：删除 30 天前的，并每人最多保留最近 50 条。"""
    cutoff = now_ts() - 30 * 86400
    conn.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff,))
    # 每人最多保留最近 50 条（超出部分按时间倒序删除最旧的）
    for r in query(conn, "SELECT DISTINCT user_id FROM notifications"):
        conn.execute(
            "DELETE FROM notifications WHERE user_id=? AND id NOT IN "
            "(SELECT id FROM notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 50)",
            (r["user_id"], r["user_id"]))
    conn.commit()


def start_scheduler():
    """APScheduler 定时扫描（懒检查已兜底，这里失败不影响主流程）"""
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from db import get_db

        def timeout_job():
            conn = get_db()
            try:
                check_timeouts(conn)
            finally:
                conn.close()

        def cleanup_job():
            conn = get_db()
            try:
                cleanup_notifications(conn)
            finally:
                conn.close()

        sched = BackgroundScheduler(daemon=True)
        sched.add_job(timeout_job, "interval", minutes=1, id="timeout_scan")
        sched.add_job(cleanup_job, "interval", minutes=30, id="cleanup_notifications")
        sched.start()
        return sched
    except Exception as e:  # noqa: BLE001
        print("[scheduler] APScheduler 启动失败（不影响懒检查）:", e)
        return None
