# Building Blocks Tested

**2026 年 12 月 19 日 · 固定源码 3f22436e · CPython 3.12.10 · OpenMinion 0.1.9**

同一套 Agent 对两个固定故障各完成一次真实调查。两次独立评分均为定位成功。下面把真实请求、模拟响应和评分器自测分开，便于复查每条结论。

## 真实模型与隔离环境

使用 `deepseek-flash`，关闭思考，单案上限 8 个请求。公开题面、演示源码和登记测试作为输入。调查结束并确认资源释放后，独立评分器检查模型当时看见的证据。核对[逐案摘要](evidence/verified-runs.json)和[输入版本](evidence/source.sha256)可追踪以下数字。

| 核验项目 | CSV 单行解析 | 分页 HTTP 422 |
| --- | --- | --- |
| 调查动作 | 计划、读文件、运行测试、评估、停止 | 计划、读文件三次、运行测试两次、评估、停止 |
| SDK 准备、编码、发送、确认 | 各 5 次 | 各 8 次 |
| 工具调用与登记组 | 2 次工具调用，1 组测试 | 5 次工具调用，2 组测试 |
| 测试证据 | `adapter_csv` 运行 5 例，普通输入和空字段通过，引号内逗号、转义引号、混合输入失败 | `pagination_repro` 运行 2 例，`adapter_pagination` 运行 5 例。两组均复现失败 |
| 直接的源码证据 | [csv_parser.py 第 4 行](src/phase2_benchmark/public/t2/repo/csv_parser.py#L4) | [catalog_client.py 第 7 行](src/cases/pagination/repo/catalog_client.py#L7) 和 [catalog_service.py 第 10 至 11 行](src/cases/pagination/repo/catalog_service.py#L10-L11) |
| 报告与评分 | `no_useful_action`，评分退出码 0 | `no_useful_action`，评分退出码 0 |
| 端到端耗时 | 35.17 秒 | 41.53 秒 |
| 容器操作释放 | 3 / 3 | 4 / 4 |

**为什么登记测试失败也能成功定位。** 调查目标是找出故障原因。复现产生的失败必须早于评估并且对模型可见。评分器接着核对同一假设是否直接引用全部必要位置、是否存在反证。停止原因只说明循环为何结束。有效结果分为定位成功或未成功，格式或来源不合规的记录直接拒绝。

## 离线验证

| 能力 | 方法 | 观察结果 |
| --- | --- | --- |
| 报告引用和证据不足时的处理 | 运行仓库内三个固定的离线调查输入 | 全部正常退出，其中一个在证据不足时要求补充信息 |
| SDK 调用、工具上下文、主循环与报告 | [首页](README.md) 列出的六个测试模块，用模拟传输核查提议、用量和异常处理 | 110 项通过，无跳过 |
| 评分器 | 对两案分别运行 `selftest.py`，检查虚拟记录、反证和引用条件 | CSV 100 项，分页 96 项，均通过 |
| 双案离线调查 | 在独立的完整源码副本中串行运行两案 `unit` | 每案 6 个模拟决策、3 次工具调用、149 项反例检查。均完成并清理，外发为零 |
| SDK 编码 | 在受控依赖目录中检查分页 `sdk`，保留实际编码，替换传输 | SDK 处理 6 次，外发为零。虚拟回复不作为真实模型成绩 |

[复验指南](docs/REPRODUCE.md)给出具体步骤。两次真实调查、六模块回归和评分器自测的分母各不相同，不能合并计算准确率。包内只有摘要和校验值，不提供私人运行目录或授权文件。

## 发现的问题和复查依据

**分页首轮规划。** 联调中出现过首轮响应无法按 JSON 解析。最终版在[提示构造](src/demos/controlled_cases/driver/boundary.py#L27)中要求紧凑的单行计划，并更新[反例检查](src/demos/controlled_cases/driver/negatives.py#L392)和[请求校验](src/demos/controlled_cases/driver/wire.py#L51)。分页首轮最终请求为 8045 字节，CSV 为 7207 字节。解析和定位判据保留原约束。

**就绪检查。** 分页的一次容器启动检查中止于模型派发前，确认 0 个模型请求。核实执行位为空并预热 Docker 后，经单独授权使用新任务完成调查。源代码里的 [3 秒容器检查](src/demos/controlled_cases/driver/local.py#L172)和[最多 10 秒发送进程就绪检查](src/demos/controlled_cases/driver/wire.py#L127)仍保持独立。

**离线时序。** 验证复验说明时，CSV 有一次 [1.5 秒超时反例](src/demos/controlled_cases/driver/negatives.py#L270-L282)未观察到子进程标记。该次没有模型外发。相同时限下后续独立复验两案均通过，不能据此推断冷启动问题已根除。
