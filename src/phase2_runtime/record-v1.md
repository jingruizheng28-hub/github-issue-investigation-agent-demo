# 调查记录 v1 · PR7 → PR8

每次调查单独建立 `<run_id>/`。PR8 从记录目录**只读**导入，不向调查回填批次、样例类别、标准答案、评分判据或隐藏状态。JSON 采用 UTF-8、无 BOM。`evidence.jsonl` 每行一个 JSON 对象。`schema_version=1` 是 B 的文件协议。编号、布尔值、数字、`null` 严格区分，未知不能推导为 0、未启动或通过。

## 导入顺序

1. 保留首跑。检查目录名等于 `run_id`，存在最后生成的 `verification.json`，核对 `files` 全集和各文件原始字节的 SHA-256。核对 `started.json` 的 `schema_version/run_id/task_id/allow_tests/issue_number/approved_commit` 与 `run.json` 一致。拒绝链接、额外文件、重复键、错误类型和未封存目录。所有附加批次资料放在记录目录以外。
2. 使用 `python -B -X utf8 -m phase2_runtime verify <目录>` 或 `phase2_runtime.verification.verify(Path(...))`。离线程序对一个已读快照重新计算核验项。仅通过散列不能证明作者、时间、已有批准或真实执行。原包来源、事先纳入计划的凭据、逐次权限和独立性由评测方另行确认。
3. 以 `run_id + task_id + repository + commit_id` 校验归属，另核 Issue 编号与摘要。遇到重复运行或重复任务、虚拟来源、缺少有效报告、真实来源未证、版本不符、清理不明或未决预算，应保留异常及原始分母，按 PR8 规范处理，不补造调查或挑选替代结果。
4. 以 `invocation_id` 对齐各次工具调用，以 `evidence_id` 回查内容。只有清单组名不足以定位执行。应关联真实的 `execution_id`、A 的 `test_result_index` 及报告中的 `result_index`。报告 `tests` 和 `observations` 是程序投影。核对模型的 `explicit_refs`、后续修订和反证后再判断解释。
5. 不支持的版本应拒绝，新增可选键可忽略但不得改写原件。v1 是首次 B 内部格式，未更改 A 的公开数据结构。A 版本、监控接口或报告结构变化时，须单独确认兼容性、重做正反例和相应联验。

## 文件和字段

### run.json

| 字段 | 含义 |
| --- | --- |
| `schema_version`、`run_id`、`task_id` | B 版本及两个不同的 32 位小写十六进制编号。重试新建整套编号，关联在记录外维护 |
| `repository`、`issue_number`、`issue_source`、`issue_sha256` | 真实运行采用 `controlled_public_github`。抓取成功和内容核准另查 `audit.issue_verified`。摘要是授权标题与正文摘要，验证失败不推定内容相同 |
| `requested_version`、`approved_commit`、`commit_id` | 请求的 SHA 或 `null`、批准的 SHA、核验过的实际固定 SHA。未成功固定时最后一项为 `null`，错配值另见 `audit.checkout.observed_commit` |
| `allow_tests`、`catalog_status` | 每任务策略和清单状态。`not_reached`、`skipped_unauthorized`、`failed`、`empty`、`registered` 分别表示未到该阶段、未授权跳过、失败、成功但空、已登记 |
| `model_real`、`environment_real` | 前者为真须能观察到指定 SDK 调用、SDK 成功返回和适配器响应。仅有请求时可能为 `null`。后者记录是否核实 B 真实检出及任务登记。二者都不表明整次调查已成功 |
| `versions` | `a_sha/b_sha` 为产品基线，`pr6/pr7` 为原始清单散列。另有 `source_sha256`、`python/httpx/jsonschema/sdk/provider/model` 和依赖入口 `dependency_sha256`。`verified_images` 是经准入探测的集合，`image_ids` 仅含任务执行账本实际出现的 ID。唯一时才填 `image_id`，零个或多个保留 `null`。不据此推测 PR6 的容器实现 |
| `budget` | A 的 `runtime`、`loop` 实际配置及 `read_seconds/tool_input_bytes/tool_output_chars`。与模型、工具、PR4 各自限制逐项核对 |
| `usage` | `model_calls` 是 A 已计入的尝试，`sdk_calls` 是可观察到的 SDK 调用，`tool_calls` 是工具历史条数，`steps` 是轨迹长度。`test_runs` 是已扣的组名额，包含启动未知。`elapsed_ms` 记录受理到清理完成或记录待回收，范围见 `elapsed_scope`，不含启动前配置与离线核验写盘。`estimated_input_bytes` 与 `input_tokens/output_tokens/total_tokens` 分开。缺一轮的某类用量则该类总量为 `null` |
| `status/stop_reason`、`task_status`、`failure_stage`、`accepted_at` | 分别保留循环状态与原因、A 任务状态、调用方故障阶段和可取得的受理时刻。没有循环时保留失败和阶段码。`external_investigation=false`。清理失败不能被较早的正常循环停止掩盖 |

### audit.json

记录与运行相同的身份锚点及以下旁证。授权范围是可信调用方声明，未包含凭据。

- `approval`、`issue_verified`、`github_error_status`、`checkout`、`catalog`。最后一项包含状态、派发与公开 ID、说明和来源。首次简报至多 12 项，清单工具返回范围另查实际行。
- `timing` 是单调时间线。`clock_bound/budget_released` 标记绑定和注销。`budget_queries/b_budget_queries` 分别为所有查询与 B 回调统计，按初始化、会话、清理分段。`reserved_slots/saved_count` 标明最终预留和 A 保存条数。
- `requests` 从 1 开始。`adapter_entered` 指到达适配器输入。`sdk_entered/sdk_calls/sdk_returned/sdk_pending/sdk_ok` 由 CPython 3.12 的 `sys.monitoring` 在实际 `LLMClient.call_sync` 代码边界配合任务上下文记录。监控位被占用时不抢占，未观察值保留未知。不抓栈帧、局部变量、请求正文或供应方内部状态。入口被调用不代表供应方已读，线程超时也不证明已停止。
- 每次请求还记录 `response`、`usage/sdk_usage/usage_reason`、`estimated_input`、超时、上限、工具名、简报清单 ID、实际投影 ID、`history_ids`、Issue 与简报中独立的 HTTP 字面值、上下文截断、解析出的建议动作和 A 的 `turn_action/turn_outcome`。`hypothesis_updates` 仅有编号和状态。未解析、拒绝或未采纳的建议不能写成已执行。未知用量原因包括未派发、未到达 SDK、仍在进行、无可观察返回或未提供。
- `actions` 每条对应 A 的工具历史，包括拒绝和空行。记录工具状态、脱敏参数、耗时、时限、可用秒数、完整返回字符数、证据 ID 及行散列。`reads` 对应实际 PR6 边界，搜索词为 `[withheld]`。`returned_count/retained_count/next_unprojected` 表示本页原数、A 留下的行数和本页第一条未投影位置，最后一项从 1 开始。文本缩短不会单独产生下一位置。`more_pages/scan_complete` 在 A #11 下均未知，不能据此声称真实翻页、扫描到第 701 个文件或搜索完毕。
- `tests` 每条记录一次进入运行层的请求、预留前后状态、释放检索与派发、`b_result`、`runtime_outcome`、`saved`、索引、扣次和执行标识。`started/tests_run` 保留原空值，`invalid_fields` 表示类型或字段错误。拒绝可以有保存记录、无启动、无实际执行号。若 A 拒存，保留原 B 事实，但不会伪造 A 证据行。
- `sandbox` 只记录 PR4 的发现或执行回执，区分是否归属、监督启动、执行标识、镜像、启动、退出、可信失败断言数、已确认例数、最终例数、执行和清理时间。工作进程发现状态与最终登记阶段状态分开。`marker_seen` 仅工作于专用导入对照，未观察为 `null`。
- `cleanup` 包含检索关闭、工作区回收、活动登记、历史归档、副本残留、待处理锁、B 执行账本摘录、未结束的 SDK 和待回收标记。`ledger_checked` 未知时不认定清理通过。仅能证实当前公开接口、回执与账本的范围，缺少 PR6 独立进程、挂载或持有容器的观测时须另验。
- `report_validated` 为清理前 A 校验和可安全导出的结果，`report_source_sha256` 取自调查结果与原始轨迹。`trace_recovered` 表示完成 A 上下文还原及关联。记录不保存完整请求、原始流、私有命令、绝对工作区路径或上游未脱敏异常。

### evidence.jsonl

一条对应一个 A `EvidenceRecord`。工具有零行时只查 `audit.actions`。`source_type` 可为 `listing/match/file/metadata/catalog/test`。源码用相对 `path` 与从 1 开始的闭区间 `start_line/end_line`。列目录不提供行号。测试用 `test_id/test_result_index`，索引从 0 开始。`test_run_id` 是 A 对已启动测试使用的调用编号，底层执行 ID 在 `origin.execution_id`。重复组必须逐次关联。

`excerpt` 为 A 的去敏摘录，最长 512 字符。`tool_excerpt_chars` 是其投影前长度。`truncated` 汇总工具或该层截断，`projection_clipped` 只指该层。`origin.matches` 表示原始返回与 A 实际行的绑定核验。源码另有原始、清洗、工具三层的长度或字面状态，测试另有 B 返回、A 保存及工具是否真的有 `text`。不承诺从摘录恢复未保留的原文。

- `request_index` 为产生证据的调用。行级 `visibility` 取 `per_request`、`no_followup` 或 `unobserved`。没有后续请求时 `requests=[]`，不能判为证据丢失或送达。
- `requests[]` 每条只核对后续一次请求里属于本证据的项。`level=adapter_input` 是实际可观察内容层，`sdk_entered` 独立记录是否到达 SDK。`visibility` 可为 `retained`、`partial`、`id_only`、`missing`、`unobserved`、`mismatch`。`ids` 保留相同指纹合并的集合，`retained_chars` 记录保留长度，`history_id` 单记历史引用。`source_matches` 检查同源及内容前缀。
- `status_retained/count_retained` 核对测试状态和例数。`detail` 反映摘要文本保留程度。`http_status` 只识别相应内容中的显式 HTTP 状态字面值，不从 Issue、历史、测试名、耗时、行号或其他来源借用。`retained` 只表示保留了 A 那条摘录。A #11 当前的测试摘录是状态 JSON，整条保留也可能 `detail=missing`。
- `explicit_refs[]` 仅含后续已接受的 `evaluate` 里模型当次明确写入的 `request_index/evidence_id/hypothesis_id/status/kind`。`kind` 为 `supporting` 或 `contradicting`。继承、自动观察、报告补入和未接受的引用不计。空数组无法说明模型的内部判断。`report_projection` 独立标记 `observation/finding/summary_from_result/http_status`，不能反推模型已读取。

### report.json、report.md、verification.json

A 报告原样保存。结构化文件使用 A 自己的 `version`，完整字段为 `actions`、`budget_exhausted`、`commit_id`、`config`、`consumed_runs`、`elapsed_ms`、`evidence`、`final_plan`、`findings`、`hypotheses`、`initial_plan`、`issue`、`issue_number`、`limitations`、`model_calls`、`next_actions`、`observations`、`questions`、`reason`、`repository`、`state`、`sufficient`、`task_id`、`tests`、`timeline`、`tool_calls`、`version`。保留假设的修订顺序和状态。报告没有 B 的 `run_id`、评分或独立的已确认根因字段。失败、无法验证或触发敏感检查时不补造报告。可读报告由 A 原样生成，离线按同版渲染规则逐字比较。

`verification.json` 记录 `schema_version/run_id/task_id/commit_id`、`report_valid/cleanup_ok/budget_ok`、`checks/gaps/outcome/files`。各核对项 `identity`、`permission`、`sdk_boundary`、`sandbox_receipts`、`settlement`、`provenance`、`clock`、`budget`、`cleanup`、`report` 分别检查归属、任务权限、SDK 边界、沙箱回执、结算、逐层来源、时钟、预算、清理与报告。`true` 表示有对应证据，`false` 表示发现矛盾，`null` 表示证据不足。`consistent`、`incomplete`、`inconsistent` 只描述核验结果。即使一致，仍须处理 `gaps` 里的供应方处理不可见、测试摘要缺失、无后续请求、未显式引用、扫描能力缺口和根因独立判断等限制。

## 最小字段示例

以下是**离线接口测试和结构节选**，故意标为非真实，编号为夹具值。省去部分扩展、旁证和散列，不能直接导入、重放或计分。`offline_interface_data` 只在测试里出现，产品不提供这个运行选项。两次请求计数来自测试构造的上下文，未调用模型。

`run.json` 的核心字段如下。

```json
{
  "schema_version": 1,
  "run_id": "22222222222222222222222222222222",
  "task_id": "11111111111111111111111111111111",
  "repository": "example/parser",
  "issue_number": 7,
  "commit_id": "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1",
  "allow_tests": true,
  "model_real": false,
  "environment_real": false,
  "issue_source": "offline_interface_data",
  "versions": {
    "a_sha": "e65a8bfe1d221771d1c588704fc4e90aeb9bc7f7",
    "b_sha": "6970e967ac424e30875eea501d1e42c975850b91",
    "pr6": null,
    "pr7": null,
    "sdk": "0.1.9",
    "model": null,
    "image_id": null
  },
  "budget": {
    "runtime": {
      "task_timeout_seconds": 120,
      "finalization_reserve_seconds": 20,
      "test_timeout_seconds": 15,
      "max_test_runs": 2,
      "max_tool_output_chars": 4000,
      "model_timeout_seconds": 30,
      "max_model_calls": 8,
      "input_token_target": 40000,
      "max_output_tokens": 1500
    },
    "loop": {
      "max_steps": 12,
      "invalid": 2,
      "repeats": 2,
      "retries": 1,
      "plan": {
        "steps": 6,
        "characters": 3200,
        "field": 240,
        "criteria": 4
      }
    },
    "read_seconds": 5,
    "tool_input_bytes": 2048,
    "tool_output_chars": 4000
  },
  "usage": {
    "model_calls": 2,
    "tool_calls": 1,
    "test_runs": 1,
    "steps": 2,
    "elapsed_ms": 0,
    "input_tokens": null,
    "output_tokens": null,
    "total_tokens": null,
    "sdk_calls": null
  },
  "status": "stopped",
  "stop_reason": "no_useful_action"
}
```

`evidence.jsonl` 的单行示意沿用测试投影。实际还包含 `summary/fingerprint/origin/report_projection` 等。

```json
{"schema_version":1,"run_id":"22222222222222222222222222222222","task_id":"11111111111111111111111111111111","commit_id":"a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1","repository":"example/parser","request_index":1,"invocation_id":"94a15345cd9dbea3-1","evidence_id":"94a15345cd9dbea3-1.0","source_type":"test","tool":"run_registered_test","test_id":"repo_001","test_result_index":0,"test_run_id":"94a15345cd9dbea3-1","path":null,"start_line":null,"end_line":null,"excerpt":"{\"source_type\":\"test\",\"test_id\":\"repo_001\",\"execution_status\":\"completed\",\"test_outcome\":\"failed\",\"started\":true,\"exit_code\":1,\"tests_run\":2,\"duration_ms\":22}","truncated":false,"visibility":"per_request","requests":[{"request_index":2,"level":"adapter_input","sdk_entered":null,"visibility":"retained","retained_chars":158,"ids":["94a15345cd9dbea3-1.0"],"http_status":[],"detail":"missing","status_retained":true,"count_retained":true,"source_matches":true,"history_id":true}],"explicit_refs":[]}
```

同一离线数据经 A 验证的 `report.json` 节选如下。可读文件以 `# Investigation report` 开头。报告中有 HTTP 422，前一行的同源后续摘录没有该值。

```json
{
  "version": 1,
  "task_id": "11111111111111111111111111111111",
  "state": "stopped",
  "reason": "no_useful_action",
  "tests": [
    {
      "duration_ms": 22,
      "evidence_id": "94a15345cd9dbea3-1.0",
      "execution_status": "completed",
      "exit_code": 1,
      "invocation_id": "94a15345cd9dbea3-1",
      "result_index": 0,
      "started": true,
      "summary": "HTTP 422 missing field",
      "test_id": "repo_001",
      "test_outcome": "failed",
      "tests_run": 2,
      "truncated": false
    }
  ],
  "limitations": [
    "Hypotheses are provisional. Causality has not been verified."
  ]
}
```

`verification.json` 的节选展示报告结构可核对、真实来源不满足、预算及清理仍未知的组合。实际文件另含完整 `checks`、`gaps` 和 `files`。

```json
{
  "schema_version": 1,
  "run_id": "22222222222222222222222222222222",
  "task_id": "11111111111111111111111111111111",
  "commit_id": "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1",
  "report_valid": true,
  "cleanup_ok": null,
  "budget_ok": null,
  "checks": {
    "identity": false,
    "provenance": true,
    "cleanup": null,
    "budget": null,
    "report": true
  },
  "gaps": [
    "identity_failed",
    "cleanup_unknown",
    "budget_unknown",
    "test_summary_missing_in_tool"
  ],
  "outcome": "inconsistent"
}
```

## 第 2 轮私有补充

由获批宿主调用原 runner.run。verification.verified_snapshot(Path) 返回同次原生核验的文件名字节映射，含最后的 verification.json。必须另查 checks、outcome、gaps、授权、版本与独立保管。无报告失败可以封存五件，写入中断缺终票不可用。旧包按其原版本复算。

摘要均用 safety.sha(safety.encode(value))，排序键、紧凑 UTF-8 JSON、末尾 LF。批准 Issue 用 [title,body]，audit.issue_object_sha256 用对象 {title,body}。run.input_sha256 用 [audit.target,issue_object_sha256,commit_id]，files_sha256 用按路径排序的 [路径,Git blob SHA-1] 对列表，取自同一 Manifest 的 VerifiedTree。model_settings_sha256 用 [provider,model,budget.runtime]。外部白名单按这些口径独立重算。started_at 至 finished_at 包含装配，accepted_at 取 A 会话，loop_elapsed_ms 到 A 循环结束，usage.elapsed_ms 到回收。clock_id 仅标识已绑定的 BudgetLink。A 内部 context_id 不可见。

audit.plans 按 test_id 记录登记入口、模块和选择，sandbox 中 plan、ran、cases 对照执行与断言，tests 分列 B 返回和 A 保存。reads.reader 仅取本次 PR6 事件白名单，batch_ref 为原事件短摘要。代表行以 ids[0] 为准，displayed_chars 是展示长度，retained_chars 为该 ID 的交集。显式引用 first_request 按假设和方向计，继承由报告历次修订对照。retry_events 是 A 进入重试分支的轮次，不保证再派发。SDK 进入和返回不证明提供方收到内容，adapter_input 不升级。失败用量和缺项派生总数不计可信累计。只读重复探针待 PR6 提供复用点，失去应答后禁止再实发。
