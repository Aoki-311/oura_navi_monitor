# Monitor 主线闭合情况与后续任务交接

更新日期为 2026 年 12 月 6 日，日本时间。代码基线为 990f604，本次提交将本交接纳入仓库。本文供接手开发、发布和运营核对使用。本版提供仓库内相对链接与验收摘要，可随 GitHub ZIP 在另一台电脑阅读。原始生产明细按既有档案取得。

本轮交付是一份交接文档。状态依据本地代码、既有验收回执及本轮只读云端查询。人员、原文和索引的数字均附有核对时间。接手后的变更以当时的实际状态为准。

## 1. 接手先看这几件事

1. Monitor 的前端改修、用户日志 CSV、人员 IAP 联动、一次性名册对齐、MR 团队补录已有实现和验收记录。
2. 人员样本的 16 轮提问／18 次回答尝试已经核对闭合，范围是 11 月 19–30 日 JST。个人详情、总览及两种 CSV 一致。
3. 资料管理已经具备选 BU、进真实文件夹、文件及文件夹上传、确认后生成 manifest.jsonl、通过元数据导入、按文档 ID 验证搜索、已有原文补登的链路。
4. 换版、恢复、批量删除已有代码及本地浏览器验收。生产页面的开关仍关闭，真实破坏性操作验收留待后续。
5. 最新修复解决了正式网址与 candidate 指向同一版时，Cloud Run 流量回执合并行导致的只读误判。网页与发布检查共用流量语义，真实冲突仍会阻止写入。
6. 应用修复已提交并推送到 main，提交为 `990f60498df64031d429c72885c5e59261391db2`。对应构建为 `8cc33ad0-03ea-43a1-894f-03257b45eedb`，审批及构建续接状态见 [CURRENT_STATE.md](CURRENT_STATE.md)。
7. 正式网页在本轮快照中仍为 `c86bd92`，流量 100%。服务级最少实例数 1 已生效。
8. Monitor 能管理 MisW 的资料库。生产问答服务 lcs-rag-app 的多 BU 分权与 MisW 问答接入仍是后续主线。
9. 最新改动的本地全量回归为 2,575 项通过，资料管理浏览器回归为 59 项通过。新增服务级常驻配置又完成 40 项相关发布检查。
10. 接手第一步是核对本次构建结果、候选镜像与实际路由，再安排用户验候选页面及后续正式切换。用户一直保留正式切流决定权。

## 2. 交接时的实际版本与资源

### 2.1 应用修复交接时的归档快照

下表保留 23:12 的归档状态，较新的只读结果见 [当前状态](CURRENT_STATE.md)。

| 项目 | 本轮读回 |
|---|---|
| 查询时间 | 2026-12-06T23:12:43+09:00 |
| 已推送代码 | 990f60498df64031d429c72885c5e59261391db2 |
| Cloud Build | 8cc33ad0-03ea-43a1-894f-03257b45eedb |
| 构建／审批状态 | WORKING / APPROVED |
| 构建中步骤 | candidate-browser-contract |
| 正式正流量分配 | oura-navi-monitor-c86bd92-c764fcaf 100% |
| 全部活动标签 | candidate → oura-navi-monitor-c86bd92-c764fcaf |
| 服务级最少实例数 | 1 |
| 服务配置代际 | 114 |
| oura-navi-monitor-c86bd92-c764fcaf 镜像 | us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:a91380df153481fa25548abefd09b0b3a89d8541602eb4420b95a2ccd181e738 |
| oura-navi-monitor-c86bd92-c764fcaf 运行身份 | lcs-agent@lcs-developer-483404.iam.gserviceaccount.com |
| oura-navi-monitor-c86bd92-c764fcaf 资料开关 | 上传=true，补登=true，换版／删除=false |
| 现有刷新 Job 镜像 | us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:4c4e4871c56921be32c95f2a9b0a135105c60d97a011cf62b7a9579041e4f00b |
| 现有刷新 Job 配置就绪 | CONDITION_SUCCEEDED；配置就绪需与每次执行成功分别核对 |
| 现有刷新 Job 运行身份 | lcs-agent@lcs-developer-483404.iam.gserviceaccount.com |

构建查询时处于 WORKING。审批已通过。接手时先更新构建终态及候选标签，当前快照中的两个网页入口仍指向旧镜像。

[本次 Cloud Build](https://console.cloud.google.com/cloud-build/builds;region=us-central1/8cc33ad0-03ea-43a1-894f-03257b45eedb?project=643644246736)

正式网址为 [Monitor](https://oura-navi-monitor-qauqyr75hq-uc.a.run.app)。候选网址为 [candidate](https://candidate---oura-navi-monitor-qauqyr75hq-uc.a.run.app)。candidate 是标签，指向会随候选发布变化。打开前应读回标签绑定。[本轮线上只读快照](EVIDENCE_INDEX.md#e001)

### 2.2 本地代码与 Git

| 项目 | 交接值 |
|---|---|
| 实际开发 checkout | 仓库解压根目录 |
| 原开发分支 | monitor-material-rag-registration-20261204，ZIP 恢复后使用 main |
| 已验收应用修复提交 | 990f60498df64031d429c72885c5e59261391db2 |
| 父提交 | c86bd92f6afb4829f5471185cfd84bc7b7a79593 |
| Git 远端 | https://github.com/Aoki-311/oura_navi_monitor.git |
| 应用提交时工作区 | 修复已提交，本次另行追加交接文档 |
| 本轮交接文档 | docs/handoff/MAINLINE_HANDOFF.md |
| 本轮查询证据 | [验收摘要](EVIDENCE_INDEX.md)及[云端状态](CURRENT_STATE.md) |

从 GitHub ZIP 解压后，以解压目录为项目根。先读根目录 START_HERE.md，通过 restore_git.py 核对文件并恢复 Git 元数据。本地开发统一使用 **Windows（PowerShell）**，云端 CI/CD 与运行环境为 **Linux（Cloud Build / Cloud Run）**。

### 2.3 云端组成

| 用途 | 项目／资源 | 说明 |
|---|---|---|
| Monitor 网页、Job、构建 | lcs-developer-483404，us-central1 | 主服务 oura-navi-monitor |
| 网页运行身份 | lcs-agent@lcs-developer-483404.iam.gserviceaccount.com | 负责管理员网页和受理 |
| 资料及 IAP Job 运行身份 | oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com | 按实际 Job 读回确认 |
| 定时触发身份 | oura-monitor-scheduler@lcs-developer-483404.iam.gserviceaccount.com | 刷新 Job 的普通执行及参数执行此前已确认 |
| 人员／运营 Firestore | lcs-developer-483404 / lcs-user-data | 名册 monitor_users，另有联动待办与发布记录 |
| Monitor BigQuery | lcs-developer-483404.oura_navi_monitor | 问答、News、发布水位与分析快照 |
| CSV 私有桶 | gs://oura-navi-monitor-user_data | 由受保护下载接口校验所有者、有效期及对象版本 |
| RAG datastore | lcs-general，global | 九库都在 default_collection 下 |
| LCS 原文桶 | gs://lcs_rag_source | 四个资料根目录 |
| MisW 原文桶 | gs://misw_rag_source | 五个资料根目录 |
| 生产问答服务 | lcs-rag-app | Monitor 本轮只服务这一生产入口 |
| OurA 多 BU PoC | oura-navi-test | 独立试验环境，保持其名单与会话边界 |

人员档案、身份绑定、聊天正文、分析快照、联动待办采用各自的数据集合／表。邮箱用于管理员管理和身份对账，已验证的 IAP subject 用于认定使用者。员工正常打开原网址，无须输入 user_id。

## 3. 主线闭合总表

“已上线并有验收”表示存在对应生产回执。“本地通过”表示已有可执行代码和离线／本地浏览器结果。“待发布或线上确认”说明仍有明确的交付动作。

| 主线 | 当前闭合情况 | 接手后重点 |
|---|---|---|
| 前端整体 a–h 改修 | 已并入后续发布，多处有真实页面与 CSV 验收 | 对新版本做常规冒烟，按用户新反馈再改 |
| 用户日志 CSV | 日历、选列默认全选、实际文件下载已验 | 保留用户日志与汇总导出的口径差别 |
| 分析匿名展示 | 分析侧五位编号，管理侧姓名邮箱；编号查重已有实现 | 保持两类页面与导出的边界 |
| 用户管理弹窗 | 三种角色、部门规范、移除重复字段与手工再集计已交付 | 角色后台校验与非 MR 统计范围 |
| IAP 自动联动 | 重复添加、停用撤权、恢复有真实回执 | 现有直接授权与 Monitor 新增授权都走同一管理方式 |
| Excel／Monitor／IAP 一次性对齐 | 2026-12-02 核对 192 个邮箱一致 | 今后按经批准的 Excel 变更处理，无每日全量任务 |
| MR チーム | 2026-12-03 实补 78 人，153 名 MR 的快照／日志 CSV 验收完成 | 团队用于后台日志 CSV，分析图表按既定展示 |
| 问答／News 每小时刷新 | 已修复内存与历史漏算问题，生产有成功刷新 | 独立观察两路 data_through，保留正常调度 |
| 人员历史回补 | 自动回补、幂等、按人按日期推进已有实现与生产首轮回执 | 仍需看队列剩余窗口，首轮完成只覆盖该轮 |
| 16／18 样本 | 已生产对账闭合 | 保留回执即可 |
| 537 次历史待确认 | 同批候选重放恢复 535 个首问，2 次证据不足 | 保留使用痕迹和不确定性 |
| BigQuery 发布／保留期整治 | 已有生产迁移、旧调度暂停及清理记录 | 仅对明确选定对象做后续清理 |
| 资料浏览、上传、补登 | 已有 MisW 真实后台验收，本次同版误判修复本地通过并已推送 | 完成本次候选核对、正式切换与新版在线验收 |
| 换版、恢复、删除 | 代码与本地浏览器闭合，生产开关关闭 | 受控上线模式、专用验证资料、逐流程实证 |
| 权限就绪 | 两个运行身份、九库、两桶有只读核对 | 新版 Job 发布后再读回真实身份及绑定 |
| 网页常驻 | 服务级 1 实例已生效 | 实测冷启动改善和正常查询耗时 |
| 生产多 BU 问答与 Monitor BU 授权 | 用户要求暂缓 | 先正式问答后端隔离，再接 Monitor 授权管理 |
| MisW 产品 ontology／价格 | 用户要求后续逐步补齐 | 产品身份与 BigQuery SQL 分别设计、接入和验收 |

## 4. Monitor 前端与 CSV 已交付内容

### 4.1 全体サマリー

- 顶部期间改变时，各模块先采用该期间，再允许模块单独调整日期。News 的 08 统一控制 09–11。
- 删除用户指出的标题、主要 KPI 及图下重复说明。正常状态使用简洁展示，过期或失败时保留必要提醒。
- 初回質問モード饼图悬停显示件数与百分比，社内／社外名称和颜色统一。
- 活性度按所选期间的营业日提问日数计算。营业日为 JST 周一至周五，祝日计入，周末排除。
- 重度下限为 ceil(N×50%)，核心下限为 ceil(N×25%)，同下限时优先判重度。
- 用户后来确认，将无可确认记录的展示并入休眠，保留后台依据用于进一步区分。界面已经撤掉“历史待确认／記録なし”这一额外档位及一直显示的名册未联结提示。
- 制品图及制品×質問種類分别有期间控制、较大字体和布局。数量应以实际分类字段及统计首问为准。
- 用户一览放宽、字号调整、表头筛选排序，详情采用真链接，可右键新窗口打开，返回保留筛选与位置。

10 月 MR（DM）验算为 N=22，重度／核心／轻度／休眠／未利用是 4／16／36／8／0。这个样本是已保留历史数据与当时名单下的验算基准，换名单或水位后应先确定比较条件。[活性度验算](EVIDENCE_INDEX.md#e002) · [后续休眠展示决定及对账](EVIDENCE_INDEX.md#e003)

### 4.2 用户分析

- 个人利用サマリー重新安排指标、字号、间距和响应式布局，明确全期间最终使用与所选期间指标。
- “同じエリア”“同じ役割”的比较为排除本人后的可比组平均，并显示本人、组平均和比较人数。人数不足时显示原因。当前分组可能跨 BU，生产 BU 分权上线时要复审比较群体。
- 用户需求／質問テーマ以有统计证据的首问分类字段为准，区分无提问、未识别产品及缺分类。删除重复質問種類区。
- 删除回答試行モード及饼图下重复小字。模式与设备悬停显示件数及百分比。
- 会话按 LCS 当前采纳的可见轮次读取，过滤编辑、重生成留下的历史分支。消息列表按需加载。
- 会话行移除旧 BU 所属不明；右侧按可见全部用户提问显示社内／社外标签，单条消息标签紧贴“ユーザー”。缺乏模式依据时留空，历史缺失量保留在后台核对。
- 个人页与总览分析侧显示稳定的五位匿名编号，新增分配时查重。用户管理侧不提供编号与实名的对照 UI／导出。

个人页真实样本已核对产品、主题、模式和设备 tooltip。页面查询优化有证据，所有使用场景的首屏速度仍须观察。查询中位数曾由 1.267 秒降至 0.533 秒，本地浏览器多轮首屏与消息打开未呈现稳定改善。[个人页产品与主题线上验收](EVIDENCE_INDEX.md#e004) · [性能实测](EVIDENCE_INDEX.md#e005)

### 4.3 用户管理与四类 CSV

角色固定为“社員MR”“コントラクトMR”“本部メンバー”，前后端都校验。部门规范为“本社（DM）”等一致写法，旧“本社（セールスマーケ）”已按人员表口径处理。弹窗移除了重复雇用区分、管理ラベル和手工期间再集计。管理页保留姓名邮箱。

四类导出为用户日志、总览、个人、News。用户日志可以用日历选 JST 起止日期，自选列默认全选。CSV 文件通过私有桶保存，由网页受保护接口交给当前管理员下载。已处理大文件下载、过期旧链接及重新生成后的实际下载，成功／失败使用自然日语反馈。

管理页的姓名邮箱搜索不会带入分析页 URL。分析导出保持匿名展示规则，用户管理相关导出保持既定实名字段边界。[四类 CSV 对账](EVIDENCE_INDEX.md#e006) · [私有桶、匿名边界和下载修复证据](EVIDENCE_INDEX.md#e007)

## 5. 人员、IAP、团队的封账记录

### 5.1 一次性名单对齐已完成

2026-12-02 的逐邮箱最终回执为 Excel 192、有效 Monitor 档案 192、lcs-rag-app IAP 直接个人授权 192，三个邮箱集合相同。另有 1 个归档档案，技术服务账号单独保留。缺的 13 人、角色不一致的 2 人、新潟 4 人及后续 9 人补档已经经过后续流程处理。今天未再次读取三方全量邮箱，这个 192 是带日期的封账结果。[逐邮箱最终核对](EVIDENCE_INDEX.md#e008)

已确认的特殊人员变更应保留在后续受控 Excel 中，包含离职归档／撤权、保留人员回填及姓名更正。7 名本社（HCS）按東京／虎ノ門，2 名 MR（ブロック）按関西／大阪、営業経歴20年以上处理。使用最新根目录人员表，后续更换时重新核对选定差异即可。

### 5.2 IAP 联动已验

管理员按邮箱新增／启用／停用人员，Monitor 受理后由独立联动处理器更新 lcs-rag-app 的 IAP 直接授权。重复添加已有授权会给出正常反馈并保持已有档案，停用／删除有确认和动态进度。操作对象包括历史人工添加的直接授权。

员工继续使用 lcs-rag-app 原网址。权限管理任务在管理操作时执行。IAP 登录与问答请求的既有身份验证继续由服务负责。

停用撤销相应邮箱的直接授权。若以后采用群组或上级项目授权，应将它们纳入有效访问核对。此前运营按直接个人授权对齐。员工只登录但尚无可验证使用痕迹时，可以还没有聊天或统计记录。Monitor 在刷新投影时用生产记录中的验证 subject 与邮箱匹配唯一名册，冲突应提示管理员复核。[重复添加／撤权／恢复实测](EVIDENCE_INDEX.md#e009) · [常驻 IAP worker 与恢复调度验收](EVIDENCE_INDEX.md#e010)

### 5.3 团队已补完

2026-12-03 实际补录 DM 65 人与ブロック 13 人，共 78 人。HCS 75 人原本已有，三个 MR 部门合计 153 人。问答、News 名册快照与 Monitor 逐人一致，用户日志 CSV 的 1,691 条 MR 记录均有团队，非 MR 样本 47 条团队为空。分析 summary 等页面没有追加团队展示。[快照对账](EVIDENCE_INDEX.md#e011) · [真实 CSV 团队验收](EVIDENCE_INDEX.md#e012)

名单 192、全体 summary MR 范围 153、个人分析可查看范围 174 是当时三个不同统计范围。本部成员在全体 summary 范围外，个人分析仍保留既有本社（DM）和本社（HCS）查看范围。不能以人数分母不同判断漏档。

## 6. 统计与历史回补的闭合程度

### 6.1 已修复的机制

- 已修复 CSV 期间参数、单个人员身份绑定冲突拖停全员刷新、详情混排旧消息分支以及管理搜索跨页泄露。
- 补登、改邮箱、身份绑定后的问答和 News 可按人、按日期回补。持久进度保留部分成功，重复执行通过事实身份避免多计。
- 提问轮数、回答尝试、回答成功率和耗时分开计算，未知对应关系保持可核查。
- 无 BU 标签的历史 lcs-rag-app 日志按实际生产 LCS 服务边界认定归属，修复了旧的版本／时间常量造成的静默少算。
- 每小时刷新内存超限问题已有修复与生产成功回执。历史回补采用独立窗口推进，保留正常刷新水位。
- DuckDB 对 WITH OFFSET 的本地测试兼容已修复，同批日志不同回放顺序结果一致，BigQuery 统计口径保持。

### 6.2 两组历史数字应如何交接

537 是当时同批 1,681 次回答尝试中旧规则未认成首问的数量。候选 SQL 重放可恢复 535 个首问，其中 513 为原生日志、22 有唯一证明。剩余 2 次缺乏足够依据，保留使用痕迹。这个 537 对账有明确样本范围。[537 项对账](EVIDENCE_INDEX.md#e013)

16／18 是另一位员工在 11/19–11/30 JST 的多日样本。生产回补后，个人详情、总览、个人 CSV、总览 CSV 都为 16 轮提问、18 次回答尝试，未对应 0。[16／18 四边对账](EVIDENCE_INDEX.md#e014)

2026-12-03 的历史回补首轮已跑完，错误或超时为 0、发布 ID 对齐、小时水位保留。仍需读取人员回补进度来判断所有人的所有保留窗口是否完成。新增人员已经补录，回补剩余窗口与人员缺档分别核查。[历史回补首轮回执](EVIDENCE_INDEX.md#e015)

### 6.3 产品统计边界

10 月 MR（DM）历史解释为 654 次回答尝试 → 576 个首问 → 63 个有主产品的首问 → Top10 合计 55。修复归属后的同 64 人、同 654 次事件对账为 654 → 653 → 76 → 66，恢复 77 个首问，1 次仍无足够轮次证明。

制品×質問種類还需要相应主类别字段，产品图只计算已识别主产品的统计首问。聊天正文出现产品名、所有产品出现次数、首问主产品是各自不同的指标。产品识别字段缺失应由问答链路补充，Monitor 保留“未识别／历史缺分类”的解释。[完整同批产品对账](EVIDENCE_INDEX.md#e016)

### 6.4 保留期与定时任务

原始日志按 180 天保留，聊天正文约 90 天。长期统计对象的整表到期设置已有专项处理。已获授权删除的旧平台日志 run_googleapis_com_varlog_system 有单独回执，其他对象是否清理应逐项确认依赖。已过保留期的原始材料不应成为本轮回补目标。

本轮只读查询中，生产小时调度 oura-navi-monitor-refresh-three-hour 启用，实际 cron 为每小时 :05；history-replay 启用，实际 cron 为每小时 :20、:35、:50；旧 quarter-hour 暂停。名称中的 three-hour 不能用来推断实际频度。接手时按实际计划和两路水位判断。[旧调度停用与平台日志清理证据](EVIDENCE_INDEX.md#e017) · [长期保留期处理](EVIDENCE_INDEX.md#e018)

## 7. 资料管理架构和九库映射

管理员从第 4 个 Tab 选择 BU 与库，查看真实 Cloud Storage 文件夹。网页负责受理和进度，持久申请绑定原文版本、manifest 与文档 ID，后台登记／换版 Job 执行。目录与原申请共享核验依据。

上传采用两步。第一步只存 Cloud Storage，显示成功。管理员再确认“アップロードしたN件をRAG検索用に登録しますか？”，系统才生成 manifest.jsonl，并通过 Vertex AI Search 的元数据导入，gcsSource.dataSchema 使用 document。已有原文补登复用桶内对应版本。

### 7.1 实际映射

统一 datastore 前缀为 `projects/lcs-general/locations/global/collections/default_collection/dataStores/`，导入目标分支按实际资源读回。GCS 目录名和大小写保持精确。

| BU | GCS 根目录 | datastore ID |
|---|---|---|
| LCS | gs://lcs_rag_source/product_base/ | lcs-product-base_1791122993584 |
| LCS | gs://lcs_rag_source/product_knowledge/ | lcs-product-knowledge_1779621185614 |
| LCS | gs://lcs_rag_source/lcs_common_knowledge/ | lcs-common-knowledge_1779621304899 |
| LCS | gs://lcs_rag_source/lcs_competitor/ | lcs-competitor_1779621411205 |
| MisW | gs://misw_rag_source/01_Product_base/ | misw-product-base_1795660923957 |
| MisW | gs://misw_rag_source/02_Product_Knowledge/ | misw-product-knowledge_1795661003488 |
| MisW | gs://misw_rag_source/03_Training_Package/ | misw-training-package_1795661058404 |
| MisW | gs://misw_rag_source/04_Product_competitor/ | misw-product-competitor_1795661103371 |
| MisW | gs://misw_rag_source/05_Internal_Operation/ | misw-internal-operation_1795661149850 |

MisW 的 SharePoint 前缀为下列地址，再接库文件夹及相对文件路径，保留 Unicode 文件名并正确 URL 编码。[MisW SharePoint 根目录](https://365terumo.sharepoint.com/sites/Teams-02164/Shared%20Documents/General/Oura%20navi作業用フォルダ/MISW_RAG_検証)

九库配置已经查过真实文件夹、索引和元数据。目录与 datastore 是固定受控映射，浏览 MisW 也不能扩大旧 LCS 专用换版 API 的允许范围。[九库目录／索引映射](EVIDENCE_INDEX.md#e019) · [映射代码](../../app/repositories/material_catalog.py)

### 7.2 五条流程的完成条件

| 流程 | 必须核对的依据 | 页面完成条件 |
|---|---|---|
| 新增上传登记 | 上传成功的原文 generation／摘要、批准清单、manifest、目标库及 ID | 正确 ID 实际可搜索，逐份核验后整批完成 |
| 已有原文补登 | 桶内路径、版本、已有 ID、同名冲突、归属及登记状态 | 直接复用批准版本生成 JSONL，通过搜索后完成 |
| 换版 | 旧版精确 ID、原文和保护状态，新版原文与 manifest，分类／产品归属／SharePoint 差异 | 新 ID 搜得到、旧 ID 搜不到，相关原文处理已确认 |
| 旧版恢复 | 冻结的旧版原文／manifest与版本、新版导入状态、撤新前的引用和保护核验 | 旧 ID 搜得到、新 ID 搜不到，晚到导入已排除 |
| 单独／批量删除 | 原文版本、保护状态、索引 ID、引用关系和持久删除回执 | 原文及目标索引按批准范围完成清理并复核 |

系统按文件保存进度。部分失败只重试失败文件，同一版本只受理一次。回执丢失时核实已完成副作用，证据不足进入“要確認”。文件版本改变时要求重新确认。旧 ID 在结案后又出现时，目录和原申请都提示再次确认。

加密 PDF 被 Vertex 明确判为解析失败后，应立即显示“登録失敗”，自然日语提示检查 PDF 加密情况。索引可读取但搜索尚未生效时显示“検索への反映待ち”，精确搜索通过后才为“登録済み／完了”。

`parentDocumentId` 等于文档自身 ID 可按当前文档核验，指向其他文档时继续拦截。LCS 旧归属字段逐份保留，已有 77／77 读端归属和 67／67 仅 edition 元数据归属的语义对账，不能在生成新 manifest 时清空。 技术测试阶段可用已核实的标题、路径、内容和归属生成文档，产品 ontology 缺项应按字段契约省略或使用受支持空值，不能凭文件名杜撰产品关系。[LCS 旧归属核查](EVIDENCE_INDEX.md#e020)

### 7.3 真实验收与本地验收边界

MisW 第五库已在 d59c66d 做过真实后台验收，新增／补登分别覆盖正常和加密 PDF。正常文件通过搜索才完成，加密文件得到解析失败，导入各 1 次。网页由用户另机查看，后台验收证据独立保留。[真实解析与重试验收](EVIDENCE_INDEX.md#e021)

88e2447 专用文件的独立测量为首次查到正确文档 ID 至持久申请显示完成约 53.923 秒，采样约束区间 51.992–56.527 秒，1 manifest、1 次实际导入。该时延不含浏览器渲染。此前“多等 8 分 48 秒”已确认文件先可搜索、状态随后更新，旧记录不足以唯一证明最初为何迟更，后续通过统一受理、状态恢复和锁处理修复并重新实测。[独立时延实测](EVIDENCE_INDEX.md#e022) · [实际导入审计](EVIDENCE_INDEX.md#e023)

上述验收只清理本次专用验证对象，清理后当时原有 23 份原文与 23 份索引无差异。这个 23 是该次验证集的基线。MisW 第 1–4 库各核对旧申请 0 份，第五库 5 份旧申请完成原文版本核对；LCS 四库各 0 份。九库旧申请迁移已有完成回执。[验证清理及基线核对](EVIDENCE_INDEX.md#e024) · [九库关卡](EVIDENCE_INDEX.md#e025)

换版、恢复、删除的异常场景已经在本地真实前后端与浏览器中验证，涵盖同名／改名、保护、冲突、断线、回执丢失及晚到导入。生产新版本的真实操作仍要按专用验证范围逐项验收。LCS 真实文件由用户指定。[换版／恢复最终保护验收](EVIDENCE_INDEX.md#e026) · [删除与目录一致性验收](EVIDENCE_INDEX.md#e027)

### 7.4 权限边界

两运行账号对九库和两桶的读写、导入、删除、原文对象保护等权限已有只读核对。MisW 有真实 Vertex 导入错误记录样本；LCS 的托管账号写错误目录缺少同等级真实失败样本，下一次授权的 LCS 验收应补齐。[九库数据面权限判断](EVIDENCE_INDEX.md#e028)

接手时按资源级权限和实际运行账号核对。网页读取 Cloud Run 服务与版本，按绑定 Job 需要 run.jobs.get、run.jobs.run、run.jobs.runWithOverrides。原文桶涉及 storage.objects.get、list、create、update、delete，保护与解除保护通过对象更新完成。Vertex 涉及 datastore／document 读取、document import／delete、operation 读取与 search。IAP 名单读写在 lcs-rag-app 对应 IAP 资源上，身份投影与待办读写在指定 Firestore 数据库中。

托管导入账号为 service-944550244370@gcp-sa-discoveryengine.iam.gserviceaccount.com。该账号此前无法模拟身份进行直接写入探测，已有 IAM 绑定与 MisW 错误对象证据。两桶既有配置包含 7 天 soft delete，默认事件保护关闭。真实操作前仍需读回目标对象的保护和保留策略。

生产换版／删除总开关为 false，后台 mutation Job 的定义和镜像已经存在。当前开关按服务控制两 BU，若后续要只对某 BU／某库／某操作开放，应先在后端定义该范围并覆盖直接 API 验证，再发布相应配置。

## 8. 最新提交 990f604 具体解决了什么

实际 Cloud Run 配置将“candidate 标签指向 c86bd92”与“c86bd92 接收 100% 流量”写为两行，生效状态将其合并为一行。旧网页和发布工具逐行比较，错误认定正在切换。

现在分别核对每个 revision 的总流量与每个标签的目标。正式网址和 candidate 都指向同版时，上传和补登可正常受理。标签目标移动、流量改变、镜像不兼容、旧进程仍在写入、未核实退役或检查期间切换路由时继续阻止写入。

生产正式检查接受已经晋升到 100% 的同版配置。专门签发 0% 候选回执的检查继续要求候选整版为 0%。历史未使用的标签入口也在核对范围。

本次用实际网页账号只读核对了 68 个版本，确认没有未退出的不兼容旧进程；本地改后的网页读取线上配置时，LCS 四库和 MisW 五库上传／补登可用，换版／删除关闭。生产源码仍需随最新镜像上线。

本地浏览器交叉验证了两 BU、两个入口与两种登记方式，共 8 份验证文件，每份只导入一次。真实冲突配置的写请求均被拒绝，新增写入、Job 和导入为 0。云服务由本地模拟器承接。[正式／候选交叉验收一](EVIDENCE_INDEX.md#e029) · [交叉验收二](EVIDENCE_INDEX.md#e030)

本次发布另增加 `gcloud run deploy --min=1`，明确服务级常驻 1。实际服务已在用户授权后以精确字段更新，保持正式路由与旧 revision。原始验证日志中有修复过程中的失败尝试，接手时以最终 verified 日志判断。[2,575 项最终回归](EVIDENCE_INDEX.md#e031) · [59 项浏览器回归](EVIDENCE_INDEX.md#e032) · [本次服务级常驻与发布配置 40 项检查](EVIDENCE_INDEX.md#e033)

常驻网页按 1 vCPU、512 MiB、us-central1 的按请求计费估算，整月空闲 730 小时约 9.86 美元，免费额度和实际访问时间会影响账单。IAP 管理 worker 的常驻配置单独存在。网页常驻改善缩到零后的首次启动，统计 SQL、Firestore 和目录查询耗时仍要分别看。[Cloud Run 官方价格](https://cloud.google.com/run/pricing) · [服务级最小实例说明](https://docs.cloud.google.com/run/docs/configuring/min-instances)

## 9. 后续完整任务与执行顺序

### H01 完成本次候选构建核对

23:21 JST 已读回 8cc33ad0 为 SUCCESS，candidate 为 oura-navi-monitor-990f604-8cc33ad0，网页与绑定的登记／换版 Job 镜像一致、账号正确、换版／删除关闭，正式流量仍 100% 在 c86bd92。对应精确回执见 CURRENT_STATE.md。接手时先复核这些状态。若失败，先读实际失败 step 与原始日志，再在相同构建方式本地复现。若成功，读回 candidate 精确 revision、完整 commit、镜像 digest、网页账号、登记与 mutation Job 镜像和账号，确认正式流量、服务级最少实例数、上传／补登及 mutation=false。

验收结果应包括构建 SUCCESS 与最后 verify-candidate 成功。构建被批准和中间步骤成功仍需继续核对。push main 已自动创建本笔构建，避免对同一提交再手动触发一笔。

### H02 核对候选只读行为及实际写端兼容

990f604 与现有 c86bd92 是不同镜像。当前兼容规则要求能够共同处理申请，故两版并存时候选可能合理显示只读。读取 candidateMaterialCompatibility 和完整资料写端清单确认原因。已修的“同版回执合并行误判”有专项本地验证。

验收需要核对所有可达正式／标签入口、在途网页请求、Job 执行、Cloud Run 未决操作和旧申请。使用现有 material_writer_preflight 与发布工具读回。遇真实兼容冲突，按批准发布顺序等待旧任务结束，保留原申请与进度。

### H03 用户确认后切正式并验证新入口

用户确认切换后，再读回正式网址 100% 目标。核对旧标签与旧进程，按实际兼容检查完成收尾。正式和 candidate 同版后，页面应能上传和补登。这里仍受发布锁、对象版本、Job 就绪等必要检查。

用用户登录电脑确认两 BU 的库列表、文件夹、上传／补登按钮与自然日语反馈。真正上传和导入使用已批准的专用验证文件。每次资料管理继续使用固定正式网址。

### H04 新版本的上传／补登真实验收

先核对专用验证基线。MisW 测新上传与已有原文补登，逐份记录 GCS generation、manifest 内容与摘要、datastore ID、文档 ID、首次搜索到的时间、原申请完成时间、实际导入次数。补验解析失败与原申请续跑，复核目录状态。

LCS 使用用户指定文件，保留原归属和 SharePoint 规则，补齐 LCS 错误回执目录真实样本。验完只处理本次验证对象，原有资料按当次基线核对。最终标准是可搜索、页面状态正确和无重复副作用。

### H05 开通换版／恢复／删除的受控配置

先根据用户确认的范围设计发布模式及后端允许范围。保持当前 upload-and-register 以及只补登模式的兼容验证，增加所需 mutation 模式与就绪检查，明确网页和 Job 同镜像及旧登记 Job 的保留策略。

若仅验 MisW 第五库，应由后端按库和操作限制。真实开关启用及破坏性生产验收需要用户明确范围。Job 定义已部署，无需为“有 Job”重复建设整套后台。

### H06 逐流程真实验收换版、恢复与批量删除

依次验同名换版、改名换版、恢复，再验单条及批量删除。每步核对原文版本、对象保护、manifest、父 ID／引用、新旧文档 ID 与实际搜索结果。

异常验证涵盖回执丢失、断线、确认后改文件、搜索延迟、加密 PDF、新版导入失败、恢复后新版迟到、旧 ID 结案后再出现。失败从原申请恢复，已完成文件保持完成。先在批准范围内验通，再考虑扩大业务使用。

### H07 历史回补运营收尾

只读统计当前回补待处理人数／窗口、成功与失败量、问答及 News 水位、最近一次正常刷新和最近回补执行。按已有每人进度继续，保留事实去重与水位。核对近期数月代表性样本，个人、总览、CSV 使用同一天／期间与发布截止。

16／18 样本已结案，历史 2 次缺依据保持不确定。已过原始保留期的窗口按证据可用性说明，避免清零进度再全量重跑。调度已启用，是否还有积压须读取当前队列后确定。

### H08 性能、运营可见性与资料状态观察

用相同电脑／网络、相同账号、相同期间比对冷启动和热访问。分别量页面初次响应、分析 API、比较组查询、会话打开、文件夹列表、逐份状态及搜索轮询耗时。

服务级常驻已生效，继续观察它减少的启动等待及实际月成本。检查监控系统是否已有刷新失败、两路水位停滞、IAP 待办失败、资料申请长时间未完成的通知，再按实际缺项补齐。现有证据不足以给全部告警配置下结论。

### H09 名册与权限日常操作的维护

按最新版 Excel 的经确认差异更新人员、团队及 IAP，继续输出差异与最终结果。系统绑定冲突由管理员复核，保留已有 subject 和历史归属。用户要求的一次性对齐已完成。

维护三种角色、部门／区域规范、非 MR 的总览排除及个人查看范围、姓名／匿名编号页面边界。以后人员 Excel 更新时按当次差异处理即可。

### H10 生产多 BU 与问答链路后续

本项按用户优先级后置。先重新读回生产 lcs-rag-app 的实际问答全链路及 OurA PoC 与生产差异，写出能共用的流程和必须按 BU 绑定的资源。

正式实现需要覆盖用户可用 BU、服务端拒绝无授权请求、会话树与配额、RAG 清单与 manifest、主数据、BigQuery 价格 SQL、News、模型及排序项目、证据引用、缓存与流式撤权。先完成正式后端的有效拦截，再接 Monitor 管理页面的 BU 授权。

MisW 先以五库文档问答验质量与检索时延。产品身份／别名和 ontology 用现有资料能证明的内容逐步接入，再接对应 BigQuery 价格表与查询映射。DM、HCS、ブロック、MisW 的人员组织属性与应用可用 BU 分别建模。HCS／管理员全 BU 权限应在正式授权设计中明确。

验收需要真实 IAP 登录、五库使用、跨 BU 隔离与撤权、会话与缓存恢复、模型／排序处理项目、来源可打开，以及价格 SQL 的实际读取与回答。PoC 通过的部分可复用，生产接入另有验收边界。

## 10. 已决定的产品约束

| 事项 | 已统一口径 |
|---|---|
| Monitor 服务范围 | 生产 lcs-rag-app，测试 Firestore／测试会话展示不纳入当前 Monitor |
| BU 授权阶段 | 后置，先完成当前资料管理与运营任务 |
| MisW 检索库 | 五库，默认一起检索，按实际用途显示库名 |
| MisW 主数据与价格 | 文档问答先行，ontology／产品身份／BigQuery 价格逐项补 |
| 模型与排序 | MisW 试验允许共用 Gemini 项目 lcs-developer-483404、排序项目 lcs-general，global |
| MisW Web 搜索 | PoC 文档问答按既定关闭配置，正式方案另行确认 |
| manifest | 系统生成 manifest.jsonl，以元数据方式导入 |
| 年度换版 | 新旧使用不同文档 ID，精确核对旧 ID 和替换结果 |
| 上传后的导入 | 原文先存成功，再由管理员确认 RAG 登记 |
| 列表团队 | MR 团队用于后台用户日志 CSV，分析页按既定展示 |
| 分析匿名编号 | 五位、稳定、分配时查重，管理页不提供编号对照 |
| 非 MR | 全体 summary 排除，保留既有个人查看范围 |
| 日常语言 | 网页自然日语与清晰动态进度，避免暴露执行标识和重复说明 |
| 正式切流 | 用户决定，接手人先读回确认 |
| 原文 SharePoint 权限 | 维持企业既有源文件访问控制，引用链接须对实际人员可打开 |
| 清理 | 只清理当次批准的验证对象，既有统计与生产资料按明确任务范围处理 |

## 11. OurA 多 BU PoC 的交接边界

阶段 1 以 OurA 96c4c30 梳理，后续 OurA-Navi-test 已实现请求空间、后端授权、独立会话与配额、五库绑定和 manifest 文档核验，并修过首页提问的账号／BU 绑定、撤权停止生成和重开清缓存。4a482c0 PoC 有五库发布证据，用户反馈 MisW 可以正常回答。

测试账号已通过独立 OurA 测试授权集合取得 lcs／misw。员工首次使用身份由验签身份绑定，无需人工输入 ID。测试项目与生产 Monitor 人员名单维持各自边界。[OurA 四项修复与复核](EVIDENCE_INDEX.md#e034) · [测试单人授权回执](EVIDENCE_INDEX.md#e035)

2026-12-06 的生产问答读端记录显示 lcs-rag-app e4e74d4 仍读 LCS 四库。Monitor 资料页已列 MisW，并不会同时改变员工问答服务的资源选择。OurA 旧文档的“待建库／待提供 ID”已被后续五库实际配置推进，接手应使用本文件的九库实值和后续回执。[生产读端库范围](EVIDENCE_INDEX.md#e036)

## 12. 接手代码导航

以下均指向当前实际 checkout。

| 范围 | 入口 |
|---|---|
| 资料库目录、搜索和原文映射 | [material_catalog.py](../../app/repositories/material_catalog.py) |
| 新增／补登／换版 HTTP | [materials.py](../../app/routers/materials.py) |
| 统一受理与资源预约 | [material_admission.py](../../app/services/material_admission.py) |
| 新增原文批次 | [material_upload_batches.py](../../app/services/material_upload_batches.py) |
| 已有原文登记 | [existing_material_registrations.py](../../app/services/existing_material_registrations.py) |
| manifest 生成 | [material_manifests.py](../../app/services/material_manifests.py) |
| 原文／manifest／ID 统一证明 | [material_document_proof.py](../../app/services/material_document_proof.py) |
| 目录与登记状态 | [material_registration_status.py](../../app/services/material_registration_status.py) |
| 换版与恢复 | [material_mutations.py](../../app/services/material_mutations.py) |
| 同版流量判断与旧写端 | [material_registration_ingress.py](../../app/services/material_registration_ingress.py) |
| 发布锁与网页在途写入 | [material_release_window.py](../../app/services/material_release_window.py) |
| 镜像、Job 与流量契约 | [material_registration_contract.py](../../app/material_registration_contract.py) |
| 九库写端与执行盘点 | [material_writer_preflight.py](../../scripts/material_writer_preflight.py) |
| 发布参数与候选兼容回执 | [release_workloads.py](../../scripts/release_workloads.py) |
| 登记／换版 Job 发布 | [registration job](../../scripts/release_material_registration_job.py) · [mutation job](../../scripts/release_material_mutation_job.py) |
| Cloud Build 正式流水线 | [cloudbuild.yaml](../../cloudbuild.yaml) |
| 普通软件发布阶段 | [routine_release.py](../../scripts/routine_release.py) |
| 用户页与 summary | [userAnalysisPage.js](../../frontend/pages/userAnalysisPage.js) · [overviewPage.js](../../frontend/pages/overviewPage.js) |
| 人员管理与资料页 | [userManagementPage.js](../../frontend/pages/userManagementPage.js) · [materialBrowserPage.js](../../frontend/pages/materialBrowserPage.js) |
| 小时刷新与身份投影 | [refresh_analytics.py](../../app/jobs/refresh_analytics.py) · [project_firestore.py](../../app/jobs/project_firestore.py) |
| 历史回补 | [history_replay.py](../../app/jobs/history_replay.py) · [person_replay.py](../../app/jobs/person_replay.py) |
| IAP 执行 | [iap_access.py](../../app/jobs/iap_access.py) |

仓库历史说明包含不同阶段和旧数字，例如早期角色兼容、旧回退流程和待建库。阅读时同时核对当前实现、提交日期与本轮回执，避免将旧说明当作当前执行前提。

## 13. 接手后的首轮只读核对与授权边界

1. 在本文件的实际 checkout 确认 HEAD、branch、dirty、remote。990f604 已推送，当前构建已创建。
2. 用指定本地 credential 的命令级覆盖读 Cloud Build 8cc33ad0，记录终态和失败 step 或已通过验证。
3. 读正式服务流量、所有标签、service-level min、网页 revision 的镜像／账号／开关及登记 Job，写入新的外置证据目录。
4. 读资料写端盘点和已有请求。无授权文件时，先保持只读核对。
5. 将候选网址与构建／版本判断给用户。正式切换等用户确认。
6. 切换后继续读实际路由和必要检查，再执行批准范围内的专用资料验收。
7. 回补与性能等后续主线按 H07–H10 顺序推进，避免在资料发布中附带更新人员名单。

在 Windows 开发机上由用户通过安全渠道提供已授权的本地凭据，再通过命令级 `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE` 或工具的 `--credential-file` 使用，路径由该电脑的用户授权确定，启动方式见 START_HERE.md。凭据内容保持在原处，文档与构建源码不包含密钥。云端进程使用自身运行账号。

当前已授权的是推送修复、服务级常驻 1 与 0% candidate 构建。正式切流、启用换版／删除、改生产资料、改名单和 IAP 需按用户后续明确指示执行。本轮文档整理只做只读状态核对。

若新电脑已有 external_outputs.py 输出路由规则，沿用该电脑的规则。项目源文件继续在解压目录编辑，临时运行和验收输出按该电脑选定的任务目录存放。

## 14. 可直接交给接手人的续接提示

> 请阅读本交接文档和本轮线上只读快照，从本仓库所含应用修复 990f604 接手。先确认工作区与远端，再只读查询 Cloud Build 8cc33ad0 的实际结果。核对候选镜像、网页与登记／换版 Job 账号、正式路由、service-level min=1 与 mutation=false。候选和正式不同版时按现有兼容规则判定可写性，保留 0% 验证约束。用户决定正式切流。后续按 H01–H10 推进，真实资料验收使用批准的专用文件并核对清理基线。192 人对齐、78 人团队及 16／18 样本都有历史闭合回执，已有回补进度继续沿用。生产 BU 分权、MisW 产品身份和 BigQuery 价格留在明确的后续阶段。每项完成时分别报告代码、构建、候选、正式与真人验收证据。
