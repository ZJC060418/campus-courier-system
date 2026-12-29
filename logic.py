# -*- coding: utf-8 -*-
"""共享业务逻辑：订单日志、信用分调整、权限判断"""
from config import CONFIG
from db import now_ts
from mail import send_notify_email


def log_order(conn, order_id, action, detail="", actor_id=None):
    conn.execute(
        "INSERT INTO order_logs(order_id, action, detail, actor_id, created_at)"
        " VALUES(?,?,?,?,?)",
        (order_id, action, detail, actor_id, now_ts()))


def notify(conn, user_id, title, body="", link="", dedup_key=None):
    """写入一条站内通知，并按配置附带邮件推送。不 commit，由调用方提交。

    dedup_key：同一订单+同一事件类型只保留一条，避免重复推送刷屏。
    """
    if not user_id:
        return
    if dedup_key:
        exists = conn.execute(
            "SELECT 1 FROM notifications WHERE user_id=? AND dedup_key=? LIMIT 1",
            (user_id, dedup_key)).fetchone()
        if exists:
            return
    conn.execute(
        "INSERT INTO notifications(user_id,title,body,link,dedup_key,is_read,created_at)"
        " VALUES(?,?,?,?,?,0,?)",
        (user_id, title, body, link, dedup_key, now_ts()))

    # 邮件推送：仅 email_enabled + email_notifications 都为 True 且用户已留邮箱时；失败不阻断业务
    if CONFIG.get("email_enabled") and CONFIG.get("email_notifications"):
        try:
            row = conn.execute("SELECT email FROM users WHERE id=?", (user_id,)).fetchone()
            if row and row["email"]:
                send_notify_email(row["email"], title, body or title)
        except Exception:  # noqa: BLE001
            pass


def notify_couriers(conn, exclude_user_id, title, body="", link="", dedup_key=None):
    """向所有普通用户（潜在代取方）广播一条通知，排除 exclude_user_id（发布者本人）。

    用于「发布新订单」时推送待抢任务。不 commit，由调用方提交。
    """
    rows = conn.execute(
        "SELECT id FROM users WHERE role='user' AND id!=?", (exclude_user_id,)).fetchall()
    for r in rows:
        notify(conn, r["id"], title, body, link, dedup_key)


def credit_level(score):
    if score >= CONFIG["level_normal"]:
        return "normal"
    if score >= CONFIG["level_warn"]:
        return "warn"
    if score >= CONFIG["level_restricted"]:
        return "restricted"
    return "frozen"


LEVEL_CN = {"normal": "正常", "warn": "提醒/限期改善", "restricted": "限制发布/接单", "frozen": "冻结"}


def masked_phone(p):
    """手机号脱敏：138****1234（为空/异常返回原样）"""
    if not p or len(p) < 7:
        return p or ""
    return p[:3] + "****" + p[-4:]


def credit_category_of(reason):
    """把信用变动原因归类为固定类型，便于流水详情展示。"""
    r = reason or ""
    if "好评" in r:
        return "好评加分"
    if "差评" in r:
        return "差评"
    if "未付款" in r:
        return "未付款处罚"
    if "举报" in r:
        return "举报处罚"
    if "申诉返还" in r or "返还" in r:
        return "申诉返还"
    if "取消" in r:
        return "取消接单"
    if "超时" in r or "释放" in r:
        return "超时自动扣分"
    return "其他"


def audit(conn, user_id, action, object_type=None, object_id=None, detail="", ip=""):
    """写入不可删除的审计日志。不 commit，由调用方提交。"""
    conn.execute(
        "INSERT INTO audit_logs(user_id,action,object_type,object_id,detail,ip,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (user_id, action, object_type, object_id, detail, ip, now_ts()))


def accept_limit_for(user):
    """接单上限：管理员单独设置 > 信用≥90 放宽 > 默认。"""
    if user.get("accept_limit") is not None:
        return int(user["accept_limit"])
    if user.get("credit_score", 0) >= CONFIG["level_normal"]:
        return CONFIG["high_credit_accept_limit"]
    return CONFIG["default_accept_limit"]


def adjust_credit(conn, user_id, delta, reason, order_id=None, category=None):
    """调整信用分并写日志；达到违约阈值时自动限制接单。不 commit，由调用方提交。"""
    row = conn.execute("SELECT credit_score FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return None
    before = row["credit_score"]
    after = max(0, min(200, before + delta))
    conn.execute("UPDATE users SET credit_score=? WHERE id=?", (after, user_id))
    conn.execute(
        "INSERT INTO credit_logs(user_id, change, before, after, reason, category, order_id, created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (user_id, delta, before, after, reason, category or credit_category_of(reason),
         order_id, now_ts()))

    # 30 天内累计严重违约 ≥ 阈值 → 限制接单 N 天
    if reason in CONFIG.get("violation_reasons", []):
        cutoff = now_ts() - 30 * 86400
        ph = ",".join("?" * len(CONFIG["violation_reasons"]))
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM credit_logs WHERE user_id=? AND reason IN (%s) AND created_at>=?"
            % ph,
            (user_id, *CONFIG["violation_reasons"], cutoff)).fetchone()["c"]
        if cnt >= CONFIG["violation_limit"]:
            until = now_ts() + CONFIG["violation_ban_days"] * 86400
            conn.execute("UPDATE users SET restricted_until=? WHERE id=?", (until, user_id))
    return after


def can_publish(user):
    if user.get("role") == "admin":
        return False, "管理员只负责系统管理，不参与发布订单"
    lv = credit_level(user["credit_score"])
    if lv in ("restricted", "frozen"):
        return False, "信用分过低，暂不能发布订单"
    return True, ""


def can_accept(user):
    if user.get("role") == "admin":
        return False, "管理员只负责系统管理，不参与接单"
    lv = credit_level(user["credit_score"])
    if lv == "frozen":
        return False, "账号已冻结，请联系管理员"
    if lv == "restricted":
        return False, "信用分过低，暂不能接单"
    if user.get("restricted_until") and user["restricted_until"] > now_ts():
        return False, "因近期多次违约，暂被限制接单"
    return True, ""
