# -*- coding: utf-8 -*-
"""真实邮箱发信（SMTP）。未配置授权码时，调用方自动退回演示模式。"""
import smtplib
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr

from config import CONFIG


def send_code_email(to, code):
    """发送注册验证码。成功返回 True；失败/未启用返回 False（调用方退回演示模式）。"""
    if not CONFIG.get("email_enabled"):
        return False
    try:
        body = (f"【{CONFIG['sender_name']}】你的注册验证码是：{code}\n"
                f"请在 {CONFIG['verify_code_ttl'] // 60} 分钟内完成注册，请勿泄露给他人。")
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header(f"{CONFIG['sender_name']} · 注册验证码", "utf-8")
        msg["From"] = formataddr((CONFIG["sender_name"], CONFIG["smtp_user"]))
        msg["To"] = to
        server = smtplib.SMTP_SSL(CONFIG["smtp_host"], CONFIG["smtp_port"], timeout=15)
        server.login(CONFIG["smtp_user"], CONFIG["smtp_pass"])
        server.sendmail(CONFIG["smtp_user"], [to], msg.as_string())
        server.quit()
        return True
    except Exception as e:  # noqa: BLE001
        print("[mail] 发信失败：", e)
        return False


def send_notify_email(to, title, body):
    """发送站内通知邮件。成功返回 True；失败/未启用返回 False（不阻断业务）。"""
    if not CONFIG.get("email_enabled"):
        return False
    try:
        msg = MIMEText(body + "\n\n（本邮件由系统自动发送，请登录系统查看详情，请勿直接回复。）",
                       "plain", "utf-8")
        msg["Subject"] = Header(f"{CONFIG['sender_name']} · {title}", "utf-8")
        msg["From"] = formataddr((CONFIG["sender_name"], CONFIG["smtp_user"]))
        msg["To"] = to
        server = smtplib.SMTP_SSL(CONFIG["smtp_host"], CONFIG["smtp_port"], timeout=10)
        server.login(CONFIG["smtp_user"], CONFIG["smtp_pass"])
        server.sendmail(CONFIG["smtp_user"], [to], msg.as_string())
        server.quit()
        return True
    except Exception as e:  # noqa: BLE001
        print("[mail] 通知邮件发信失败：", e)
        return False
