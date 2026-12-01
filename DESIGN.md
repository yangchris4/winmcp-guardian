# DESIGN —— WinMcpGuardian 架构与取舍

## 背景

2026-12-01 故障复盘：家里电脑强制重启后，Windows-MCP 通道只在第一次连接成功、
随后握手屡断。人工排查链路很长（计划任务、frpc 窗口、TX frps、nginx 逐层验），
最后把 frp 与 MCP 服务后台全关干净、再各只开一份才恢复。老大拍板：仿截图吧
jietuba 的路线（GitHub 私有仓库 + Actions 打单文件 exe），把两个后台收进一个
带 GUI 的管家，并把当天踩的坑做成防挂设计。

## 架构（v1，已定）

- 管家本体：Python + tkinter，PyInstaller `--onefile --windowed` 打单文件 exe。
- frpc：**真打包**。Actions 构建时下载 frp 官方 v0.65.0 windows_amd64 的
  frpc.exe，`--add-binary` 带入；运行时释放到 `%LOCALAPPDATA%\WinMcpGuardian\frpc\`
  再以 `-c <现成 frpc.toml>` 启动（frpc 必须带 -c，双击 exe 无效——这也是旧
  方案里人工启动容易翻车的点）。
- MCP 服务：**v1 不打包**。电脑上已有 uv tool 安装的 windows-mcp 且验证可用，
  管家直接用现成命令拉起：
  `%APPDATA%\uv\tools\windows-mcp\Scripts\python.exe -m windows_mcp serve
  --transport streamable-http --host 127.0.0.1 --port 8000`
  找不到该 python 时回退 `uvx windows-mcp serve …`，再不行红字报错写日志。
  取舍：服务本体依赖重（FastMCP 等），打包体积与踩坑成本高；现成环境已验证，
  v1 先托管进程生命周期，打包服务本体留作 v2 选项。
- 配置：**只读现成的**。frpc 用 `%USERPROFILE%\.windows-mcp\winmcp-frpc\frpc.toml`；
  MCP 的 `config.toml` 由服务自己读，管家不碰。仓库只放 `frpc.toml.example`
  占位样例。任何密钥/令牌绝不进仓库、不进日志、不进诊断包（诊断包只有状态摘要）。

## 状态机与探活

- 组件状态：stopped / starting / running / failed，界面灯色灰/黄/绿/红。
- MCP 探活：每 30 秒 `GET http://127.0.0.1:8000/mcp`，无凭据拿到 401 也算活
  （服务有响应即活）；连接失败/超时算死。进程同时要在。
  ——依据：当天故障正是「进程活着、服务不答」，只看进程会漏检。
- frpc 探活：进程在 + stdout 出现过 `start proxy success` + 近期无
  `login to server failed`。frpc 无本地管理口配置时，日志是最可靠的信号源。
- 任一组件连失 3 次 → 只重启该组件（不连累另一个）。
- 防疯转：重启时间戳滑动窗口，5 分钟内满 5 次停手亮红灯。

## 启停顺序

- 全开：清野生进程 → 起服务 → 轮询 8000 监听（上限 60s）→ 起 frpc →
  等 `start proxy success`（上限 45s）→ 绿灯。
- 一键重启：先停 frpc、再停服务、再清残留（确认 8000 空了），然后走全开流程。
- 杀进程口径：frpc 按进程名杀；8000 占用者先查 PID + 进程名，确认为 python
  才杀。**绝不 blanket kill python**（电脑上还有录制等其他 python 程序）。

## 单实例与自启

- 管家单实例：Windows 命名 mutex `Global\WinMcpGuardianSingleInstance`，
  已在跑则弹窗提示并退出新实例。
- 开机自启：HKCU `Software\Microsoft\Windows\CurrentVersion\Run\WinMcpGuardian`
  指向 exe 本体；登录自启后自动拉齐两个后台。替代旧计划任务 + VBS 自启。

## 日志与诊断

- 管家日志：`%LOCALAPPDATA%\WinMcpGuardian\logs\guardian.log`（1MB 滚动，留 5 份）。
- 组件日志：mcp.log / frpc.log 同目录，子进程 stdout/stderr 全量接管
  （GUI 日志框只显示，文件留全量）。
- 导出诊断：桌面 zip = status.json（状态摘要，无敏感信息）+ logs 全目录。

## 未做 / 已知边界

- GUI 无法在开发机（Linux）实跑，界面与托盘行为待 Windows 真机首跑验证。
- MCP 服务本体打包、frpc 管理口（adminPort）探活留 v2。
- 管家退出时会一并停掉两个后台（托盘「退出」即全停）；关窗口只是缩托盘，不停后台。
