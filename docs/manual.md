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
make restart-schedules  # Deploy, reload, and run both schedules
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

`EARLIEST_SYNC_DATE` 是已确认的 Toggl 来源历史起点及最早同步日期。Reports API 每次最多一年, 本应用按日期窗和游标读取, 单轮最多 20 页, 用服务端 HTTP Date 水位核查扫描变更; 过大历史或扫描期间变更会明确失败, 保留目标。历史起点前不应存在延伸到此后的记录。若需要更早历史, 先确认并调整该配置, 再进行隔离验证。

`DRY_RUN=true` 预览两条 CLI 命令, 允许查询和运行日志, 不写目标或业务缓存。两个补步脚本默认预览, `--apply` 也不解除归档和步数保护。

状态锁默认位于 macOS `~/Library/Application Support/notes-sync/locks/` (Linux 使用用户 state 目录), 与 TMPDIR 无关。若显式设置 `NOTES_SYNC_LOCK_DIR`, 所有入口须使用相同路径。

Notion 未知写入结果的标记不能按等待时间自动清除, 见[处置手册](RUNBOOK-notion-unknown-write.md)。本地日记为符号链接时拒绝替换, 需明确配置实际 Vault 路径。只有 frontmatter 的既有文件按防损策略保持原样。

`make restart-schedules` 先准备两份定义并备份, 失败恢复磁盘保存的定义及 loaded/unloaded 状态。原内存任务若与磁盘文件不同, 无法据此保证原运行参数完全恢复。失败信息会给出备份目录; 回滚失败时保留现场。重载触发的 RunAtLoad 业务结果独立于调度注册, 不能靠回滚 plist 撤销。

历史补步只修正可识别的生成数值行; Notion 的带格式/链接/mention 摘要保持原样, 不通过扁平化改写手工富文本。
