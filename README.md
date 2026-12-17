# 网络哨兵 · NetSentinel

一个常驻 Windows 系统托盘的小工具，帮你实时盯着当前网络**能不能用 Gemini / 反重力（Antigravity）/ Muse**，断了立刻提醒，不用再靠"跑着跑着突然断了"来发现问题。

> 这是一件为解决自己痛点而做的小工具：只检测网络层的通断与地区判定，专注"网络这条路通不通"这一件事。它不检测账号登录态、desktop daemon 是否运行等应用层状态。

## 特性

- **零第三方依赖**：纯 Python 标准库，克隆下来不用 `pip install`
- **原生系统托盘**：用 `ctypes` 直接调 Windows API，不引入重型 GUI 框架
- **并发探测**：多个端点同时检测，断网时总耗时约等于单次超时而非累加
- **断线 / 恢复提醒**：托盘变色 + 气泡通知 + 提示音（可静音）
- **单实例保护**：重复双击不会开出多个
- **配置与日志本地化**：配置文件和日志都放在脚本同目录，路径自适应

## 快速开始

### 环境要求

- Windows 系统（托盘功能依赖 Win32 API）
- Python 3（安装时勾选 "Add Python to PATH"）

### 启动

双击仓库里的 `网络哨兵.cmd` 即可。启动器会自动查找 Python（`pyw` → `pythonw` → `python`），无需改动任何路径。

- 启动后没有黑窗口，图标出现在屏幕右下角系统托盘（若被折叠，点 `^` 展开）。
- 想退出：右键托盘图标 → 退出。

也可以命令行启动：

```bat
python net_sentinel.py
python net_sentinel.py --test    :: 只跑一次检测并打印结果，不启动托盘
python net_sentinel.py --help
```

## 怎么看状态

托盘小圆点的颜色就是当前结论：

| 颜色 | 含义 |
|---|---|
| 🟢 绿色 | Gemini / 反重力 / Muse 全部正常 |
| 🔴 红色 | 至少有一个服务断了 |
| 🟡 黄色 | 正在检测中 |

鼠标悬停会显示明细，例如：

```
网络哨兵  有服务断开
Gemini:正常  反重力:断  Muse:正常  地区:正常
16:35:20 双击/右键菜单
```

**断线或恢复时**会弹出气泡通知并"叮"一声。右键菜单：

- **立即检测**：手动测一次，不等下一周期
- **静音提醒**：切换声音开关（打勾=静音），设置会保存
- **退出**：关闭程序

## 检测内容

默认每 45 秒检测一次：

| 项目 | 检测端点 | 判定方式 |
|---|---|---|
| 地区 | `google.com` | 是否跳转到 `.hk` / 出现 hkredirect |
| Gemini | `gemini.google.com/app` | HTTP 200 且页面标题含 Gemini，且地区正常 |
| 反重力 | `generativelanguage.googleapis.com` | 端点可达（404 也算通，只关心网络层），且地区正常 |
| Muse | `muse.ai` | HTTP 200 / 302 |

注意：这里检测的是**网络层通断和地区判定**，即"网络这条路通不通"，不检测账号登录态或任何应用层状态。

## 配置

首次运行会在脚本同目录自动生成 `net_sentinel_config.json`，可参考 `config.example.json`：

```json
{
  "interval_sec": 45,
  "timeout_sec": 20,
  "mute": false,
  "checks": {
    "Gemini": true,
    "反重力": true,
    "Muse": true,
    "地区": true
  }
}
```

- `interval_sec`：检测间隔（秒），想更灵敏就调小，比如 20
- `timeout_sec`：单次请求超时（秒），节点慢可适当调大
- `mute`：true = 关闭声音
- `checks`：不想监控某一项就改成 false

改完配置需**退出并重开**程序才生效。

## 日志

每次检测结果都写到脚本同目录的 `net_sentinel_log.txt`：

```
[2026-12-17 16:35:20] START 网络哨兵已启动，间隔=45s 静音=False
[2026-12-17 16:35:20] CHECK 正常 | Gemini:OK 反重力:OK Muse:OK 地区:OK
[2026-12-17 16:40:11] EVENT DOWN | 反重力,地区
[2026-12-17 16:42:00] EVENT RECOVERED
```

排查"什么时候断的、断了多久"看这个日志即可。

## 文件结构

| 文件 | 说明 |
|---|---|
| `net_sentinel.py` | 主程序 |
| `网络哨兵.cmd` | Windows 无窗口启动器（自动查找 Python） |
| `config.example.json` | 配置模板 |
| `net_sentinel_config.json` | 运行时生成，首次启动后出现 |
| `net_sentinel_log.txt` | 运行时生成，日志 |

## 许可

MIT License，见 [LICENSE](LICENSE)。
