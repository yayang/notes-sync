# Notes Sync 架构

## 当前同步流程

有效配置在 CLI 合并一次, 随 main/Builder 传到来源、加工器和目标端, 优先级为 JSON > 环境变量/.env > 默认值。`run` 同步窗口内日记, `create-diary` 只创建缺失日记, 两个历史补步入口遵守同一写入契约。

1. **按窗口读取来源。** `EARLIEST_SYNC_DATE` 约束允许同步与创建的最早业务日期。Toggl 通过 Track API v9 (`GET /api/v9/me/time_entries`) 单次读取同步窗口前推 2 天跨日缓冲内的条目, 仅保留与 `[context_start, end]` 相交的已完成记录。读取失败、响应畸形、残缺条目或项目/客户分类无法解析时拒绝覆盖。项目与客户元数据按账号凭据指纹本地原子缓存 24 小时, 遇到未缓存的项目或客户时按需刷新。
2. **统一时间区间。** 只统计已完成条目。无 stop 的正时长记录推导结束点, 明确运行中的条目等待完成后同步。按本地日界拆分并去除零长切片。睡眠取前一日作上下文, 优先使用显式起床动作, 其次使用当日有效睡眠结束点。空白时间按区间并集统计。
3. **限定写入范围。** 上下文可超出目标窗口, 最终日记集合只允许 `[start,end]`, 且不得早于最早同步日期。上下文读取失败有明确错误状态, 本地单日坏文件只阻止该日, 其他日期继续, 末尾汇总失败并非零退出。
4. **在目标端提交保护。** Guard 是提前跳过优化。两端 Sink 在按业务日期取得本应用跨进程锁后重读当前状态, 再决定最终动作; 历史脚本复用 Sink。归档不改、步数不回退、CREATE 已存在则跳过、UPDATE 缺失则报告失败。更新不以来源的 `current` 覆写目标状态, 步数摘要使用最终接受值。
5. **可观察地保存结果。** Obsidian 用独立标记限定生成区。旧笔记迁移时保留手工区块、格式不完整的统计行及归属不明的时间条目续文。迁移只在来源能够证实分隔线属于旧计时描述时越过分隔线。可能重复且无法确认归属时, 保留原文件并报告该日迁移失败。列表移出生成区后仍保持其 Markdown 层级。写入用同目录暂存、fsync 和原子替换, 创建以 no-clobber 发布。Notion 以 Date 为身份, 支持原生 Status 和 Select, 可通过 `NOTION_DATA_SOURCE_ID` 指定日记所属数据源。任何分页报告结果不完整时, 中止该目标的写入。写入结果未知时持久保留待核对记录。

### 不变量的责任与边界

- **归档、步数及缺失创建:** [PRD](PRD.md) 是业务契约正文, `core/write_policy.py` 是共同判定, 两个 Sink 是各自提交责任方。手动同步、调度、创建、重试和历史补写都不能隐含解除保护。
- **预览:** `DRY_RUN=true` 不修改 Vault、Notion 或 Toggl 业务缓存。可读取服务并写运行日志/协调锁; Notion 查询本身使用 POST, 不属于页面写入。历史脚本默认预览, `--apply` 仍不允许降步数或改归档。
- **本地协调:** 同一用户默认使用稳定的平台用户目录 `notes-sync/locks`。显式配置 `NOTES_SYNC_LOCK_DIR` 时, 同一部署的入口须共用该目录。写入型 `run` 先固定同步窗口, 再按 Notion 数据库及窗口覆盖的实际 Obsidian 月份目录取得同步锁。路径别名解析到同一月份目录时共用锁, 持有至本轮提交结束。各 Sink 另按目标+日期协调最终写入。单把锁最多等待 30 秒, 锁文件保留 inode。
- **外部并发:** 锁只协调本应用使用同一状态目录的进程。Notion API 没有本应用可用的条件写入/CAS, 无法原子阻止外部用户在重查与 PATCH 间修改。Obsidian 提交前核对原字节, 但非协作编辑与替换间仍有 TOCTOU。需独占的维护阶段应暂停会干扰目标的外部编辑; 不将这些检查宣传为跨客户端事务。
- **未知结果:** pending 记录保存在稳定用户目录, 内容限于目标标识、请求追踪资料、字段和值摘要, 以及核对得到的页面版本和步数下界。恢复见 [Notion 未知结果处置](RUNBOOK-notion-unknown-write.md)。

### 验收入口

`make check` 同时检查类型和测试。CLI 回归使用真实 Builder、加工、Guard、Transformer、Sink, 仅替换 HTTP 传输和 Vault 路径; 历史脚本从 main/--apply 验证。验收覆盖归档、步数、重复创建、跨日/时区、截断/变更、配置优先级、预览、错误隔离和文件提交失败。测试使用合成配置, 不依赖操作者 .env 或真实凭据。

## 为什么调整写入和重试

2026-11-15，Notion 拒绝了一条超过 2000 字符的 `Time Entries` 富文本。同步流程虽然继续写其他日期和 Obsidian，但最终以非零状态退出。旧 LaunchAgent 对失败进程约每分钟重启一次，每次重新向 Toggl 取数，最终触发 402 限流。旧 Toggl 适配器把 402 转成空列表，导致 11 月 14–16 日两端的时间条目和相关统计被空数据覆盖。11 月 13 日的日记已归档，未被更新。

取数失败会中止写入，写入前也会检查空记录。小时调度模板移除了失败即重启的设置，保留加载时和整点执行。模板变更在重新加载后生效。[写入 Guard](../src/notes_sync/core/guard.py) · [调度模板](../deploy/macos/com.notes-sync.hourly.plist)

## 局部重试规则

流程按 **目标端 × 日期** 处理失败。适配器只有在能确认写入未生效、且适合短暂等待后重发时，才抛出 `RetryableSinkError`。服务特有的限制留在各自的适配器里。[重试契约](../src/notes_sync/core/protocols.py) · [同步流程](../src/notes_sync/core/diary_workflow.py)

| 失败类型 | 处理方式 | 原因 |
|---|---|---|
| 可安全重发的写入失败 | 等待 5 秒，重读失败项的目标状态，再用本轮已有的日记数据决策和写入，最多一次。 | 避免重抓 Toggl、重算统计或重写成功项，并尊重等待期间的创建和归档。 |
| 校验失败或写入结果不明 | 记录目标端、日期和原因，继续处理其他项。 | 重发不能修正无效数据，也可能重复执行已生效的写入。 |
| 来源取数失败 | 读取层仍按现有设置重试。读失败传到流程时，整轮写入中止。 | 获取失败与有效的空记录有不同含义。 |

Notion 适配器在发送前对富文本无损分片，单段最多 2000 字符，每个字段最多 100 段。收到 429 后，等待期间暂停该端后续写入，其他目标端照常处理。[Notion 请求限制](https://developers.notion.com/reference/request-limits) · [Notion 写入](../src/notes_sync/infrastructure/sink/notion/sink.py)

普通可安全重试状态只在本轮有效; 结果未知的 Notion 写入另持久化待核对标记, 跨运行阻止同日后续写入。不能把普通读取重试等同于重放未知结果的写入。[流程回归测试](../tests/notes_sync/core/test_diary_workflow.py) · [读取重试](../src/notes_sync/core/decorators.py)

## 历史设计草案

以下保留早期接口、状态归约方案与统计计算笔记。当前同步执行顺序和错误处理以上文为准。

## 系统架构

### 数据层 Data Model

```python
class BaseNote(ABC):
    remote_id: Optional[str]
    source: str                    # optional
    content: str                   # optional
    tags: list[str]                # optional
    created_at: datetime           # optional
    updated_at: datetime           # optional
```

### 接口层 Contract

#### Source 接口

```python
class BaseSource(ABC):
    @abstractmethod
    def fetch_raw_data(self, url: str, start_date: datetime, end_date: datetime, timezone: timezone = local_tz, tokens: str = None) -> Any:
        """负责 I/O: 从 API 或文件读取原始数据"""
        pass
```

#### Source_Transformer 接口

```python
class BaseSourceTransformer(ABC):
    @abstractmethod
    def to_internal_model(self, raw_data: Any) -> list[BaseNote]:
        """负责解耦: 将原始 JSON 转为系统内部的 Note/Diary 对象"""
        pass
```

#### Sink_Transformer 接口

```python
class BaseSinkTransformer(ABC):
    @abstractmethod
    def to_sink_format(self, internal_model: list[BaseNote]) -> Any:
        """负责解耦: 将系统内部的 Note/Diary 对象转为目标端需要的格式(Markdown, JSON等)"""
        pass
```

#### Sink 接口

```python
class BaseSink(ABC, tokens: str = None):
    @abstractmethod
    def sink_data(self, formatted_data: Any):
        """负责 I/O: 将格式化后的数据保存到文件或调用API"""
        pass
```

### 数据流

Source -> Source_Transformer -> Sink_Transformer -> Sink

1. BaseSource 接口
   从不同数据源读取原始数据, 目前只支持 Toggl
   用户可以自己扩展到各种网络来源(API, MCP, SDK 等), 本地数据(文件,数据库等)

2. BaseSourceTransformer 前端接口
   将不同数据源原始数据转为系统内部的具体对象(如 Note)

3. BaseSinkTransformer 后端接口
   将 Note 和 TimeEntry 数据转为不同数据源保存格式

4. BaseSink 接口
   将数据保存到不同数据源, 目前只支持 Obsidian, Notion
   用户可以自己扩展到各种网络来源(API, MCP, SDK 等), 本地数据(文件,数据库等)

#### 异常处理

1. 当 BaseSource / BaseSink 实现类 读取/写入数据失败时, 需要写 sync 日志
   1.1 网络原因, 需要重试 1 次
   1.2 其他原因, 不重试
   1.3 对应父类处理
   1.4 日志内容包括, 失败时间, 实现类的类型和接口, 具体参数, 错误原因
2. 当 BaseSourceTransformer / BaseSinkTransformer 实现类, 转换数据出现异常时, 需要写 sync 日志
   2.1 对应父类需要捕获异常
   2.2 日志内容包括, 失败时间, 实现类的类型和接口, 具体参数(含输入数据), 错误原因

### 具体类

```python
class Diary:
    date: datetime
    time_entries: list[TimeEntry]
    report: DiaryReport
```

```python
class DiaryReport:
    # Summary data
    summary: str
    steps: int
    sleep: SleepReport
    weather: WeatherReport
    # ... other derived stats
```

```python
class DiarySyncContext:
    """Represents remote state for synchronization"""
    remote_id: Optional[str]
    status: Optional[str]
    steps: Optional[int]
    # ...
```

```python
class TimeEntry(BaseNote):
    start: datetime
    end: datetime
    duration: int     # optional
    category: str     # optional
    sub_category: str     # optional
```
