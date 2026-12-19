# GitHub Issue Investigation Agent

**Cortensor Hackathon 5 · OpenMinion 0.1.9 · Python 3.12**

An investigation agent turns a Python issue into source citations and reproducible test evidence. Start with the [offline walkthrough](docs/REPRODUCE.md) or inspect the [two recorded runs](evidence/verified-runs.json). Both controlled runs used OpenMinion with DeepSeek. The Cortensor Portal example is a separate integration path.

给出一个固定版本的 Python 仓库和一条 Issue，Agent 自己选择查看哪些文件、运行哪些已登记测试。它把判断和引用的证据交给开发者复查，开发者决定如何修复。演示没有仓库写权限。

**本次交付对应源码版本 `3f22436e`。** [src](src/) 完整保留双案实测版本的 297 个文件。源码内的 README 和验证笔记记录了不同开发阶段。当前的运行方式、实际结果和限制以本页及同层材料为准。

## 代码从哪里看

打开全仓时先看 `src/agent/`。`src/environment/` 负责读取仓库和运行登记测试，`src/demos/controlled_cases/` 把这两层接到共用的调查循环。评委可以从下列入口直接跳到对应代码。

[全仓结构](docs/ARCHITECTURE.md) · [按文件名查找](docs/FILES.md) · [调查流程](src/agent/investigation.py#L79) · [双案共用入口](src/demos/controlled_cases/driver/session.py#L567) · [复验步骤](docs/REPRODUCE.md)

## 先看两个结果

| 固定输入 | Agent 引用的源码 | 复现测试 | 独立结论 |
| --- | --- | --- | --- |
| [CSV 解析](src/phase2_benchmark/public/t2/issue.md) 将 `A,"B,C"` 拆为三项 | [解析器第 4 行](src/phase2_benchmark/public/t2/repo/csv_parser.py#L4) 按每个逗号切分，忽略引号内的逗号 | `adapter_csv` 执行 5 例，3 例失败 | 定位成功，5 次请求，35.17 秒 |
| [分页请求](src/cases/pagination/issue.md) 获取第二页时收到 HTTP 422 | [客户端](src/cases/pagination/repo/catalog_client.py#L7) 发送 `page_size`，[服务端](src/cases/pagination/repo/catalog_service.py#L10-L11) 要求 `limit` | `pagination_repro` 和 `adapter_pagination` 两组均复现失败 | 定位成功，8 次请求，41.53 秒 |

这里的测试失败正是要调查的故障。评分器检查模型是否在评估前看到了复现结果，以及同一有效假设是否直接引用所需源码位置且无反证。每案一次成功只证明了这两次定位。它们不计入正式批次，也不能用于估计长期成功率。

## 不用密钥的快速开始

从交付根目录运行，即 `src` 的上一级。最短检查使用 Windows x64、官方 CPython 3.12.10 和 PowerShell 7。无需安装依赖、启动 Docker 或配置模型。两条命令运行评分器的虚拟记录自测。

```powershell
python -I -B -S src/demos/controlled_cases/grading/csv/selftest.py
python -I -B -S src/demos/controlled_cases/grading/pagination/selftest.py
```

预期均为 `status = passed`、`dispatch = 0`，检查数依次为 100、96。要跟踪两案完整的调查循环，请保持检出目录结构，在同一位置继续运行。

```powershell
$ErrorActionPreference = 'Stop'
$demo = 'src/demos/controlled_cases'
$packages = Join-Path (Get-Location).Path 'packages'
New-Item -ItemType Directory -Path work, proof -Force | Out-Null
foreach ($caseName in 'csv', 'pagination') {
    $out = & python -I -B -S "$demo/driver/run.py" $caseName $packages unit
    $out
    if ($LASTEXITCODE -ne 0) { throw "$caseName failed" }
}
```

每案应打印独立的运行编号和 `offline_complete`。按编号打开 `proof/offline-编号.json`，核对 `dispatch = 0`、`cleanup = true`。`unit` 模式使用脚本化模型和模拟测试服务，传入的 packages 路径仅是接口参数。它验证程序能否走完整个调查流程。表格中的 5 次和 8 次请求来自实际模型运行。

## 依赖与模型配置

评分自测和 `unit` 不加载外部依赖。如需验证 OpenMinion 适配器，在根目录使用独立虚拟环境，保持 `src` 内没有额外文件。以下命令安装[指定版本](requirements.txt)，再用模拟传输验证 SDK 调用。安装需要访问 Python 包源或准备离线依赖，测试无需模型凭据。

```powershell
py -3.12 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -r requirements.txt
Push-Location src
try {
    & $python -B -X utf8 -m unittest tests.test_openminion_adapter tests.test_context tests.test_delivery tests.test_investigation tests.test_agent_loop tests.test_evaluation
} finally {
    Pop-Location
}
```

本次同版复验使用已核对的本地依赖，六个模块共 110 项检查通过。完整的 `sdk` 和 `docker` 驱动另要求按文件清单准备独立依赖目录，详见[复验指南](docs/REPRODUCE.md)。

### 模型和额度

| 路径 | 所需配置 | 网络和额度 |
| --- | --- | --- |
| 两案评分自测与 `unit` | 官方 CPython 3.12.10，完整驱动还校验 Windows 安装布局 | 无外发，无密钥 |
| 双案 `sdk` 与 `docker` 离线验证 | [驱动复验说明](docs/REPRODUCE.md) 所列的独立只读依赖，容器模式还需要本机镜像 | SDK 编码后使用模拟传输，模型请求为零 |
| Cortensor Portal 示例 | 仅向进程注入 `CORTENSOR_API_KEY`，默认模型 `oss-20b` | 必须显式选择 `--live`，最多 8 个可能计费的请求，测试执行关闭 |
| 双案实测记录 | OpenMinion 配合 `deepseek-flash`，关闭思考。受控主管另行核验凭据、固定版本和单次许可 | 每案最多 8 次。发布包不含凭据、许可、标签或已消费的运行目录 |

Cortensor 示例的参数、无发送检查和可选启动步骤见 [SDK 流程](OPENMINION_FLOW.md)。[默认配置](src/config/defaults.toml) 给出运行预算，[受控配置示例](src/phase2_runtime/control.example.json) 使用占位值且权限默认关闭。通用示例的 API 密钥不能替代双案受控任务的授权。

## 评审导航

- [代码结构与调用路径](docs/ARCHITECTURE.md) 说明 13 个源码目录、根目录文件和调查循环。VS Code 可打开 `Issue-Agent.code-workspace` 或 `CSV-Pagination.code-workspace`。
- [OpenMinion 工作流](OPENMINION_FLOW.md) 追踪模型请求、工具提议、授权执行和证据回传，并说明如何接入 Cortensor。
- [Building Blocks Tested](BUILDING_BLOCKS_TESTED.md) 汇总测试方法、结果、故障反例和可核对的证据。
- [What We Learned](WHAT_WE_LEARNED.md) 给出工程经验、限制和可验证的 SDK 改进建议。
- [实测摘要](evidence/verified-runs.json) 和 [源码校验清单](evidence/source.sha256) 可用于核对请求计数、资源回收和文件版本。

## 已知限制

双案使用固定的公开演示输入。工具只允许在任务范围内读取源码、检索并执行已登记的测试。没有开放任意仓库的自主调查、补丁写入或自动提交。严格驱动会校验路径、文件字节和依赖版本。部分机器在冷启动时可能触发就绪超时。下载包未分发第三方依赖、Docker 镜像或独立评分参考。
