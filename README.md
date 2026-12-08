# OurA Navi Monitor

[换机／GitHub ZIP 续接入口](START_HERE.md)提供当前主线交接、状态快照、验收摘要和本地环境步骤。

LCS RAG APP 的用户使用数据分析平台有四个主导航页。

- `全体サマリー`
- `ユーザー分析`
- `ユーザー管理`
- `資料管理`

在全体总览或员工详情页，点击顶部的「CSV出力」可选择问答日志、总览人员一览、个人分析或 News・学会报表。各类报表默认导出完整内容，也支持勾选列。问答日志可用日历指定日本时间起止日期，News 使用总览中 08 所选的期间。

本仓库现在采用一套未版本化的正式契约：没有第二套 dashboard、旧 API
fallback、旧 BigQuery 读取链或关键词分类器。

全体サマリー提供 `全体`、`DM`、`HCS`、`ブロック` 四个页签。
`cohort=all|dm|hcs|block` 与日期、地域共同作用于整页指标及导出。全体是启用的
DM/HCS/ブロック MR 合集，比例按合并后的分子、分母重算。本社和管理员不进入
全体统计；MisW本社也不进入用户地图或个人分析。用户管理中的 `チーム` 支持
DM／HCS／ブロック三类 MR，允许留空；非 MR 保持空值。三类 MR 都保留 MR 经历。

## 文档入口

- [最终产品与数据规范](docs/OURA_NAVI_MONITOR_FINAL_SPEC.md)
- [字段白话辞典](docs/MONITOR_FIELD_CATALOG.md)
- [实施、删除与切换清单](docs/IMPLEMENTATION_AND_CUTOVER_CHECKLIST.md)
- [日常更新与名单发布流程](docs/MR_ROSTER_RELEASE.md)：以 `scripts/routine_release.py` 为入口
- [文档权威说明](docs/README.md)

## 当前本地代码

- `app/`：FastAPI、IAP 管理员校验、分析 API、用户名单/标签管理、
  Firestore 会话读取和增量任务。
- `frontend/`：四个页面的 ES Modules、Chart.js、日本 SVG 地图和响应式样式。
- `sql/`：同一 `oura_navi_monitor` dataset 内的正式事实表、唯一的
  `dashboard_events_v2` / `dashboard_user_list_v2` run-bound 读取合同和数据质量检查；不维护
  `user_daily` 或第二套 dashboard 快照。
- `scripts/`：默认仅输出 plan；需要云端写入的脚本必须同时提供精确参数、
  受批准凭据和 `--apply`。
- `deploy/`：唯一运行环境配置。Monitor Web 服务的候选创建由
  `cloudbuild.yaml` 负责。仅更新网页时，管理员可在 Cloud Run 切换流量后用原网址验收。
  同时更新网页和后台 Job 时，按 `scripts/routine_release.py` 执行联合发布。

LCS 上游的结构化事件实现位于相邻仓库：

```text
../lcs_mrchatbot-main
```

修改两仓日志合同时，先用实际 YAML、运行环境和 LCS serializer 做一次无云端
依赖的联合检查：

Windows（PowerShell）：

```powershell
.\.venv\Scripts\python.exe scripts/verify_lcs_monitor_local_contract.py `
  --lcs-repo ..\lcs_mrchatbot-main
```

Linux（Cloud Build / 容器环境）：

```bash
.venv/bin/python scripts/verify_lcs_monitor_local_contract.py \
  --lcs-repo ../lcs_mrchatbot-main
```

这项检查只证明本地 producer/consumer 与部署配置相容，不替代 Cloud Build、
BigQuery Refresh Job、候选 API 或页面验收。

## 本地启动

生产模式校验 IAP 签名凭据 `x-goog-iap-jwt-assertion` 和受众，并核对凭据中的邮箱是否在 Monitor 管理员名单中。仅在本机验收时显式启用本地管理员 header。

Windows（PowerShell）：

```powershell
$env:MONITOR_ALLOW_UNVERIFIED_LOCAL = "true"
$env:MONITOR_ADMIN_ALLOWLIST = "2401145@tc.terumo.co.jp"
.\scripts\run_local.ps1
```

Linux（容器环境）：

```bash
MONITOR_ALLOW_UNVERIFIED_LOCAL=true \
MONITOR_ADMIN_ALLOWLIST=2401145@tc.terumo.co.jp \
./scripts/run_local.sh
```

打开 `http://127.0.0.1:8080/dashboard`。本地 header 只用于明确启用的本机
测试；部署配置固定为 `MONITOR_ALLOW_UNVERIFIED_LOCAL=false`。

## 安全与发布边界

- 名单姓名、邮箱和标签只保存在 Monitor 专用 Firestore 集合；分析事件和
  BigQuery 事实表只使用 LCS 已验证登录 `user_id`，不保存邮箱或问答正文。
- 标签只影响 Monitor 展示，不能改变 MR/用户分析范围或 IAP 权限。
- 仓库修改不等于 BigQuery、Firestore、Logging、IAM、Scheduler、Cloud Run
  或流量已经改变。
- 历史原始来源 `run_googleapis_com_requests`、stdout、stderr 与 LCS Firestore
  不删除。旧 `monitor_answer_events` 只有在历史编译、数量核对和正式事实验收后
  才能删除；它的旧成功标志不会迁移成“完整交付率”。
- 生产旧 BigQuery 定时查询已于 2026-11-28 暂停，四张旧表继续保留。
  软件发布核对旧查询的标识、SQL、停用状态以及现役问答和 News 的数据来源。
  小时刷新由 Cloud Scheduler 单独触发。软件发布保持旧 15 分钟 Scheduler 暂停。
  历史重建工具 `rebuild_history` 仍读取 `monitor_answer_events`，需要单独安排。
- 构建成功、候选 revision、IAP 登录验收、业务验收和生产流量是六个不同
  状态，不能互相代替。

## 用户名单更新

`scripts/import_monitor_users.py` 按 A:G 标题识别唯一名单 sheet，不依赖 sheet 顺序。
当前来源是 `260811_OurANavi開発・運営業務チェックリスト_最終版_20261117.xlsx`
的 `OurA-Naviユーザー管理`；每次使用前重算最新文件哈希，其余开发、选项和地图 sheet
不会导入为用户。A:G 使用现有字段；H 列额外职务忽略，不保存、不显示；I 列
`HCSチーム` 等兼容团队列可为三类 MR 保存到 `team`。G 列同时识别 `MR(ブロック)`、
`本社(MisW)`、`本社(セールスマーケ)` 及全角括号；旧 `MR`/`DM専任` 仍对应 DM。
本社/管理员的 `東京 + 虎ノ門` 在导入时
沿用已有 `本社・虎ノ門` 地区身份。MR 的所属区域以 A 列为准，不从勤務地推断。

默认仅核对工作簿，不联网。重复邮箱必须用 `--resolve-duplicate 'EMAIL=MR(HCS)'`
等明确选择其中一个部門，不能自动保留最后一行。2026-11-17 的名单输入为183人，
保留线上7人停用并启用新增13人时，预期启用176人、整体统计150人
（DM 64、HCS 75、ブロック11）、用户分析172人。这是核对基线，不是运行时常量；
最终使用 compare 的 `resultingRosterCounts` / `resultingScopeCounts` 和写后读回确认。

既有名单更新使用 `--sync`，按规范化邮箱匹配原记录，保留 roster ID、已绑定登录
身份、标签、启停状态和创建时间。已删除身份保留删除状态并跳过同步，旧Excel不能
将其恢复。未出现在工作簿中的用户保持原状。先读当前名单：

Windows（PowerShell）：

```powershell
$env:PYTHONPATH = "."
.\.venv\Scripts\python.exe scripts/import_monitor_users.py "<LATEST_WORKBOOK_XLSX>" `
  --sync --compare-current `
  --credential-file "<APPROVED_CREDENTIAL_PATH>"
```

Linux（Cloud Build / 容器环境）：

```bash
PYTHONPATH=. .venv/bin/python scripts/import_monitor_users.py '<LATEST_WORKBOOK_XLSX>' \
  --sync --compare-current \
  --credential-file '<APPROVED_CREDENTIAL_PATH>'
```

核对输出的新增数、修改数、字段变化数后，使用同一份输入及参数，移除
`--compare-current`，增加 `--apply --actor '<ADMIN_EMAIL>'`
和 `--expected-sync-digest '<syncDigest>'`。摘要变化时拒绝执行，必须重新比对。
同步逐用户事务提交并写审计，任一失败后重新比对可继续，不能把它当作全名单原子事务。
保留原无 `--sync` 的 bootstrap 模式，其禁止覆盖既有不同记录。

Monitor Web 支持读取 `summary_role_v1`、`summary_department_v2` 和新
`summary_department_v3` 已发布快照。旧策略按冻结的部门/范围规则验证，
不能用旧回执接纳新部门。v3 Refresh 发布前必须确保承接生产流量的Web能读取v3；
不能在旧Web仅支持v1/v2时提前发布v3快照。未知策略和损坏的快照仍拒绝读取。
新增名单需完成 Firestore 同步、Refresh Job 更新和新快照发布后才会出现在分析页面。
发布前应使用候选代码只读验证当前线上快照的全体、DM、HCS、ブロック、用户明细和 News 接口，
仅通过模拟 API 的浏览器测试或部署信息校验不足以确认数据可读。
`team` 同步到 Firestore、问答与 News 名册快照，供用户日志 CSV 使用；分析图表不追加团队展示。

地图使用 `DMエリア追加` sheet 的县域划分，并供四个页签共用。地图按エリア
统计，47 个都道府县按支店业务区域显示。新潟归関東A，沖縄归九州。
用户管理保留实名，分析页使用人员档案号。

Cloud Build 创建无流量候选 Web 版本。正式软件发布独立读回网页、统计及资料 Job。
[日常更新流程](docs/MR_ROSTER_RELEASE.md) 中的默认软件计划先验证两路数据契约，
保存并恢复调度器原始状态，核对一次自然发布。一次性人员迁移另行办理。

## 删除Monitor用户

用户管理区分有効、停用和删除。停用用户仍在默认名册中；删除确认后归档名册记录，
保留身份约束、历史日志及删除审计，默认列表隐藏该用户。

网页默认只维护 Monitor 名册。发布配置确认授权处理服务就绪后，在 Monitor 网页显式设置 `MONITOR_IAP_ROSTER_SYNC_ENABLED=true` 才开启联动。

联动启用后，管理员通过用户管理页新增启用人员或重新启用人员时，Monitor 会登记该邮箱的 IAP 开通请求。停用或删除时，会登记撤销请求。更换邮箱时，先撤旧邮箱再处理新邮箱。目标是生产 `lcs-rag-app` 上的个人 `roles/iap.httpsResourceAccessor`。网页会显示每项处理结果，管理员也可以从「IAP 連携履歴」查看或重试。同一邮箱已有个人授权时保留原授权条件。群组和上级资源另行授予的访问权继续由原策略管理。

常驻模式使用 `MONITOR_IAP_DISPATCH_MODE=tasks`。保存名单时，Monitor 同步保存这次授权操作，再向 Cloud Tasks 的 `oura-navi-monitor-iap` 队列投递操作编号。私有服务 `oura-navi-monitor-iap-worker` 在 `us-central1` 保持一个实例就绪，用 `oura-navi-monitor` 账号处理并读回个人授权。队列使用专用的 `oura-monitor-iap-invoker` 身份调用服务。员工日常登录和提问沿用原流程。

名单保存后若网页意外退出，`oura-navi-monitor-iap-outbox` 每两分钟检查已到期的常驻模式待办。重复投递共用同一份操作记录。管理员可在「IAP 連携履歴」查看需要处理的失败。旧版网页使用的 Cloud Run Job `oura-navi-monitor-iap` 按原镜像保留。候选构建会核对队列、服务镜像、调用身份与恢复调度，然后给新网页挂上 `candidate` 标签。

管理 API 给浏览器返回当前管理员专用的 `managementRef`，用于编辑、归档、解决绑定冲突和申请补录。分析页显示既有分析编号。首次授权访问管理名单时，网页运行账号在 Monitor Firestore 的 `monitor_web_configuration/management_refs_v1` 建立一份随机密钥配置。各网页实例共享这份配置，长期保留以支持已打开的编辑页和回退版。
管理员 `DELETE /api/admin/users/{management_ref}` 必须携带当前 `expected_updated_at`
和 `expected_scope_policy_version`；并发变更拒绝覆盖，归档与审计在同一事务提交。
`include_deleted=true` 可读取删除记录，普通PATCH、身份绑定及Excel同步不能恢复它。
前端确认归档标记及默认列表均读回一致后显示成功；分析页在下一次成功发布快照后排除。
