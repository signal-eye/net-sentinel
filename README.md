# 网络哨兵 · NetSentinel

一个常驻 Windows 系统托盘的小工具，帮你实时盯着当前网络**能不能用 Gemini / 反重力（Antigravity）/ Muse**，断了立刻提醒，不用再靠"跑着跑着突然报错"来发现问题。

> 这是一件为解决自己痛点而做的小工具：只检测网络层的通断与地区可用性，专注"网络这条路通不通"这一件事。它不检测账号登录态、客户端进程是否运行等应用层状态。

## 特性

- **零第三方依赖**：纯 Python 标准库实现，克隆或下载解压后无需 `pip install`
- **原生系统托盘**：`ctypes` 直接调用 Win32 API，内存中生成抗锯齿圆点图标，高分屏清晰不发虚，支持 Explorer 重启自动恢复图标
- **并发探测 + 智能防抖**：多端点并发请求，耗时约等于单次超时；首次失败后 3 秒自动快速复测一次，过滤偶发单包抖动误报
- **精准地区与劫持识别**：支持识别 Google `.hk`/`.cn` 跳转、Gemini 地区不支持页（`/faq`）、代理本地 `502/504/403` 及校园网/酒店认证页异常跳转
- **细粒度断线 / 恢复提醒**：按每个服务独立追踪状态，托盘四色区分 + 气泡通知 + 提示音（可静音）
- **开箱即用菜单**：托盘右键一键打开配置、查看日志、热重载配置（无需重启）、切换开机自启动
- **单实例保护 & 自动轮转日志**：重复启动有友好提示；日志单文件上限 1MB 自动轮转，常驻不占磁盘

## 快速开始

### 环境要求

- Windows 10 / 11（托盘功能依赖 Win32 API）
- Python 3（若发布页已提供打包好的 `NetSentinel.exe`，则无需安装 Python）

### 启动

双击仓库里的 `网络哨兵.cmd` 即可。启动器会真实校验 Python 3 可用性（自动避开 Windows 应用商店的假 `python.exe` 占位符，未勾选 PATH 时也会自动扫描默认安装目录）。

- 启动后无黑窗口，圆点图标出现在屏幕右下角系统托盘（若被折叠，点 `^` 展开）。
- 想退出：右键托盘图标 → **退出**。

命令行启动与测试：

```bat
python net_sentinel.py                :: 启动系统托盘常驻
python net_sentinel.py --test         :: 命令行跑一次检测并打印结果与延迟，不启动托盘
python net_sentinel.py --test --json  :: 以 JSON 格式输出单次检测结果
python net_sentinel.py --help         :: 查看命令行参数说明
```

## 怎么看状态

托盘小圆点的颜色代表当前综合结论（后台定时轮询静默完成，不会周期性闪烁打扰视线）：

| 颜色 | 含义 |
|---|---|
| 🟢 绿色 | 所有启用的服务全部正常 |
| 🟡 黄色 | 部分服务异常（例如 Muse 断了，但 Gemini 正常） |
| 🔴 红色 | 所有启用的服务全部不可用 |
| ⚪ 灰色 | 首次启动初始化中，或手动点击了"立即检测" |

鼠标悬停会显示每个服务的实时延迟或具体失败原因：

```text
网络哨兵 · 部分异常 (16:35:20)
地区: 正常 (145ms)
Gemini: 正常 (310ms)
反重力: 断 (地区不支持)
Muse: 正常 (420ms)
```

### 托盘交互

- **左键双击图标**：立即触发一次检测
- **右键菜单**：
  - **立即检测**：刚换完节点想立刻验证时点它
  - **打开配置文件**：直接用系统默认编辑器打开 `net_sentinel_config.json`
  - **查看运行日志**：直接打开 `net_sentinel_log.txt`
  - **重新加载配置**：改完配置文件点一下立即生效，无需退出重开
  - **静音提醒**：切换声音开关（打勾=静音），自动保存
  - **开机自启动**：一键开关当前用户的 Windows 登录自启
  - **退出**：清理托盘图标并彻底退出后台进程

## 检测内容

默认每 45 秒并发检测一次：

| 项目 | 默认检测端点 | 判定方式 |
|---|---|---|
| 地区 | `www.google.com` + Gemini 地区校验 | 检查 3xx `Location` 头与正文是否跳 `.hk`/`.cn`，以及 Gemini 是否被重定向至地区不支持说明页（`/faq`） |
| Gemini | `gemini.google.com/app` | HTTP 200、未被踢至 `/faq` 地区受限页，且页面内容正常 |
| 反重力 | `generativelanguage.googleapis.com` | 验证 Google API 边缘真实响应（排除本地代理 `502/503/504`、`403` 及地区受限） |
| Muse | `muse.ai` | HTTP 2xx/3xx 且未发生跨域劫持跳转 |

> 说明：若你的代理使用精准分流规则（例如只代理了 `gemini.google.com` 而未代理 `www.google.com`），`www.google.com` 超时只会让"地区"项本身报不可达，不会连坐误判已经连通的 Gemini 和反重力（此时可在配置中将 `"地区"` 设为 `false`）。

## 配置

首次运行会自动生成 `net_sentinel_config.json`（优先生成在脚本同目录；若放在 `Program Files` 等只读目录则自动保存在 `%APPDATA%\NetSentinel`），可参考 `config.example.json`：

```json
{
  "interval_sec": 45,
  "timeout_sec": 15,
  "fail_threshold": 2,
  "mute": false,
  "proxy": "",
  "checks": {
    "Gemini": true,
    "反重力": true,
    "Muse": true,
    "地区": true
  }
}
```

- `interval_sec`：检测间隔（秒，范围 `10`~`3600`），默认 `45`
- `timeout_sec`：单次请求超时（秒，范围 `3`~`60`），默认 `15`
- `fail_threshold`：连续失败多少次才触发断线弹窗（默认 `2`；首次失败后 3 秒会自动快速复测一次，兼顾灵敏度与防抖；设为 `1` 则单次失败立即告警）
- `mute`：`true` = 关闭提示音
- `proxy`：可选代理地址。留空 `""` 跟随 Windows 系统代理；若使用仅端口代理可填如 `"http://127.0.0.1:7890"`；填 `"direct"` 则强制直连
- `checks`：不想监控某一项就改成 `false`
- `endpoints`（可选高级项）：可自定义覆盖或新增任意 `https://` 检测目标，例如：
  ```json
  "endpoints": {
    "Claude": "https://claude.ai/"
  }
  ```

改完配置后，右键托盘图标点 **「重新加载配置」** 即可立即生效。

## 日志

检测记录写入 `net_sentinel_log.txt`（超过 1MB 自动轮转保留最近备份）：

```text
[2026-12-17 16:35:20] START 网络哨兵已启动，间隔=45s 阈值=2 静音=False 数据目录=...
[2026-12-17 16:35:21] CHECK OK | 地区:OK(正常 (145ms))  Gemini:OK(HTTP 200 (310ms))  反重力:OK(HTTP 404 (190ms))  Muse:OK(HTTP 200 (420ms))
[2026-12-17 16:40:11] EVENT DOWN | Gemini(地区不支持), 反重力(地区不支持)
[2026-12-17 16:42:00] EVENT RECOVERED | Gemini, 反重力
[2026-12-17 18:00:05] STOP 网络哨兵已退出
```

## 文件结构

| 文件 | 说明 |
|---|---|
| `net_sentinel.py` | 主程序（探测引擎 + Win32 原生托盘 + CLI） |
| `网络哨兵.cmd` | Windows 无窗口启动器（智能校验并查找 Python 3） |
| `config.example.json` | 配置文件模板 |
| `.gitattributes` | 保证 Windows 批处理脚本下载后保持 `CRLF` 换行 |
| `新手使用指南.md` | 面向零基础用户的图文流程指南 |
| `net_sentinel_config.json` | 运行时自动生成的本地配置 |
| `net_sentinel_log.txt` | 运行时自动轮转日志 |

## 许可

MIT License，见 [LICENSE](LICENSE)。
