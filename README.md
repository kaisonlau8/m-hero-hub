# 猛士售后智能管理 · 控制台黄页（m-hero-hub）

全平台统一工作台入口、三合一身份认证中心、五级角色权限与账号管理中心、只读权限申请工作台以及全员公告系统。

> 工具集总览、文档地图与架构依赖见顶层仓 `m-hero`。

## 核心功能

1. **工作台入口与关键词搜索（`/`）**：
   - 分组展示「核心中台」「业务应用」「网点与热力图」全部系统入口，支持按系统名称、功能说明及关键词（如「区域报表」「车主档案」「车辆档案」「用户分群」「MCP」）秒级检索与并发健康探活。
   - 按 `permissions-policy.json` 实时过滤当前用户可见卡片；「猛士售后MCP」「售后网点地图」「30城客户热力图」对所有已登录角色默认开放。
2. **统一三合一登录与首次设密（`/_auth/*`）**：
   - 支持**飞书验证码登录**（默认推荐：输入飞书绑定的 `<11位手机号>`，6 位验证码发送至个人飞书私聊；首次登录自动注册为「用户」）、**通过飞书一键登录**（网页 OAuth 2.0，飞书端内静默免登）与**账号密码登录**（连续输错 5 次锁定 15 分钟）。
   - 新注册及重置密码账号在全局会话中带 `npw=True`，统一引导至 `/_auth/set-password` 完成首次登录设密后自动跳回原目标。
3. **账号设置与自助安全能力（`/account`）**：
   - **免原密码修改登录密码**：通过飞书验证码（`POST /account/password/otp/send` → `POST /account/password`）直接设置新密码，无需记忆或输入当前密码。
   - **绑定 / 更换登录手机号（登录账号）**：输入新 `<11位手机号>` 并完成飞书验证码核验（`POST /account/phone/otp/send` → `POST /account/phone`），原子重命名登录账号、迁移全部权限策略/角色覆写与公告/权限申请记录、吊销旧号会话并无缝续签新会话。
   - 全页面严格展示用户姓名与绑定状态标签（`已绑定` / `待绑定`），严禁展示明文或脱敏手机号。
4. **五级权限与账号管理中心（`/admin/accounts`，仅超级管理员）**：
   - 五类用户群体（`admin` / `readonly_admin` / `supervisor` / `store` / `user`）权限模板矩阵，保存后无需重登实时生效；
   - 账号名录多维筛选、新建账号、编辑权限（督导所辖售后区域 / 门店 110 店多选器 / 自定义系统 / 单系统角色覆写）、重置密码、停用/启用与操作记录审计。
5. **系统只读权限申请与飞书快审（`/access-requests`、`/admin/access-requests`）**：
   - 员工在线申请未开通业务系统的只读访问权限，自动通过 HeroClaw 向超级管理员推送带「同意 / 驳回 / 查看详情」按钮的飞书审批卡片，审批通过后即时生效且严守只读约束。
6. **富文本公告系统（`/announcements`、`/admin/announcements`）**：
   - 支持全体 / 按角色群体 / 按指定人员发布富文本与附件公告、首页置顶与重要公告自动弹窗、已读统计及飞书卡片同步推送。

## 本地监听与收录系统端口

公网统一网关通过反向代理发布（`https://<your-hostname>/...`），**不写入本仓库**；本地默认监听 `http://127.0.0.1:9004`。

| 分组 | 系统名称 | 本地默认地址 | 说明 |
|------|----------|--------------|------|
| 核心中台 | DMS 数据同步控制台 | `http://127.0.0.1:9003` | 统一 DMS 数据同步与区域日报推送 |
| 核心中台 | 猛士联络人 | `http://127.0.0.1:9015` | 特约店、服务督导与门店负责人权威通讯录 |
| 核心中台 | 门店与用户分群 | `http://127.0.0.1:9016` | 人/车/店实体档案、门店关联与多维分群 |
| 核心中台 | HeroClaw通知控制台 | `http://127.0.0.1:9017` | 全系统飞书通知/待办发送、统计与日志 |
| 核心中台 | 猛士售后MCP | 外链文档（`MHERO_MCP_DOC_URL`） | 全员默认可见，不做端口探活，状态恒定在线 |
| 业务应用 | 区域报表 | `http://127.0.0.1:9013` | 全国与各区域售后指标总览、明细与豁免审批 |
| 业务应用 | 事故车提醒 | `http://127.0.0.1:9000` | 事故维修超期跟进与飞书提醒 |
| 业务应用 | VIP 保养提醒 | `http://127.0.0.1:9002` | VIP 客户保养跟进与飞书提醒 |
| 业务应用 | 企业微信管理 | `http://127.0.0.1:5001` | 客户群管理、客户群归属、超时回复统计与评分 |
| 业务应用 | NSS 问卷提醒 | `http://127.0.0.1:9005` | 交付 90 天售后问卷回访提醒 |
| 网点与热力图 | 售后网点地图 / 30城客户热力图 | 静态外链（可在未入库 `config/services.local.json` 覆盖） | 全员默认可见 |

> 历史已下线服务（原助手 APP 安装看板 `:9006`、旧门店管理 `:9014`、旧一客一档 `:9011`）已从黄页移除。

## 数据存储与环境变量

- **业务存储**：SQLite 数据库 `data/hub.sqlite3`（可通过 `MHERO_HUB_DB` 覆写），存储权限申请（`access_requests`）、公告正文与附件索引（`announcements`）及阅读回执（`announcement_reads`）；公告附件存放在 `HUB_MEDIA_DIR`。
- **关键环境变量**：`MHERO_AUTH`、`MHERO_AUTH_LOGIN_MODE`、`MHERO_AUTH_SSO_SECRET`、`MHERO_AUTH_POLICY_FILE`、`MHERO_AUTH_REVOKE_FILE`、`MHERO_AUTH_ROLE_OVERRIDES_FILE`、`MHERO_AUTH_OTP_FILE`、`MHERO_ADMIN_CRED_FILE`、`MHERO_HEROCLAW_URL`、`MHERO_HEROCLAW_TOKEN`、`MHERO_MCP_DOC_URL`、`MHERO_PUBLIC_BASE_URL`。
- 对外跳转覆盖写在**未入库**的 `config/services.local.json`（模板见 `config/services.local.json.example`）。

## 快速开始与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config/services.local.json.example config/services.local.json   # 按需填写
./run.sh

# 运行单元测试
PYTHONPATH=../m-hero-1/m-hero-auth pytest -q
```
