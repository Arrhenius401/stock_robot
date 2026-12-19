# AGENTS.md

## 项目事实

Stock Robot：AI 股票研报助手；确定性代码采集数据、计算指标，LLM 负责自然语言解读。
架构：CLI → 数据层 → 分析层 → LLM → 报告构建 → 输出，各层通过抽象基类解耦。
Python 3.11+，Pydantic v2、AkShare、pandas、SQLite、Jinja2、OpenAI/Anthropic SDK。

- 注释、文档和提交信息使用中文；提交格式如 `fix(某功能模块): 修复过期判断`。
- 安装、运行和验证使用同一个项目环境。跨平台命令和开发工具见[开发与维护](docs/开发与维护.md)。
- 业务核心不含 chromadb、sentence-transformers。依赖变化须重新导出 core/rag 锁定清单并验证。

## 定位代码

修改前先定位项目入口、相关调用方和已有验证，确认哪些行为需要保留。

## 核心流程与底线

- 新功能、业务变化、跨模块重构和明显 UI 改动先确认方案。UI 改动还需确认预览，详见[实施与审查约定](docs/references/workflow.md)。
- 使用已有项目文档记录实施中的修复、阶段和验收。独立小修复可以在改动说明中记录。
- 设计、个人草稿、实施记录和预览分别放在 `docs/development/` 下的 `specs/`、`drafts/`、`plans/` 和 `previews/`，由 Git 忽略。阶段记录归入同一项目。投资研究结论保存在 `docs/research/`，关键复核脚本放在 `scripts/research/`，逐笔数据和临时实验留在 `tmp/`。
- 检查范围随改动和风险确定，优先复用已有测试。先读取下表中适用的项目细则。
- 推送、合并、发布及改写已有提交前，确认具备相应权限。
- 在改动说明中记录关键决定和验证结果。

## 按任务必读

以下是项目约束的维护来源。开始相关操作前读取对应文件；一项任务命中多行时都要读取，不能只读其中一份。

| 任务 | 必须读取 |
|---|---|
| 投资研究、量化验证、选股策略、估值模型或深度分析 | 先读[投资研究总览](docs/research/README.md)和相关专题。开始前说明已有结论、失败尝试及本轮增量。结束时按[维护约定](docs/research/README.md#维护约定)更新受影响的专题和总览。 |
| 新增或更换数据源（含备源） | [数据源接入规范](docs/开发与维护.md#接入新的数据源)。涉及下载文件时，同时读取 [采集原件规则](docs/references/python.md#采集原件) |
| 修改 Python 源码或测试 | [Python 编码约定](docs/references/python.md) |
| 运行检查/测试、修改测试资源、依赖/配置变化或提交 | [验证与提交检查](docs/references/verification.md) |
| 新功能、业务变化、跨模块/高风险改动、复杂任务实施或安排审查 | [实施与审查约定](docs/references/workflow.md) |
| 前端、页面布局、会话、SSE 或历史消息解析 | [Web 与会话验收](docs/references/web.md) |
| 配置雷达、回测曲线或相关详情页 | [配置雷达与图表约定](docs/references/radar.md)；涉及前端时还读 Web 约定 |

## 验证入口

- 日常按改动范围验证，合并或发布前执行全量检查。命令和报告范围见[验证与提交检查](docs/references/verification.md)。
- Ruff 和 Pyright 配置在 `pyproject.toml`。
- 前端、会话和 SSE 改动需要在真实服务中完成一次浏览器交互，见[Web 与会话验收](docs/references/web.md)。

## 维护规则

可自动检查的规则优先写进配置或脚本。每条详细约定保留一个维护来源，本页保留项目要求和查阅入口。
