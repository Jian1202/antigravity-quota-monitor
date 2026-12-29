<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Quota Monitor Logo" />
</p>

<h1 align="center">antigravity-quota-monitor</h1>

<p align="center">
  调用官方 <code>agy usage --json</code> 并集成到 Antigravity 生命周期 Hook，让智能体自己监控 <strong>5 小时</strong>与<strong>周限额</strong>并自动预警/停止。
</p>

<p align="center">
  <a href="https://github.com/Jian1202/antigravity-quota-monitor/actions/workflows/ci.yml"><img src="https://github.com/Jian1202/antigravity-quota-monitor/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB.svg" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/dependencies-zero-22C55E.svg" alt="Zero Dependencies" />
</p>

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

---

## 背景

Antigravity 默认没有供智能体直接读取的内置工具或本地 JSON 额度文件，因此智能体无法自己查看剩余的 5 小时/周限额。本插件通过官方 `agy usage --json` CLI 命令拉取额度数据并落盘为本地 JSON，再通过生命周期 Hook 注入给智能体，实现自主监控与停止控制。

## 主要功能

- 通过官方 `agy usage --json` 拉取 5 小时与周限额（自动剥离冲突环境变量、零 token 消耗），并记录本地缓存与消耗速率历史（`data/cache.json`、`data/history.jsonl`）。
- 按当前模型自动匹配对应额度分组，同时取 5 小时与周限额中更严格的一方，并跳过 `disabled` 桶。
- 集成 `SessionStart` 与 `PreInvocation` Hook，提供三档自动控制：**WARN**（预警提醒）、**SOFT_STOP**（软停止）和 **HARD_STOP**（硬停止，消息含 `[override-quota]` 可单次放行）。
- 在 `SOFT_STOP` 时计算 `resume_wait_seconds`（重置倒计时 + 可配置缓冲秒数），配合原生 `schedule` 工具实现恢复后自动续跑。
- 零第三方依赖（Python 3.10+ 标准库），支持 Windows / macOS / Linux，未安装 `agy` 时自动 fail-open 放行。

## 工作原理

```mermaid
flowchart LR
    A["agy usage --json"] --> B["本地 JSON 缓存与历史<br/>(data/*.json, *.jsonl)"]
    B --> C["按当前模型匹配分组<br/>取 5h / weekly 较严者"]
    C --> D["SessionStart / PreInvocation<br/>生命周期 Hook"]
    D --> E["OK / WARN / SOFT_STOP / HARD_STOP"]
```

| 状态 | 默认 `5h` | 默认 `weekly` | 退出码 | Hook 行为 |
| :--- | :---: | :---: | :---: | :--- |
| `OK` | `> 25%` | `> 20%` | `0` | `PreInvocation` 静默；`SessionStart` 简短报告 |
| `WARN` | `<= 25%` | `<= 20%` | `10` | 防抖提醒智能体精简操作 |
| `SOFT_STOP` | `<= 10%` | `<= 5%` | `20` | 要求智能体总结进度并立即停止 |
| `HARD_STOP` | `<= 3%` | `<= 2%` | `30` | 直接终止本轮，含 `[override-quota]` 可单次放行 |

> `SOFT_STOP` 会输出 `resume_wait_seconds`（重置倒计时 + `resumeBufferSeconds`），配合 Antigravity 原生 `schedule` 工具即可在额度恢复后自动续跑（需开启 App Settings 中的 **Keep computer awake** 与 **Run in background**）。

## 快速启动

### 1. 安装并登录 `agy`

**Windows PowerShell：**
```powershell
irm https://antigravity.google/cli/install.ps1 | iex
# 重开 PowerShell 后执行：
agy login
```

**macOS / Linux：**
```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash
agy login
```

### 2. 安装插件

**Windows PowerShell：**
```powershell
git clone https://github.com/Jian1202/antigravity-quota-monitor.git
cd antigravity-quota-monitor
.\install.ps1
```

**macOS / Linux：**
```bash
git clone https://github.com/Jian1202/antigravity-quota-monitor.git
cd antigravity-quota-monitor
chmod +x install.sh && ./install.sh
```

脚本会将插件安装到 `~/.gemini/config/plugins/quota-monitor/`（Windows 为 `%USERPROFILE%\.gemini\config\plugins\quota-monitor\`），升级时保留已有 `data/` 目录，并自动执行 `doctor` 自检。

## 常用命令与配置

将 `<script>` 替换为 `$env:USERPROFILE\.gemini\config\plugins\quota-monitor\scripts\quota_monitor.py`（macOS/Linux 为 `~/.gemini/config/plugins/quota-monitor/scripts/quota_monitor.py`）：

```bash
python -X utf8 <script> check --refresh                                 # 实时查询全部分组
python -X utf8 <script> check --model "Orchestrator (Neon)"             # 按模型自动匹配分组
python -X utf8 <script> history --limit 20 --hours 24                   # 查看历史与消耗速率
python -X utf8 <script> doctor                                          # 诊断环境与 agy CLI
python -X utf8 <script> config --show                                   # 查看配置
python -X utf8 <script> config --set 5h.warn=30 5h.soft_stop=15 5h.hard_stop=5 weekly.warn=25 weekly.soft_stop=10 weekly.hard_stop=3
python -X utf8 <script> config --set hardStopEnabled=false              # 将硬停止降级为软停止
python -X utf8 <script> config --set resumeBufferSeconds=120            # 恢复等待缓冲秒数
python -X utf8 scripts/quota_monitor.py check --mock-file examples/mock_usage.json  # 离线示例体验
```

## 许可证

[MIT](LICENSE)
