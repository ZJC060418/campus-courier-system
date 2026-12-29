# -*- coding: utf-8 -*-
"""系统可配置参数。

敏感配置优先从环境变量读取；仓库中不保存邮箱授权码或其他凭据。
"""
import os


def _load_dotenv():
    """读取项目根目录的可选 .env 文件，不依赖第三方包。"""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv()

CONFIG = {
    # ---- 超时阈值（分钟）----
    "accept_timeout_min": 30,   # N ：待接单超时 → 自动关闭
    "remind_min": 60,           # T1：已接单未取件 → 第一次超时提醒
    "remind_interval_min": 30,  # 两次提醒之间的间隔
    "remind_limit": 2,          # 提醒封顶次数
    "release_min": 120,         # T2：严重超时   → 自动释放回抢单池

    # ---- 延误报备 ----
    "report_grace_min": 60,     # 报备延误后，取件时间顺延的分钟数
    "report_max_times": 1,      # 每单最多报备次数

    # ---- 邮箱（SMTP 真实发信：注册验证码 + 站内通知邮件推送）----
    "email_enabled": os.getenv("EMAIL_ENABLED", "").lower() in {"1", "true", "yes"},
    "email_notifications": os.getenv("EMAIL_NOTIFICATIONS", "").lower() in {"1", "true", "yes"},
    "smtp_host": os.getenv("SMTP_HOST", "smtp.qq.com"),
    "smtp_port": int(os.getenv("SMTP_PORT", "465")),
    "smtp_user": os.getenv("SMTP_USER", ""),
    "smtp_pass": os.getenv("SMTP_PASS", ""),
    "sender_name": "校园快递代取管理系统",
    "verify_code_ttl": 600,          # 验证码有效期（秒），默认 10 分钟

    # ---- 订单冲突限制 ----
    "max_active_orders": 2,     # 同一代取人同期最多进行中的订单数

    # ---- 信用分规则 ----
    "credit_init": 100,
    "credit_cancel": -10,        # 接单后无故取消
    "credit_timeout_remind": -5, # 超时未更新（每次提醒）
    "credit_timeout_release": -15,  # 严重超时自动释放
    "credit_good_review": 2,     # 完成且好评
    "credit_bad_review": -5,     # 差评
    "credit_report": -10,        # 举报核实
    "credit_unpaid": -20,        # 代取完成未付款（严重违约）

    # ---- 信用分档位 ----
    "level_normal": 90,
    "level_warn": 60,
    "level_restricted": 40,

    # ---- 接单上限动态规则 ----
    "default_accept_limit": 2,      # 默认同时进行中订单上限
    "high_credit_accept_limit": 4,  # 信用≥90 分放宽后的上限

    # ---- 评价 ----
    "review_window_hours": 48,      # 订单完成后可互评的时间窗口

    # ---- 登录安全（防暴力破解）----
    "login_max_attempts": 5,        # 连续失败 N 次
    "login_lock_seconds": 300,      # 锁定 N 秒（5 分钟）

    # ---- 文件上传（凭证/截图，仅本地存储）----
    "upload_folder": "uploads",
    "allowed_upload_exts": {"png", "jpg", "jpeg", "gif", "webp"},
    "max_upload_size": 5 * 1024 * 1024,  # 5MB

    # ---- 违约限制 ----
    "violation_limit": 3,        # 30 天内累计严重违约次数阈值
    "violation_ban_days": 7,     # 达到阈值后限制接单天数
    "violation_reasons": ["接单后取消", "严重超时自动释放", "举报核实扣分", "代取完成未付款"],

    # ---- 推荐评分权重（score = 站点匹配×3 + 履约率×2 + 时间新鲜度×1 - 当前负载）----
    "w_station": 3,
    "w_fulfill": 2,
    "w_fresh": 1,
    "w_load": 1,
}
