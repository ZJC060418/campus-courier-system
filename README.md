# 校园快递代取管理系统

一个面向校园场景的 Flask Web 项目，覆盖发布快递代取需求、抢单、订单状态流转、履约评价、信用分风控和后台审核。项目不接入支付，报酬由双方线下结算。

## 核心功能

- 发布/接单：取件码仅对当前接单代取方可见，订单消息仅参与方和管理员可访问。
- 状态流转：待接单 → 已接单 → 已取件 → 已送达 → 已完成，关键操作写入订单日志。
- 超时调度：使用 APScheduler 定时处理无人接单关闭、取件提醒和严重超时释放。
- 信用风控：支持分档权限、接单数量限制、近期违约限制和信用流水。
- 推荐排序：按历史常用站点、履约率、新鲜度和当前负载进行可解释评分。
- 规则式聊天助手：使用对话驱动的意图解析完成查单、发单、接单、报修和评价等操作，不依赖外部 AI API。
- 管理与审计：支持举报审核、申诉、评价管理、用户详情和管理员仪表盘。
- 基础安全：密码加盐哈希、CSRF 校验、登录失败锁定、手机号脱敏和上传凭证访问控制。

## 技术栈

Python 3 · Flask · SQLite · APScheduler · Waitress · Chart.js

## 页面预览

![登录页面](docs/screenshots/login.png)

![订单大厅](docs/screenshots/order-hall.png)

## 项目结构

```text
app.py            Flask 路由与页面流程
chat.py           规则式自然语言交互
config.py         可配置阈值与超时窗口
db.py             SQLite 建库、迁移与演示数据
logic.py          信用分、通知、审计等共享业务逻辑
recommend.py      订单推荐评分
scheduler.py      超时扫描与通知清理
templates/        Jinja2 页面模板
static/           PWA 资源与页面样式
tests/            自动化冒烟测试
```

## 本地运行

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python app.py
```

浏览器访问 `http://127.0.0.1:5000`。首次启动会创建 SQLite 数据库和演示数据。

如需启用真实邮箱验证码，复制 `.env.example` 为 `.env`，填写发件邮箱和 SMTP 授权码，并将 `EMAIL_ENABLED` 设置为 `true`。不要在仓库或聊天记录中提交真实授权码。

## 演示账号

| 角色 | 账号 | 密码 |
|---|---|---|
| 需求方 | `20240001` | `123456` |
| 代取方 | `20240002` | `123456` |
| 管理员 | `admin` | `admin123` |

演示账号仅用于本地运行。部署到公开环境前必须修改密码并移除默认数据。

## 测试

```bash
python -m unittest discover -s tests -v
```

当前包含 14 个自动化测试，覆盖订单并发接单、状态流转、超时提醒与释放、信用分扣减与违约限制、评价幂等、上传凭证权限、CSRF 和规则式聊天查询。

## 数据与隐私

- `data.db`、`uploads/`、`.env` 和缓存目录均不进入版本控制。
- 上传凭证只允许上传者、相关订单参与方或管理员读取。
- 订单详情需要登录，且仅参与方和管理员可查看。
- 仓库中的演示姓名、邮箱和手机号均为测试数据。
