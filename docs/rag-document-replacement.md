# 生产问答资料换版

Monitor 的「資料管理」操作生产 `lcs-rag-app` 已核实的四个 Vertex AI Search datastore。读端基线是 `e4e74d4`，对应归档的生产版本 `lcs-rag-app-00280-tey`。四库均在 `lcs-general/global`，原文桶为 `lcs_rag_source`。

| 页面用途 | Datastore ID | 原文目录 |
| --- | --- | --- |
| 产品基础 | `lcs-product-base_1791122993584` | `product_base/` |
| 产品知识 | `lcs-product-knowledge_1779621185614` | `product_knowledge/` |
| LCS 共通知识 | `lcs-common-knowledge_1779621304899` | `lcs_common_knowledge/` |
| 竞品资料 | `lcs-competitor_1779621411205` | `lcs_competitor/` |

## 管理员需要准备什么

- 准备旧、新两个不同的文档 ID，两份单文档、单行的 JSONL manifest，以及两个独立的原文路径。在页面选择库，填入两个 ID 和两份 manifest 的 `gs://` 地址。
- 旧 manifest 要与当前索引中的 ID、`content` 和 `structData` 相符，供原样恢复。对于缺少 `source_ownership` 的旧记录，或使用了已核实的上一版归属表的旧记录，只允许作为旧版核对、备份和恢复。
- 新 manifest 应使用与当前生产读端匹配的实体注册表生成。`source_ownership` 中的文档 ID、来源路径、资料范围及标题要与行内字段一致；声明了具体产品时，其实体身份要与生产注册表一致。共通知识可以如实填写未绑定产品。管理员仍需核实原文的业务归属。
- 原文路径、所选库、SharePoint 引用地址要指向同一份资料。若 manifest 声明原文 SHA-256，预检会按指定对象版本读取原文验证。检查通过后，先登记，再准备恢复副本，最后确认删除画面所示库和旧文档 ID。

## 后台如何执行

网页以管理员身份将命令写入 `lcs-user-data/monitor_rag_commands`。本库当前换版及其历史保存在 `monitor_rag_replacements/{库 ID}/jobs/{runId}`。同一库的不同换版按顺序执行。后台 Job 和网页应使用同一版本镜像。

Monitor 发布取得服务锁后，页面会提示暂缓提交新的预检、登记及后续操作。发布前已受理的命令仍可执行，使用原操作编号重试可以查看同一条回执。发布完成释放锁后，管理员可以从原资料页继续。正式切换前已撤销的发布会重新开放提交；已切换且正在恢复的发布要等恢复收尾。

1. 删除前重读按对象版本登记的 manifest、原文和索引。Job 在同一桶的 `monitor_recovery/` 下保存新旧原文副本，再核对正在承接流量的生产问答版本、镜像和四库绑定。若读端发生未核实的变更或旧 ID 对应内容已变，操作在删除前停止。等价的新 revision 名可以通过已核实的镜像和配置核对。
2. 管理员确认删除后，Job 对所选库的旧 ID 发出单文档删除请求，然后按冻结的新版 manifest 提交单文档增量导入。网页可以关闭。Job 记录阶段、执行编号、操作号、执行者和阶段变更。网络回执丢失时，依据已登记的阶段、运行中的操作和文档现状核对后继续。[按 ID 删除文档](https://docs.cloud.google.com/generative-ai-app-builder/docs/reference/rest/v1/projects.locations.collections.dataStores.branches.documents/delete) · [增量导入文档](https://docs.cloud.google.com/generative-ai-app-builder/docs/reference/rest/v1/projects.locations.collections.dataStores.branches.documents/import)
3. Job 核对长任务结果和单条文档错误，再按 ID 获取记录并用标题检索，核对实际文档或分块资源名，必要时翻页。新版与登记内容一致且可检索、旧版按 ID 已不存在且标题检索不再返回该 ID 后，页面才显示完成。生产问答是否引用新版，需要实际提问验收。
4. 若新版导入失败，打开「資料管理」，可从服务端找回原任务。选择「新版のインポートを再試行」只重试已登记的新版本。已确认删除旧版后，后续步骤使用已保存的计划；读端改版、网页关闭、原 manifest 文件被移动都不会要求重新审批。若需更改已登记内容，选择恢复旧版，核对恢复成功后再登记修正后的换版。
5. 旧版恢复使用冻结的旧资料。恢复导入已结束，但旧文档 ID 或检索结果尚未出现时，Job 从第一次未通过的索引检查起观察 15 分钟。检查时间和次数随任务保存，换浏览器或更换执行进程后继续累计。超过观察期后，页面允许从原任务重试旧版恢复。再次提交前会检查正在运行的作业、原件和索引；这期间已可检索的同一版可以直接进入核对。确认旧版检索可用后再清理本次新版。若原文已被其他内容占用，先处理冲突。完成恢复后，该库可登记下一份换版。
   旧版一时无法恢复时，在资料页选「復旧を保留して他の資料を処理」。系统按原执行号保留已核实的旧／新文档 ID、两版原件、manifest 和已有恢复副本。管理员可以马上在同库办理不重叠的资料；同 ID 或同原件会在登记事务中阻断。其他换版完成或保留后，从「保留中の旧版復旧」取回原任务，再继续核对、恢复。保留和取回只改任务记录。后台仍按每库同时一项执行，过期页面或重复命令不能再次取回或覆盖另一份活跃任务。
   运行记录保留最近完成的步骤、云端操作号、服务报告的错误代码及件数。管理员可以区分等待索引、暂时故障、原文或 manifest 待核、作业账号权限不足。云端返回的错误样本正文不会进入回执。
6. 云端仍在处理时，Job 分段检查并保留进度。一条命令最多自动跟踪一小时；到时仍未确认索引，管理员可从已保存阶段继续检查。若新一轮 Job 未能唤起，可从页面重新唤起原命令。人工重新提交的命令也会核对阶段和版本号。

## 上线时需要核对的连接

- 网页和专用 Job 都须能读写各自使用的 Firestore 换版记录。网页须能唤起 `oura-navi-monitor-rag-versions`，Job 在需要续跑时也须能唤起同一 Job。运行入口为 `python -m app.jobs.rag_versions`，项目 `lcs-developer-483404`，地区 `us-central1`，账号 `oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com`。
- 切换换版写端前让旧执行结束，核对网页与专用 Job 都支持资料预约。历史已登记的任务可以直接保留。保留任务仍存在时，回退到不支持预约的旧镜像须同时停用该旧版本的资料写入口，直到恢复兼容版本或全部预约已完成。
- Job 还须能读取生产问答服务及其承接流量的 revisions、在原文桶读取指定对象版本及创建恢复副本、在四个 datastore 读取和检索文档、按 ID 删除、增量导入，以及查询长任务。
- 若生产镜像或绑定变化，先用新的生产源码、归档部署证据和 `scripts/sync_rag_reader_contract.py` 复核库配置及注册表，再更新 Monitor 的已核实读端。MisW 目前没有开放生产换版入口。
