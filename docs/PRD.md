**Project Requirements Document (PRD)** **v1.5**

---

# Notes Sync (v1.5)

> **Project Status**: Notes Sync (v1.5)
> **Architecture**: Toggl-Master / Dual-Write / State-Driven / Service-Oriented
> **Last Updated**: 2026-12-01

## 1. 项目概述 (Overview)

Antigravity Sync Engine 是一个高鲁棒性的个人数据同步引擎。它的核心使命是将 **Toggl Track** 中的客观时间数据，并行、无感地同步到 **Notion**（可视化看板）和 **Obsidian**（永久知识库）。

---

## 2. 系统架构 (Architecture)

### 2.1 核心流程 (Pipeline)

```mermaid
graph LR
    Toggl[Toggl Track API] -->|Fetch| Source[Source Layer]
    Source -->|Raw Data| Transformer[Transformer Layer]
    Transformer -->|Internal Model| Enricher[Enricher Layer]
    Enricher -->|Inject Steps| Model[Enriched Model]
    Model -->|Push| Notion[Notion Sink]
    Model -->|Write| Obsidian[Obsidian Sink]
```

### 2.2 模块设计

- **Source**: 负责从外部 API (Toggl) 拉取原始数据，处理分页与重试。
- **Transformer**: 将原始 JSON 转换为内部统一据模型 (Pydantic Models)。
- **Enricher**: 数据增强层，负责合并本地步数、计算睡眠状态等衍生数据。
- **Sink**: 输出层，适配不同平台的写入逻辑 (Notion API / Obsidian Markdown)。

## 3. 核心功能与数据模型

### 4.1 时间数据同步 (Core Sync)

脚本从 Sources 拉取数据后, 生成中间对象并分发.

#### 4.1.1 字段映射表 (Field Mapping)

FIELD_MAP 定义在
`src/notes_sync/infrastructure/sinks/notion/diary_trans.py`
`src/notes_sync/infrastructure/sinks/obsidian/diary_trans.py`

#### 4.1.2 智能作息分析 (Sleep & Wake Logic)

基于 Toggl 时间点自动推算, 拒绝主观判断.
`src/notes_sync/infrastructure/processors/sleep/enricher.py`

#### 4.1.3 Steps 数据单增, 不回撤

同一天的累计步数样本取最大值。目标端当前步数是保留旧值的依据。来源缺失或降低时不得回撤, 结构化字段与生成摘要使用同一最终值。同步、创建和历史维护入口均遵守。历史维护的 `--apply` 只确认执行。

#### 4.1.4 来源范围与完整性

`EARLIEST_SYNC_DATE` 由使用者确认, 约束 `run` 与 `create-diary` 允许同步/创建的最早业务日期。Toggl 通过 Track API v9 (`/api/v9/me/time_entries`) 按同步窗口加 2 天跨日缓冲单次读取近期条目 (官方仅支持近约 3 个月范围); 读取失败或条目畸形时拒绝替换已有日记。仅将完成条目纳入统计, 运行中的计时在完成后的下一轮同步。

日记身份是目标端和业务日期。创建只补缺失, `run` 与 `create-diary` 均受最早同步日期限制, 同步窗口外日期不得写入。错误或未解析身份不能当作“日记不存在”。重叠的应用同步不得用较早读取的快照回撤较新的同步结果。

### 4.2 文档模板

- Notion: `docs/references/eg_notion.md`
- Obsidian: `docs/references/eg_obsidian.md`

### 4.3 Mock 数据源

- Toggl: `src/notes_sync/infrastructure/toggl/mock_source.py`

## 5. 🛡️ 功能特性

### 归档保护 (Archive Protection)

本应用在提交前确认 Notion 或 Obsidian 日记为 `status: archived` 时跳过该日期。所有应用写入入口均受此保护, 调用方和历史脚本不得隐含解除归档。目标状态由使用者确认, 来源默认值不得重开归档。外部用户或编辑器在检查与提交之间的并发操作不具备跨客户端原子保证, 具体能力及使用边界见[当前架构](ARCHITECTURE.md#不变量的责任与边界)。
