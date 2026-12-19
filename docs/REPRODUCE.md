# CSV 与分页复验指南

本页对应固定源码 3f22436e。查看 [真实结果和测试记录](../BUILDING_BLOCKS_TESTED.md) 或 [SDK 调用流程](../OPENMINION_FLOW.md)。

两案共用一套调查循环。第一次看代码，先从 [run.py 的 launch](../src/demos/controlled_cases/driver/run.py#L352) 进入，再看 [session.py 的 execute](../src/demos/controlled_cases/driver/session.py#L567) 如何调用 [主库 investigate](../src/agent/investigation.py#L79)。只想验证评分时，直接运行下面第一段，两个案例共 196 项虚拟检查，无需 SDK 或 Docker。

| 案例参数 | 公开题面与源码 | 登记组 | 独立评分 |
| --- | --- | --- | --- |
| `csv` | [题面](../src/phase2_benchmark/public/t2/issue.md) · [源码](../src/phase2_benchmark/public/t2/repo/) | `adapter_csv` 5 例 | [判据](../src/demos/controlled_cases/grading/csv/grade.py) · [自测](../src/demos/controlled_cases/grading/csv/selftest.py) |
| `pagination` | [题面](../src/cases/pagination/issue.md) · [源码](../src/cases/pagination/repo/) | `pagination_repro` 2 例、`adapter_pagination` 5 例 | [判据](../src/demos/controlled_cases/grading/pagination/grade.py) · [自测](../src/demos/controlled_cases/grading/pagination/selftest.py) |

## 按问题读代码

| 想查什么 | 先看哪里 | 接着看哪里 |
| --- | --- | --- |
| 如何选案、核对源码和运行依赖 | [run.py](../src/demos/controlled_cases/driver/run.py) 的 CASE、provenance、preflight | [base.json](../src/demos/controlled_cases/driver/base.json)、[python.json](../src/demos/controlled_cases/driver/python.json)、[deps.json](../src/demos/controlled_cases/driver/deps.json) 和 [driver.sha256](../src/demos/controlled_cases/driver.sha256) |
| 题面、文件、登记组如何进入主库 | [local.py](../src/demos/controlled_cases/driver/local.py) 的 services | [session.py](../src/demos/controlled_cases/driver/session.py) 建任务、[TaskRuntime](../src/agent/runtime.py) 校验登记与预算 |
| 如何从计划走到测试和报告 | [investigate](../src/agent/investigation.py#L79) → [AgentLoop](../src/agent/loop.py) | [ToolExecutor](../src/agent/tools.py) → [ReportValidator](../src/agent/report.py) |
| 为什么分页首轮更短 | [boundary.py](../src/demos/controlled_cases/driver/boundary.py#L27) 的 instructions | [wire.py](../src/demos/controlled_cases/driver/wire.py#L51) 的 final 固定首帧，[negatives.py](../src/demos/controlled_cases/driver/negatives.py#L392) 的 plan_checks 复核长度与摘要 |
| 离线模式如何隔离 | [doubles.py](../src/demos/controlled_cases/driver/doubles.py) 的 unit 替身、[sender.py](../src/demos/controlled_cases/driver/sender.py) 的 Memory | [supervise.py](../src/demos/controlled_cases/driver/supervise.py) 的进程时限、[gate.py](../src/demos/controlled_cases/driver/gate.py) 的单次记录 |
| 谁决定是否定位成功 | 两个 grading 目录的 evidence、supported、assess | 先核对同次失败在评估前可见，再看同一有效假设是否直接覆盖所需源码位置且无反证 |

## 离线复验

在 **Windows x64、PowerShell 7、CPython 3.12.10 官方用户安装布局**下，从 `src` 的**父目录**打开同一个 PowerShell 会话。下列代码分段运行。先核对来源和独立交付清单，保持 `core.autocrlf=false`，禁止批量改换行。检出树只容纳核准的 277 项底本、双案目录及 Git 元数据，不放缓存、重解析点、额外模块或依赖。

```text
工作目录/
├─ src/demos/controlled_cases/   双案驱动与评分，src 还须包含完整主库
├─ packages/                     sdk 和 docker 所需的独立只读依赖
├─ work/                         本次工作区和锁，运行时创建
└─ proof/                        每次独立的离线回执
```

### 1. 先验证评分

两案分别应通过 100 项和 96 项。使用虚拟记录，不需要真实参考。若默认 Python 不符合固定版本，先把下方 `$python` 指向核准的解释器。

```powershell
$ErrorActionPreference = 'Stop'
$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$demo = 'src/demos/controlled_cases'
$counts = @{ csv = 100; pagination = 96 }

foreach ($caseName in 'csv', 'pagination') {
    $out = & $python -I -B -S "$demo/grading/$caseName/selftest.py"
    if ($LASTEXITCODE -ne 0) { throw "$caseName 评分自测失败" }
    $result = $out | ConvertFrom-Json
    if ($result.status -ne 'passed' -or $result.checks -ne $counts[$caseName] -or
        $result.dispatch -ne 0) { throw "$caseName 评分自测结果不符" }
    "$caseName   $($result.checks) 项通过，发送 $($result.dispatch) 次"
}
```

### 2. 尝试一次完整的离线循环

接着运行整段。默认 `unit` 使用脚本回复和模拟测试端口。驱动要求传入依赖目录参数，unit 不加载外部依赖。函数根据进程返回的运行编号读取对应的新回执，避免把上一案的结果当成这一案。

```powershell
$packages = Join-Path (Get-Location).Path 'packages'
$targets = @{
    csv        = '63f783bbf63c3a999d596b3395d6bc89a2c92ca1'
    pagination = '19d0a58d4422cfc8a32c27bbef461e0d7f703886'
}
New-Item -ItemType Directory -Path work, proof -Force | Out-Null

function Invoke-ControlledDemo {
    param(
        [Parameter(Mandatory)][ValidateSet('csv','pagination')][string]$CaseName,
        [ValidateSet('unit','sdk','docker')][string]$Mode = 'unit'
    )
    if ($Mode -ne 'unit' -and !(Test-Path -LiteralPath $packages -PathType Container)) {
        throw '需先准备独立的 packages 目录'
    }
    $prior = @(Get-ChildItem -LiteralPath proof -File -Filter 'offline-*.json' -Name)
    $output = & $python -I -B -S "$demo/driver/run.py" $CaseName $packages $Mode
    $exitCode = $LASTEXITCODE
    if ("$output" -cnotmatch '^(offline-[0-9]+)\s+(offline_complete|refused)\b') {
        throw "$CaseName $Mode 没有返回运行编号，请检查入口和环境"
    }
    $runId = $Matches[1]
    $status = $Matches[2]
    if ($prior -contains "$runId.json") { throw '拒绝旧回执' }
    $r = Get-Content -LiteralPath "proof/$runId.json" -Raw | ConvertFrom-Json
    if ($exitCode -ne 0 -or $status -cne 'offline_complete') {
        throw "$CaseName $Mode 未完成，请查 proof/$runId.json 并确认清理"
    }
    if ($r.run -cne $runId -or $r.mode -cne $Mode -or $r.sample_commit -cne $targets[$CaseName] -or
        $r.status -cne 'offline_complete' -or $r.exit -ne 0 -or $r.dispatch -ne 0 -or
        ![object]::Equals($r.cleanup, $true) -or ![object]::Equals($r.revoked, $true) -or
        ![object]::Equals($r.live_transport, $false) -or ![object]::Equals($r.step4b, $false)) { throw "$runId 回执未通过，请停止" }
    if ($Mode -eq 'docker' -and ($r.environment -ne 'container' -or $r.starts -lt 1 -or
        $r.released_executions -lt $r.starts)) { throw "$runId 容器记录不完整" }
    $r | Select-Object run, mode, status, dispatch, cleanup, released_executions
}

Invoke-ControlledDemo -CaseName csv
Invoke-ControlledDemo -CaseName pagination
```

`offline_complete`、`dispatch = 0`、`cleanup = true` 表示离线流程完成、未实发、工作区已清理。模拟流程按预期以 `no_useful_action` 停止。登记测试的预期失败可作为调查证据，独立评分仍需另验。

### 3. 可选的 SDK 编码检查

先把已审核的 Windows CPython 3.12 离线依赖准备在与 `src` 平级的 `packages`。从 wheel 集合（含 OpenMinion 0.1.9）按 [deps.json](../src/demos/controlled_cases/driver/deps.json) 提取同名成员到空目录，按未填充的 URL-safe Base64 核对 SHA-256。只保留清单中的 3101 项，保留层级，缺项、冲突就停止。不复制 dist-info、脚本、缓存或 .pth。解释器和 649 个运行库文件由驱动固定，发行内容不包含 wheel。此模式使用真实 SDK 编码和离线发送替身。

```powershell
Invoke-ControlledDemo -CaseName csv -Mode sdk
Invoke-ControlledDemo -CaseName pagination -Mode sdk
```

### 4. 单独获准后才做容器检查

仅在预装 Docker Desktop Linux 引擎、原镜像、[local.py](../src/demos/controlled_cases/driver/local.py) 固定的二进制、独占执行位和隔离条件都已确认时执行。`DockerDesktop` 与 `Python` 位于同一 `Programs` 下。沿用原单槽，禁止拉取、构建、额外挂载、联网或在宿主运行目标。每案结束须核对登记失败和释放回执。前案异常或回收未确认就停止，保留原目录和锁。

```powershell
Invoke-ControlledDemo -CaseName csv -Mode docker
Invoke-ControlledDemo -CaseName pagination -Mode docker
```

## 如何读回执

- `proof/offline-<编号>.json` 记录本次状态、模式、目标、派发和清理。CSV 另保留逐例状态。容器模式检查 `starts` 与 `released_executions`，并由驱动校验登记、无待清理资源及空槽。
- 若状态为 `refused`，先对照回执中的 `stage`、`failure`、`lines` 和 `cleanup`。例如 `counterexamples` 指向 [negatives.py](../src/demos/controlled_cases/driver/negatives.py#L270) 第 270–282 行时，核对限时就绪反例的完成标记。不要删除锁、延长时限或沿用旧回执。
- `work/offline-<编号>/visibility.json` 记录调查过程中实际可见的证据和时序。不要把工作目录、通知、原始日志或评审参考加入源码。
- `driver/run.py` 只接受 `unit`、`sdk`、`docker`，省略最后一参时使用 unit。Step 4B 保持关闭。上述示例均不提供真实调用许可。

## 版本、单次授权与评分边界

| 身份 | 固定提交 |
| --- | --- |
| 核验底本 | `c800be7ea9da4dbcdecb74a418c0da39bfebf72f` |
| CSV 样例 | `63f783bbf63c3a999d596b3395d6bc89a2c92ca1` |
| 分页样例 | `19d0a58d4422cfc8a32c27bbef461e0d7f703886` |

底本树为 `31cb2a2669b680f2afbb9252e2f786efc381e89d`。提交身份来自封存映射。`external_provenance_checked` 表示在本地按清单验证底本字节并重建树，同时核验公开题面、文件名和样例树。程序不查询远端或重建提交对象。

[controlled.py](../src/demos/controlled_cases/driver/controlled.py) 是另行授权的单次入口。须重新核验入口摘要、按案按目录的 scope 和独立通知，reviews 留在检出树外。scope 的 SHA-256 输入依次是 driver.sha256 原字节、案名 UTF-8、一个零字节与目录摘要的小写 ASCII 十六进制串。目录摘要来自 STATE 严格解析绝对路径后经 os.path.normcase 规范化的 UTF-8 字节。迁移目录需要重新授权，不在日志或通知记录明文目录。任务名为 `controlled-v1-` 加案名。禁止用自测通知、重置或复用消费目录。

调查完成并确认清理后，独立评审才能在检出树外的 labels 提供对应参考。按相同 Python 隔离参数调用对应 grade.py，依序提供结果摘要、参考摘要、任务 ID、scope、参考文件名。退出码 0 表示定位成功，1 表示有效但未成功，2 表示拒绝。未满足原始证据条件时，不用离线自测代替独立结论。
