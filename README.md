# mac-hotkey-refresh

Prevent **Raycast** and other macOS menu bar / global-hotkey apps (Alfred, Maccy, Rectangle, Paste, etc.) from silently losing global shortcuts after weeks of uptime, sleep/wake cycles, or remote-desktop sessions — with a safe, idle-aware `launchd` refresher.

Mac 长期不关机后，**Raycast（如 `Option+V` 剪贴板历史）** 或其他菜单栏工具的全局快捷键突然唤不出，但进程还在？`mac-hotkey-refresh` 通过零依赖的 macOS `launchd` 定时任务，在系统**空闲时静默重启**指定菜单栏应用，刷新全局热键注册，不打断工作、不弹出权限提示。

## 为什么不只写一句 `killall` cron？ / Why Not a One-Line Cron?

macOS 的 `launchd` 在笔记本合盖休眠期间错过凌晨 4 点任务后，会在**第二天早上开盖瞬间补跑**。简单的 `killall Raycast && open -a Raycast` 会直接打断正在打字的你、抢焦点弹窗，甚至把你手动退出的应用强行拉起来。

`mac-hotkey-refresh` 内置四道安全保护：

1. **HID 空闲检测（`--min-idle 300`）**：通过 `ioreg -c IOHIDSystem` 读取系统键盘/鼠标空闲时长；若用户正在操作（默认空闲不足 5 分钟），直接安全跳过并记日志。
2. **仅刷新运行中的应用**：如果你之前主动退出了某应用，默认不会擅自启动它（除非显式传 `--start-if-stopped`）。
3. **静默后台拉起 & 零权限弹窗**：默认使用优雅 `SIGTERM` 退出（`launchd` 后台运行零 Automation 权限弹窗），等待进程彻底退出后再用 `open -g -a` 静默拉起（不抢焦点、不弹窗），并核验新 PID 存活；若旧进程超时未退出则中止拉起，杜绝双实例。
4. **自包含部署**：`install` 会将脚本复制到 `~/.local/share/mac-hotkey-refresh/` 并通过 `plutil -lint` 与 `launchctl bootstrap` 校验，删掉或移动源码目录也不会导致定时任务失效。

## 安装 / Installation

需要 macOS 与 Python 3.11+（零外部依赖，仅使用标准库）。

```sh
# 方式一：pipx
pipx install git+https://github.com/Zhangs-11/mac-hotkey-refresh.git

# 方式二：uv tool
uv tool install git+https://github.com/Zhangs-11/mac-hotkey-refresh.git

# 方式三：克隆源码直接运行
git clone https://github.com/Zhangs-11/mac-hotkey-refresh.git
cd mac-hotkey-refresh
python3 mac_hotkey_refresh.py --help
```

## 快速上手 / Quick Start

### 1. 先演练确认（严格只读，不触碰任何进程）

```sh
# 模拟定时任务运行（当前正在操作时会自动跳过）
mac-hotkey-refresh run --app Raycast --dry-run

# 忽略空闲检测演练并输出 JSON
mac-hotkey-refresh run --app Raycast --force --dry-run --json
```

实测输出示例：

```text
[2026-12-22T17:07:36+08:00] SKIPPED: User active (idle 4s < 300s); skipped Raycast to avoid interrupting work.
```

### 2. 安装每周自动静默刷新（默认每周日 04:00）

```sh
# 默认每周日 04:00 刷新 Raycast（至少空闲 300 秒才执行）
mac-hotkey-refresh install --app Raycast

# 同时刷新多个菜单栏工具（支持应用名、Bundle ID 或 .app 完整路径）
mac-hotkey-refresh install --app Raycast --app Rectangle --weekday 0 --hour 4 --minute 0

# 每天凌晨 03:30 刷新
mac-hotkey-refresh install --app Raycast --daily --hour 3 --minute 30
```

### 3. 查看状态、一键诊断（SecureInput 检测）、手动刷新与卸载

```sh
# 排查快捷键为什么失灵（自动检测是否被 Chrome/密码框等锁住 macOS SecureInput）
mac-hotkey-refresh doctor

# 查看 LaunchAgent 加载状态、计划时间、目标进程与最近日志
mac-hotkey-refresh status

# 快捷键突然失灵时，手动立刻刷新一次（--force 跳过空闲检测）
mac-hotkey-refresh run --app Raycast --force

# 卸载 LaunchAgent（加 --remove-logs 同时清理日志）
mac-hotkey-refresh uninstall
```

## 常用参数 / CLI Options

| 子命令 | 常用参数 | 说明 |
| --- | --- | --- |
| `install` | `--app <name\|bundle_id\|path>` | 目标应用（可重复，默认 `Raycast`） |
| `install` | `--weekday 0..7` / `--daily` | 每周几（`0`/`7`=周日，`1`=周一…）或每天 |
| `install` | `--hour 0..23` `--minute 0..59` | 触发时间（默认 `04:00`） |
| `install` | `--interval-hours N` | 改用固定间隔小时数（`StartInterval`） |
| `install` | `--min-idle N` | 最小键鼠空闲秒数（默认 `300`） |
| `run` | `--force` / `--dry-run` / `--json` | 强制跳过空闲检测 / 只读演练 / JSON 输出 |
| `run` | `--quit-method {sigterm,applescript}` | 退出方式（默认 `sigterm`，后台无弹窗） |
| `status` | `--json` | 查看 LaunchAgent、PID、SecureInput 状态、空闲秒数与日志 |
| `doctor` | `--app ...` `--json` | 一键诊断快捷键失灵原因（含 macOS `SecureInput` 锁死进程定位） |
| `uninstall` | `--remove-logs` | 卸载并可选删除 `~/Library/Logs/mac-hotkey-refresh/` |

## 常见根因：为什么 Raycast 和所有全局快捷键会突然一起失灵？ / Common Causes

除了应用跑太久热键句柄掉注册外，macOS 上还有另一个高频元凶：**「安全键盘输入（SecureInput）」泄漏**（最常见于长期不重启的 **Google Chrome** / Edge / Brave、密码管理器或终端的 Secure Keyboard Entry）：

- 当 Chrome 某个网页的密码框或登录插件触发 `EnableSecureEventInput()` 却忘记释放时，macOS 内核会**屏蔽全系统的所有全局快捷键和 `CGEventTap` 监听**（Raycast `Option+V`、Alfred、剪贴板工具全部同时失灵），而且只有锁住它的进程自己退出或释放才能解锁。
- 直接运行 `mac-hotkey-refresh doctor`，10ms 内即可定位锁死进程并给出无损修复方案：

```text
mac-hotkey-refresh doctor (io.github.zhangs-11.mac-hotkey-refresh)
  [WARN] SecureInput: LOCKED by Google Chrome (PID 519)
  [OK]   LaunchAgent: installed=yes, loaded=yes (Every Sunday at 04:00)
  [OK]   App Raycast: running (PIDs: [4792])

Actionable hints:
  - macOS SecureInput is LOCKED by Google Chrome (PID 519) — a known Chromium/macOS leak after password fields or autofill. All global hotkeys (Raycast, Alfred, CGEventTap) are blocked until Google Chrome releases it. Open a new tab and visit `chrome://restart` to restart the browser while preserving all open tabs, or switch out of the password tab.
```

> **无损重启 Chrome 技巧**：在 Chrome 地址栏输入 `chrome://restart` 回车，即使未勾选「启动时恢复上次页面」，Chrome 也会自动重启并**完整保留所有已开标签页**，瞬间释放 `SecureInput` 锁。

## 注意与边界 / Limitations

- **适用对象**：推荐用于 Raycast、Alfred、Maccy、Rectangle 等无未保存文档的菜单栏/快捷键工具；**请勿对编辑器、浏览器等含未保存内容的应用使用定时重启**。
- **不会修改应用数据**：只执行优雅退出与后台拉起，不改动 Raycast 数据库、剪贴板历史或系统辅助功能设置。
- **不解决远程控制软件绕过 Carbon 热键的问题**：若通过 UU 远程 / ToDesk 等远控操作时某工具失效，但本机键盘正常，通常与远控注入机制有关，而非热键掉注册。

## 开发与测试 / Development

```sh
python3 -m unittest discover -v
```

测试全部在隔离临时目录中运行，不会写入真实的 `~/Library/LaunchAgents`，也不会重启本机任何正在运行的应用。

## 搜索关键词 / Search Keywords

Raycast hotkey stopped working macOS, Raycast Option+V clipboard history not opening, Chrome SecureInput blocks Raycast global hotkeys, kCGSSessionSecureInputPID macOS fix, chrome://restart SecureInput, macOS global shortcut stops working after sleep, auto restart Raycast launchd, macOS menu bar app hotkey refresh, Raycast 快捷键失效, Chrome 锁死安全输入, macOS 剪贴板快捷键唤不出, 定时静默重启 Raycast

## License

[MIT](LICENSE)
