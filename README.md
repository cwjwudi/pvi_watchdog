# PVI 6 自动监控与重启工具 (`p201_pvi_auto_run`)

用于监控本机贝加莱（B&R）**PVI 6**（`Pvi6Man.exe` / `Pvi6Mon.exe`），结合**定时阈值**与 **`LOCKED` 状态实时检测**，在未注册试用模式下自动重启 PVI Manager，避免 2 小时到期后一直卡在 `LOCKED`。

纯 Python 标准库实现（`tkinter` + Win32 `ctypes`），**无需额外安装第三方依赖**。

## 主要功能

1. **实时刷新面板（每秒刷新）**：
   - 实时显示当前时间、`Pvi6Man`/`Pvi6Mon` PID、**进程已运行时长**、**距定时重启倒计时**、**上次状态检测时间**与运行日志。
2. **系统托盘支持**：
   - 点击窗口右上角 **最小化 (`-`)** 或 **「最小化到托盘」** 按钮可隐藏到 Windows 系统托盘。
   - **双击托盘图标**即可重新打开主窗口；鼠标悬停在托盘图标上可查看实时状态与已运行时长。
   - **右键托盘图标**支持：打开监控窗口 / 立即刷新状态 / 立即重启 PVI / 退出监控。
   - 托盘图标颜色随状态自动变化：蓝色=`TRIAL`、绿色=`RUNTIME`、红色=`LOCKED`/未运行、灰蓝=`UNDEFINED`。
3. **双重自动重启策略**：
   - **检测到 `LOCKED` 状态**：每 10 秒通过 `Pvi6Com64.dll` 查询 `@Pvi` 授权状态，进入 `LOCKED (0x04)` 立即重启。
   - **Trial 模式达到运行时长阈值**：在 `TRIAL (0x01)` 状态下连续运行达到默认 **115 分钟**时主动重启。
   - **异常兜底**：`Pvi6Man.exe` 意外退出时自动拉起；存活但 API 连续查询失败 3 次时重启。
   - **已授权自动放行**：检测到正式授权 `RUNTIME (0x02)` 时不触发定时重启。

## 使用方法

### 1. 直接启动（图形窗口 + 系统托盘）
双击运行 `start_pvi_watchdog.cmd` 即可打开监控窗口（默认通过 `pythonw` 启动，无多余黑框）。
默认参数可在 `start_pvi_watchdog.cmd` 顶部修改（`PVI_BIN`、`MAX_MINUTES=115`、`INTERVAL=10`）。

### 2. 常用命令
```cmd
:: 启动后直接最小化到系统托盘
start_pvi_watchdog.cmd --start-minimized

:: 使用纯命令行模式运行（底部每秒实时刷新状态行）
start_pvi_watchdog.cmd --cli

:: 仅查看当前 Pvi6Man/Pvi6Mon 进程与授权状态
start_pvi_watchdog.cmd --status

:: 立即手动测试一次重启
start_pvi_watchdog.cmd --restart-now

:: 演练模式（模拟触发逻辑，不实际结束/重启进程）
start_pvi_watchdog.cmd --dry-run

:: 仅依赖 LOCKED 检测（关闭定时重启）
start_pvi_watchdog.cmd --max-minutes 0
```

## 日志与注意事项

- 日志文件自动写入 `logs/pvi_watchdog.log`（单文件最大 2MB，最多保留 5 份轮转日志）。
- 若原有 `Pvi6Man.exe` 以**管理员权限**运行，请右键以管理员身份运行 `start_pvi_watchdog.cmd`，否则无法结束原进程。
- 重启期间 PLC 通信会短暂中断几秒，上位机客户端需具备自动重连能力。
