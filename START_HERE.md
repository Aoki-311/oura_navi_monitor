# 换机后从这里开始

本仓库包含截至 2026 年 12 月 6 日的 Monitor 源码、前后端、SQL、发布配置和主线交接。应用修复基线为 990f604。先阅读 [主线闭合与后续任务](docs/handoff/MAINLINE_HANDOFF.md)，再查看 [构建和流量快照](docs/handoff/CURRENT_STATE.md)。

## 1. 先确认当前进度

本次应用构建是 8cc33ad0-03ea-43a1-894f-03257b45eedb，使用 990f604。最新查询时间为 2026-12-06T23:21:37+09:00，构建状态为 SUCCESS。正式流量及 candidate 的精确目标见 [云端快照](docs/handoff/CURRENT_STATE.md)。服务级最少实例数 1 已生效，后续状态以新的只读查询为准。

人员三方 192 个邮箱对齐、78 人团队补录及 16 轮／18 次样本已有封账回执。上传和已有原文补登已有实现与验证。换版／删除生产开关关闭，生产 BU 分权后置。各项证据摘要见 [EVIDENCE_INDEX.md](docs/handoff/EVIDENCE_INDEX.md)。

## 2. 下载和恢复 Git

GitHub 的 Code → Download ZIP 可以提供完整当前文件。建议使用交接人提供的提交固定 ZIP，解压后在修改文件前执行下面的本地 Git 恢复。本地开发使用 **Windows（PowerShell）**，云端构建与运行使用 **Linux（Cloud Build / Cloud Run）**。

Windows（PowerShell）：

```powershell
Set-Location "<解压后的项目目录>"
py -3.12 docs/handoff/restore_git.py --initialize
# 若本机安装的是 Python 3.11，改用 py -3.11
git status
```

Linux（Cloud Build / 容器环境）：

```bash
cd <解压后的项目目录>
python3 docs/handoff/restore_git.py --initialize
git status
```

工具读取公开远端，逐文件校验 ZIP 与远端提交的 Git 内容摘要，通过后恢复 main 分支的 Git 元数据。ZIP 与远端 main 变化时会停止，工作文件保留。使用固定提交 ZIP 时，将其完整提交号传入（Windows 用 `py -3.12` 或 `py -3.11`，Linux 用 `python3`）：

```powershell
py -3.12 docs/handoff/restore_git.py --initialize --ref <ZIP对应的40位提交号>
```

恢复失败后重试前可重新解压一份干净 ZIP。已用 git clone 的目录直接执行 `git status`。完成恢复后，可按正常 Git 工作流提交与推送。

## 3. 本地开发环境（Windows）

推荐使用 Python 3.11／3.12、Git 和 Node.js 22。Node 依赖用于浏览器检查，Cloud SDK 用于明确需要的云端核对，Docker 用于复现 Cloud Build 的容器路径。

Windows（PowerShell）：

```powershell
py -3.12 -m venv .venv   # 若本机为 3.11，改用 py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q -ra
```

Linux（Cloud Build / 容器环境）：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q -ra
```

依赖文件、浏览器用例和合成测试数据都在仓库中。测试中需要 Firestore 模拟器或 POSIX bash 的用例在未满足条件时会明确显示 skip，完整历史验收数字记录的是当时实际启用模拟器的结果。

浏览器依赖按锁文件安装：

```powershell
Push-Location e2e
npm ci --no-audit --no-fund
npx playwright install chromium
Pop-Location
```

本地模拟页面可使用现有的 `e2e.local_browser_server`。先启动仅监听回环地址的 Firestore 模拟器：

```powershell
gcloud emulators firestore start --host-port=127.0.0.1:8787 --project=demo-monitor-local
```

在另一终端运行本地页面（使用合成的员工、统计和会话数据）。

Windows（PowerShell）：

```powershell
$env:FIRESTORE_EMULATOR_HOST = "127.0.0.1:8787"
$env:GOOGLE_CLOUD_PROJECT = "demo-monitor-local"
$env:MONITOR_LOCAL_PORT = "8099"
.\.venv\Scripts\python.exe -m e2e.local_browser_server
```

Linux（容器环境）：

```bash
FIRESTORE_EMULATOR_HOST=127.0.0.1:8787 \
GOOGLE_CLOUD_PROJECT=demo-monitor-local \
MONITOR_LOCAL_PORT=8099 \
.venv/bin/python -m e2e.local_browser_server
```

打开 http://127.0.0.1:8099/dashboard。需要完整浏览器用例时，将 `MONITOR_E2E_BASE_URL` 指向该地址，在 `e2e` 目录运行 `npm.cmd test`（Windows 若受公司代理限制无法下载 Playwright 浏览器，可设置 `$env:MONITOR_E2E_EXECUTABLE = "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"` 与 `$env:MONITOR_E2E_VIDEO = "off"` 直接调用本机 Chrome）。特定历史回放用例另需其合成事件 fixture，条件见用例的 skip 说明。

生产资料管理链路的既有验收摘要和异常覆盖均在交接文档。云端原文、索引、生产名单与原始问答日志继续保存在既有 GCP 资源内。

## 4. 新电脑的云端凭据

由用户通过安全渠道在当前电脑提供已授权的本地凭据，选择该电脑上的路径。随后用命令级环境覆盖调用，云端网页和 Job 继续使用各自运行身份。

Windows（PowerShell）：

```powershell
$MonitorCred = "<本机已授权的credential文件路径>"
$env:CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE = $MonitorCred
try {
  gcloud builds describe 8cc33ad0-03ea-43a1-894f-03257b45eedb `
    --project=lcs-developer-483404 --region=us-central1 `
    --format='yaml(id,status,approval,steps.id,steps.status,logUrl)'
} finally {
  Remove-Item Env:CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE -ErrorAction SilentlyContinue
}
```

Linux（Cloud Build / 容器环境）：

```bash
MONITOR_CREDENTIAL_FILE="<本机已授权的credential文件路径>"
CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE="$MONITOR_CREDENTIAL_FILE" \
gcloud builds describe 8cc33ad0-03ea-43a1-894f-03257b45eedb \
  --project=lcs-developer-483404 --region=us-central1 \
  --format='yaml(id,status,approval,steps.id,steps.status,logUrl)'
```

原始人员表、生产审计明细和凭据通过其既有安全渠道取得。公开仓库提供去标识化的验收摘要、原档定位和摘要校验值。

## 5. 续接顺序

1. 只读更新本次构建、candidate、正式流量和 Job 镜像状态。
2. 完成候选核对，正式切流由用户确认。
3. 在批准的专用文件范围内验上传与已有原文补登。
4. 继续受控开通和验收换版、恢复、删除。
5. 查看历史回补进度及页面性能。
6. 再进入用户确认的生产 BU 分权和 MisW 产品／BigQuery 价格任务。

完整 H01–H10、九库映射、验收条件和代码导航见 [主线交接](docs/handoff/MAINLINE_HANDOFF.md)。本次文档入库沿用触发器对 Markdown／docs 的忽略规则，应用候选构建仍对应 990f604。
