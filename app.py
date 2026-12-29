# -*- coding: utf-8 -*-
"""校园快递代取管理系统 —— Flask 主应用

数据模型：users / orders / stations / credit_logs / courier_station_stats
          reviews / reports / order_logs / settings
"""
import os
import time
import random
import secrets
import threading
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, g, send_from_directory, jsonify, abort)
from werkzeug.utils import secure_filename

from config import CONFIG
from db import (get_db, query, query_one, init_db, seed_db, now_ts, hash_pw, verify_pw)
from logic import (adjust_credit, log_order, notify, notify_couriers, can_accept,
                   can_publish, credit_level, LEVEL_CN, masked_phone, audit, accept_limit_for)
from recommend import rank_orders
from scheduler import check_timeouts, cleanup_notifications
from chat import handle_message, proactive
from mail import send_code_email

app = Flask(__name__)
# 会话密钥：优先读环境变量 SECRET_KEY（公网部署务必设置）；否则每次启动随机生成。
# 随机生成意味着重启后所有登录态失效（需重新登录），本地演示可接受。
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, CONFIG["upload_folder"])
os.makedirs(UPLOAD_DIR, exist_ok=True)


def _save_upload(file):
    """保存上传的凭证/截图，返回文件名；失败返回 '!ext' / '!size' / None。"""
    if not file or not file.filename:
        return None
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in CONFIG["allowed_upload_exts"]:
        return "!ext"
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size > CONFIG["max_upload_size"]:
        return "!size"
    fname = f"{int(time.time())}_{random.randint(1000, 9999)}.{ext}"
    file.save(os.path.join(UPLOAD_DIR, fname))
    return fname


# ---- CSRF 防护：会话内随机 token，所有 POST 表单经 base.html 自动携带 ----
def get_csrf_token():
    tok = session.get("csrf_token")
    if not tok:
        tok = secrets.token_hex(16)
        session["csrf_token"] = tok
    return tok


# ---- 登录暴力破解防护：进程内失败计数 + 锁定（重启清零，公网可用反向代理层再兜底）----
_login_fails = {}          # account -> [fail_count, lock_until_ts]
_login_lock = threading.Lock()

STATUS_CN = {
    "pending": "待接单", "assigned": "已接单", "picked": "已取件",
    "delivered": "已送达", "completed": "已完成", "cancelled": "已取消",
    "expired": "已失效",
}

# 状态页签分组（「我发布的 / 我接的单」共用）
STATUS_GROUPS = {
    "active": ["pending", "assigned", "picked", "delivered"],
    "done": ["completed"],
    "closed": ["cancelled", "expired"],
}


# ---------- 基础设施 ----------
@app.before_request
def _before():
    g.db = get_db()
    # 懒检查：即使定时器没跑，访问页面时也会补做超时处理（双保险）
    try:
        check_timeouts(g.db)
    except Exception:  # noqa: BLE001
        pass


@app.before_request
def _csrf_protect():
    """所有写请求（POST 等）校验 CSRF token，防止跨站请求伪造。"""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        token = session.get("csrf_token")
        sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken")
        if not token or not sent or not secrets.compare_digest(token, sent):
            flash("请求校验失败，请刷新页面后重试", "error")
            return redirect(request.referrer or url_for("index"))


@app.teardown_request
def _teardown(exc):
    db = getattr(g, "db", None)
    if db:
        db.close()


@app.context_processor
def _inject():
    u = current_user()
    unread = 0
    if u:
        unread = query_one(g.db, "SELECT COUNT(*) c FROM notifications WHERE user_id=? AND is_read=0",
                           (u["id"],))["c"]
    return dict(u=u, STATUS_CN=STATUS_CN, LEVEL_CN=LEVEL_CN,
                credit_level=credit_level, now_ts=now_ts, unread=unread,
                paginate_url=paginate_url, csrf_token=get_csrf_token())


app.jinja_env.filters["dt"] = lambda ts: time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""

PER_PAGE = 20


def paginate(rows, per_page=PER_PAGE):
    """对已加载的列表做内存分页，返回 (当前页数据, page, pages, total)。"""
    try:
        page = int(request.args.get("page", "1"))
    except (TypeError, ValueError):
        page = 1
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    start = (page - 1) * per_page
    return rows[start:start + per_page], page, pages, total


def paginate_url(page):
    """在当前路由下构造带 page 参数的链接（保留已有查询参数）。"""
    args = request.args.to_dict()
    args["page"] = str(page)
    return url_for(request.endpoint, **args)


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    """仅允许上传者、订单参与方或管理员查看凭证文件。"""
    u = current_user()
    if not u:
        flash("请先登录", "error")
        return redirect(url_for("login"))
    if u["role"] != "admin":
        allowed = any((
            query_one(
                g.db,
                "SELECT 1 FROM orders WHERE receipt_image=? AND (publisher_id=? OR courier_id=?)",
                (filename, u["id"], u["id"]),
            ),
            query_one(
                g.db,
                "SELECT 1 FROM reports WHERE evidence=? AND reporter_id=?",
                (filename, u["id"]),
            ),
            query_one(
                g.db,
                "SELECT 1 FROM cancel_appeals WHERE evidence=? AND courier_id=?",
                (filename, u["id"]),
            ),
            query_one(
                g.db,
                "SELECT 1 FROM settlements "
                "WHERE (payer_image=? OR courier_image=?) "
                "AND (payer_id=? OR courier_id=?)",
                (filename, filename, u["id"], u["id"]),
            ),
        ))
        if not allowed:
            abort(403)
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/sw.js")
def service_worker():
    """Service Worker 需在根路径作用域，才能控制整个应用（PWA 离线/安装）。"""
    return send_from_directory(app.static_folder, "sw.js",
                               mimetype="application/javascript")


@app.route("/agreement")
def agreement():
    return render_template("agreement.html")


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    return query_one(g.db, "SELECT * FROM users WHERE id=?", (uid,))


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not current_user():
            flash("请先登录", "error")
            return redirect(url_for("login"))
        return f(*a, **kw)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        u = current_user()
        if not u or u["role"] != "admin":
            flash("需要管理员权限", "error")
            return redirect(url_for("index"))
        return f(*a, **kw)
    return wrapper


# ---------- 认证 ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        action = request.form.get("action")
        email = request.form.get("email", "").strip()
        # 每次提交都记住已填内容，跳转回来不丢失
        session["reg_student_id"] = request.form.get("student_id", "").strip()
        session["reg_name"] = request.form.get("name", "").strip()
        session["reg_email"] = email
        session["reg_phone"] = request.form.get("phone", "").strip()

        if action == "send_code":
            if not email:
                flash("请先填写邮箱", "error")
            else:
                code = f"{secrets.randbelow(900000) + 100000}"
                session["verify_code"] = code
                session["verify_email"] = email
                session["verify_code_ts"] = now_ts()
                session["verify_attempts"] = 0
                if send_code_email(email, code):
                    flash(f"验证码已发送到 {email}，请查收邮箱", "info")
                else:
                    flash(f"验证码已发送到 {email}（演示模式，验证码：{code}）", "info")
            return redirect(url_for("register"))

        # 提交注册
        code = request.form.get("verify_code", "").strip()
        attempts = session.get("verify_attempts", 0)
        if attempts >= 5:
            flash("验证码错误次数过多，请重新获取验证码", "error")
            return redirect(url_for("register"))
        session["verify_attempts"] = attempts + 1
        expected_code = session.get("verify_code") or ""
        if (not secrets.compare_digest(code, expected_code)
                or email != session.get("verify_email")):
            flash("验证码错误或邮箱不匹配", "error")
            return redirect(url_for("register"))
        if now_ts() - session.get("verify_code_ts", 0) > CONFIG["verify_code_ttl"]:
            flash("验证码已过期，请重新获取", "error")
            return redirect(url_for("register"))
        student_id = request.form.get("student_id", "").strip()
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        pw = request.form.get("password", "")
        if not (student_id and name and pw):
            flash("请填写完整信息", "error")
            return redirect(url_for("register"))
        if not request.form.get("agree"):
            flash("请先阅读并勾选《用户互助协议》", "error")
            return redirect(url_for("register"))
        try:
            g.db.execute(
                "INSERT INTO users(student_id,name,email,phone,password_hash,credit_score,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (student_id, name, email, phone, hash_pw(pw), CONFIG["credit_init"], now_ts()))
            g.db.commit()
        except Exception:  # 学号/邮箱重复（一人一号）
            flash("学号或邮箱已被注册", "error")
            return redirect(url_for("register"))
        # 注册成功，清空本次注册相关会话
        for k in ("verify_code", "verify_email", "verify_code_ts", "verify_attempts",
                  "reg_student_id", "reg_name", "reg_email", "reg_phone"):
            session.pop(k, None)
        flash("注册成功，请登录", "ok")
        return redirect(url_for("login"))

    # GET：读取上次已填内容（一次性），预填表单
    prefill = {
        "student_id": session.pop("reg_student_id", ""),
        "name": session.pop("reg_name", ""),
        "email": session.pop("reg_email", ""),
        "phone": session.pop("reg_phone", ""),
    }
    return render_template("register.html", prefill=prefill)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        acc = request.form.get("account", "").strip()
        pw = request.form.get("password", "")
        now = now_ts()

        # 防暴力破解：连续失败锁定
        with _login_lock:
            rec = _login_fails.get(acc)
        if rec and rec[1] > now:
            flash(f"尝试次数过多，请 {int(rec[1] - now)} 秒后再试", "error")
            return render_template("login.html")

        u = query_one(g.db, "SELECT * FROM users WHERE student_id=? OR email=?",
                      (acc, acc))
        ok, legacy = verify_pw(pw, u["password_hash"]) if u else (False, False)
        if u and ok:
            # 老库裸 sha256 密码校验通过 → 透明升级为加盐哈希
            if legacy:
                g.db.execute("UPDATE users SET password_hash=? WHERE id=?",
                             (hash_pw(pw), u["id"]))
                g.db.commit()
            with _login_lock:
                _login_fails.pop(acc, None)
            session["uid"] = u["id"]
            session["role"] = u["role"]
            flash(f"欢迎回来，{u['name']}", "ok")
            return redirect(url_for("index"))

        # 失败计数
        with _login_lock:
            c = _login_fails.get(acc, [0, 0])[0] + 1
            lock_until = now + CONFIG["login_lock_seconds"] if c >= CONFIG["login_max_attempts"] else 0
            _login_fails[acc] = [c, lock_until]
        flash("账号或密码错误", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("已退出登录", "info")
    return redirect(url_for("index"))


# ---------- 订单大厅 ----------
@app.route("/")
def index():
    station = request.args.get("station", "").strip()
    keyword = request.args.get("q", "").strip()
    urgent_only = request.args.get("urgent") == "1"
    sort = request.args.get("sort", "").strip()
    min_reward = request.args.get("min_reward", "").strip()
    max_reward = request.args.get("max_reward", "").strip()
    sql = "SELECT * FROM orders WHERE status='pending'"
    params = []
    if station:
        sql += " AND station_id=?"
        params.append(int(station))
    orders = query(g.db, sql, params)
    if keyword:
        orders = [o for o in orders
                  if keyword in (o["item"] or "") or keyword in (o["description"] or "")
                  or keyword in (o["order_no"] or "")]
    if urgent_only:
        orders = [o for o in orders if o["urgent"]]
    if min_reward:
        try:
            orders = [o for o in orders if o["reward"] >= float(min_reward)]
        except ValueError:
            pass
    if max_reward:
        try:
            orders = [o for o in orders if o["reward"] <= float(max_reward)]
        except ValueError:
            pass
    u = current_user()
    if sort == "reward_desc":
        orders.sort(key=lambda o: -o["reward"])
    elif sort == "reward_asc":
        orders.sort(key=lambda o: o["reward"])
    elif sort == "newest":
        orders.sort(key=lambda o: -o["created_at"])
    elif u:
        orders = rank_orders(g.db, u["id"], orders)
    else:
        orders = [dict(o) for o in orders]
        orders.sort(key=lambda o: (-o["urgent"], o["created_at"]))
    stations = query(g.db, "SELECT * FROM stations")
    smap = {s["id"]: s["name"] for s in stations}
    for o in orders:
        o["station_name"] = smap.get(o["station_id"], "未指定")
    orders, page, pages, total = paginate(orders)
    return render_template("index.html", orders=orders, stations=stations,
                           station=station, keyword=keyword, sort=sort,
                           urgent_only=urgent_only, min_reward=min_reward, max_reward=max_reward,
                           page=page, pages=pages, total=total)


# ---------- 发布需求 ----------
@app.route("/publish", methods=["GET", "POST"])
@login_required
def publish():
    u = current_user()
    ok, msg = can_publish(u)
    if not ok:
        flash(msg, "error")
        return redirect(url_for("index"))
    stations = query(g.db, "SELECT * FROM stations")
    if request.method == "POST":
        station_id = request.form.get("station_id", type=int)
        pickup_code = request.form.get("pickup_code", "").strip()
        item = request.form.get("item", "").strip()
        reward = request.form.get("reward", type=float) or 0
        description = request.form.get("description", "").strip()
        urgent = 1 if request.form.get("urgent") else 0
        expected_from = request.form.get("expected_from", "").strip()
        expected_to = request.form.get("expected_to", "").strip()
        if not station_id or not pickup_code or not item:
            flash("请选择快递点、填写取件码，并说明要取的物品", "error")
            return redirect(url_for("publish"))
        order_no = "KD" + time.strftime("%m%d%H%M%S") + str(random.randint(10, 99))
        g.db.execute(
            "INSERT INTO orders(order_no,publisher_id,station_id,pickup_code,item,reward,"
            "description,urgent,status,created_at,expected_from,expected_to) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (order_no, u["id"], station_id, pickup_code, item, reward, description,
             urgent, "pending", now_ts(), expected_from or None, expected_to or None))
        oid = g.db.execute("SELECT last_insert_rowid() i").fetchone()["i"]
        log_order(g.db, oid, "created", "发布需求")
        notify_couriers(g.db, u["id"], "有新订单待接",
                        f"{u['name']} 发布了新需求「{item}」，协商酬劳 ¥{reward}，快来抢单",
                        f"/order/{oid}", f"new_order_{oid}")
        g.db.commit()
        flash("发布成功", "ok")
        return redirect(url_for("order_detail", oid=oid))
    return render_template("publish.html", stations=stations)


# ---------- 订单详情 ----------
def _client_ip():
    return request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or \
        request.remote_addr or ""


def _order_context(oid, viewer):
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o:
        return None
    o["publisher"] = query_one(g.db, "SELECT * FROM users WHERE id=?", (o["publisher_id"],))
    o["courier"] = query_one(g.db, "SELECT * FROM users WHERE id=?", (o["courier_id"],)) if o["courier_id"] else None
    o["station"] = query_one(g.db, "SELECT * FROM stations WHERE id=?", (o["station_id"],)) if o["station_id"] else None

    # 取件码权限加固：仅「已接单 + 代取方本人」后端才返回取件码，否则一律置空
    show_code = bool(viewer and o["courier_id"] == viewer["id"] and o["status"] == "assigned")
    if not show_code:
        o["pickup_code"] = None
    elif viewer:
        audit(g.db, viewer["id"], "查看取件码", "order", oid,
              f"查看订单 {o['order_no']} 取件码", _client_ip())
        g.db.commit()

    # 手机号默认脱敏；经「二次确认查看」后才在本次会话显示完整号码
    o["publisher_phone"] = masked_phone(o["publisher"]["phone"]) if o["publisher"] else ""
    o["courier_phone"] = masked_phone(o["courier"]["phone"]) if o["courier"] else ""
    reveal = session.get("reveal_phone") or {}
    if reveal.get("oid") == oid and viewer:
        if reveal.get("party") == "publisher" and o["publisher"]:
            o["publisher_phone"] = o["publisher"]["phone"]
        if reveal.get("party") == "courier" and o["courier"]:
            o["courier_phone"] = o["courier"]["phone"]
    o["reviews"] = query(g.db,
        "SELECT r.*, u.name reviewer_name, "
        "(SELECT a.status FROM review_appeals a WHERE a.review_id=r.id ORDER BY a.id DESC LIMIT 1) AS appeal_status "
        "FROM reviews r "
        "LEFT JOIN users u ON u.id=r.reviewer_id "
        "WHERE r.order_id=? AND r.status != 'removed' ORDER BY r.created_at", (oid,))
    o["logs"] = query(g.db, "SELECT * FROM order_logs WHERE order_id=? ORDER BY created_at DESC", (oid,))
    o["messages"] = query(g.db,
        "SELECT m.*, u.name sender_name FROM order_messages m "
        "LEFT JOIN users u ON u.id=m.sender_id "
        "WHERE m.order_id=? ORDER BY m.created_at", (oid,))
    o["settlement"] = query_one(g.db, "SELECT * FROM settlements WHERE order_id=?", (oid,))
    o["can_review"] = bool(viewer and o["status"] == "completed" and o["completed_at"]
                           and now_ts() - o["completed_at"] <= CONFIG["review_window_hours"] * 3600)
    return o


@app.route("/order/<int:oid>")
@login_required
def order_detail(oid):
    u = current_user()
    o = _order_context(oid, u)
    if not o:
        flash("订单不存在", "error")
        return redirect(url_for("index"))
    if u["role"] != "admin" and u["id"] not in (o["publisher_id"], o["courier_id"]):
        abort(403)
    # 打开订单详情即把「对方发来」的留言标记为已读
    if u and u["id"] in (o["publisher_id"], o["courier_id"]):
        g.db.execute(
            "UPDATE order_messages SET is_read=1 WHERE order_id=? AND sender_id != ? AND is_read=0",
            (oid, u["id"]))
        g.db.commit()
    return render_template("order_detail.html", o=o)


@app.route("/order/<int:oid>/repost", methods=["POST"])
@login_required
def repost(oid):
    """一键重发：把已失效/已取消的订单原样复制为一笔新待接订单。"""
    u = current_user()
    ok, msg = can_publish(u)
    if not ok:
        flash(msg, "error")
        return redirect(url_for("order_detail", oid=oid))
    o = query_one(g.db, "SELECT * FROM orders WHERE id=? AND publisher_id=?", (oid, u["id"]))
    if not o or o["status"] not in ("expired", "cancelled"):
        flash("仅已失效/已取消的订单可一键重发", "error")
        return redirect(url_for("order_detail", oid=oid))
    order_no = "KD" + time.strftime("%m%d%H%M%S") + str(random.randint(10, 99))
    g.db.execute(
        "INSERT INTO orders(order_no,publisher_id,station_id,pickup_code,item,reward,"
        "description,urgent,status,created_at,expected_from,expected_to) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (order_no, u["id"], o["station_id"], o["pickup_code"] or "", o["item"], o["reward"],
         o["description"], o["urgent"], "pending", now_ts(), o["expected_from"], o["expected_to"]))
    nid = g.db.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    log_order(g.db, nid, "created", f"一键重发（源自订单 {o['order_no']}）")
    log_order(g.db, oid, "reposted", f"一键重发为新订单 {order_no}", u["id"])
    notify_couriers(g.db, u["id"], "有新订单待接",
                    f"{u['name']} 重新发布了需求「{o['item']}」，协商酬劳 ¥{o['reward']}，快来抢单",
                    f"/order/{nid}", f"new_order_{nid}")
    g.db.commit()
    flash("已重新发布", "ok")
    return redirect(url_for("order_detail", oid=nid))


@app.route("/order/<int:oid>/reveal_phone/<party>", methods=["POST"])
@login_required
def reveal_phone(oid, party):
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or not o["courier_id"]:
        flash("当前不能查看手机号", "error")
        return redirect(url_for("order_detail", oid=oid))
    if party == "publisher":
        allowed = u["id"] == o["courier_id"]
    elif party == "courier":
        allowed = u["id"] == o["publisher_id"]
    else:
        allowed = False
    if not allowed:
        flash("无权查看", "error")
        return redirect(url_for("order_detail", oid=oid))
    audit(g.db, u["id"], "查看完整手机号", "order", oid,
          f"查看订单 {o['order_no']} 的{'需求方' if party == 'publisher' else '代取方'}完整手机号",
          _client_ip())
    session["reveal_phone"] = {"oid": oid, "party": party}
    g.db.commit()
    flash("已记录查看行为（完整号码本次会话可见）", "info")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/settle", methods=["POST"])
@login_required
def settle(oid):
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["status"] != "completed":
        flash("订单完成后才能确认款项", "error")
        return redirect(url_for("order_detail", oid=oid))
    if u["id"] not in (o["publisher_id"], o["courier_id"]):
        flash("无权操作", "error")
        return redirect(url_for("order_detail", oid=oid))
    s = query_one(g.db, "SELECT * FROM settlements WHERE order_id=?", (oid,))
    if not s:
        g.db.execute("INSERT INTO settlements(order_id,payer_id,courier_id) VALUES(?,?,?)",
                     (oid, o["publisher_id"], o["courier_id"]))
    img = _save_upload(request.files.get("image"))
    if img in ("!ext", "!size"):
        flash("截图格式或大小不符合要求", "error")
        return redirect(url_for("order_detail", oid=oid))
    if u["id"] == o["publisher_id"]:
        g.db.execute("UPDATE settlements SET payer_confirmed=1, payer_image=COALESCE(?,payer_image), "
                     "payer_at=? WHERE order_id=?", (img, now_ts(), oid))
    else:
        g.db.execute("UPDATE settlements SET courier_confirmed=1, courier_image=COALESCE(?,courier_image), "
                     "courier_at=? WHERE order_id=?", (img, now_ts(), oid))
    s2 = query_one(g.db, "SELECT * FROM settlements WHERE order_id=?", (oid,))
    if s2 and s2["payer_confirmed"] and s2["courier_confirmed"] and not s2["settled_at"]:
        g.db.execute("UPDATE settlements SET settled_at=? WHERE order_id=?", (now_ts(), oid))
        g.db.execute("UPDATE orders SET settled=1 WHERE id=?", (oid,))
        log_order(g.db, oid, "settled", "双方确认款项结清")
    audit(g.db, u["id"], "确认款项", "order", oid,
          f"订单 {o['order_no']} 确认款项（{'需求方转账' if u['id'] == o['publisher_id'] else '代取方收款'}）",
          _client_ip())
    g.db.commit()
    flash("已记录，截图仅作举报举证，平台不核验转账真假", "ok")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/message", methods=["POST"])
@login_required
def order_message(oid):
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o:
        flash("订单不存在", "error")
        return redirect(url_for("index"))
    if o["status"] in ("completed", "cancelled", "expired"):
        flash("订单已完结/取消，不能继续发消息", "error")
        return redirect(url_for("order_detail", oid=oid))
    if u["id"] not in (o["publisher_id"], o["courier_id"]):
        flash("无权发言", "error")
        return redirect(url_for("order_detail", oid=oid))
    body = request.form.get("body", "").strip()
    if body:
        g.db.execute("INSERT INTO order_messages(order_id,sender_id,body,created_at) VALUES(?,?,?,?)",
                     (oid, u["id"], body, now_ts()))
        # 通知对方：订单内收到新留言
        other = o["courier_id"] if u["id"] == o["publisher_id"] else o["publisher_id"]
        if other and other != u["id"]:
            notify(g.db, other, "订单有新留言",
                   f"{u['name']} 在订单 {o['order_no']} 中给你留言：{body[:40]}",
                   f"/order/{oid}")
        g.db.commit()
    return redirect(url_for("order_detail", oid=oid))


# ---------- 订单状态流转 ----------
@app.route("/order/<int:oid>/accept", methods=["POST"])
@login_required
def accept(oid):
    u = current_user()
    ok, msg = can_accept(u)
    if not ok:
        flash(msg, "error")
        return redirect(url_for("order_detail", oid=oid))
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["status"] != "pending":
        flash("该订单不可接", "error")
        return redirect(url_for("index"))
    if o["publisher_id"] == u["id"]:
        flash("不能接自己发布的订单", "error")
        return redirect(url_for("order_detail", oid=oid))
    # 冲突限制：同期进行中订单数
    active = query_one(g.db,
        "SELECT COUNT(*) c FROM orders WHERE courier_id=? AND status IN ('assigned','picked')",
        (u["id"],))["c"]
    limit = accept_limit_for(u)
    if active >= limit:
        flash(f"你已有 {active} 个进行中订单，达到上限（{limit} 单），请先完成再抢单", "error")
        return redirect(url_for("index"))
    # 条件更新保证幂等：仅当仍为 pending 才成功
    cur = g.db.execute(
        "UPDATE orders SET status='assigned', courier_id=?, accepted_at=?, "
        "extend_seconds=0, report_count=0, timeout_processed=0 "
        "WHERE id=? AND status='pending'", (u["id"], now_ts(), oid))
    if cur.rowcount == 0:
        flash("手慢了，订单已被抢", "error")
        return redirect(url_for("order_detail", oid=oid))
    log_order(g.db, oid, "accepted", "接单", u["id"])
    notify(g.db, o["publisher_id"], "订单被接单",
           f"{u['name']} 接了你发布的订单 {o['order_no']}", f"/order/{oid}")
    if o["station_id"]:
        g.db.execute(
            "INSERT INTO courier_station_stats(courier_id,station_id,order_count,last_taken_at)"
            " VALUES(?,?,1,?) ON CONFLICT(courier_id,station_id) DO UPDATE SET "
            "order_count=order_count+1, last_taken_at=excluded.last_taken_at",
            (u["id"], o["station_id"], now_ts()))
    g.db.commit()
    flash("接单成功", "ok")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/pick", methods=["POST"])
@login_required
def pick(oid):
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=? AND courier_id=? AND status='assigned'",
                  (oid, u["id"]))
    if not o:
        flash("当前状态不能取件", "error")
        return redirect(url_for("order_detail", oid=oid))
    if not request.form.get("pickup_confirm"):
        flash("请勾选「本人使用自己菜鸟身份码完成驿站自助出库」承诺", "error")
        return redirect(url_for("order_detail", oid=oid))
    shelf = request.form.get("shelf", "").strip()
    receipt = _save_upload(request.files.get("receipt_image"))
    if receipt in ("!ext", "!size"):
        flash("出库小票图片格式或大小不符合要求", "error")
        return redirect(url_for("order_detail", oid=oid))
    cur = g.db.execute(
        "UPDATE orders SET status='picked', picked_at=?, pickup_note=?, pickup_confirm=1, receipt_image=? "
        "WHERE id=? AND courier_id=? AND status='assigned'",
        (now_ts(), shelf, receipt, oid, u["id"]))
    if cur.rowcount:
        log_order(g.db, oid, "picked", "已取件（本人身份码出库承诺）", u["id"])
        notify(g.db, o["publisher_id"], "代取方已取件",
               f"{u['name']} 已取件：{o['order_no']}（货架/柜号：{shelf or '未填'}）", f"/order/{oid}")
        g.db.commit()
        flash("已标记取件", "ok")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/confirm", methods=["POST"])
@login_required
def confirm(oid):
    """收件人（需求方）确认收货 —— 已送达由收件人确认，代取方不能自行确认"""
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=? AND publisher_id=? AND status='picked'",
                  (oid, u["id"]))
    if not o:
        flash("当前状态不能确认收货", "error")
        return redirect(url_for("order_detail", oid=oid))
    cur = g.db.execute(
        "UPDATE orders SET status='completed', completed_at=? "
        "WHERE id=? AND publisher_id=? AND status='picked'", (now_ts(), oid, u["id"]))
    if cur.rowcount:
        log_order(g.db, oid, "completed", "收件人确认收货", u["id"])
        if o["courier_id"]:
            notify(g.db, o["courier_id"], "订单已完成",
                   f"{u['name']} 已确认收货：{o['order_no']}，可互评", f"/order/{oid}")
        g.db.commit()
        flash("已确认收货，订单完成，可互评", "ok")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/cancel", methods=["POST"])
@login_required
def cancel(oid):
    """发布者在待接单阶段撤回需求"""
    u = current_user()
    cur = g.db.execute(
        "UPDATE orders SET status='cancelled', close_reason='publisher_cancel' "
        "WHERE id=? AND publisher_id=? AND status='pending'", (oid, u["id"]))
    if cur.rowcount:
        log_order(g.db, oid, "cancelled", "发布者撤回", u["id"])
        g.db.commit()
        flash("已撤回需求", "ok")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/courier_cancel", methods=["POST"])
@login_required
def courier_cancel(oid):
    """代取方接单后取消（无故取消扣分）"""
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=? AND courier_id=? AND status='assigned'",
                  (oid, u["id"]))
    if not o:
        flash("当前状态不能取消接单", "error")
        return redirect(url_for("order_detail", oid=oid))
    reason = request.form.get("reason", "normal").strip()
    evidence = _save_upload(request.files.get("evidence"))
    if evidence in ("!ext", "!size"):
        flash("凭证图片格式或大小不符合要求", "error")
        return redirect(url_for("order_detail", oid=oid))
    cur = g.db.execute(
        "UPDATE orders SET status='pending', courier_id=NULL, accepted_at=NULL, "
        "extend_seconds=0, report_count=0, timeout_processed=0 "
        "WHERE id=? AND courier_id=? AND status='assigned'", (oid, u["id"]))
    if cur.rowcount:
        log_order(g.db, oid, "courier_cancel", "代取方取消接单", u["id"])
        notify(g.db, o["publisher_id"], "代取方取消接单",
               f"{u['name']} 取消接单：{o['order_no']}，订单回到大厅", f"/order/{oid}")
        if reason == "restricted":
            g.db.execute(
                "INSERT INTO cancel_appeals(order_id,courier_id,reason,evidence,status,created_at)"
                " VALUES(?,?,?,?,?,?)", (oid, u["id"], reason, evidence, "pending", now_ts()))
            admin = query_one(g.db, "SELECT id FROM users WHERE role='admin'")
            if admin:
                notify(g.db, admin["id"], "收到取消接单申诉",
                       f"{u['name']} 因驿站客观限制取消订单 {o['order_no']}，请审核", "/admin/appeals")
            flash("已取消，申诉已提交，管理员审核通过则不扣分", "ok")
        else:
            adjust_credit(g.db, u["id"], CONFIG["credit_cancel"], "接单后取消", oid)
            flash("已取消接单，扣除信用分", "ok")
        g.db.commit()
    return redirect(url_for("order_detail", oid=oid))


@app.route("/order/<int:oid>/report_delay", methods=["POST"])
@login_required
def report_delay(oid):
    """代取方报备延误：取件时间顺延，顺延期内不提醒、不扣分、不释放"""
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["courier_id"] != u["id"] or o["status"] != "assigned":
        flash("当前状态不能报备延误", "error")
        return redirect(url_for("order_detail", oid=oid))
    if o["report_count"] >= CONFIG["report_max_times"]:
        flash("该订单报备次数已用完", "error")
        return redirect(url_for("order_detail", oid=oid))
    reason = request.form.get("reason", "").strip()
    minutes = request.form.get("minutes", type=int) or CONFIG["report_grace_min"]
    minutes = max(1, min(minutes, 120))  # 限制 1~120 分钟
    g.db.execute(
        "UPDATE orders SET extend_seconds=extend_seconds+?, report_count=report_count+1 "
        "WHERE id=?", (minutes * 60, oid))
    log_order(g.db, oid, "reported_delay",
              f"报备延误：{reason or '未填原因'}（顺延 {minutes} 分钟）", u["id"])
    notify(g.db, o["publisher_id"], "代取方报备延误",
           f"{u['name']} 报备延误：{o['order_no']}（顺延 {minutes} 分钟）", f"/order/{oid}")
    g.db.commit()
    flash(f"已报备，取件时间顺延 {minutes} 分钟，期间不扣分", "ok")
    return redirect(url_for("order_detail", oid=oid))


# ---------- 互评 ----------
@app.route("/order/<int:oid>/review", methods=["POST"])
@login_required
def review(oid):
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o or o["status"] != "completed":
        flash("订单未完成，不能评价", "error")
        return redirect(url_for("order_detail", oid=oid))
    if o["completed_at"] and now_ts() - o["completed_at"] > CONFIG["review_window_hours"] * 3600:
        flash(f"评价窗口（{CONFIG['review_window_hours']} 小时）已关闭", "error")
        return redirect(url_for("order_detail", oid=oid))
    if u["id"] == o["publisher_id"]:
        reviewee = o["courier_id"]
    elif u["id"] == o["courier_id"]:
        reviewee = o["publisher_id"]
    else:
        flash("你不是该订单参与方", "error")
        return redirect(url_for("order_detail", oid=oid))
    rating = request.form.get("rating", type=int)
    comment = request.form.get("comment", "").strip()
    if rating not in range(1, 6):
        flash("请选择 1~5 星", "error")
        return redirect(url_for("order_detail", oid=oid))
    exists = query_one(g.db, "SELECT id FROM reviews WHERE order_id=? AND reviewer_id=?",
                       (oid, u["id"]))
    if exists:
        flash("你已评价过该订单", "error")
        return redirect(url_for("order_detail", oid=oid))
    g.db.execute(
        "INSERT INTO reviews(order_id,reviewer_id,reviewee_id,rating,comment,created_at)"
        " VALUES(?,?,?,?,?,?)", (oid, u["id"], reviewee, rating, comment, now_ts()))
    if rating >= 4:
        adjust_credit(g.db, reviewee, CONFIG["credit_good_review"], "完成且好评", oid)
    elif rating <= 2:
        adjust_credit(g.db, reviewee, CONFIG["credit_bad_review"], "差评", oid)
    log_order(g.db, oid, "reviewed", f"{rating} 星评价", u["id"])
    notify(g.db, reviewee, "收到新评价", f"{u['name']} 给你 {rating} 星评价", f"/order/{oid}")
    g.db.commit()
    flash("评价成功", "ok")
    return redirect(url_for("order_detail", oid=oid))


@app.route("/review/<int:rid>/appeal", methods=["POST"])
@login_required
def appeal_review(rid):
    """被差评方申诉差评，管理员审核通过则撤销差评并返还扣分。"""
    u = current_user()
    r = query_one(g.db, "SELECT * FROM reviews WHERE id=?", (rid,))
    if not r or r["reviewee_id"] != u["id"]:
        flash("无权申诉该评价", "error")
        return redirect(request.referrer or url_for("index"))
    if r["rating"] > 2:
        flash("仅差评（≤2 星）可申诉", "error")
        return redirect(request.referrer or url_for("index"))
    exists = query_one(g.db, "SELECT id FROM review_appeals WHERE review_id=?", (rid,))
    if exists:
        flash("该评价已有申诉在处理中", "error")
        return redirect(request.referrer or url_for("index"))
    reason = request.form.get("reason", "").strip()
    g.db.execute(
        "INSERT INTO review_appeals(review_id,order_id,appellant_id,reason,status,created_at)"
        " VALUES(?,?,?,?,?,?)", (rid, r["order_id"], u["id"], reason, "pending", now_ts()))
    admin = query_one(g.db, "SELECT id FROM users WHERE role='admin'")
    if admin:
        notify(g.db, admin["id"], "收到差评申诉",
               f"{u['name']} 申诉了一条差评，请审核", "/admin/review_appeals")
    audit(g.db, u["id"], "差评申诉", "review", rid, reason or "未填原因", _client_ip())
    g.db.commit()
    flash("申诉已提交，等待管理员审核", "ok")
    return redirect(request.referrer or url_for("order_detail", oid=r["order_id"]))


# ---------- 举报 ----------
@app.route("/order/<int:oid>/report", methods=["POST"])
@login_required
def report(oid):
    u = current_user()
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (oid,))
    if not o:
        flash("订单不存在", "error")
        return redirect(url_for("index"))
    report_type = request.form.get("report_type", "general").strip()
    reason = request.form.get("reason", "").strip()
    evidence = _save_upload(request.files.get("evidence"))
    if evidence in ("!ext", "!size"):
        flash("凭证图片格式或大小不符合要求", "error")
        return redirect(url_for("order_detail", oid=oid))
    if report_type == "unpaid" and not evidence:
        flash("「未付款」举报必须上传履约凭证（出库凭证/聊天记录截图）", "error")
        return redirect(url_for("order_detail", oid=oid))
    g.db.execute(
        "INSERT INTO reports(order_id,reporter_id,report_type,reason,evidence,status,created_at)"
        " VALUES(?,?,?,?,?,?,?)", (oid, u["id"], report_type, reason, evidence, "pending", now_ts()))
    log_order(g.db, oid, "reported", f"用户举报（{report_type}）：" + reason, u["id"])
    admin = query_one(g.db, "SELECT id FROM users WHERE role='admin'")
    if admin:
        notify(g.db, admin["id"], "收到新举报",
               f"{u['name']} 举报了订单 {o['order_no']}", "/admin/reports")
    g.db.commit()
    flash("举报已提交，等待管理员审核", "ok")
    return redirect(url_for("order_detail", oid=oid))


# ---------- 我的 ----------
@app.route("/my_orders")
@login_required
def my_orders():
    u = current_user()
    tab = request.args.get("status", "active")
    if tab in STATUS_GROUPS:
        ph = ",".join("?" * len(STATUS_GROUPS[tab]))
        orders = query(g.db,
            f"SELECT * FROM orders WHERE publisher_id=? AND status IN ({ph}) ORDER BY created_at DESC",
            (u["id"], *STATUS_GROUPS[tab]))
    else:
        tab = "all"
        orders = query(g.db, "SELECT * FROM orders WHERE publisher_id=? ORDER BY created_at DESC",
                       (u["id"],))
    smap = {s["id"]: s["name"] for s in query(g.db, "SELECT * FROM stations")}
    for o in orders:
        o["station_name"] = smap.get(o["station_id"], "未指定")
    orders, page, pages, total = paginate(orders)
    return render_template("my_orders.html", orders=orders, tab=tab,
                           page=page, pages=pages, total=total)


@app.route("/my_tasks")
@login_required
def my_tasks():
    u = current_user()
    tab = request.args.get("status", "active")
    if tab in STATUS_GROUPS:
        ph = ",".join("?" * len(STATUS_GROUPS[tab]))
        orders = query(g.db,
            f"SELECT * FROM orders WHERE courier_id=? AND status IN ({ph}) ORDER BY COALESCE(accepted_at, created_at) DESC",
            (u["id"], *STATUS_GROUPS[tab]))
    else:
        tab = "all"
        orders = query(g.db, "SELECT * FROM orders WHERE courier_id=? ORDER BY COALESCE(accepted_at, created_at) DESC",
                       (u["id"],))
    smap = {s["id"]: s["name"] for s in query(g.db, "SELECT * FROM stations")}
    for o in orders:
        o["station_name"] = smap.get(o["station_id"], "未指定")
    orders, page, pages, total = paginate(orders)
    return render_template("my_tasks.html", orders=orders, tab=tab,
                           page=page, pages=pages, total=total)


@app.route("/profile")
@login_required
def profile():
    u = current_user()
    logs = query(g.db, "SELECT * FROM credit_logs WHERE user_id=? ORDER BY created_at DESC LIMIT 30",
                 (u["id"],))
    return render_template("profile.html", logs=logs)


@app.route("/user/<int:uid>")
def user_profile(uid):
    """公开主页：任何人都能看到某用户（含代取方）收到的评价与信用"""
    u = query_one(g.db, "SELECT * FROM users WHERE id=? AND role='user'", (uid,))
    if not u:
        flash("用户不存在", "error")
        return redirect(url_for("index"))
    reviews = query(g.db,
        "SELECT r.*, o.order_no FROM reviews r "
        "JOIN orders o ON o.id=r.order_id "
        "WHERE r.reviewee_id=? AND r.status != 'removed' ORDER BY r.created_at DESC", (uid,))
    agg = query_one(g.db,
        "SELECT COUNT(*) c, ROUND(AVG(rating),1) avg FROM reviews WHERE reviewee_id=? AND status != 'removed'", (uid,))
    published = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE publisher_id=?", (uid,))["c"]
    accepted = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE courier_id=?", (uid,))["c"]
    completed = query_one(g.db,
        "SELECT COUNT(*) c FROM orders WHERE courier_id=? AND status='completed'", (uid,))["c"]
    return render_template("user_profile.html", u=u, reviews=reviews,
                           avg=agg["avg"], review_count=agg["c"],
                           published=published, accepted=accepted, completed=completed)


# ---------- 站内通知 ----------
@app.route("/notifications")
@login_required
def notifications():
    u = current_user()
    # 懒清理：即使定时器没跑，打开通知页也会顺手清掉过期/超量通知（双保险）
    try:
        cleanup_notifications(g.db)
    except Exception:  # noqa: BLE001
        pass
    rows = query(g.db, "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC",
                 (u["id"],))
    g.db.execute("UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0", (u["id"],))
    g.db.commit()
    rows, page, pages, total = paginate(rows)
    return render_template("notifications.html", notifications=rows,
                           page=page, pages=pages, total=total)


@app.route("/notifications/<int:nid>/delete", methods=["POST"])
@login_required
def delete_notification(nid):
    u = current_user()
    g.db.execute("DELETE FROM notifications WHERE id=? AND user_id=?", (nid, u["id"]))
    g.db.commit()
    return redirect(url_for("notifications"))


@app.route("/notifications/clear", methods=["POST"])
@login_required
def clear_notifications():
    u = current_user()
    g.db.execute("DELETE FROM notifications WHERE user_id=?", (u["id"],))
    g.db.commit()
    return redirect(url_for("notifications"))


@app.route("/api/unread")
def api_unread():
    """前端轮询未读通知数，实时刷新导航栏角标。"""
    u = current_user()
    if not u:
        return jsonify({"unread": 0})
    c = query_one(g.db, "SELECT COUNT(*) c FROM notifications WHERE user_id=? AND is_read=0",
                  (u["id"],))["c"]
    return jsonify({"unread": c})


@app.route("/messages")
@login_required
def messages():
    """留言聚合：列出我参与且有过留言的订单，显示最近一条。"""
    u = current_user()
    rows = query(g.db,
        "SELECT o.id, o.order_no, o.item, o.status, m.body, m.created_at, "
        "u2.name sender_name, "
        "(SELECT COUNT(*) FROM order_messages m2 WHERE m2.order_id=o.id "
        " AND m2.sender_id != ? AND m2.is_read=0) AS unread_count "
        "FROM orders o "
        "JOIN order_messages m ON m.order_id = o.id "
        "LEFT JOIN users u2 ON u2.id = m.sender_id "
        "WHERE (o.publisher_id=? OR o.courier_id=?) AND m.id = "
        " (SELECT MAX(id) FROM order_messages WHERE order_id=o.id) "
        "ORDER BY m.created_at DESC", (u["id"], u["id"], u["id"]))
    rows, page, pages, total = paginate(rows)
    return render_template("messages.html", conversations=rows,
                           page=page, pages=pages, total=total)


# ---------- 自然语言助手 ----------
@app.route("/chat", methods=["GET", "POST"])
@login_required
def chat():
    u = current_user()
    if request.method == "POST":
        if request.form.get("action") == "reset":
            session.pop("chat_history", None)
            session.pop("draft", None)
            return redirect(url_for("chat"))
        text = request.form.get("msg", "").strip()
        if text:
            history = session.get("chat_history", [])
            history.append({"role": "user", "text": text})
            reply, draft = handle_message(g.db, u, text, session.get("draft"))
            history.append({"role": "bot", "text": reply})
            session["chat_history"] = history[-50:]
            if draft is None:
                session.pop("draft", None)
            else:
                session["draft"] = draft
        return redirect(url_for("chat"))
    history = session.get("chat_history", [])
    if not history:
        pro = proactive(g.db, u)
        if pro:
            history = [{"role": "bot", "text": pro}]
    return render_template("chat.html", history=history)


# ---------- 管理端 ----------
def _stats():
    now = now_ts()
    lt = time.localtime(now)
    today_start = now - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    total = query_one(g.db, "SELECT COUNT(*) c FROM orders")["c"]
    today = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE created_at>=?", (today_start,))["c"]
    completed = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE status='completed'")["c"]
    expired = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE status='expired'")["c"]
    cancelled = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE status='cancelled'")["c"]
    released = query_one(g.db, "SELECT COUNT(*) c FROM orders WHERE released_count>0")["c"]
    finished = completed + expired + cancelled
    return {
        "today": today,
        "total": total,
        "completion_rate": round(completed / finished * 100, 1) if finished else 0,
        "timeout_rate": round((expired + released) / total * 100, 1) if total else 0,
        "violation": released,
        "users": query_one(g.db, "SELECT COUNT(*) c FROM users WHERE role='user'")["c"],
        "high_credit": query_one(g.db, "SELECT COUNT(*) c FROM users WHERE credit_score>=90")["c"],
        "low_credit": query_one(g.db, "SELECT COUNT(*) c FROM users WHERE credit_score<60")["c"],
    }


@app.route("/admin")
@admin_required
def admin():
    stats = _stats()
    # 各站点订单量
    st = query(g.db,
        "SELECT s.name n, COUNT(o.id) c FROM orders o LEFT JOIN stations s ON o.station_id=s.id "
        "GROUP BY o.station_id")
    # 每日趋势（近 7 天）
    import collections
    cnt = collections.Counter()
    for r in query(g.db, "SELECT created_at FROM orders"):
        cnt[time.strftime("%m-%d", time.localtime(r["created_at"]))] += 1
    days = [time.strftime("%m-%d", time.localtime(now_ts() - i * 86400)) for i in range(6, -1, -1)]
    trend = {"labels": days, "counts": [cnt.get(d, 0) for d in days]}
    return render_template("admin.html", stats=stats,
                           station_labels=[r["n"] or "未指定" for r in st],
                           station_counts=[r["c"] for r in st],
                           trend=trend)


@app.route("/admin/reports")
@admin_required
def admin_reports():
    rows = query(g.db,
        "SELECT r.*, o.order_no, u1.name reporter, u2.name target FROM reports r "
        "JOIN orders o ON o.id=r.order_id JOIN users u1 ON u1.id=r.reporter_id "
        "JOIN users u2 ON u2.id=o.publisher_id ORDER BY r.status, r.created_at DESC")
    rows, page, pages, total = paginate(rows)
    return render_template("admin_reports.html", reports=rows,
                           page=page, pages=pages, total=total)


@app.route("/admin/reports/<int:rid>/review", methods=["POST"])
@admin_required
def review_report(rid):
    decision = request.form.get("decision")
    r = query_one(g.db, "SELECT * FROM reports WHERE id=?", (rid,))
    if not r:
        flash("举报不存在", "error")
        return redirect(url_for("admin_reports"))
    o = query_one(g.db, "SELECT * FROM orders WHERE id=?", (r["order_id"],))
    if decision == "confirm":
        if o and r.get("report_type") == "unpaid":
            g.db.execute("UPDATE reports SET status='confirmed', admin_result='举报成立：未付款，扣分' WHERE id=?", (rid,))
            adjust_credit(g.db, o["publisher_id"], CONFIG["credit_unpaid"], "代取完成未付款", o["id"])
            log_order(g.db, o["id"], "reported", "举报成立：代取完成未付款，扣分")
            flash("已确认未付款并扣分", "ok")
        else:
            g.db.execute("UPDATE reports SET status='confirmed', admin_result='举报成立，下架' WHERE id=?", (rid,))
            if o:
                g.db.execute("UPDATE orders SET status='cancelled', close_reason='report' WHERE id=?", (o["id"],))
                adjust_credit(g.db, o["publisher_id"], CONFIG["credit_report"], "举报核实扣分", o["id"])
                log_order(g.db, o["id"], "removed", "举报成立，订单下架")
            flash("已确认举报并下架订单", "ok")
    else:
        g.db.execute("UPDATE reports SET status='rejected', admin_result='举报不成立' WHERE id=?", (rid,))
        flash("已驳回举报", "ok")
    audit(g.db, current_user()["id"], "举报审核", "report", rid,
          f"举报审核：{decision}", _client_ip())
    g.db.commit()
    return redirect(url_for("admin_reports"))


@app.route("/admin/users")
@admin_required
def admin_users():
    users = query(g.db, "SELECT * FROM users WHERE role='user' ORDER BY credit_score")
    users, page, pages, total = paginate(users)
    return render_template("admin_users.html", users=users,
                           page=page, pages=pages, total=total)


@app.route("/admin/users/<int:uid>")
@admin_required
def admin_user_detail(uid):
    u = query_one(g.db, "SELECT * FROM users WHERE id=? AND role='user'", (uid,))
    if not u:
        flash("用户不存在", "error")
        return redirect(url_for("admin_users"))
    credit_logs = query(g.db, "SELECT * FROM credit_logs WHERE user_id=? ORDER BY created_at DESC", (uid,))
    published = query(g.db, "SELECT * FROM orders WHERE publisher_id=? ORDER BY created_at DESC", (uid,))
    accepted = query(g.db, "SELECT * FROM orders WHERE courier_id=? ORDER BY created_at DESC", (uid,))
    smap = {s["id"]: s["name"] for s in query(g.db, "SELECT * FROM stations")}
    for o in published + accepted:
        o["station_name"] = smap.get(o["station_id"], "未指定")
    return render_template("admin_user_detail.html", u=u, credit_logs=credit_logs,
                           published=published, accepted=accepted)


@app.route("/admin/audit")
@admin_required
def admin_audit():
    rows = query(g.db,
        "SELECT a.*, u.name user_name FROM audit_logs a "
        "LEFT JOIN users u ON u.id=a.user_id ORDER BY a.created_at DESC")
    rows, page, pages, total = paginate(rows)
    return render_template("admin_audit.html", logs=rows,
                           page=page, pages=pages, total=total)


@app.route("/admin/appeals")
@admin_required
def admin_appeals():
    rows = query(g.db,
        "SELECT a.*, u.name courier_name, o.order_no FROM cancel_appeals a "
        "JOIN users u ON u.id=a.courier_id JOIN orders o ON o.id=a.order_id "
        "ORDER BY a.status, a.created_at DESC")
    rows, page, pages, total = paginate(rows)
    return render_template("admin_appeals.html", appeals=rows,
                           page=page, pages=pages, total=total)


@app.route("/admin/appeals/<int:aid>/review", methods=["POST"])
@admin_required
def review_appeal(aid):
    decision = request.form.get("decision")
    a = query_one(g.db, "SELECT * FROM cancel_appeals WHERE id=?", (aid,))
    if not a:
        flash("申诉不存在", "error")
        return redirect(url_for("admin_appeals"))
    if a["status"] != "pending":
        flash("该申诉已处理", "error")
        return redirect(url_for("admin_appeals"))
    if decision == "approve":
        g.db.execute("UPDATE cancel_appeals SET status='approved', admin_result='通过：免扣分', "
                     "reviewed_at=? WHERE id=?", (now_ts(), aid))
        log_order(g.db, a["order_id"], "appeal_approved", "取消接单申诉通过，免扣分")
        flash("已通过，免扣分", "ok")
    else:
        g.db.execute("UPDATE cancel_appeals SET status='rejected', admin_result='驳回：正常扣分', "
                     "reviewed_at=? WHERE id=?", (now_ts(), aid))
        adjust_credit(g.db, a["courier_id"], CONFIG["credit_cancel"],
                      "接单后取消（申诉驳回）", a["order_id"])
        log_order(g.db, a["order_id"], "appeal_rejected", "取消接单申诉驳回，扣分")
        flash("已驳回，正常扣分", "ok")
    audit(g.db, current_user()["id"], "申诉审核", "appeal", aid,
          f"取消接单申诉审核：{decision}", _client_ip())
    g.db.commit()
    return redirect(url_for("admin_appeals"))


@app.route("/admin/review_appeals")
@admin_required
def admin_review_appeals():
    rows = query(g.db,
        "SELECT a.*, u.name appellant_name, r.rating, r.comment, o.order_no "
        "FROM review_appeals a "
        "JOIN users u ON u.id=a.appellant_id "
        "JOIN reviews r ON r.id=a.review_id "
        "JOIN orders o ON o.id=a.order_id "
        "ORDER BY a.status, a.created_at DESC")
    rows, page, pages, total = paginate(rows)
    return render_template("admin_review_appeals.html", appeals=rows,
                           page=page, pages=pages, total=total)


@app.route("/admin/review_appeals/<int:aid>/review", methods=["POST"])
@admin_required
def review_review_appeal(aid):
    decision = request.form.get("decision")
    a = query_one(g.db, "SELECT * FROM review_appeals WHERE id=?", (aid,))
    if not a:
        flash("申诉不存在", "error")
        return redirect(url_for("admin_review_appeals"))
    if a["status"] != "pending":
        flash("该申诉已处理", "error")
        return redirect(url_for("admin_review_appeals"))
    if decision == "approve":
        g.db.execute("UPDATE review_appeals SET status='approved', admin_result='通过：撤销差评、返还扣分', "
                     "reviewed_at=? WHERE id=?", (now_ts(), aid))
        # 返还差评扣分（credit_bad_review 为负数，取负即加回）并下架该差评
        adjust_credit(g.db, a["appellant_id"], -CONFIG["credit_bad_review"],
                      "申诉返还-差评", a["order_id"])
        g.db.execute("UPDATE reviews SET status='removed' WHERE id=?", (a["review_id"],))
        flash("已通过，撤销差评并返还扣分", "ok")
    else:
        g.db.execute("UPDATE review_appeals SET status='rejected', admin_result='驳回：维持差评', "
                     "reviewed_at=? WHERE id=?", (now_ts(), aid))
        flash("已驳回，维持差评", "ok")
    audit(g.db, current_user()["id"], "差评申诉审核", "review_appeal", aid,
          f"差评申诉审核：{decision}", _client_ip())
    g.db.commit()
    return redirect(url_for("admin_review_appeals"))


@app.route("/admin/reviews/<int:rid>/delete", methods=["POST"])
@admin_required
def delete_review(rid):
    r = query_one(g.db, "SELECT * FROM reviews WHERE id=?", (rid,))
    if not r:
        flash("评价不存在", "error")
        return redirect(request.referrer or url_for("admin"))
    g.db.execute("UPDATE reviews SET status='removed' WHERE id=?", (rid,))
    audit(g.db, current_user()["id"], "删除评价", "review", rid, "删除恶意/报复评价", _client_ip())
    g.db.commit()
    flash("已下架该评价（已记入审计日志）", "ok")
    return redirect(request.referrer or url_for("admin"))


@app.route("/admin/users/<int:uid>/limit", methods=["POST"])
@admin_required
def set_accept_limit(uid):
    limit = request.form.get("accept_limit", "").strip()
    val = int(limit) if limit.isdigit() else None
    g.db.execute("UPDATE users SET accept_limit=? WHERE id=? AND role='user'", (val, uid))
    audit(g.db, current_user()["id"], "修改接单上限", "user", uid,
          f"接单上限改为 {val if val is not None else '默认'}", _client_ip())
    g.db.commit()
    flash("已更新接单上限", "ok")
    return redirect(url_for("admin_user_detail", uid=uid))


if __name__ == "__main__":
    import os
    init_db()
    seed_db()
    from scheduler import start_scheduler
    start_scheduler()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "5000"))
    print(f"服务启动：本机 http://127.0.0.1:{port}")
    print(f"局域网/共享访问 http://<本机IP>:{port}  （ipconfig 查 IPv4 地址）")
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        app.run(host=host, port=port, debug=False, threaded=True)
