# Monitor 日常更新与用户名单发布

## 只更新 Monitor 网页

1. 向 `main` 推送后，按现有 Cloud Build 流程审批。构建执行后端、浏览器及镜像检查，再把新版部署到生产 Monitor 服务的 `candidate` 标签，分配 0% 正式流量。
2. 发布人读回构建结果、Git 提交、镜像摘要、运行账号和正式流量，把就绪的 revision 名称交给切流量的管理员。
3. 涉及资料操作的网页切换，应安排资料停写窗口。在窗口内用下列只读命令重新核对正式网址、全部标签、尚在处理的资料请求和 Job。`$CANDIDATE_REVISION` 和 `$MONITOR_IMAGE` 取自本次构建回执，`$WRITER_EVIDENCE` 指向本次新核对文件。发现不兼容入口、在途任务或读取失败时先保留当前流量；恢复时用新文件重新核对。控制台切流不会自动调用这项检查，核对后到切换结束期间要保持停写。

   ```sh
   python scripts/material_writer_preflight.py \
     --candidate-revision "$CANDIDATE_REVISION" --candidate-image "$MONITOR_IMAGE" \
     --credential-file "$RELEASE_CREDENTIAL" --evidence-file "$WRITER_EVIDENCE"
   ```

4. 核对通过后，管理员在 Cloud Run 的 `oura-navi-monitor` 服务选择「管理流量」，把 100% 分给核对过的 revision。随后用原网址验收。联合发布的 `promote-reader` 步骤会持锁执行同一项检查。

### 正式网页仍用 88e2447 时的资料停写窗口

1. 用正式网页当前 revision 的 Cloud Run JSON 回读运行 `python -m scripts.prepare_material_intake_pause --revision-file "$OLD_WEB_JSON"`。它在本地生成要修改的设置。获准停写时，从该正式配置复制一份 revision，固定输出中的旧镜像摘要，采用完整的 `command` 和 `args`，按 `updateEnv` 逐项更新三个资料开关。其他网页设置沿用这份正式配置。启动命令保留旧接口的查询功能，移除其资料写入入口。仅关闭三个开关仍会留下旧换版接口。
2. 在获准的停写窗口内，让旧镜像的暂停用 revision 承接正式网址。检查全部标签。原来的可写 revision 即使只剩一个 0% 标签，也还可以受理。切换检查会核实各入口实际使用的镜像、启动命令和开关。
3. 等平台确认先前的可写网页实例已经退出，并让已经提交的任务自然结束。重新运行上面的只读检查。查看同一份报告中的网页请求、Job 交接标记、旧命令、库占用、Cloud Run 启动操作和正在执行的 Job。一个申请可能同时出现在网页和 Job 两处，各项数量按来源分别计算。候选可先构建为 0%。暂停用旧版仍持有正式流量时，候选资料入口保持只读。[Cloud Run 版本状态说明](https://docs.cloud.google.com/run/docs/managing/revisions)
4. 若某份申请已经重试成功，报告仍列出旧的 `job_handoff`，从该行复制 `receiptPath`、`dispatchToken`，用下列命令核对。它会核对同一申请的已完成回执、旧执行以及成功接手的执行。输出 `verified` 后，经授权在同一命令末尾加 `--apply`，只清除该版本的旧标记；已清除时返回 `absent`。输出 `blocked` 时保留原标记，根据具体原因查证。不要手工删除标记或重复登记资料。随后再跑一次完整检查，保存新的只读报告。

   ```sh
   python -m scripts.reconcile_material_handoffs \
     --credential-file "$RELEASE_CREDENTIAL" \
     --receipt "$RECEIPT_PATH" --dispatch-token "$STALE_TOKEN"
   ```

这条流程只发布网页。现有统计定时任务照常运行，资料换版 Job 和人员 IAP 联动另行启用。

## 单独发布人员 IAP Job

网页把管理员对 `lcs-user-data/monitor_users` 的人员变更和相应待办一起保存。`oura-navi-monitor-iap` 在同一数据库读取 `monitor_lcs_iap_operations`，以 `oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com` 运行。把以下命令中的 `$MONITOR_IMAGE` 设为已批准的 Monitor 完整镜像 URI（含 `@sha256:` 摘要）。`$RELEASE_CREDENTIAL` 指向已选用的本地发布凭据。

1. 在本地运行 `python scripts/release_iap_job.py plan --image "$MONITOR_IMAGE"`，检查将使用的 Job、镜像、运行账号、名单库和入口。
2. 获准发布后运行 `python scripts/release_iap_job.py deploy --apply --image "$MONITOR_IMAGE" --credential-file "$RELEASE_CREDENTIAL"`。命令创建或更新专用 Job，等 Cloud Run 完成，再读回实际配置。重复发布相同配置只会读回。单独只读核对可运行 `python scripts/release_iap_job.py verify --image "$MONITOR_IMAGE" --credential-file "$RELEASE_CREDENTIAL"`。
3. 网页开关在 `deploy/iap-roster-sync.json`。默认配置为 `{"enabled":false,"jobImage":null}`。准备启用时将 `enabled` 设为 `true`，`jobImage` 指向刚读回的完整镜像 URI，再走网页候选发布。网页只读检查 Job。开关联动后，在 0% 流量的候选页作人员变更也会提交真实待办。
4. 已启用的网页会核对固定的 Job 摘要。只更新网页可以继续使用已验收的 Job 镜像。升级 Job 镜像时要同步更新网页的 `jobImage`。两者不匹配期间，相关人员授权操作会被拦住。确认真实权限和受控邮箱后，再进行线上联动验收。

## 网页与后台 Job 联合发布

默认 CLI 入口是 `python scripts/routine_release.py plan` 和 `step`。发布 manifest 的协议为 `monitor.software-release.v1`。保留精确项目、区域、构建、镜像、候选 revision、上一版本、Web 和刷新 Job 身份、调度器、操作人及 DTS 依赖证明。另填 `ragJob=oura-navi-monitor-rag-versions`、`ragServiceAccount=oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com`、`iapAudience`、`exportBucket`。软件发布清单只接收这一协议的字段。Excel、名单计数和同步操作属于下节的一次性入口。每步仍绑定上一步 checkpoint、精确确认、读回和恢复状态。

Cloud Build 必须提供真实入口实际使用的 `_MONITOR_IAP_AUDIENCE` 及专用、私有的导出桶 `_MONITOR_EXPORT_BUCKET`。Web 运行账号需要导出前缀的对象创建、读取和删除权限。上线前核实桶的匿名访问、生命周期、导出的到期授权和 IAM。这些设置由发布人提供。构建生成并读回 Web 专用环境；两个 Job 不需要 Web 登录受众。

1. 先用兼容的 DDL、来源视图和表函数准备数据库。软件计划与 freeze 都会检查现有表的写入列类型并对 Chat 和 News 的实际发布 SQL 提交 BigQuery dry run。该平台对多语句脚本采用部分验证，最终仍需用自然刷新证明真实事务可完成。
2. `freeze` 保存并暂停现有调度器，须有 `candidate-software` 的真实管理员 API 与浏览器回执。随后 `update-rag-job` 按目标镜像创建或更新独立资料 Job，核对启动命令、环境、并发及身份；该阶段不会唤起实际资料处理。发布人需要目标 Job 创建（首次）或更新权限、对应运行账号的 actAs 权限。
3. `promote-reader` 验证候选并切换网页，`update-job` 按 `production-software` 回执更新小时刷新 Job；`verify-readers` 用同类回执核对当前发布的 Chat 和 News 数据。常规发布读取当前 v3 快照；首次 v2 迁入按下一节的桥接步骤执行。
4. `restore-schedulers` 恢复原调度状态，`complete` 核验一次原定调度自然产生的真实运行。软件发布不会调用名单导入、手工刷新或 IAP 政策写入。日常运行的原有身份绑定和审计写入有独立的业务来源。
5. 在获得线上确认后，可通过专用资料 Job 的参数覆盖运行 `-m,app.jobs.rag_versions,--preflight`。该模式回读生产问答读端、四库以及 Firestore 任务记录，验证运行身份和续跑权限；不会领取队列或改索引。另以真实 Web 身份验证启动 Job 的权限。回滚前核对原网页、两个 Job 的镜像、原调度状态和当前索引任务；数据库使用向后兼容迁移。

### 发布前只读核对调度

在已有的外部证据目录下运行正式发布器的只读入口。命令会读取旧 BigQuery 定时查询、Cloud Scheduler、
Cloud Run 执行、日志以及 BigQuery 中的两路发布记录，将结果写到新的本地证据文件。

```sh
python scripts/routine_release.py preflight-schedulers \
  --credential-file '<已批准凭据>' --evidence-dir '<本次已有的证据目录>'
```

预检逐一核对最近三次自然刷新，包括计划触发、执行身份、镜像、问答发布号、News 发布号及其引用的问答快照。
现网 v2 可以完成预检。正式发布的 `complete` 仍需恢复调度后，目标镜像真实运行并成功发布 v3。
首发时还会比较冻结前后的两路统计截止时间。
历史回放和小时刷新共用一个 Job。若两者穿插，发布器逐次核对回放的触发、命令与身份。
回放若已替换当前发布号，等下一次小时刷新再完成验收。

### 首次从 v2 统计迁入的软件发布

仅当现网问答、News 均已成功发布 v2，且 News 引用当前问答名单快照时，在软件 manifest 增加 `"firstV2Upgrade": true`。日常 v3 发布省略此字段。旧的 15 分钟调度登记其真实账号，并一直保持暂停。小时调度及个人回放调度的账号须独立于写端。首发使用候选构建的 Build ID、完整 Git SHA、镜像摘要和 revision。`previousRevision` 填写冻结前正式网页实际提供服务的版本，用于核对路由和旧统计。候选开放前先保持资料命令入口关闭。首次 Job 缺失且已有命令或租约时，先保持原小时刷新运行，按原命令与兼容 worker 的处理进度清理积压，空闲后重新核对发布计划。

首发的每份 `candidate-software`、`production-software` 和 `complete` 阶段的 `production-software-v3` 只读验收增加 `historicalTurnsEvidence`。其中的 `path` 是核对文件的绝对路径，`sha256` 为该文件摘要。文件记录：

- `origin`、`revision`、`chatPublishedRunId`、`newsPublishedRunId` 与本入口回执相同，`chatDataThrough` 为同一问答发布水位。
- `sampleIdHash` 为样本档案的 64 位小写 SHA-256，`dateJst` 为核对的日本日期。使用实际有提问的已核实样本，原始对照依据保存在受控证据目录。
- 连续性样本须选旧 v2 已能查到提问的员工和日期。在冻结水位由现有 v2 读端实际取得至少 1 轮，记录该值为 `oldPublishedCount`，在 `oldReaderEvidence.{path,sha256}` 引用独立保存的旧端读数回执。其字段为旧正式 `origin`、`revision`、两路发布编号、`chatDataThrough`、`sampleIdHash`、`dateJst`、`oldPublishedCount`。切换后继续使用冻结时同一份回执，发布器会比对摘要。冻结期间读写端均核对这一已存在的历史。归档漏记样本从 0 轮回放到 2 轮是另一项核对；尚待回放的业务量不能当作冻结时的旧端读数。如果历史已在先前的数据准备中补齐，应按冻结时重新读到的数值登记。
- `verifiedTurns` 为依照实际来源可证实的提问轮数，至少 1 轮。`readerTurns` 是本次网页实际显示的轮数，两者须一致。`oldPublishedCount`、`restoredTurns`、`removedRepeatAttempts` 记录旧计数、据证据补回的轮数和剔除的重复尝试。三数按“旧计数 + 补回 − 去重 = 本次轮数”核对。正式和候选必须核对同一员工、同一天，并给出相同的业务计数。

每次软件发布，在 `candidate-software` 阶段用已登录的管理员浏览器实际下载四种 CSV。选择有数据的样本期间，核对总览和个人的轮数、News 的发布号。打开问答明细日历，填写日本时间起止日期，确认默认全选，再仅勾选「質問日時（日本時間）」和「利用モード」下载。核对文件只有所选列，日期位于选段内，数据行数与创建导出接口返回的 `rowCount` 相同。

在回执中填写 `csvDownloadEvidence.path` 和 `csvDownloadEvidence.sha256`。下载记录 JSON 的 `gitSha`、`image`、`origin` 取自本次候选。`downloads` 下的 `summary`、`person`、`news`、`user_logs` 各记录文件的实际 `url`、原始 `filename`、`bytes` 和 `sha256`。把四份实下文件保存在 JSON 同目录，分别命名为 `candidate-summary.csv`、`candidate-person.csv`、`candidate-news.csv` 和 `candidate-user_logs.csv`。三个导出任务各记录自己的下载地址，News 从浏览器 Network 面板保留带发布号和名单指纹的完整请求 URL。问答明细额外记录日历的 `startDate`、`endDate`（YYYY-MM-DD）、导出请求中的 `selectedColumns`（按发送顺序，如 `["questionAt", "mode"]`）、该请求使用的 `publishedRunId`（取 `expectedPublishedRunId`）和创建结果的 `rowCount`。

首位获准进入管理页的管理员会触发网页在 Monitor 的 Firestore 内原子创建应用配置 `monitor_web_configuration/management_refs_v1`，后续进程沿用该配置。

生产导出桶为 `oura-navi-monitor-user_data`。在获准上线时，把桶名和实际 IAP 受众分别写入触发器的 `_MONITOR_EXPORT_BUCKET` 和 `_MONITOR_IAP_AUDIENCE`。总览和个人文件置于私有桶 `exports/v1/`，员工分析与名单仍由原数据库提供。News 的下载由已登录的网页按发布水位生成。首发时使用真实管理员分别核对候选标签和正式域名。

冻结后保存两路发布编号和水位，恢复调度前重验这组 v2 及其 News 关联。若恢复调度时应答丢失，使用原阶段 `--recover` 读回调度的实际状态。首个小时自然发布必须取得新问答和 News 的 v3 编号、两路均向前的水位、同次名单快照与对应 Cloud Run 执行凭据。最后的 `step --stage complete` 同时使用 `--natural-evidence` 与新 `--acceptance-receipt`，用新的两路发布编号复核同一员工、同一天的可证实旧轮次。人员名单变更走独立入口。

### 入口与中断时的检查

软件发布再次检查 IAP 的实际开启状态。对于 Cloud Run 原生 IAP，核对服务和候选标签共用的 IAP 配置；对于外部 IAP，逐项读取对应 Backend Service、Serverless NEG 及其所指的 Monitor 服务，同时检查受限的 ingress 和 Invoker。候选及正式地址各提供成功的管理员浏览器／API 凭据、普通员工被拒绝、未登录被拒或跳转至 Google 登录的凭据。验收 JSON 的 `deniedRequests` 记录 `ordinaryEmployee: 403`、`unauthenticated: 401|403|"google-sign-in"`。另提供 `denialEvidence.path` 和 `denialEvidence.sha256` 供复核。记录必须对应本次 origin、镜像及发布快照。继承 IAM 的有效访问和真实员工入口均在获准上线后的该次验收核对。

故障时从本次目录的 `routine-state.json` 读取 `pendingStage` 和 `baseline`。先核对当前 Web 指向、两个 Job 版本和调度器原状态，再以同一阶段的确认串加 `--recover`。发布器能认出目标 Web 已切换、刷新 Job 已更新、资料 Job 已创建／更新的准确状态；如果现场既不符合原状态也不符合目标，保留当前回执并停止。资料 Job 已存在但尚未 Ready 时等待读回就绪，避免重复创建。发布本身不领取换版任务。首发时新建的资料 Job 保持空闲。若已有资料任务运行，先查明其状态。单独执行兼容网页恢复时使用 [CSV 文件保管与恢复说明](export-storage.md)。

### 资料写入窗口与旧版本回退

发布器核对每个承接流量或带标签的 Web revision。已核实摘要的生产旧镜像 `6aa7864` 没有资料写路由，可以保留。CSV 应急网页按原恢复 Build、所对应的候选 Build、镜像摘要及服务绑定单独验明身份，也可保留。下次发布从已回退的 CSV 网页开始时，仍按它原来的构建记录确认。新网页须使用本次审核的镜像和标准入口，并带 `MONITOR_RAG_COMMAND_FENCE=service-lock-v2`。v1 旧写端只能识别发布锁。一个没有发布锁、又不能证明是上述只读镜像的旧入口，应先撤掉标签或改为受保护的 revision。发布器在加锁前和加锁后重新读取实际入口，两次都通过才暂停刷新。仍可访问的 v1 或不同摘要的上版 v2 若由发布锁保护，在候选回执登记 `legacyRagIntakePaused: true` 后可以按通常顺序冻结、更新 Job、切换生产流量。完成时再次读取实际路由，任何仍承接流量或保有标签的旧写端都会阻止解锁。管理员把这些标签换到已核实的新 revision 后接着运行 `complete`。

`freeze` 拿锁后读回全体管理员的排队、运行命令、各生产库活动租约和独立资料 Job 所有未终结的执行（含已派发、尚未启动）。`update-rag-job` 在换镜像前后重新核对，读端切换与最终解锁前再次核对。首次确认 Job 尚不存在时仍检查 Firestore，跳过不存在的 Job 执行端点。若此时已有积压命令，先核实并恢复原有兼容的处理路径。存在旧 writer 时阶段返回等待，待已有命令正常完成后按保存的阶段恢复；管理员可重唤醒已登记的命令。换 Job 镜像本身不会停止已在运行的旧容器。旧标签或其他客户端仍可向旧网页发起写入时，不得继续首次切换。

回退至不能识别 `paused` 及 `reserved_resources` 的旧网页或旧 Job 前，先安排同样的人工写入窗口。在当前版本下逐项取回暂停的操作，完成换版、正式恢复或使用业务允许的取消操作；保留运行和预约记录直至流程自行清理。如软件发布已持有锁，新提交的取回命令也会被阻止。先按当前阶段恢复兼容版本的发布，或由发布负责人另行安排兼容修复版本的恢复窗口，再由该版本完成资料操作；保留发布锁与原预约作为现场状态。检查旧镜像兼容性时运行：

```sh
python scripts/routine_release.py rag-rollback-check --manifest '<本次软件发布 manifest>' --credential-file '<已批准凭据>' --evidence-dir '<本次已存在的证据目录>'
```

仅当退出码为 0 且输出中各库没有活动换版、暂停记录、资源预约、执行、命令或租约，才可按记录回退。保存带时间的输出，保持人工停写直到目标网页与 Job 的摘要核对完成。任一项尚在或读权限不足时继续使用当前版本处理。此检查只读取记录；真实回退由发布人单独执行。

## 一次性名单迁移

仅做人员变更时，`scripts/import_monitor_users.py --compare-current --sync` 生成一次性差异预览，按确认的 digest 与人员流程处理。历史上同时迁移读端的旧名单协议 `monitor.routine-update.v1` 只由 `roster-migration-plan` 和 `roster-migration-step` 接收。以下历史工作簿和目标人数仅供这次迁移复核。

本轮来源为 `260811_OurANavi開発・運営業務チェックリスト_最終版_20261117.xlsx`
中的 `OurA-Naviユーザー管理` 和 `DMエリア追加 支店別対象管轄エリア `。
工作簿可能由用户继续保存，每次计划均重新计算文件哈希，不能仅按文件名复用旧计划。
工作簿、用户身份明细及发布证据留在仓库外的受控目录，不提交 Git 或放入构建镜像。

## 数据与展示合同

| 来源 | 字段及处理 |
|---|---|
| A エリア | `area`；MR 按原值规范化，不根据勤務地改写 |
| B 勤務地 | `workplace`；沿用现有文本规范化 |
| C 社員名 / D 邮箱 | `name` / `email`；按规范化邮箱匹配既有名单 |
| E 役割 | `role`；社員MR、コントラクトMR、本部メンバー等，与 H 列不同 |
| F MR经历 | `mr_experience`；DM/HCS/ブロック保存，本社/管理员沿用 `-` |
| G 備考 | `department`；含 MR(ブロック)、MisW本社、セールスマーケ本社 |
| H 额外职务 | 忽略；不保存、不新增字段、标签或输入项 |
| I HCSチーム | `team`；仅 HCS 可填写和保存 |

本社/管理员的 `東京 + 虎ノ門` 沿用既有 `本社・虎ノ門` 地区身份。
2026-11-17 名单及保留当前启停状态的同步计划基线如下：

| 范围 | 人数 |
|---|---:|
| 管理名单 | 183 |
| 启用 / 停用 | 176 / 7 |
| 全体统计 | 150 |
| DM / HCS / ブロック | 64 / 75 / 11 |
| 用户地图及个人分析 | 172 |

保留原有 7 人停用，新增 13 人默认启用。本次同步不删除真实用户，不为凑人数强行
启用既有用户。全体统计仅含启用的三类 MR；启用的 DM本社、ヘルスケア本社和
セールスマーケ本社进入用户地图及个人分析，MisW本社和管理员仅保留在用户管理。
最终以新计划的 `resultingRosterCounts` / `resultingScopeCounts` 和写后读回为准。

以下是旧版迁移记录。当前本地版按核实后的支店归区，新潟归関東A，沖縄在地图可见并归九州。历史迁移清单记录的全体サマリー提供 `全体 / DM / HCS / ブロック` 四个页签。旧版全体比例按合并后的
分子、分母重算，不能相加各组百分比。四个页签共用エリア地理划分；冲绳没有图形，
用户仍计入九州及所属人群。勤務地为新潟的 4 名 HCS 按名单 A 列计入北海道東北，
新潟县图形归関東A。支店管辖细分不产生独立县级统计，也不把人数重复分摊到各县。

## 1. 固定发布输入并生成只读计划

1. 固定待发布的完整 Git SHA、最新工作簿哈希和本地验证结果。完成 commit/push，
   经本次构建授权后执行 Cloud Build；保存真实 build ID、终态、候选 revision、
   Ready 状态、前后端 build identity 及不可变 image digest。构建仅创建无流量候选。
2. 按脚本合同准备本次 `release.json`，使用受控的仓库外证据目录；不要复用旧候选
   或旧工作簿的 manifest、验收回执。实际参数以脚本 `--help` 和已验证输入为准。
3. 生成只读基线与 `routine-state.json`：

   ```bash
   "$PY" scripts/routine_release.py roster-migration-plan \
     --manifest '<RELEASE_JSON>' --evidence-dir '<EVIDENCE_DIR>' \
     --credential-file '<APPROVED_CREDENTIAL_PATH>'
   ```

`release.json` 使用脚本严格校验的字段：

- `protocol=monitor.routine-update.v1`，以及 `project`、`projectNumber`、`region`、
  `service`、`job`。
- 本次 `gitSha`、`buildId`、`revision`、不可变 `image` 和原 `previousRevision`。
- `webServiceAccount`、`jobServiceAccount`、两个实际触发器对应的
  `schedulerAccounts`、既有 `legacyTransferResource`。
- 已审查依赖证据的绝对路径 `legacyDependencyEvidence`，及其文件
  `legacyDependencyEvidenceSha256`；本轮证据为
  `legacy-dts-canonical-dependency-readback.json`，留在仓库外受控目录。
- 工作簿绝对路径 `workbook`、`workbookSha256`、审计操作者 `actor`；`actor` 为
  实际固定凭据的 service account 邮箱，与浏览器验收的人类管理员身份分开。
- `expectedRoster` 包含 `total`、`active`、`inactive`、`deleted`、`global`、
  `userMap`；本轮分别为 183、176、7、0、150、172。

触发器键使用当前规范 `oura-navi-monitor-refresh-three-hour` 与已暂停旧资源
`oura-navi-monitor-refresh-quarter-hour`。名称里的 three-hour 不代表实际周期；
现有规范计划为 `5 * * * *`、`Asia/Tokyo`。脚本要求规范触发器启用、旧触发器暂停
的既有基线；遇到不同状态先核对原因，不能为了满足计划而启用未知或已暂停资源。

`PY` 指向本次已验证的 Python 环境。本地 GCP 命令使用用户指定的
`/Users/lee/Downloads/VScode/credentials/lcs-developer-483404-9c869eeb70bd.json`，
通过单条命令参数传入，不改变 Cloud Run、Job、Cloud Build 或 Scheduler 的运行身份。
目标为项目 `lcs-developer-483404`、区域 `us-central1`、Firestore 数据库
`lcs-user-data`、BigQuery dataset `oura_navi_monitor`（`US`）。

计划保存当前流量、候选身份、既有 Refresh Job 配置、所有实际触发器及原始启停
状态、在途 executions，以及 Chat/News 两条发布链的快照和 publisher leases。
执行前再次读取这些状态；旧计划不是对当前云端状态的保证。两条发布链由同一个
`oura-navi-monitor-refresh` Job 执行，不是两个独立 Job。

## 2. 按阶段执行一次性名单迁移

每一步默认只输出计划。先核对输出，再以同一状态文件和参数添加
`--apply --confirm '<EXACT_CONFIRMATION_FROM_PLAN>'` 执行；确认串使用脚本本次
输出值，不能自造或复用其他阶段的值。例如冻结阶段的只读命令为：

```bash
"$PY" scripts/routine_release.py roster-migration-step \
  --state '<EVIDENCE_DIR>/routine-state.json' --stage freeze \
  --acceptance-receipt '<CANDIDATE_V2_ACCEPTANCE_JSON>' \
  --credential-file '<APPROVED_CREDENTIAL_PATH>'
```

| 阶段 | 操作及完成条件 |
|---|---|
| `freeze` | 提供候选 v2 真实验收回执；暂停实际启用的触发器，保留原始状态，等待 Refresh Job、相关写入及 Chat/News 两个 publisher leases 全部退出 |
| `promote-reader` | 提供 `--acceptance-receipt` 的候选 v2 真实 API/浏览器验收，先切入可读取 v2/v3 的 Web；此时数据仍为原快照 |
| `update-job` | 提供生产 v2 验收回执；仅把现有 Refresh Job 的 image 更新为本次不可变 digest，逐字段核对其他配置不变 |
| `sync-roster` | 冻结后重新生成名单差异；核对本次 `syncDigest`，执行时以 `--expected-sync-digest` 传入原值，再核对逐项读回 |
| `refresh` | 运行更新后的 Chat/News 刷新，验证 execution、镜像、身份、发布状态及 v3 快照范围 |
| `verify-v3` | 提供生产 v3 真实 API/浏览器验收回执，确认新名单、四个页签及相关明细一致 |
| `restore-schedulers` | 恢复冻结前各 Scheduler 的原始状态；原先暂停的仍暂停，核对计划、时区、目标和运行身份 |
| `complete` | 以 `--natural-evidence` 选择一次自然定时 execution；脚本实时读取 execution、发布状态、日志及审计证明，再完成校验 |

`freeze` 和 `promote-reader` 使用 `candidate-v2` 回执，`update-job` 使用
`production-v2`，`verify-v3` 使用 `production-v3`，均由 `--acceptance-receipt`
传入。回执格式为 `receiptType=monitor.routine-acceptance.v1`，并包含：

- 精确 `project`、`region`、`service`、`revision`、`image`、`gitSha`、`buildId`、
  对应 `stage`，以及实时 candidate tag URL 或生产 URL 的 `origin`。
- 60 分钟内的 `capturedAt`、`verifiedBy`，以及均为 true 的
  `authenticatedApiAcceptance`、`loggedInBrowserAcceptance`、`readOnlyAcceptance`。
- `authenticatedIdentity` 的 `source=iap`、`verified=true`，及真正登录且属于
  管理员 allowlist 的人类邮箱 `email`，不能使用 service account 代替。
- `apiEvidence` 和 `browserEvidence` 各自的绝对 `path` 与实际文件 `sha256`。
- `endpointStatus` 中 `overview`、`regions`、`users`、`userDetail`、`news`、
  `newsCsv`、`management` 均为 200；`newsCsv` 仅指只读 GET News CSV。
- 与当前线上发布完全一致的 `chatPublishedRunId`、`newsPublishedRunId`。

验收必须来自真实接口和登录页面。模拟 API 测试、HTTP 200、旧截图或手写 PASS
字样不能替代验收。计划绑定 controller 文件哈希；本地导入和运行依赖必须与候选
镜像的 Git SHA 对应，不能计划后替换控制器或用未发布的本地代码执行同步。

中断阶段保存为 pending；读回实际状态后，使用同一阶段、确认串和 `--recover`
续做。`refresh` 提交异步 execution 后会暂停等待，不能再次盲目提交；终态读回后
继续该阶段。只有提交结果不明且已独立核实具体 execution 时，才在恢复命令中
使用 `--execution-name` 指定它。

冻结同时覆盖 Chat 和 News，暂停触发器不等于在途任务或租约已结束。新 v3 快照发布
前，生产 reader 必须已能读取 v3；不能先写新快照再让仅支持 v1/v2 的旧 reader 服务。
旧快照仍按各自冻结的策略验证，不能用旧策略回执接受新部门。

Job 更新保留 service account、command/args、环境变量、数据库、来源、分析起点、
任务数、重试和超时。这里不运行 `bootstrap_gcp.sh`，不重建 IAM、日志源、Scheduler
或数据集，不手动修改 watermark。除 image 及平台元数据外的意外差异应停止该阶段。

生产 BigQuery 定时查询 `oura_navi_monitor_aggregate_refresh` 于 2026-11-28 暂停，
资源 ID 为 `6a1d2e24-0000-22fe-b534-582429aee120`。停用后已观察 46 分钟，期间问答和 News
继续发布，四张旧表的内容保持一致。每次软件发布都重新检查该查询仍处于停用状态。
Cloud Scheduler 里的旧 15 分钟任务也应保持暂停。现役小时任务负责触发问答和 News 的刷新。

manifest 绑定已审查的依赖证据路径和哈希。发布器在各阶段重新读取生产对象的类型、定义哈希和字段，
对照旧查询写入的四张表与现役读写链路的依赖，核对旧查询的 SQL 和调度配置。有在途写入时须等操作结束。
生产核对的原始证据保存在仓库外。

这种分离证明不代表初次迁移已全部完成，也不授权停用或修改 DTS。本流程不调用
`rebuild_history`，因为它仍读取旧 `monitor_answer_events`，不在上述独立增量链中。

## 3. 名单同步与读回

冻结后必须重新读取线上状态，不能复用构建前的 `syncDigest`。底层同步工具仍可用于
独立只读比对；一次性名单迁移的写入由 `sync-roster` 阶段统一记录：

```bash
PYTHONPATH=. "$PY" scripts/import_monitor_users.py '<LATEST_WORKBOOK_XLSX>' \
  --sync --compare-current --credential-file '<APPROVED_CREDENTIAL_PATH>'
```

1. 对照工作簿哈希检查 `createUsers`、`updateUsers`、`unchangedUsers`、
   `outsideWorkbookUsers`、字段变化及最终范围。使用相同文件、参数和新生成的
   `syncDigest` 执行，任何输入或线上记录变化都要重新生成计划。
2. 确认 `readbackMatched=true`，再次 compare 得到新增 0、更新 0。逐字段核对
   工作簿中的用户，保留原 `roster_id`、身份绑定、标签、启停状态和创建时间。
   不在工作簿中的用户保持原状；已删除身份跳过同步，旧 Excel 不能将其恢复。
3. 确认原有 7 人仍停用、没有真实用户删除；H 列未进入存储，75 名 HCS 的 `team`
   与规范化后的 I 列一致，非 HCS 的 `team` 为空。三类 MR 保留 MR 经历。
4. 同步按用户事务执行。中途失败后重新 compare 并使用新 digest 续做，不能把已
   提交的部分修改当作整批回滚，也不能重新创建既有身份。

## 4. 真实数据与页面验收

1. 候选 v2 验收确认新代码能读当前已发布快照；切换 reader 后再次确认生产 v2。
   这两个验收均在新名单和 v3 快照发布前完成。浏览器使用真实管理员登录，记录
   revision/build identity、数据版本及 API 与页面结果，不用模拟接口代替。
2. v3 发布后核对名单 183、启用 176、停用 7；全体 150、DM 64、HCS 75、
   ブロック 11；用户地图及个人分析 172。若实际源状态变化，报告具体差异，
   不强行修改人员状态以满足基线。
3. 在相同日期、地域、人群条件下，核对四个页签的 KPI、趋势、地图、用户列表、
   CSV，以及 News 和个人历史的对应关系。缺失数据或无法读取来源不能显示为
   确定的零。已有关联历史的用户应能打开会话，暂无活动的用户仍保留在名单。
4. 确认 46 个可见县归属、冲绳人数及新潟 HCS 的 A 列归属。确认 H 列没有新增
   标签，原有 7 名停用用户可在管理页面查看。不能为测试删除入口而删除真实用户。
5. 恢复各触发器原始状态后，观察实际自然定时执行，核对新镜像、运行身份、成功
   发布及人数未回退。手动 Job execution 不替代自然执行证明。`complete` 的
   `--natural-evidence` 文件仅含 `{"executionName":"oura-navi-monitor-refresh-..."}`；
   脚本自行读取实时 execution、发布状态、日志和审计并验证关联，不接受调用方
   自制的成功回执作为自然执行证明。

普通增量刷新仅读取近期更新的会话，一次成功不能证明新绑定用户的旧历史全部覆盖。
有历史缺口时按下方受控补齐流程处理；暂无已验证身份或活动不等于导入失败。

## 5. 管理页面删除的含义

停用用户继续出现在默认管理名单中。删除会归档员工档案，保留删除时间、操作者、
历史日志和审计，默认列表隐藏已归档人员。网页 IAP 联动默认关闭，此时停用或删除
只更新 Monitor。启用 `deploy/iap-roster-sync.json` 后，管理员在网页停用或删除员工
还会提交一条后台操作，撤销该邮箱在生产 `lcs-rag-app` 上的直接 IAP 授权。
管理员可在页面查看 Google 名单的核对结果。本次 Excel 名单同步保留现有停用人员。

删除确认明确显示姓名和邮箱，以当前更新时间及范围策略版本防止覆盖并发修改。
前端读回归档标记与默认列表，均一致后才显示成功；冲突先刷新状态，网络结果不明时
只读确认，避免重复删除。普通编辑、身份绑定及 Excel 同步不能恢复已删除身份。
分析页在下一次成功发布快照后排除该用户，不承诺删除后立即改变现有统计。

## 初次迁移及历史补齐工具保留

`register_monitor_v2_revision.py`、`cutover_refresh_scheduler.sh` 和
`promote_candidate.sh` 保留初次迁移用途与原有校验合同；不再作为每次日常更新的
首入口。它们要求的 activation、backfill、API、浏览器与 DTS 观察凭据不能用
routine 状态文件冒充，旧 v2 验收也不能证明本次 v3 数据已通过。
无 `--sync` 的名单 bootstrap 模式仍禁止覆盖既有不同记录。

仅在真实来源核对确认历史缺口，并授权明确身份与时间范围后使用
`app.jobs.backfill_roster_history`。保留原工具的冻结证据、已验证 `roster_id`、
带时区的起止时间、当前分析起点、计划 digest、批次限制及写后覆盖验证要求。
routine 冻结回执不能未经适配就当作旧补齐工具的冻结 JSON。补齐仅插入经核实的缺失
事实，不覆盖已有事实、不推进或回退 watermark；无法证实的遥测保持“未测量”。
按原合同完成补齐后再正常刷新，并重新验证最终快照及历史覆盖。

其他初次切换与 News 合同见 [实施与切换清单](IMPLEMENTATION_AND_CUTOVER_CHECKLIST.md)
及 [News 发布步骤](NEWS_USAGE_RELEASE.md)。

### 自动回补的首次启用

当线上网页已经是 `359e30a`、生产 Chat 和 News 快照仍为 v2 时，仍走首次 v2 迁移。
首发检查会验证已在服务的 Build `324f71f7` 对应的镜像摘要、生产数据源和运行配置。

更新小时 Job 镜像并取得新版成功发布的 Chat 与 News 水位后，用同一镜像、同一运行身份执行
`python -m app.jobs.history_replay --probe`。这个只读模式检查人员范围、待办和两个来源的水位。
运行 `scripts/configure_history_scheduler.py` 的计划模式可取得带参数的 Cloud Run 命令。
将该 execution 名称、不可变镜像、运行账号、小时调度账号及本地凭据传给 `--check`。
检查会以实际调度身份在刷新 Job 上核对 `run.jobs.run` 和 `run.jobs.runWithOverrides`。
返回 `missing` 时，获准创建后用相同参数执行 `--apply`。已有调度若返回
`paused_legacy_timeout`（旧版 600 秒）或 `paused`，先完成新版单人回补验收。
获准恢复后，用相同参数执行 `--resume`。旧调度会先在暂停状态下更新到 840 秒并复查，再恢复；
已更新的暂停调度直接恢复。随后用 `--check` 确认 `enabled`。问答、News 各自的单人发布
在 BigQuery 设置 300 秒执行时限，控制查询仍为 90 秒，正常小时刷新沿用原有设置。
按同一员工、同一日期记录两次问答和 News 回放的事实数量，并核对小时水位继续推进。

旧 Chat 回执会按当前提问归属规则在仍保留的范围内自动重跑。News 使用独立回执。
补登或重新绑定产生的新一轮任务优先于尚未开始的旧名单全量补登；失败人员保留游标，
由后续轮次重试。过期原文或缺少身份依据的事件仍按来源覆盖情况记录。

## 中断与交接

失败后保留阶段 intent、锁及状态文件，读取实际结果后续做，不把部分成功说成整批
回滚。发布 v3 后不能自动退回不兼容的旧 reader，也不能恢复不支持新部门的旧 Job。
Scheduler 按保存的原始状态恢复，不将所有触发器一律启用。

交接分别列出代码/commit/push、Build、reader 流量、Refresh Job、名单、身份/历史、
快照、真实验收和 Scheduler 的实际状态，注明未执行项及对应证据。
