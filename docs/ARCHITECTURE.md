# GitHub Issue Investigation Agent 代码结构

同一份源码服务于两个案例。先从 [session.execute](../src/demos/controlled_cases/driver/session.py#L567) 跟进共用入口，再读 [investigate](../src/agent/investigation.py#L79) 和 [AgentLoop](../src/agent/loop.py#L328)。文件名已知时可直接在 [297 个文件索引](FILES.md) 中查找。

## 从入口到独立评分

```text
src/
├── demos/controlled_cases/
│   ├── driver/
│   │   ├── run.py            离线入口
│   │   ├── controlled.py     获准的单次真实任务入口
│   │   ├── session.py        加载案例，调用调查循环，记录证据
│   │   ├── local.py          连接工作区、读文件和测试服务
│   │   └── boundary.py       组装提示，核对 SDK 请求
│   └── grading/              csv 和 pagination 分案评分
├── agent/                    共用的模型决策、工具执行和报告
├── environment/              受控工作区、搜索、测试发现与执行
├── sandbox_images/           容器内测试及样例适配
├── shared/                   共同数据格式与契约
├── config/                   默认配置
├── phase2_benchmark/public/t2/  CSV 题面与源码
└── cases/pagination/            分页题面与源码
```

下图展示本次受控调查会经过的主要组件。受控任务在结束并回收资源后才进入独立评分。

```mermaid
flowchart TD
    CSV[CSV] --> S[driver/session.py]
    PAG[Pagination] --> S
    S --> INV[agent/investigation.py]
    INV --> LOOP[agent/loop.py]
    LOOP --> M[OpenMinionAdapter]
    M --> SDK[OpenMinion 0.1.9]
    SDK --> R[Checked transport and DeepSeek]
    R --> LOOP
    LOOP --> T[ToolExecutor]
    T --> READ[Read or search]
    T --> TEST[Registered tests in sandbox]
    READ --> C[Evidence in task context]
    TEST --> C
    C --> LOOP
    LOOP --> REPORT[ReportValidator]
    REPORT --> CLEAN[Cleanup and evidence checks]
    CLEAN --> G[Independent grading per case]
```

## 先看一条调查如何完成

1. [双案入口 run.py](../src/demos/controlled_cases/driver/run.py) 第 352 行 `launch` 选择离线运行方式。第 167 行 `preflight` 校验本机环境，第 124 行 `provenance` 校验固定底本、公开题面与样例树。
2. [session.py](../src/demos/controlled_cases/driver/session.py) 第 567 行 `execute` 组织调查。它经 [local.py](../src/demos/controlled_cases/driver/local.py) 第 177 行选择服务，向主库 [TaskRuntime](../src/agent/runtime.py) 提交任务。第 599 行调用主库的 `investigate`，两案共享同一循环。
3. [agent/investigation.py](../src/agent/investigation.py) 第 79–100 行把上下文、工具执行器和模型编排器交给 [AgentLoop](../src/agent/loop.py)。第 279 行请求调查决策，第 245 行执行已选工具。模型提出动作，主库检查可用工具、证据和预算。
4. [agent/tools.py](../src/agent/tools.py) 第 183 行开始分派。查看文件走仓库探索接口，登记测试经第 372 行进入 [TaskRuntime.run_registered_test](../src/agent/runtime.py) 第 224 行。受控容器路径由 [CatalogManager](../src/environment/catalog.py) 查登记，再到 [Sandbox.execute](../src/environment/sandbox/service.py) 和 [容器内执行器](../src/sandbox_images/runner.py)。unit 与 sdk 在此处使用模拟端口。
5. [ReportValidator](../src/agent/report.py) 检查引用和报告。[session.py](../src/demos/controlled_cases/driver/session.py) 第 618 行起组织报告与可见证据，最后回收工作区。[CSV 评分](../src/demos/controlled_cases/grading/csv/grade.py) 与 [分页评分](../src/demos/controlled_cases/grading/pagination/grade.py) 在调查完成后独立核对同次证据，评分参考不进入调查。

## 按职责查文件

| 实际位置 | 文件数 | 读代码时先看 | 职责 |
| --- | ---: | --- | --- |
| [仓库根目录](README.md) | 10 | [README](../src/README.md)、[INVESTIGATION](../src/INVESTIGATION.md) | 八份说明、依赖声明和忽略规则。历史说明有各自适用阶段。 |
| [demos/controlled_cases](../src/demos/controlled_cases/README.md) | 20 | [run.py](../src/demos/controlled_cases/driver/run.py)、[session.py](../src/demos/controlled_cases/driver/session.py) | 14 项驱动、两案各一对评分与自测、说明与驱动摘要。 |
| [agent](../src/agent/investigation.py) | 16 | investigate、AgentLoop、ToolExecutor、TaskRuntime | 决策、模型接口、会话、预算、可见证据、调查与报告。 |
| [environment](../src/environment/workspace.py) | 31 | WorkspaceManager、CatalogManager | 本层 10 项负责检出、工作区、登记与结果。discovery 6 项发现用例，exploration 6 项处理搜索、阅读和续页，sandbox 9 项管理隔离执行。 |
| [sandbox_images](../src/sandbox_images/README.md) | 19 | [runner](../src/sandbox_images/runner.py)、[worker](../src/sandbox_images/worker.py) | 本层 16 项包含构建清单、依赖锁、发现、执行与遮盖。templates 3 项提供 CSV 和分页适配模板。 |
| [shared](../src/shared/contracts.py) | 4 | contracts、config、display | 请求、工作区、测试结果、状态、配置类型与展示。 |
| [config](../src/config/defaults.toml) | 1 | defaults.toml | 项目默认配置。具体入口另有运行时检查。 |
| [phase2_runtime](../src/phase2_runtime/README.md) | 15 | [命令入口](../src/phase2_runtime/__main__.py)、[runner](../src/phase2_runtime/runner.py)、[verification](../src/phase2_runtime/verification.py) | 单任务 单任务准入、受控执行、预算、跟踪、封存和复核。 |
| [phase2_benchmark](../src/phase2_benchmark/README.md) | 27 | [命令入口](../src/phase2_benchmark/__main__.py)、[engine](../src/phase2_benchmark/engine.py) | 本层 20 项负责计划、导入、审计、证据、判分与报告。公开样例 t2、t3、t4 分别 2、2、3 项。 |
| [cases/pagination](../src/cases/pagination/issue.md) | 4 | issue.md、repo/ | 分页案的一份公开题面、三个受控样例文件。 |
| [evaluation](../src/evaluation/run_benchmarks.py) | 4 | run_benchmarks、harness | 使用固定夹具的离线评估和指标计算。 |
| [examples](../src/examples/README.md) | 7 | [run_fake_investigation](../src/examples/run_fake_investigation.py) | 一份说明、六个独立示例。含单轮、工具回执、模型适配和修复效果示例。 |
| [tests](../src/tests/) | 138 | [test_investigation](../src/tests/test_investigation.py)、[test_ab](../src/tests/test_ab.py) | 顶层 56。exploration 11、phase1_acceptance 15、phase2_benchmark 14、phase2_runtime 含夹具 11、sandbox 20、workspaces 11。文件数不等同于测试用例数。 |
| [docs](../src/docs/b-pr6-exploration.md) | 1 | b-pr6-exploration.md | 仓库探索接口与限制。 |
| 合计 | **297** |  | 每个文件只计一次。 |

## 两案从哪里分开

| 关注点 | CSV | 分页 |
| --- | --- | --- |
| 公开输入 | [t2 题面](../src/phase2_benchmark/public/t2/issue.md) 和 [repo](../src/phase2_benchmark/public/t2/repo/) | [分页题面](../src/cases/pagination/issue.md) 和 [repo](../src/cases/pagination/repo/) |
| 登记测试 | adapter_csv，5 例 | pagination_repro，2 例，adapter_pagination，5 例 |
| 首轮格式 | 保留既有提示，最终请求 7207 字节 | 缩短模板格式提示，最终请求 8045 字节 |
| 评分入口 | [grade.py](../src/demos/controlled_cases/grading/csv/grade.py) 与 [selftest.py](../src/demos/controlled_cases/grading/csv/selftest.py) | [grade.py](../src/demos/controlled_cases/grading/pagination/grade.py) 与 [selftest.py](../src/demos/controlled_cases/grading/pagination/selftest.py) |

首轮格式在 [boundary.py](../src/demos/controlled_cases/driver/boundary.py) 第 27 行构造。[wire.py](../src/demos/controlled_cases/driver/wire.py) 第 51–87 行核验请求。分页 8001 字节为固定序列化基体，8045 字节为最终请求。CSV 基体为 7163 字节。[negatives.py](../src/demos/controlled_cases/driver/negatives.py) 第 392 行起保留拒绝用例。评分与模型参数在这次五文件修复中均未改变。

## 双案演示和正式评测的区别

- **双案** 离线复验从 [driver/run.py](../src/demos/controlled_cases/driver/run.py) 进入，获准的实测从 [controlled.py](../src/demos/controlled_cases/driver/controlled.py#L99) 进入。两者都在 [driver/session.py](../src/demos/controlled_cases/driver/session.py) 中调用主库。容器模式复用 [phase2_runtime/resources.py](../src/phase2_runtime/resources.py) 的 ApprovedEngine。评分器在调查结束后独立核对证据。
- **正式单任务** 从 [phase2_runtime/__main__.py](../src/phase2_runtime/__main__.py) 进入。授权和版本由 [admission.py](../src/phase2_runtime/admission.py) 核实，[runner.py](../src/phase2_runtime/runner.py) 第 253、294、304 行衔接运行、建任务和主库调查。[verification.py](../src/phase2_runtime/verification.py) 核实回执、预算和证据。入口存在不代表已获授权。
- **正式批次** 由 [phase2_benchmark/plan.py](../src/phase2_benchmark/plan.py) 固定十个位置。命令行提供 sample、template、plan、preflight、import、score。[dispatch.py](../src/phase2_benchmark/dispatch.py) 第 60、106 行在获准的主机调用中调用单任务入口。[engine.py](../src/phase2_benchmark/engine.py) 第 191 行起聚合核验，[judge.py](../src/phase2_benchmark/judge.py) 和 [metrics.py](../src/phase2_benchmark/metrics.py) 分别判分和汇总。两个合成案例的成绩不能外推到正式批次。


## 如何确认版本

源代码快照为 3f22436e。检出内容以 [297 个文件摘要](../evidence/source.sha256) 为准。两个编辑器工作区只用相对路径指向原文件。可以直接从[双案复验](REPRODUCE.md)、[SDK 调用](../OPENMINION_FLOW.md)或[实测证据](../BUILDING_BLOCKS_TESTED.md)继续阅读。
