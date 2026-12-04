# Antigravity Sync Engine Manual

> Synchronize Toggl time records to Notion and Obsidian.

## 1. 🚀 Quick Start

The project uses `Makefile` as the unified interface.

### Standard Commands

```bash
# 1. Install Dependencies
make install

# 2. Run Sync (One-off)
# Requires a configuration file (defaults to params/default.json)
make run

# Or specify a custom config
make run config=params/custom.json
```

### Scheduling

Hourly sync and daily diary creation run as independent schedules.

```bash
make restart-schedules  # Validate and reload both schedules
```

Edit `deploy/macos/com.notes-sync.create-diary.plist` to change the daily
`Hour` and `Minute`, then run `make restart-schedules`. Hourly sync uses only
`Minute = 0`, so it runs at the start of every hour.

---

## 2. ⚙️ Configuration

The configuration is split into **Secrets** (Environment) and **Logic** (JSON).

### 2.1 Secrets (.env)

Create a `.env` file for sensitive credentials:

```bash
cp .env.example .env
```

### 2.2 Logic Parameters (JSON)

Create JSON files in `params/` to control runtime behavior.

### 2.3 参数优先级

1. json
2. .env
3. settings.py 默认值

**1. Copy Examples**

Copy the examples to create your active configuration files:

```bash
cp params/examples/default.json params/default.json
```

**2. Customize**

**One-off Sync (`params/default.json`)**:

## 3. 📂 Project Structure

- `src/`: Source code
- `params/`: Configuration files
- `docs/`: Documentation (PRD, Architecture)
- `~/Library/Logs/notes-sync/`: Runtime logs
- `$WORKSPACE_RUNTIME_DIR/20_Logs/notes-sync`: Optional Workspace symlink to the log directory

# Official Free Plan Limit

https://developers.notion.com/reference/request-limits
NOTION_PAYLOAD_LIMIT = 500000
NOTION_URL_LIMIT = 2000

https://community.toggl.com/t/api-rate-limit-reset/2310
TOGGL_RATE_LIMIT_PER_HOUR = 30


## 数据保护与恢复

`EARLIEST_SYNC_DATE` 约束 `run` 和 `create-diary` 的最早写入日期。Toggl 日常同步使用 Track API v9 (`/api/v9/me/time_entries`) 按窗口加 2 天跨日缓冲单次读取, 读取限制和失败行为见[当前架构](ARCHITECTURE.md#当前同步流程)。

`DRY_RUN=true` 预览两条 CLI 命令, 允许查询和运行日志, 不写目标或业务缓存。两个补步脚本默认预览, `--apply` 也不解除归档和步数保护。

状态锁默认位于 macOS `~/Library/Application Support/notes-sync/locks/` (Linux 使用用户 state 目录), 与 TMPDIR 无关。若显式设置 `NOTES_SYNC_LOCK_DIR`, 所有入口须使用相同路径。

Notion 未知写入结果的标记不能按等待时间自动清除, 见[处置手册](RUNBOOK-notion-unknown-write.md)。本地日记为符号链接时拒绝替换, 需明确配置实际 Vault 路径。只有 frontmatter 的既有文件按防损策略保持原样。

`make restart-schedules` 先用两份模板的解释器、工作目录和环境检查配置及本地日志路径, 再备份并重载。配置请放在 JSON、项目 `.env` 或 plist 的 `EnvironmentVariables`。加载失败时恢复磁盘定义及 loaded/unloaded 状态, 并给出备份目录。原任务的内存参数可能与磁盘定义不同, 已触发的业务写入也需要单独核对。注册完成后在 `hourly.log` 和 `create-diary.log` 核对 RunAtLoad 任务结果。

实时同步与历史补步都可以读取 Shortcut 逐次追加的累计步数, 同日取最大值。历史补步只修正可识别的生成数值行, 并保留 Notion 带格式、链接或 mention 的摘要。
