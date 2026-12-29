# -*- coding: utf-8 -*-
"""数据库连接、表结构、种子数据"""
import os
import time
import hashlib
import sqlite3

from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DATA_DB_PATH", os.path.join(BASE_DIR, "data.db"))


def now_ts():
    """统一时间戳（Unix 秒），避免时区问题"""
    return int(time.time())


def hash_pw(pw):
    """加盐慢哈希存储密码（werkzeug，自带随机盐 + 迭代）。"""
    return generate_password_hash(pw)


def _is_legacy_hash(stored):
    """老库密码是裸 sha256（64 位 hex），用于透明升级识别。"""
    return bool(stored) and len(stored) == 64 and all(c in "0123456789abcdef" for c in stored)


def verify_pw(pw, stored):
    """校验密码，返回 (是否通过, 是否老格式)。老格式校验通过后由调用方升级。"""
    if not stored:
        return False, False
    if _is_legacy_hash(stored):
        return hashlib.sha256(pw.encode("utf-8")).hexdigest() == stored, True
    return check_password_hash(stored, pw), False


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # 多用户共享：WAL 提升并发读写，busy_timeout 避免「database is locked」
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def query(conn, sql, params=()):
    """返回 list[dict]，模板里访问方便"""
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_one(conn, sql, params=()):
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  student_id TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  email TEXT UNIQUE NOT NULL,
  phone TEXT,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  credit_score INTEGER NOT NULL DEFAULT 100,
  restricted_until INTEGER NOT NULL DEFAULT 0,
  accept_limit INTEGER,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS stations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_no TEXT UNIQUE NOT NULL,
  publisher_id INTEGER NOT NULL,
  courier_id INTEGER,
  station_id INTEGER,
  pickup_code TEXT,
  pickup_note TEXT,
  item TEXT,
  reward REAL NOT NULL DEFAULT 0,
  description TEXT,
  urgent INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  close_reason TEXT,
  created_at INTEGER NOT NULL,
  accepted_at INTEGER,
  picked_at INTEGER,
  delivered_at INTEGER,
  completed_at INTEGER,
  remind_count INTEGER NOT NULL DEFAULT 0,
  extend_seconds INTEGER NOT NULL DEFAULT 0,
  report_count INTEGER NOT NULL DEFAULT 0,
  released_count INTEGER NOT NULL DEFAULT 0,
  pickup_confirm INTEGER NOT NULL DEFAULT 0,
  receipt_image TEXT,
  settled INTEGER NOT NULL DEFAULT 0,
  timeout_processed INTEGER NOT NULL DEFAULT 0,
  expected_from TEXT,
  expected_to TEXT,
  FOREIGN KEY(publisher_id) REFERENCES users(id),
  FOREIGN KEY(courier_id) REFERENCES users(id),
  FOREIGN KEY(station_id) REFERENCES stations(id)
);

CREATE TABLE IF NOT EXISTS credit_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  change INTEGER NOT NULL,
  before INTEGER NOT NULL,
  after INTEGER NOT NULL,
  reason TEXT,
  category TEXT,
  order_id INTEGER,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS courier_station_stats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  courier_id INTEGER NOT NULL,
  station_id INTEGER NOT NULL,
  order_count INTEGER NOT NULL DEFAULT 0,
  last_taken_at INTEGER,
  UNIQUE(courier_id, station_id)
);

CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL,
  reviewer_id INTEGER NOT NULL,
  reviewee_id INTEGER NOT NULL,
  rating INTEGER NOT NULL,
  comment TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL,
  reporter_id INTEGER NOT NULL,
  report_type TEXT NOT NULL DEFAULT 'general',
  reason TEXT,
  evidence TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  admin_result TEXT,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS order_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL,
  action TEXT,
  detail TEXT,
  actor_id INTEGER,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  title TEXT,
  body TEXT,
  link TEXT,
  dedup_key TEXT,
  is_read INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER,
  action TEXT NOT NULL,
  object_type TEXT,
  object_id INTEGER,
  detail TEXT,
  ip TEXT,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS order_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL,
  sender_id INTEGER NOT NULL,
  body TEXT NOT NULL,
  is_read INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cancel_appeals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL,
  courier_id INTEGER NOT NULL,
  reason TEXT,
  evidence TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  admin_result TEXT,
  created_at INTEGER NOT NULL,
  reviewed_at INTEGER
);

CREATE TABLE IF NOT EXISTS review_appeals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  review_id INTEGER NOT NULL,
  order_id INTEGER NOT NULL,
  appellant_id INTEGER NOT NULL,
  reason TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  admin_result TEXT,
  created_at INTEGER NOT NULL,
  reviewed_at INTEGER
);

CREATE TABLE IF NOT EXISTS settlements (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL UNIQUE,
  payer_id INTEGER NOT NULL,
  courier_id INTEGER,
  payer_confirmed INTEGER NOT NULL DEFAULT 0,
  payer_image TEXT,
  courier_confirmed INTEGER NOT NULL DEFAULT 0,
  courier_image TEXT,
  payer_at INTEGER,
  courier_at INTEGER,
  settled_at INTEGER
);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT
);
"""


def init_db():
    conn = get_db()
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    conn.close()


def _migrate(conn):
    """为老库补齐新增字段（幂等，可重复运行）"""
    _add_cols(conn, "orders", (
        ("extend_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("report_count", "INTEGER NOT NULL DEFAULT 0"),
        ("item", "TEXT"),
        ("pickup_note", "TEXT"),
        ("pickup_confirm", "INTEGER NOT NULL DEFAULT 0"),
        ("receipt_image", "TEXT"),
        ("settled", "INTEGER NOT NULL DEFAULT 0"),
        ("timeout_processed", "INTEGER NOT NULL DEFAULT 0"),
        ("expected_from", "TEXT"),
        ("expected_to", "TEXT"),
    ))
    _add_cols(conn, "users", (
        ("phone", "TEXT"),
        ("accept_limit", "INTEGER"),
    ))
    _add_cols(conn, "reports", (
        ("report_type", "TEXT NOT NULL DEFAULT 'general'"),
        ("evidence", "TEXT"),
    ))
    _add_cols(conn, "credit_logs", (("category", "TEXT"),))
    _add_cols(conn, "notifications", (("dedup_key", "TEXT"),))
    _add_cols(conn, "reviews", (("status", "TEXT NOT NULL DEFAULT 'active'"),))
    _add_cols(conn, "order_messages", (("is_read", "INTEGER NOT NULL DEFAULT 0"),))
    # 老库演示账号补齐手机号（仅当为空，不覆盖真实手机号）
    for sid, phone in (("20240001", "13800000001"), ("20240002", "13800000002"),
                       ("20240003", "13800000003")):
        conn.execute("UPDATE users SET phone=? WHERE student_id=? AND (phone IS NULL OR phone='')",
                     (phone, sid))


def _add_cols(conn, table, cols):
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col, ddl in cols:
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def seed_db():
    """写入演示数据（幂等：已存在管理员则跳过）"""
    conn = get_db()
    try:
        if query_one(conn, "SELECT COUNT(*) c FROM users WHERE role='admin'")["c"] > 0:
            return
        t = now_ts()

        # 管理员
        conn.execute(
            "INSERT INTO users(student_id,name,email,phone,password_hash,role,credit_score,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("admin", "管理员", "admin@campus.edu.cn", "", hash_pw("admin123"), "admin", 100, t))

        # 快递站点
        for sn in ["9号楼后菜鸟驿站", "星巴克后妈妈驿站", "顺丰快递", "京东快递"]:
            conn.execute("INSERT INTO stations(name) VALUES(?)", (sn,))

        # 演示用户（密码统一 123456）
        def _add_user(sid, name, email, phone, score):
            conn.execute(
                "INSERT INTO users(student_id,name,email,phone,password_hash,role,credit_score,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (sid, name, email, phone, hash_pw("123456"), "user", score, t))
        _add_user("20240001", "张三", "zhangsan@stu.edu.cn", "13800000001", 100)
        _add_user("20240002", "李四", "lisi@stu.edu.cn", "13800000002", 100)
        _add_user("20240003", "王五", "wangwu@stu.edu.cn", "13800000003", 58)

        def uid(sid):
            return query_one(conn, "SELECT id FROM users WHERE student_id=?", (sid,))["id"]

        zhang = uid("20240001")
        li = uid("20240002")
        wang = uid("20240003")

        # 演示订单（覆盖不同状态，全部落在过去几天，避免污染管理端「今日订单」）
        def add_order(no, pub, station, code, item, reward, desc, status, created, courier=None,
                      accepted=None, urgent=0, close_reason=None):
            conn.execute(
                "INSERT INTO orders(order_no,publisher_id,courier_id,station_id,pickup_code,item,reward,"
                "description,urgent,status,close_reason,created_at,accepted_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (no, pub, courier, station, code, item, reward, desc, urgent, status, close_reason,
                 created, accepted))
            return conn.execute("SELECT last_insert_rowid() i").fetchone()["i"]

        o1 = add_order("KD202410120001", zhang, 1, "8-3-1010", "两件衣服", 3.0, "送到 3 号楼楼下",
                       "completed", t - 1 * 86400, courier=li, accepted=t - 1 * 86400 + 1800)
        add_order("KD202410120002", zhang, 2, "7-1-2205", "水果", 5.0, "比较重，送到南门",
                  "completed", t - 2 * 86400, courier=li, accepted=t - 2 * 86400 + 1200)
        add_order("KD202410120003", li, 1, "5-2-3301", "一本教材", 2.0, "放门卫即可",
                  "completed", t - 3 * 86400, courier=zhang, accepted=t - 3 * 86400 + 2400, urgent=1)
        add_order("KD202410120004", zhang, 3, "9-4-1108", "小包裹", 4.0, "送到 5 号楼",
                  "expired", t - 4 * 86400, close_reason="accept_timeout")
        add_order("KD202410120005", li, 2, "7-1-2206", "耳机", 3.5, "超时无人接单",
                  "expired", t - 5 * 86400, close_reason="accept_timeout")
        add_order("KD202410120006", zhang, 4, "6-3-2109", "生活用品", 6.0, "发布者撤回",
                  "cancelled", t - 6 * 86400, close_reason="publisher_cancel")

        # 互评种子：让「公开评价」在演示时就有内容可看
        def add_review(oid, reviewer, reviewee, rating, comment, created):
            conn.execute(
                "INSERT INTO reviews(order_id,reviewer_id,reviewee_id,rating,comment,created_at)"
                " VALUES(?,?,?,?,?,?)", (oid, reviewer, reviewee, rating, comment, created))
        add_review(o1, zhang, li, 5, "取件快，态度好，赞！", t - 1 * 86400 + 3600)
        add_review(o1, li, zhang, 5, "需求描述清楚，好沟通", t - 1 * 86400 + 7200)

        # 给李四一条站点偏好记录，用于演示推荐
        conn.execute(
            "INSERT INTO courier_station_stats(courier_id,station_id,order_count,last_taken_at)"
            " VALUES(?,?,?,?)", (li, 1, 3, t - 86400))
        conn.commit()
    finally:
        conn.close()
