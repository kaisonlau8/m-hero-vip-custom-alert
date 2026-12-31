# VIP 客户保养提醒

**猛士售后智能管理**的 VIP 客户保养招揽跟进与督导闭环系统。系统对接 **DMS 数据同步控制台（`:9003`）** 获取每日保养提醒任务，自动匹配在册 VIP 客户清单，经 **HeroClaw 通知控制台（`:9017`）** 向区域服务督导、门店售后负责人与全国收件人下发带交互按钮的飞书卡片与飞书待办；督导点击卡片「已提醒门店」后自动回写跟踪表并关闭对应飞书待办。

> 工具集总览 / 文档地图 / 依赖关系：[m-hero](https://github.com/kaisonlau8/m-hero)

| 项 | 值 |
|----|-----|
| 本地控制台 | `http://127.0.0.1:9002` |
| 卡片回调 | `POST /feishu/card`（网关转发至 `127.0.0.1:9002`，路径为 `https://<your-hostname>/vip/feishu/card`） |
| 统一入口（黄页） | `http://127.0.0.1:9004` |
| DMS 数据来源 | **DMS 数据同步控制台**（`http://127.0.0.1:9003` / `MHERO_DMS_DATA_DIR`） |
| 门店联系人中台 | **猛士联络人**（`http://127.0.0.1:9015` / `MHERO_CONTACTS_EXPORT_PATH`） |
| 实体档案与分群中台 | **门店与用户分群**（`http://127.0.0.1:9016`） |
| 通知与待办网关 | **HeroClaw 通知控制台**（`http://127.0.0.1:9017` / `MHERO_HEROCLAW_URL`） |

## 自动调度与闭环能力

本系统已全面取消前端「启动登录 / 开始录制 / 手动同步 / 手动触发」等手工按钮，所有数据同步与消息匹配推送均由后台定时任务自动运行（北京时间 `Asia/Shanghai`）：

| 触发时刻（北京时间） | 自动执行内容 |
|------|--------------|
| **00:00** | 自动同步飞书多维表 VIP 客户清单与区域提醒人，同步刷新门店目录缓存 |
| **08:30** | 由 **DMS 数据同步控制台（`:9003`）** 自动采集并发布最新保养提醒任务 `maintenance_reminders.json` |
| **09:00** | 自动执行 VIN 匹配 → 按区域/级别/角色分卡推送（**同一任务编码仅提醒一次**）→ 督导任务 upsert「VIP 客户维保跟踪」多维表并创建飞书待办 |

### 角色卡片与交互按钮

| 接收角色 / 场景 | 飞书卡片交互按钮 | 跟踪与待办闭环 |
|-----------------|------------------|----------------|
| 区域服务督导（未确认） | `[已提醒门店]`（主回调）+ `[查看本店 VIP 车辆]` + `[前往 VIP 概览]` | 按 `(任务编码, 督导)` upsert 跟踪表；点击「已提醒门店」后异步回写确认状态与时间，并自动完成该任务关联飞书待办 |
| 区域服务督导（已确认）/ 门店 / 管理员 / 全国 | 单店卡片附 `[查看本店 VIP 车辆]` + `[前往 VIP 概览]`；无门店编码汇总附 `[查看 VIP 保养明细]` | 已闭环任务仅补全业务字段，不重置确认状态也不重复发卡 |
| 服务健康守护通知 | 附 `[查看 VIP 保养明细]`（`primary`） | 连续探测异常触发告警，恢复后自动通知 |

同人多行提醒人配置会自动合并「区域」与「提醒级别」；任一行为督导则按督导角色处理。

## 控制台页面与权限体系

系统已接入全平台统一认证 `mh_sso`（默认飞书验证码登录 + 飞书一键登录 + 密码登录）与五级角色权限体系（由黄页 `/admin/accounts` 统一分配）：

- **超级管理员（`admin`）**：全部页面浏览与通知管理、全国收件人配置（门店联系人页保持只读）。
- **只读管理员（`readonly_admin`）**：全国全量只读浏览，所有写接口统一禁止。
- **区域服务督导（`supervisor`）**：全国可读对标，门店联系人页只读，不开放通知管理页。
- **门店用户（`store`）**：严格按所绑定门店编码行级隔离，仅可查看本店 VIP 车辆与保养提醒。
- **普通用户（`user`）**：仅可查看仪表盘区域与门店汇总概览，不展示单客/单车 VIN 明细。

### 现行导航栏

| 页面 | 路径 | 用途 |
|------|------|------|
| 仪表盘 | `/` | 保养数据状态、自动运行状态与 VIP 保养提醒明细（支持 VIN / 车主直达分群中台档案页，门店跳转单店工作台；普通用户展示汇总概览） |
| 联系人 | `/contacts` | **纯只读**展示门店列表、区域督导与售后负责人姓名；提供「前往猛士联络人维护」跳转引导，所有非中台门店联系人写接口统一返回 `403` |
| 通知管理 | `/notifications` | 接入 HeroClaw 统一配置飞书通知/待办模板、接收角色、适用 VIP 级别与安全测试发送，并维护本系统**全国收件人**（支持按客户级别勾选，持久化至未入库的 `config/national_recipients.json`，界面仅展示人员姓名与匹配状态，不展示手机号） |
| 单店工作台 | `/stores/<store_code>` | 单店基础信息、本店 VIP 保养提醒明细、归属 VIP 客户清单及 7 大系统跨站切换条 |

界面交互统一采用 `MheroFeedback` 悬浮反馈（Toast / Confirm / Modal），零顶部流内提示条跳动；全系统仅对 11 位手机号与 18 位身份证号脱敏，员工一律展示姓名。

## 快速开始与 CLI

```bash
python3 scripts/bootstrap.py
cp .env.example .env
# 填写 APP_ID、APP_SECRET、BITABLE_*、TRACKING_*、FEISHU_VERIFICATION_TOKEN 等配置

# 启动 Web 控制台（默认端口 9002）
./run.sh --console
```

常用 CLI（运维与离线试算）：

```bash
# 仅同步 VIP 清单与提醒人
./run.sh --sync

# 使用本地 Excel 干跑试算（不发送消息）
./run.sh --pipeline --skip-crawl \
  --import-xlsx path/to/maintenance_reminders.xlsx --dry-run

# 指定单个测试手机号发卡验证（严禁不指定测试人触发群发）
./run.sh --test --skip-crawl --test-phone <11位手机号>

# 启动定时调度（00:00 / 09:00）
./run.sh --prod
```

## 多维表格与主数据协同

### VIP / 提醒人（知识库 Base）

- Base token：`BITABLE_APP_TOKEN`（默认 `LaF7bGsZ5aGxIbskmP7cnp1Qnac`）
- VIP 表：`tblO0YW2AG2lPJBn`（VIN / 姓名 / 客户类别 / VIP级别 / VIP属性 / 车系）
- 提醒人表：`tblBCgluJyPS8NWT`（提醒人 / 区域 / 提醒级别 / **提醒人角色**：`管理员`｜`督导`）
- 路由口径：DMS「区域」∩ VIP「VIP级别」精确匹配提醒人的「区域」「提醒级别」
- 门店主数据：实时只读同步自 **猛士联络人（`:9015`）**；本系统全国收件人在 `/notifications` 页面维护（不选客户级别表示全部级别；勾选 `S级` 同时覆盖「S级（高管）」），同一 `open_id` 自动去重且不写督导跟踪表。

### 闭环跟踪「VIP 客户维保跟踪」

- Base：`TRACKING_BITABLE_APP_TOKEN`（默认 `YKtMbDFwjaoOSosJ8j4cBT74nbe`），表 ID：`TRACKING_TABLE_ID`
- 写入凭证：`TRACKING_APP_ID` / `TRACKING_APP_SECRET`（须开通 `bitable:app`）；未单独配置时 `TRACKING_FALLBACK_TO_MAIN=1` 回退 HeroClaw

| 字段分组 | 字段 | 更新策略 |
|----------|------|----------|
| DMS 任务 | 任务编码、VIN、门店编码/名称、区域、任务类型/状态、售后车系、用车人/车主及电话、下次预约时间、预约单号、任务创建日期、到期日期、首次回访日期/人、DMS有效状态、关闭时间 | 每日 upsert 刷新 |
| VIP | 客户姓名、VIP级别/属性、客户类别、车系 | 每日 upsert 刷新 |
| 系统 | 最近同步时间、提醒触发时间、督导、飞书消息ID | 同步时间每日刷新；触发时间/消息 ID 仅首次写入 |
| 闭环 | 跟踪状态（待提醒门店 / 已提醒门店）、督导确认时间、确认人 | 仅按钮回写；upsert **不覆盖** |

## 卡片回传配置（HeroClaw）

回调须在 **3 秒内** 返回 HTTP 200（超时客户端报错 `200341`）。本服务同步返回 Toast 与更新后的卡片（保留单店直达按钮），多维表回写、消息 PATCH 与飞书待办结案在后台异步完成。

1. 在飞书开放平台进入应用 **HeroClaw** → **事件与回调** → 配置 **卡片回传交互**（`card.action.trigger`）
2. 请求地址：`https://<your-hostname>/vip/feishu/card`（网关转发至 `127.0.0.1:9002/feishu/card`）
3. 将 Verification Token 写入 `.env` 的 `FEISHU_VERIFICATION_TOKEN`（如启用加密同步配置 `FEISHU_ENCRYPT_KEY`）
4. 本机自检：

```bash
curl -s http://127.0.0.1:9002/feishu/card
# {"ok":true,"service":"vip-alert-card-callback"}
```

## 关键脚本与数据文件

| 路径 | 说明 |
|------|------|
| `scripts/bitable_sync.py` | 自动同步 VIP 清单与提醒人（含角色合并） |
| `scripts/directory_sync.py` | 热读猛士联络人门店主数据、维护本系统全国收件人与姓名解析 |
| `scripts/dms_client.py` | 从 DMS 数据同步控制台热读 `maintenance_reminders.json` |
| `scripts/match_and_notify.py` | VIN 匹配、角色分卡、督导 upsert、IM 去重与飞书待办生命周期 |
| `scripts/feishu_client.py` | HeroClaw 交互卡片构造（含 `multi_url` 按钮）与发送/更新 |
| `scripts/tracking_bitable.py` | 「VIP 客户维保跟踪」多维表 create/upsert/闭环回写 |
| `scripts/health_watchdog.py` | 服务健康守护与异常/恢复告警 |
| `scripts/web_console.py` | `:9002` Web 控制台、只读联系人视图、通知管理集成与 `/feishu/card` 回调 |
| `data/vip_cache.json` | VIP VIN 缓存（运行态生成，不提交） |
| `data/recipients_list.json` | 提醒人缓存（运行态生成，不提交） |
| `data/sent_tasks.json` | 已发送任务编码与待办 `task_guid`（运行态生成，不提交） |
| `config/national_recipients.json` | 本系统全国收件人配置（运行态生成，不提交） |
| `data/heroclaw_notify_rules.json` | HeroClaw 通知管理规则与变更审计（运行态生成，不提交） |

## 环境变量（摘要）

见 [`.env.example`](.env.example)：

- HeroClaw：`APP_ID` / `APP_SECRET` / `MHERO_HEROCLAW_URL`
- DMS 与中台：`MHERO_DMS_DATA_DIR` / `MHERO_CONTACTS_EXPORT_PATH` / `MHERO_GROUPS_DB_PATH`
- 多维表：`BITABLE_*`、`TRACKING_APP_*`、`TRACKING_BITABLE_APP_TOKEN`、`TRACKING_TABLE_ID`、`TRACKING_FALLBACK_TO_MAIN`
- 卡片回调：`FEISHU_VERIFICATION_TOKEN` / `FEISHU_ENCRYPT_KEY`
- 测试与时区：`ADMIN_MOBILE=<11位手机号>`、`TZ=Asia/Shanghai`

**严禁提交** `.env`、密钥或包含真实手机号的运行态数据文件。

## 时区锁定（UTC+8 北京）

调度、日志、文件名时间戳统一使用 `Asia/Shanghai`（`scripts/time_utils.py` 中的 `ensure_beijing_tz()` 与 `beijing_*` 工具，进程环境配置 `TZ=Asia/Shanghai`）。

## 数据中台对接说明

本系统不再内置 DMS 浏览器爬虫、录制器或会话保活，所有 DMS 采集统一由 **DMS 数据同步控制台（`:9003`）** 定时自动执行，本系统通过 `MHERO_DMS_DATA_DIR` 自动热读 `maintenance_reminders.json`。
