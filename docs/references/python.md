# Python 编码约定

由根目录 `AGENTS.md` 按任务触发读取；适用内容具有同等约束力，不需在每次任务中加载其他主题。

## 检查工具

- **Ruff**：项目级配置在 `pyproject.toml` 的 `[tool.ruff]`，规则集与扩展默认一致，勿在 `lint.select` 中随意添加规则组（会引入大量新告警）
- **Pyright**：项目级配置在 `pyproject.toml` 的 `[tool.pyright]`，通过命令行运行项目环境中的 `pyright`。
- **pytest**：必须用 `.venv/Scripts/python -m pytest` 运行

## 编码规范

### 异常处理

- 禁止裸 `except Exception`，以下两类隔离边界除外，且必须记录日志并加 `# noqa: BLE001` 注明理由：
  1. 第三方 SDK/网络边界（akshare、requests、LLM SDK、chromadb、子进程）——异常类型不可预测，兜底降级
  2. 管道/工具执行隔离——单个数据源、分析模块、目标失败不影响整体
- `src/stock_robot/data/providers/akshare.py` 整文件为数据源适配层，通过 `[tool.ruff.lint.per-file-ignores]` 豁免 BLE001
- `try/except ... pass` 禁止静默吞异常（S110）：pass 前加 `logger.debug` 说明降级原因
- 解析类异常（日期、数字转换）收窄为具体类型（`ValueError`/`TypeError`/`KeyError`）
- raise 必须抛具体异常实例（TRY002），禁止 `raise "字符串"`

### 日期时间（DTZ 系列）

- 禁止 naive datetime：`date.today()` → `datetime.now().astimezone().date()`；`datetime.now()` → `datetime.now().astimezone()`；`strptime(...)` 后接 `.astimezone()`

### 类属性

- 可变类属性（RUF012）默认禁止；**工具定义类**的 `name`/`description`/`parameters`/`tags`/`source` 为类级常量元数据（只读约定），与 `tests/**` 一起通过 per-file-ignores 豁免
- 协议（Protocol）成员声明为**普通属性**，不要用 ClassVar——动态工具（实例属性实现，如测试 FakeTool）无法满足 ClassVar 协议成员的结构匹配

### 类型标注

- 动态配置/第三方数据返回值诚实标注 `Any`：`Config.get()` 返回 `Any`；akshare/chromadb 等无类型标注 SDK 的返回值显式 `df: Any = ak.xxx()`
- akshare 版本间接口漂移：可选接口用 `getattr(ak, "接口名")(...)` 包裹在 `except AttributeError` 回退中
- 枚举字符串字段（`AnalysisResult.dimension`、`AnalysisTarget.index_style` 等 Literal 类型）构造时用 Literal 标注或 `cast(...)`，禁止裸 str
- 闭包捕获的变量不做流收窄：在闭包内复制到局部变量再判空
- `subprocess.Popen.stdin/stdout` 类型为 `IO | None`，使用前显式判空
- Pydantic 模型私有扩展字段用 `PrivateAttr` 声明（如 `IndustryData._target_mcap`）
- 字段名遮蔽类型名时（如 `date: date`），后续同名字段用字符串标注 `"date | None"`
- 测试假实现（FakeEmbeddingProvider 等）应名义继承被替换的基类，避免结构匹配失败

### 采集原件

- 声明下载文件的覆盖范围、主键、字段、单位和校验方式。默认在内存解析。需要文件路径时，用共用组件创建本次任务独占的临时文件。
- 将观测值、来源、日期、获取时间、摘要、解析版本和处理数量与批次凭据一同提交。校验并提交成功后，清理该任务独占且无其他消费者的原件。失败时保留上次有效数据和失败原因。无法解析的完整诊断副本按来源和错误去重，最多保留 7 天，总量上限为 200 MiB。
- 接入文件来源时，可复用 [`ingest_source_file()`](../../src/stock_robot/data/storage/source_files.py)。解析函数接收原始内容和摘要。入库函数提交数据与凭据后返回凭据。清理由共用入口执行。恢复时从原数据库读取已提交的凭据，再调用 `cleanup_source_file()`。
- 原有读取入口消费 JSON 快照时，把解析结果和来源凭据写入同一份快照，再用 [`publish_source_json()`](../../src/stock_robot/data/storage/source_files.py) 原子替换。读取时校验快照内容，旧格式可按原规则读取。
- 清理存量前先核对入库凭据、文件摘要和原件消费者。仍需逐字节核验的原件按摘要去重归档，并保留业务引用。用户提供的文件、报告和测试样本由各自的流程管理。

### 其他约定

- 导入按 ruff 规则排序（I001），未使用导入/变量直接删除或改 `_`（F401/F841/RUF059）
- 嵌套 if 能合并就合并（SIM102）；遍历只取值的字典用 `.values()`（PERF102）
- 类级常量列表/字典用 ClassVar 标注
