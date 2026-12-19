# PR7 受控调查入口

`phase2_runtime` 是 B 侧的一次性调用方。入口校验授权和版本，将真实 GitHub Issue、B 固定副本、PR6、PR4 与 A #11 的 `investigate` 连在一起。工具选择、计划、重试、停止和报告仍由 A 负责。每次运行只处理一个获准的受控目标。没有离线答题、脚本模型、指定工具次序或续跑旧任务的选项。

**本次交付只执行了本地检查与开发自测。** Step 4B 前外部仓库自主调查关闭。本次组合中缺少 PR6，未获准启用 Docker、联网、向模型传输数据或付费。示例不会赋予这些权限。下文的真实运行步骤留给后续获准的受控联验。

## 1. 从干净目录开始

从项目根目录执行命令，使用 CPython 3.12。首包开发环境为 Python 3.12.10、httpx 0.28.1、jsonschema 4.26.0、OpenMinion 0.1.9。脚本不安装软件，不加载 .env 文件。应使用可信的解释器、已核对的运行依赖与干净的模块搜索路径。避免旧字节码、额外导入钩子和指向其他工作树的 PYTHONPATH。

| 层 | 依据 |
| --- | --- |
| 初始 159 文件 | `INITIAL-COMBINED.json` 的 SHA-256 为 `2e7ccf9a09408d1b95c0c52be1d9a3f6c057af16c516999e06dc56d3dca05a5b`，按清单使用对应 ZIP 的原始字节 |
| A #11 | `e65a8bfe1d221771d1c588704fc4e90aeb9bc7f7`，含实际调查循环、报告与模型适配器 |
| B #14 | `6970e967ac424e30875eea501d1e42c975850b91`，包含 #13 `749dc29f3ce43c869a380678a62a8572482f3b32` |
| B PR7 | 首包 `files.sha256` 和 `files/`，仅增加 `phase2_runtime/`、`tests/phase2_runtime/` |
| B PR6 | 后续取独立确认的交付包、原始 `files.sha256` 与对应文件。当前缺件。必须确认实际支持项、镜像及版本，禁止构造空实现占位 |

首包的 `REBUILD.py` 可把初始档和净文件写入一个全新目录。独立复核命令见首包 `REVIEW.md`。后续组合应在全新副本上按 PR6 清单应用已确认依赖，保留所有原始清单文件及其摘要，不碰共用工作区。PR6 对运行代码的叠加限 `environment/` 与 `sandbox_images/`。若交付形式或共享文件超出此范围，先确认兼容性。

以下 PowerShell 片段约定 `$Py` 已指向该解释器，当前目录是组合根。无需运行脚本或查询账号即可检查导入和帮助。

```powershell
& $Py -B -X utf8 -m phase2_runtime --help
& $Py -B -X utf8 -m phase2_runtime run --help
& $Py -B -X utf8 -m phase2_runtime check
& $Py -B -X utf8 -m phase2_runtime check --control phase2_runtime/control.example.json
& $Py -B -X utf8 -m unittest discover -s tests/phase2_runtime -t .
```

第三条缺清单时返回 2 并列出缺件。第四条读取关闭所有授权的示例，返回 `missing_environment_permitted`。测试只使用本地接口数据、临时 SQLite、A 的已有测试夹具及报告投影，临时目录位于 `tests/phase2_runtime/`。不会创建真实调查或调用 SDK。仓库其他测试有不同的环境要求，切勿用整库发现替代本命令。

## 2. 后续联验的先决条件

每次新的目标或运行都要事先取得当次范围的批准。可信调用方负责保管本地授权文件和数据目录，不接受被调查仓库、Issue、模型或上次任务提供的授权。`control.example.json` 中的零、占位符和关闭状态只用于演示拒绝。授权文件是部署配置，无法自行证明批准人的身份或对抗有权更改本机程序的人。

| 配置 | 核对规则 |
| --- | --- |
| `scope`、`provider` | 仅 `controlled_public_fixture` 与 `cortensor_portal`。使用 A #11 固定的 Cortensor Portal 服务及 OpenMinion OpenAI 兼容传输。没有自定义地址、认证插件或模型回退 |
| `repository`、`issue_number` | 已确认的受控公开 Python 样例仓库 `owner/name` 和正整数 Issue 编号。调用参数要用同仓的标准 GitHub HTTPS 链接，拒绝其他仓库、重定向和 PR |
| `commit_id` | 获准样例的 **40 位小写**提交。调用可显式指定或省略 `--commit`。省略时让 B 在启动阶段解析一次默认分支 HEAD，检出必须与授权相同。偏移时停止并回收 |
| `issue_sha256` | 对批准的原始标题和正文使用 `phase2_runtime.safety.sha(encode([title, body or ""]))`。这里 `encode` 同属该模块，使用 UTF-8、无 BOM、紧凑 JSON、原 Unicode 字符、末尾一个 LF。真实抓取后核对内容，拒绝未重新审核的变更 |
| `pr6`、`pr7` | 对相应 `files.sha256` 文件原始字节计算 SHA-256，均为 64 位小写。清单行形如 `<64 位散列>  phase2_runtime/runner.py`，路径相对组合根。不会使用 Git HEAD 作推断 |
| `images` | 列出经批准的可用本地 B 受信镜像 ID，形式为 `sha256:` 加 64 位小写十六进制。探测前检查允许集合，再核对 B 验证成功的全集。沿用 B 的离线镜像探测、引擎、资源上限、只读挂载和关闭网络的约束 |
| `model` | 经双方确认的模型名。无默认授权。真实调用时由可信环境向 A 提供 `CORTENSOR_API_KEY`，不要写入命令行、授权文件、项目或记录目录 |
| `environment_permitted`、`transfer_permitted`、`charges_permitted` | 分别表示本次获准启用真实环境、向真实模型发送本次已审核范围的数据、允许计费。三者都须明确为 JSON 布尔真。批准前应核对 Issue、固定副本可见内容、测试摘要及费用上限。任何一项不成立均不得运行 |
| `tests_permitted` | 运行方许可的上限。还需本次任务显式传入 `--allow-tests` 才能发现和执行。请求超出上限时拒收。选择允许不会强制模型运行测试 |

控制文件必须是独立本地 JSON，不能嵌入评分标签、标准答案、场景类别、批次、额外提示或任意配置。拒绝未知键和重复键。已获准的真实环境还须具有 B 原本要求的公共仓库访问、Git、经核对的本地 Linux 容器引擎、受信镜像和清理条件。受控样例应先人工确认没有敏感内容或隐藏答案。自动筛查仅是补充防护，无法识别任意秘密。

## 3. 获准后逐个任务执行

先串行核对服务、执行位和历史待回收状态。使用可信私有目录，禁止链接、重解析点及与代码根互相包含。`$Records` 是已经存在的运行记录父目录，`$DataRead`、`$DataTest` 各为单次任务已有的独立空数据目录。二者均须与记录父目录分开。B 构造时会执行启动恢复，因此拒绝复用已有内容的数据目录。若上次待回收，先由获准人员沿 B 的恢复流程核实，不能仅换目录继续占用执行位。禁止将授权或评测资料放进数据或记录目录。

参数 `$Initial` 指向初始 JSON，`$Manifest6` 与 `$Manifest7` 指向对应原始清单。用经核准的路径和输入替换变量。下列命令涉及真实网络、容器、模型及可能的费用，当前工作单未执行。

```powershell
$Sources = @('--baseline', $Initial, '--pr6-manifest', $Manifest6, '--pr7-manifest', $Manifest7)
$Target = @('--repo-url', $RepoUrl, '--issue-url', $IssueUrl, '--commit', $TargetSha, '--output', $Records)
& $Py -B -X utf8 -m phase2_runtime check @Sources --control $GrantRead
& $Py -B -X utf8 -m phase2_runtime run @Sources @Target --control $GrantRead --data-dir $DataRead
```

`check` 只核本地资料和版本，不探测引擎、账号、真实 Issue、余额、服务在线状态或 SDK 响应。成功时为 `local_sources_checked`。真实运行前还会再次核验配置、实际导入位置、依赖入口和镜像。默认任务 `skipped_unauthorized` 表示未授权，已跳过测试发现。不会构造测试清单管理器、导入样例模块或派发测试。PR6 只接收受限检索线索。读取源码仍须走真实 PR6。

先单独复核该次结果和清理。以下命令需 **另一份当次批准**。若有登记组，模型仅可通过 A 选择登记 ID，不能提交命令、宿主路径或执行时限。发现完成且没有适用组为 `empty`，发现失败为 `failed`。可选集合为空、主动不选和执行零例分开解释。

```powershell
& $Py -B -X utf8 -m phase2_runtime check @Sources --control $GrantTest
& $Py -B -X utf8 -m phase2_runtime run @Sources @Target --control $GrantTest --data-dir $DataTest --allow-tests
```

每次运行生成新的 `run_id`、`task_id`、工作副本和时钟。同一任务只调用 A 的 `investigate` 一次。无调试提问、人工指定关键词、拼接任务或补充模型推理。SDK 失败、时限到、取消、报告拒绝或清理中断均保留已能确认的事实。任务受理后从 `started.json` 记录起点，`verification.json` 最后写入。进程强停或介质故障可能留下未封存目录，保留原目录并先确认资源。不要在原目录重试。

### 构造与生命周期

- 程序接口为 `await phase2_runtime.runner.run(Target(...), control_file=..., baseline=..., pr6_manifest=..., pr7_manifest=..., output=..., data_dir=...)`。`Target` 从 `phase2_runtime.admission` 导入，顺序为仓库链接、Issue 链接、可选 SHA、默认关闭的测试开关。路径用 `pathlib.Path`，其余检查与 CLI 相同。仅批准后才调用，独立进程一次一项。
- `BudgetLink` 以 A `BudgetState` 的首次单调时钟采样为起点。会话返回前按同一配置和期限提供查询，返回后核对实际起点、截止点和对象再绑定。保留准备、会话和清理的查询次数，不能借用其他任务预算。B 使用 `WorkspaceConfig(data_dir=...)` 和 `WorkspaceManager` 的查询回调。
- 延迟加载 `from environment.exploration import RepositoryExploration`，构造 `RepositoryExploration(workspaces)`。同步 `bind_issue(task_id, issue)` 只提供线索，`before_test(task_id)` 先释放检索容器，`close_task(task_id)` 幂等收尾。接受无返回值或明确成功，异常或未确认结果阻止后续危险动作。三项异步方法严格沿用 A #11。无 PR6 时没有本地搜索替代品。
- `BoundRuntime` 沿用 A 创建、校验、预留、扣次与保存。`TaskPort` 在创建前锁住单任务策略，按真实登记 ID、任务、提交、时限和账本检查。先关闭检索，确认没有待释放或迟到创建，再调用 PR4。执行后若未确认释放，仍将真实结果交给 A 结算，并停止后续危险动作。
- 报告在清理前用原会话及调查结果生成。调用方在 `finally` 中关闭检索、调用 B 清理、核对活动登记、归档、残留目录、锁和执行账本，然后解除时钟查询。无法确认卸载时不冒险移除副本。内容核验和写盘使用内存中保留的授权投影，不复读被调查副本。

### 时限与成本

任务 120 秒，含 20 秒收尾预留。工作余量为总剩余减预留并取非负。准备、发现与检索切换均花费同一额度。A 只读工具最多 5 秒，列表和搜索默认 10、最多 20 条，读取至多 100 行。单次测试最多 15 秒，按有效工作余量向下取整并在切换后复核。总剩余 21 秒至多 1 秒，20.9 秒不得派发。预留的测试名额只有确认未启动才释放，已启动或启动未知均计一次，每任务最多两次。沿用 PR4 独立的最多 2 秒沙箱回收限制。

A 默认最多 8 次模型尝试、每次 30 秒和 1,500 输出 Token，循环最多 12 步，非法、重复、重试上限各为 2、2、1。上下文目标 40,000 由 A 用 UTF-8 字节估计，不能折算成实际 Token 或价格。工具输入 2,048 字节，工具完整返回最多 4,000 字符。B 测试摘要、标准输出、标准错误合计另限 4,000 字符。缺少 SDK 用量时累计值保留 `null`。

## 4. 离线复核

```powershell
& $Py -B -X utf8 -m phase2_runtime verify $ReadRecord
& $Py -B -X utf8 -m phase2_runtime verify $TestRecord
& $Py -B -X utf8 -m phase2_runtime compare-import $PositiveRecord $NegativeRecord
```

传入单次 `run_id` 目录。离线程序不联网、不读取凭证、不恢复容器、不重新运行 Agent。对照命令只比较独立任务，详见下节。程序将一份简洁 JSON 写到标准输出，帮助除外。

| 退出码 | 含义 |
| --- | --- |
| 0 | 帮助、本地来源检查或指定核对一致。仍须读 `gaps`、`status` 与 `stop_reason`，不能据此判定根因、联验或阶段验收通过 |
| 2 | 参数、权限、依赖、版本、目录或启动前配置不满足。无调查证据可替代 |
| 3 | 已记录但关键核验仍有未知或运行失败，保留缺口 |
| 4 | 不一致、未封存、文件集合或摘要错误，或对照条件不全 |
| 130 | 外层中断未能正常返回。若 A 或调用方已捕获取消并封存，以记录中的终态和核验码为准 |

### 受控导入正反例

另行获准后，在可丢弃的受控样例根使用 `tests/phase2_runtime/fixtures/import_probe.py.txt` 的精确 LF 字节，文件名为 `test_import_probe.py`。不要在主机上导入或运行。它要求既有沙箱的 `/workspace` 与 UID 65532，导入时独占写入并复读 `/tmp` 中的无害标记。只使用既有临时文件系统，不增加宿主写挂载、网络、权限或框架钩子。

先做独立的已授权发现正对照。读取 B 在销毁前从监督进程收到的模块事件，紧密核对分支、文件、源码摘要、导入后完成状态、数量和唯一用例名。标记读写失败会阻止该完成事件。再用同一受控样例、提交和版本做全新的未授权任务，需有实际 `read_file` 来源、已跳过发现、无测试派发、无执行账本记录和已核实的清理。调用 `compare-import` 时正对照在前。负对照无发现容器，`negative_marker=null`，只报告路径及账本证据。标记不构成宿主级全进程追踪或恶意仓库的通用证明。这两次不拼成一例自主调查。

[记录 v1 与 PR8 接口](record-v1.md) 说明证据的来源、层级、最小格式、核对方法和已知缺口。
