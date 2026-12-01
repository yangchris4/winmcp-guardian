# WinMCP 管家（WinMcpGuardian）

把家里电脑上的 **Windows-MCP 服务** 和 **frpc 隧道** 收进一个带界面的小程序托管，
替代原来「计划任务 + frpc 控制台窗口 + VBS 自启」的三件套。

## 它管什么

| 组件 | 来源 | 说明 |
|---|---|---|
| MCP 服务 | 电脑上已装的 windows-mcp（uv tool） | 监听 `127.0.0.1:8000`，管家只负责拉起/探活/重启，不打包服务本体 |
| frp 隧道 | frpc.exe 0.65.0（真打包进 exe） | 运行时释放到 `%LOCALAPPDATA%\WinMcpGuardian\frpc\`，读现成的 `frpc.toml` 连 TX frps |

配置只读电脑上现成的，**管家不保存、不生成任何密钥/令牌/配置**：

- MCP 服务配置：`%USERPROFILE%\.windows-mcp\config.toml`（服务自己读）
- frpc 配置：`%USERPROFILE%\.windows-mcp\winmcp-frpc\frpc.toml`（缺了界面会报红，不自编）

## 界面

- 两个状态灯：**MCP 服务** / **frp 隧道**（绿=运行中，黄=启动中，灰=已停，红=异常）
- 日志框：管家与两个后台的关键日志滚动显示（同时落文件到 `%LOCALAPPDATA%\WinMcpGuardian\logs\`）
- 按钮：**一键重启**（先全杀再有序拉起）、**一键全停**、**一键全开**、**导出诊断**（日志+状态摘要打成 zip 放桌面）
- **开机自启**勾选框：写 HKCU 的 Run 项，登录后自启、自动把两个后台拉齐、缩托盘
- 关窗口 = 缩到托盘；托盘菜单：打开窗口 / 一键重启 / 退出

## 防挂设计（都是踩过坑才加的）

1. **真探活**：进程活着 ≠ 服务活着。每 30 秒对 8000 发一次真实 HTTP 请求（拿到 401 也算活），
   frpc 则看进程 + 日志里是否出现过 `start proxy success`。任一连失 3 次 → 只重启那一个组件。
2. **有序启动**：先服务 → 等 8000 真在听（上限 60 秒）→ 再 frpc → 等 `start proxy success` 才亮绿灯。
3. **防双开/防残留**：管家自身单实例；每次启动前清掉野生 frpc 与占 8000 的旧服务
   （只杀确认过的目标 PID，绝不一刀切杀所有 python）。
4. **防疯转**：同一组件 5 分钟内自动重启满 5 次 → 停手、亮红灯、日志写明，等人工处理。

## 怎么构建

GitHub Actions 手动触发（workflow_dispatch）：

1. 打开本仓库 Actions 页 → **Build WinMcpGuardian** → Run workflow
2. 跑完在该次运行的 Artifacts 里下载 `WinMcpGuardian`（单文件 exe）

构建在 windows-latest 上用 PyInstaller 打包；frpc.exe 在构建时从 frp 官方
release（v0.65.0 windows_amd64）下载并 `--add-binary` 带入。

## 首次使用 / 切换步骤

1. 下载 exe，放到一个固定位置（如 `D:\Tools\WinMcpGuardian.exe`，别放下载夹随手删）。
2. 双击运行：它会自动清掉野生 frpc/旧服务，把 MCP 服务与隧道有序拉齐，状态灯变绿即接通。
3. 勾上「开机自启」。
4. 确认我这边（Muse）能连通后，再停用旧三件套：
   - 禁用计划任务 `windows-mcp-server`
   - 禁用计划任务 `winmcp-frpc-autostart`（VBS 自启）
   - 关掉原来常开的 frpc 控制台窗口（管家已接管，留着会双开打架）
5. 旧的先别删，观察一两天稳了再清理。

## 出问题时

点「导出诊断」，把桌面上的 zip 发给小缪；或直接说现象，小缪能通过 MCP 通道
（通的时候）读管家日志定位。
