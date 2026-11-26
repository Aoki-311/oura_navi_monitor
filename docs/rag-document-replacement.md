# 生产资料换版

Monitor 的「資料管理」列出 LCS 四库、MisW 五库。输入两个不同文档 ID、对应的两份单行 JSONL 的 gs:// 地址。每行包含 id、content.uri、content.mimeType、structData.title 和 structData.url，保留其余原有元数据。新旧原文分别保存，原文目录及 SharePoint 原文链接必须属于所选库。预览会核对索引中的旧记录、尚未占用的新 ID、manifest 及原文对象的 generation 和校验和。原文和恢复清单保持可读。

网页以现有管理员身份将操作写入生产 lcs-user-data 的 monitor_rag_commands，并唤起项目 lcs-developer-483404、地区 us-central1 的 Cloud Run Job `oura-navi-monitor-rag-versions`。同一操作重试时复用命令号。Job 使用与网页相同的已审查镜像，入口为 `python -m app.jobs.rag_versions`，运行账号为 `oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com`。网页账号需要提交命令和运行这个 Job 的权限。Job 需要读写自己的 Firestore 命令和回执、读取生产服务当前流量、读取两个原文桶、在指定桶内留存恢复副本，以及九库的文档读取、查询、删除、增量导入和操作查询权限。部署镜像和创建 Job 属于上线步骤。

换版记录位于 monitor_rag_replacements/{库 ID}/jobs/{runId}。操作入口以显示的阶段、库、执行编号及内容摘要比对后执行，同库的并发操作须等前一操作完成。各步骤保存执行人、前后阶段、云操作号或错误。单文档导入从指定版本的 JSONL 读出唯一一行，按原记录调用 INCREMENTAL import 的 inlineSource，每次只提交这一个 ID。导入完成后，还要查到新索引记录、按标题搜到该文档，确认旧文档在索引与同题检索中消失，并核对生产回答的引用。正式删除前先在同一桶的 monitor_recovery 目录按指定 generation 复制旧原文、核对校验和；原路径缺失时可从副本恢复，同名异内容不会被覆盖。中途失败可在网页恢复旧版，保留恢复所需的旧记录与原文。若原文或文档内容发生意外变化，先核实再继续。

## 生产读端与回执

负责生产问答发布的人员先核实实际运行的读取器确实执行该库的批准目录，且能够读取旧、新两个版本。取该问答版本实际加载的每库目录和发布证据。未接入目录、未供数或尚未查清文档归属的库保留在预览阶段。上传一份相同名字的 manifest 本身不能证明生产代码已读取。LCS 现有发现的 48 个仅云端 ID、3 个仅清单 ID 逐一归属后再换版。

`python -m app.jobs.rag_reader_receipt --receipt <生产回执.json> --reader-catalog <已发布库目录.jsonl>` 在本地校验。回执包含 service（lcs-rag-app）、revision（生产服务版本）、library、planDigest（换版内容摘要）、validUntil（有时区的到期时间），以及 old 和 new 两个完整的单文档对象。正式授权将回执交给生产时，使用同一入口的 `--publish`。该入口核对当前登记的换版和两份资料后写入 rag_reader_releases。每次关键操作还会检查生产服务接收实际流量的版本。当前回执支持一种线上版本，遇到多版本同时承接流量时暂缓换版。

实际问答后，发布人员从该业务线的生产请求取得 requestId、revision、实际引用 documentId 和 url，并带上本次 runId。在同一回执加上 newCitation（恢复用 oldCitation）后再行校验、提交。当前目录与引用证据分别由生产发布和问答核对提供。生产读端仍需接好该资料目录，运营人员还需以实际账号核对引用。

[Google 文档按 ID 删除](https://docs.cloud.google.com/generative-ai-app-builder/docs/reference/rest/v1/projects.locations.collections.dataStores.branches.documents/delete) · [Google 单批增量导入](https://docs.cloud.google.com/generative-ai-app-builder/docs/reference/rest/v1/projects.locations.collections.dataStores.branches.documents/import)
