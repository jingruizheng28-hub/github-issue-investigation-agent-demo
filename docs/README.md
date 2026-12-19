# 阅读入口

[交付首页](../README.md) · [结构与调用关系](ARCHITECTURE.md) · [297 个文件索引](FILES.md) · [运行双案](REPRODUCE.md)

在 VS Code 打开 [全仓工作区](../Issue-Agent.code-workspace) 看 14 个功能分组，或打开 [双案工作区](../CSV-Pagination.code-workspace) 看共用驱动与两案分别使用的源码和评分。运行命令时从包含 src 的交付根目录开始。

| 需要了解 | 最短阅读顺序 |
| --- | --- |
| 总体架构 | [调查入口](../src/agent/investigation.py#L79) → [主循环](../src/agent/loop.py#L328) → [报告](../src/agent/report.py#L278) |
| 两案从哪里进入主库 | [案例选择](../src/demos/controlled_cases/driver/run.py#L15) → [模型与环境](../src/demos/controlled_cases/driver/session.py#L567) → [调用主库](../src/demos/controlled_cases/driver/session.py#L599) |
| 验收证据 | [测试记录](../BUILDING_BLOCKS_TESTED.md) → [两案摘要](../evidence/verified-runs.json) → [经验与建议](../WHAT_WE_LEARNED.md) |

## 源码根目录的 10 个原始文件

以下文件属于受校验的源码快照。查阅本次双案的结果和启动步骤，请使用上面的交付入口。

| 想了解什么 | 文件 |
| --- | --- |
| 项目、启动与限制 | [README.md](../src/README.md) |
| 安装依赖 | [requirements.txt](../src/requirements.txt) |
| 提交时忽略的本地文件 | [.gitignore](../src/.gitignore) |
| 调查流程与停止条件 | [INVESTIGATION.md](../src/INVESTIGATION.md) |
| 工具与证据 | [TOOLS_AND_CONTEXT.md](../src/TOOLS_AND_CONTEXT.md) |
| 模型适配 | [OPENMINION_FLOW.md](../src/OPENMINION_FLOW.md) |
| 评估与报告 | [EVALUATION.md](../src/EVALUATION.md) |
| Phase 2 首批约定 | [PHASE2.md](../src/PHASE2.md) |
| 组件验证历史 | [BUILDING_BLOCKS_TESTED.md](../src/BUILDING_BLOCKS_TESTED.md) |
| 设计回顾 | [WHAT_WE_LEARNED.md](../src/WHAT_WE_LEARNED.md) |
