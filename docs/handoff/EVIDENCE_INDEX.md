# 验收证据摘要与原档校验索引

本文件保留交接所需的定量结论与原始文件校验值。公开仓库中的摘要经过人员去标识化，原始生产明细按既有档案保管流程取得。代码、本地续接和发布状态的复核可直接使用本 ZIP。

## E001

正式网址为 Monitor。候选网址为 candidate。candidate 是标签，指向会随候选发布变化。打开前应读回标签绑定。本轮线上只读快照

原档定位为 `oura-navi-monitor/mainline-handoff-20261206-rag-release/evidence/线上只读快照.json`。

原档大小为 9368 字节，SHA-256 为 `e0c662dcb1a29336f7398782241bfb33974bf5f9030c9471ddca2fbb12241848`。

## E002

10 月 MR（DM）验算为 N=22，重度／核心／轻度／休眠／未利用是 4／16／36／8／0。这个样本是已保留历史数据与当时名单下的验算基准，换名单或水位后应先确定比较条件。活性度验算 · 后续休眠展示决定及对账

原档定位为 `oura-navi-monitor/summary-period-activity-a615014/evidence/october-mr-dm-local-api.json`。

原档大小为 1131 字节，SHA-256 为 `94a16b7f624a6dcd7f068366b00fc23e8a2c0b7263ab7eb49a65a8f566eb8704`。

## E003

10 月 MR（DM）验算为 N=22，重度／核心／轻度／休眠／未利用是 4／16／36／8／0。这个样本是已保留历史数据与当时名单下的验算基准，换名单或水位后应先确定比较条件。活性度验算 · 后续休眠展示决定及对账

原档定位为 `oura-navi-monitor/merge-dormant-activity-e7f2894-20261201/evidence/retained-7d-14d-reconciliation.json`。

原档大小为 682 字节，SHA-256 为 `cadcf4f66a2f86991fb2387f111588bcb28ee3c1075fe50da1b809d5367a059e`。

## E004

个人页真实样本已核对产品、主题、模式和设备 tooltip。页面查询优化有证据，所有使用场景的首屏速度仍须观察。查询中位数曾由 1.267 秒降至 0.533 秒，本地浏览器多轮首屏与消息打开未呈现稳定改善。个人页产品与主题线上验收 · 性能实测

原档定位为 `oura-navi-monitor/personal-page-replay-release-20261202/evidence/final/products/live-api-and-browser.json`。

原档大小为 1202 字节，SHA-256 为 `bdf44d6a37951f7f0c09f04f197c7ff165314856bc92e37443e49f8779adb98f`。

## E005

个人页真实样本已核对产品、主题、模式和设备 tooltip。页面查询优化有证据，所有使用场景的首屏速度仍须观察。查询中位数曾由 1.267 秒降至 0.533 秒，本地浏览器多轮首屏与消息打开未呈现稳定改善。个人页产品与主题线上验收 · 性能实测

原档定位为 `oura-navi-monitor/personal-page-replay-release-20261202/evidence/perf/verified-performance.json`。

原档大小为 2492 字节，SHA-256 为 `3ceae3c0a411de87c09702aefc0a7e6b8736cc8e363b9d438e1825faff8e0356`。

## E006

管理页的姓名邮箱搜索不会带入分析页 URL。分析导出保持匿名展示规则，用户管理相关导出保持既定实名字段边界。四类 CSV 对账 · 私有桶、匿名边界和下载修复证据

原档定位为 `oura-navi-monitor/frontend-csv-roster-closeout-20261130/evidence/four-csv/reconciliation.json`。

原档大小为 1207 字节，SHA-256 为 `31d8f99c3e6fc9d07799510eefdfd4be903daa53eea9b70dab5b6b2b1219860c`。

## E007

管理页的姓名邮箱搜索不会带入分析页 URL。分析导出保持匿名展示规则，用户管理相关导出保持既定实名字段边界。四类 CSV 对账 · 私有桶、匿名边界和下载修复证据

原档定位为 `oura-navi-monitor/privacy-export-seven-f623e1a-20261129/evidence`。

该定位为历史证据目录。本文保留相关阶段结论，原始目录按既有档案取得。

## E008

2026-12-02 的逐邮箱最终回执为 Excel 192、有效 Monitor 档案 192、lcs-rag-app IAP 直接个人授权 192，三个邮箱集合相同。另有 1 个归档档案，技术服务账号单独保留。缺的 13 人、角色不一致的 2 人、新潟 4 人及后续 9 人补档已经经过后续流程处理。今天未再次读取三方全量邮箱，这个 192 是带日期的封账结果。逐邮箱最终核对

原档定位为 `oura-navi-monitor/personal-analysis-excel-roster-20261202/evidence/independent-three-emails-final.json`。

原档大小为 1770 字节，SHA-256 为 `33a8ed27b845dda1cdeb7956c4ab9563794a1c2db89df09680a0261727a6149c`。

## E009

停用撤销相应邮箱的直接授权。若以后采用群组或上级项目授权，应将它们纳入有效访问核对。此前运营按直接个人授权对齐。员工只登录但尚无可验证使用痕迹时，可以还没有聊天或统计记录。Monitor 在刷新投影时用生产记录中的验证 subject 与邮箱匹配唯一名册，冲突应提示管理员复核。重复添加／撤权／恢复实测 · 常驻 IAP worker 与恢复调度验收

原档定位为 `oura-navi-monitor/iap-candidate-acceptance-20261201/evidence`。

该定位为历史证据目录。本文保留相关阶段结论，原始目录按既有档案取得。

## E010

停用撤销相应邮箱的直接授权。若以后采用群组或上级项目授权，应将它们纳入有效访问核对。此前运营按直接个人授权对齐。员工只登录但尚无可验证使用痕迹时，可以还没有聊天或统计记录。Monitor 在刷新投影时用生产记录中的验证 subject 与邮箱匹配唯一名册，冲突应提示管理员复核。重复添加／撤权／恢复实测 · 常驻 IAP worker 与恢复调度验收

原档定位为 `oura-navi-monitor/warm-iap-candidate-final-audit-20261201/evidence/recovery-schedule-verified.json`。

原档大小为 176 字节，SHA-256 为 `1beab5293ef6c9c2eb79f3b97330abfc990ef4901d41d03db5563893abef19f7`。

## E011

2026-12-03 实际补录 DM 65 人与ブロック 13 人，共 78 人。HCS 75 人原本已有，三个 MR 部门合计 153 人。问答、News 名册快照与 Monitor 逐人一致，用户日志 CSV 的 1,691 条 MR 记录均有团队，非 MR 样本 47 条团队为空。分析 summary 等页面没有追加团队展示。快照对账 · 真实 CSV 团队验收

原档定位为 `oura-navi-monitor/mr-team-20261203/evidence/team-live/hourly-compare.json`。

原档大小为 813 字节，SHA-256 为 `b50905a99101d5c930df343a4c89606480d9ed0a1749073e73f7c2dce19ad9b7`。

## E012

2026-12-03 实际补录 DM 65 人与ブロック 13 人，共 78 人。HCS 75 人原本已有，三个 MR 部门合计 153 人。问答、News 名册快照与 Monitor 逐人一致，用户日志 CSV 的 1,691 条 MR 记录均有团队，非 MR 样本 47 条团队为空。分析 summary 等页面没有追加团队展示。快照对账 · 真实 CSV 团队验收

原档定位为 `oura-navi-monitor/mr-team-20261203/evidence/team-live-csv-natural-100118.json`。

原档大小为 1164 字节，SHA-256 为 `e6f5a72b3f66217ee0bafbfa00007306519ffdf012d028904f9161106582f27e`。

## E013

537 是当时同批 1,681 次回答尝试中旧规则未认成首问的数量。候选 SQL 重放可恢复 535 个首问，其中 513 为原生日志、22 有唯一证明。剩余 2 次缺乏足够依据，保留使用痕迹。这个 537 对账有明确样本范围。537 项对账

原档定位为 `oura-navi-monitor/local-turn-replay-359e30a-20261129/evidence/537-reconciliation.json`。

原档大小为 2201 字节，SHA-256 为 `13d649fde5483d44de3ca941fc5a173ef5904cf866cb9805762254de6cbe86c3`。

## E014

16／18 是另一位员工在 11/19–11/30 JST 的多日样本。生产回补后，个人详情、总览、个人 CSV、总览 CSV 都为 16 轮提问、18 次回答尝试，未对应 0。16／18 四边对账

原档定位为 `oura-navi-monitor/personal-analysis-excel-roster-20261202/evidence/history/surfaces-full-range-after-apply.json`。

原档大小为 1767 字节，SHA-256 为 `41cade37d6e174a9f4c8bede1fe8d7daef7967ec34110742fea0a4defcdb2ab4`。

## E015

2026-12-03 的历史回补首轮已跑完，错误或超时为 0、发布 ID 对齐、小时水位保留。仍需读取人员回补进度来判断所有人的所有保留窗口是否完成。新增人员已经补录，回补剩余窗口与人员缺档分别核查。历史回补首轮回执

原档定位为 `oura-navi-monitor/personal-page-replay-release-20261202/evidence/promotion-1203/first-round-verification.json`。

原档大小为 90 字节，SHA-256 为 `c53f62ac602400e755b7d2c286eebbf87c87b5028ba4c4fc1f7d717b1c11fd7c`。

## E016

制品×質問種類还需要相应主类别字段，产品图只计算已识别主产品的统计首问。聊天正文出现产品名、所有产品出现次数、首问主产品是各自不同的指标。产品识别字段缺失应由问答链路补充，Monitor 保留“未识别／历史缺分类”的解释。完整同批产品对账

原档定位为 `oura-navi-monitor/product-summary-october-2dfdcb4-20261130/evidence/october-product-reconciliation.json`。

原档大小为 7062 字节，SHA-256 为 `b2e069a459e2ce3363fa70dba99dc39d7693e79afeb305558953d00155462cba`。

## E017

本轮只读查询中，生产小时调度 oura-navi-monitor-refresh-three-hour 启用，实际 cron 为每小时 :05；history-replay 启用，实际 cron 为每小时 :20、:35、:50；旧 quarter-hour 暂停。名称中的 three-hour 不能用来推断实际频度。接手时按实际计划和两路水位判断。旧调度停用与平台日志清理证据 · 长期保留期处理

原档定位为 `oura-navi-monitor/production-dts-pause-and-varlog-retire-26e1947/evidence`。

该定位为历史证据目录。本文保留相关阶段结论，原始目录按既有档案取得。

## E018

本轮只读查询中，生产小时调度 oura-navi-monitor-refresh-three-hour 启用，实际 cron 为每小时 :05；history-replay 启用，实际 cron 为每小时 :20、:35、:50；旧 quarter-hour 暂停。名称中的 three-hour 不能用来推断实际频度。接手时按实际计划和两路水位判断。旧调度停用与平台日志清理证据 · 长期保留期处理

原档定位为 `oura-navi-monitor/t10-3-production-retention-config-26e1947/evidence`。

该定位为历史证据目录。本文保留相关阶段结论，原始目录按既有档案取得。

## E019

九库配置已经查过真实文件夹、索引和元数据。目录与 datastore 是固定受控映射，浏览 MisW 也不能扩大旧 LCS 专用换版 API 的允许范围。九库目录／索引映射 · 映射代码

原档定位为 `oura-navi-monitor/all-materials-final-preflight-20261206/evidence/live-nine-folders-index-mapping.json`。

原档大小为 11245 字节，SHA-256 为 `ec6f1644401efe6d409dfcd2307cb0bf52070d2c5cc082637273ec7ad531109d`。

## E020

`parentDocumentId` 等于文档自身 ID 可按当前文档核验，指向其他文档时继续拦截。LCS 旧归属字段逐份保留，已有 77／77 读端归属和 67／67 仅 edition 元数据归属的语义对账，不能在生成新 manifest 时清空。 技术测试阶段可用已核实的标题、路径、内容和归属生成文档，产品 ontology 缺项应按字段契约省略或使用受支持空值，不能凭文件名杜撰产品关系。LCS 旧归属核查

原档定位为 `oura-navi-monitor/material-nine-store-release-audit-20261206/evidence/lcs-ownership-verified.json`。

原档大小为 1141 字节，SHA-256 为 `0284e6f5b7a629e40bdf4ace674d346e278c644cf267345c48ddee76fef759e9`。

## E021

MisW 第五库已在 d59c66d 做过真实后台验收，新增／补登分别覆盖正常和加密 PDF。正常文件通过搜索才完成，加密文件得到解析失败，导入各 1 次。网页由用户另机查看，后台验收证据独立保留。真实解析与重试验收

原档定位为 `oura-navi-monitor/misw-d59c66d-live-rag-acceptance-20261205/evidence/acceptance-result.json`。

原档大小为 12583 字节，SHA-256 为 `c9bb793df8edf85ec4e216e46b168c5bfb6dd2cf22c90f24e0c7d01f5929447f`。

## E022

88e2447 专用文件的独立测量为首次查到正确文档 ID 至持久申请显示完成约 53.923 秒，采样约束区间 51.992–56.527 秒，1 manifest、1 次实际导入。该时延不含浏览器渲染。此前“多等 8 分 48 秒”已确认文件先可搜索、状态随后更新，旧记录不足以唯一证明最初为何迟更，后续通过统一受理、状态恢复和锁处理修复并重新实测。独立时延实测 · 实际导入审计

原档定位为 `oura-navi-monitor/misw-fifth-live-after-pause-20261205/evidence/one-file-timing-result.json`。

原档大小为 2256 字节，SHA-256 为 `7bc262c7983f72a3f159c7752f6d7ab7c70fad0847d9cb0dda9b1eaf6aaa05a0`。

## E023

88e2447 专用文件的独立测量为首次查到正确文档 ID 至持久申请显示完成约 53.923 秒，采样约束区间 51.992–56.527 秒，1 manifest、1 次实际导入。该时延不含浏览器渲染。此前“多等 8 分 48 秒”已确认文件先可搜索、状态随后更新，旧记录不足以唯一证明最初为何迟更，后续通过统一受理、状态恢复和锁处理修复并重新实测。独立时延实测 · 实际导入审计

原档定位为 `oura-navi-monitor/misw-fifth-live-after-pause-20261205/evidence/one-file-import-audit.json`。

原档大小为 3268 字节，SHA-256 为 `f12978ac5897080d8a5cebf9cdb7a877dfa8929780b8865416a5d59c8aef1c16`。

## E024

上述验收只清理本次专用验证对象，清理后当时原有 23 份原文与 23 份索引无差异。这个 23 是该次验证集的基线。MisW 第 1–4 库各核对旧申请 0 份，第五库 5 份旧申请完成原文版本核对；LCS 四库各 0 份。九库旧申请迁移已有完成回执。验证清理及基线核对 · 九库关卡

原档定位为 `oura-navi-monitor/misw-fifth-live-after-pause-20261205/evidence/after-cleanup-final.json`。

原档大小为 952 字节，SHA-256 为 `98dda0c76add9647a2825c52f91493d94cdb08639ce9d514a983c0bf277f48fa`。

## E025

上述验收只清理本次专用验证对象，清理后当时原有 23 份原文与 23 份索引无差异。这个 23 是该次验证集的基线。MisW 第 1–4 库各核对旧申请 0 份，第五库 5 份旧申请完成原文版本核对；LCS 四库各 0 份。九库旧申请迁移已有完成回执。验证清理及基线核对 · 九库关卡

原档定位为 `oura-navi-monitor/lcs-four-admission-cutover-20261205/evidence/final-registration-gates.json`。

原档大小为 4890 字节，SHA-256 为 `492774cca6383f81bd3481b5348c1afc04dc3844823efe6c214838cbf8989603`。

## E026

换版、恢复、删除的异常场景已经在本地真实前后端与浏览器中验证，涵盖同名／改名、保护、冲突、断线、回执丢失及晚到导入。生产新版本的真实操作仍要按专用验证范围逐项验收。LCS 真实文件由用户指定。换版／恢复最终保护验收 · 删除与目录一致性验收

原档定位为 `oura-navi-monitor/material-final-proof-and-retry-20261206/evidence/final-guard-proof/browser.json`。

原档大小为 5018 字节，SHA-256 为 `bea735c74773b292e3829f85200d1e6361d301560ad42e0447f40aaa440884f0`。

## E027

换版、恢复、删除的异常场景已经在本地真实前后端与浏览器中验证，涵盖同名／改名、保护、冲突、断线、回执丢失及晚到导入。生产新版本的真实操作仍要按专用验证范围逐项验收。LCS 真实文件由用户指定。换版／恢复最终保护验收 · 删除与目录一致性验收

原档定位为 `oura-navi-monitor/material-delete-directory-closure-20261206/evidence/real-browser-verified.log`。

原档大小为 174 字节，SHA-256 为 `592528d6f9520c82ee6db869a24d428384b6bb747434362a10128460dc9598f8`。

## E028

两运行账号对九库和两桶的读写、导入、删除、原文对象保护等权限已有只读核对。MisW 有真实 Vertex 导入错误记录样本；LCS 的托管账号写错误目录缺少同等级真实失败样本，下一次授权的 LCS 验收应补齐。九库数据面权限判断

原档定位为 `oura-navi-monitor/dual-web-nine-store-release-preflight-20261206/evidence/nine-store-data-plane-verdict.json`。

原档大小为 8688 字节，SHA-256 为 `ea6df615e104936144e51f147b1b4432c3633dd5ec99bfe9eaca8749ef092f7b`。

## E029

本地浏览器交叉验证了两 BU、两个入口与两种登记方式，共 8 份验证文件，每份只导入一次。真实冲突配置的写请求均被拒绝，新增写入、Job 和导入为 0。云服务由本地模拟器承接。正式／候选交叉验收一 · 交叉验收二

原档定位为 `oura-navi-monitor/same-revision-intake-20261206/evidence/browser-verified/business-flow.json`。

原档大小为 5031 字节，SHA-256 为 `d71d3b8a85f446335b42b4dd7ac3c1c894e96a53d3feccabe4128a2bca497810`。

## E030

本地浏览器交叉验证了两 BU、两个入口与两种登记方式，共 8 份验证文件，每份只导入一次。真实冲突配置的写请求均被拒绝，新增写入、Job 和导入为 0。云服务由本地模拟器承接。正式／候选交叉验收一 · 交叉验收二

原档定位为 `oura-navi-monitor/same-revision-intake-20261206/evidence/alternate-entry-browser/business-flow.json`。

原档大小为 5031 字节，SHA-256 为 `dfa97bfe48546631ebfeadbf5b7d478692461d47fa2df6e6e0cb801b12646116`。

## E031

本次发布另增加 `gcloud run deploy --min=1`，明确服务级常驻 1。实际服务已在用户授权后以精确字段更新，保持正式路由与旧 revision。原始验证日志中有修复过程中的失败尝试，接手时以最终 verified 日志判断。2,575 项最终回归 · 59 项浏览器回归 · 本次服务级常驻与发布配置 40 项检查

原档定位为 `oura-navi-monitor/same-revision-intake-20261206/evidence/verified-full-regression.log`。

原档大小为 4118 字节，SHA-256 为 `7100518b44dc05b882876f75536cc82596fbc31f2095d6bf02dc5bbd9a71ddf6`。

## E032

本次发布另增加 `gcloud run deploy --min=1`，明确服务级常驻 1。实际服务已在用户授权后以精确字段更新，保持正式路由与旧 revision。原始验证日志中有修复过程中的失败尝试，接手时以最终 verified 日志判断。2,575 项最终回归 · 59 项浏览器回归 · 本次服务级常驻与发布配置 40 项检查

原档定位为 `oura-navi-monitor/same-revision-intake-20261206/evidence/materialBrowser/results.json`。

原档大小为 66862 字节，SHA-256 为 `068bd7b8b8de0a026b7ff96171b65d3809b27e1af533255c9229385461cef937`。

## E033

本次发布另增加 `gcloud run deploy --min=1`，明确服务级常驻 1。实际服务已在用户授权后以精确字段更新，保持正式路由与旧 revision。原始验证日志中有修复过程中的失败尝试，接手时以最终 verified 日志判断。2,575 项最终回归 · 59 项浏览器回归 · 本次服务级常驻与发布配置 40 项检查

原档定位为 `oura-navi-monitor/monitor-warm-candidate-intake-20261206/evidence/release-check-final.log`。

原档大小为 110 字节，SHA-256 为 `0f52770763fa94d8c7f69adc7b6a5aebcb968a768ad30b91f9ee9df2a1c1e601`。

## E034

测试账号已通过独立 OurA 测试授权集合取得 lcs／misw。员工首次使用身份由验签身份绑定，无需人工输入 ID。测试项目与生产 Monitor 人员名单维持各自边界。OurA 四项修复与复核 · 测试单人授权回执

原档定位为 `oura-navi-test/misw-four-boundaries-20261126/outputs/OurA-MisW-四项修复与全量复核.md`。

原档大小为 9034 字节，SHA-256 为 `f20e2fde1d740f2b25fb03a82342f9b04f3d84298013d251119255b3f0d86d4a`。

## E035

测试账号已通过独立 OurA 测试授权集合取得 lcs／misw。员工首次使用身份由验签身份绑定，无需人工输入 ID。测试项目与生产 Monitor 人员名单维持各自边界。OurA 四项修复与复核 · 测试单人授权回执

原档定位为 `oura-navi-test/misw-personal-poc-grant-20261127/evidence/personal-grant-receipt.json`。

原档大小为 502 字节，SHA-256 为 `cb152312efc701dc0632c87e8fe670936b9c88e7dd70e60487f9a086dd0edf1c`。

## E036

2026-12-06 的生产问答读端记录显示 lcs-rag-app e4e74d4 仍读 LCS 四库。Monitor 资料页已列 MisW，并不会同时改变员工问答服务的资源选择。OurA 旧文档的“待建库／待提供 ID”已被后续五库实际配置推进，接手应使用本文件的九库实值和后续回执。生产读端库范围

原档定位为 `oura-navi-monitor/material-nine-store-release-audit-20261206/evidence/answer-reader-library-scope.json`。

原档大小为 2109 字节，SHA-256 为 `3ca39fb91701765c0557a22eb4835761874337541f1f77fd4cbaaa9af2f6709d`。
