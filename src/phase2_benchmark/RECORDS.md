# B 内部记录衔接 v1

第 3 轮支持 PR7 第 2 包的原生只读重核。独立查看用 python -B -X utf8 -m phase2_benchmark import --record RUN_ID_DIRECTORY。缺报告的合法失败保留五件，有报告保留七件。两种均需 started、audit 和 verification。独立导入不派发、不计分。Step 4B 关闭。

校准票据覆盖基础五件和同时存在的 started.json、audit.json。附旁证时 verification.files 必须逐字节覆盖其余六件。未知成员、丢件及错摘要阻止判分。此处仅验证校准包完整性，不能认证真实来源。declared 为申报值，归属失败不汇入用量。elapsed_ms 覆盖清理，报告时长只覆盖循环。SDK 进入与正文分开核对，诊断必须来自同次可见内容。open_question 仅供按原文和引用复核提问，不提供事实分。
原生读取以 phase2_runtime/record-v1.md 和 native.py 为准。原件不增补校准字段。PR7 第 2 包的 adapter_input、代表行、保留长度和显式引用只作对应层证据。缺 SDK 内容保留未验证，缺上下文实例身份阻止续派。以下扩展格式仅说明既有校准输入。

## 两层校验

[records.import_record](records.py) 只读一个本地目录的五个基础文件和可选的完整旁证对。它检查最小结构、身份、类型和有限长度，不需要计划，也不认定成绩。未知用 JSON `null` 表示。拒绝重复 JSON 键、非有限数、过深对象、文件链接及超限输入。禁止把原始提示词、终端输出、访问密钥或用户绝对路径放入这些文件。原件必须先由 PR7 去敏。

| 文件 | 共同最小内容 | 本端上限 |
|---|---|---:|
| `run.json` | `schema_version=1`、`run_id`、`task_id`、`repository`、`issue_number`、`commit_id`、`allow_tests`、`model_real`、`environment_real`、`issue_source`、`versions`、`budget`、`usage`、`status`、`stop_reason` | 256,000 字节 |
| `verification.json` | `schema_version=1`、相同运行、任务、提交、`report_valid`、`cleanup_ok`、`budget_ok`、`checks`、`gaps` | 512,000 字节 |
| `report.json` 与 `report.md` | 同一 A `ReportValidator` 的原始结构和可读投影。不得添加计分字段 | 各 1,024,000 字节 |
| `evidence.jsonl` | 一证据一行。运行、任务、提交、`invocation_id`、`evidence_id`、`source_type`、`excerpt`、`truncated`、`requests`、`explicit_refs`，另带相应定位字段 | 2,000,000 字节、1,024 行、每行 128,000 字节 |

- `versions` 至少有 `a_sha`、`b_sha`、`pr6`、`pr7`、`sdk`、`model`、`image_id`。`usage` 至少有 `model_calls`、`tool_calls`、`test_runs`、`elapsed_ms`、`input_tokens`、`output_tokens`。用量为非负整数或 `null`，布尔值不可充数。可追加 `model_requests`、`model_responses`、`tool_executions`、`retries`、`recoveries`，缺项按未知处理。
- `file` / `match` 保留 `path`、`start_line`、`end_line`，行号从 1 开始，含首尾。`test` 保留 `test_id`、`test_result_index`，后者从 0 开始。其他来源沿用 A 的 `listing`、`metadata`、`catalog`。保留去敏摘录与裁剪标记。`requests` 和 `explicit_refs` 保留数组，确实没有后续请求或明确引用时使用空数组。记录遗失应在核验缺口标明。
- `checks` 在导入层可为对象或数组，`gaps` 为数组。布尔核验只认 JSON `true`。缺项、未知、核验失败和出现未清缺口均不能直接得分。导入成功不会补写原件、生成预约或发起调查。

## 批次配置与宿主边界

使用 `template` 生成配置。在新文件内填写已经独立核实的值。所有 SHA-256 字段用小写十六进制，Git 提交为完整 40 位。普通对象摘要按 `storage.canonical` 的 UTF-8 JSON 计算，键排序、无多余空格、保留 Unicode。所有原件摘要按原始字节计算。已批准样例的文件摘要先统一 CRLF 到 LF。

| 配置 | 约束 |
|---|---|
| `versions` | 六个产品版本字段与实际一致，镜像按目标固定。`a_sha` 和 `b_sha` 默认是组合基线两端 SHA。PR6、PR7、SDK 和模型须另行核对 |
| `model_settings_sha256` | 受信宿主的去敏模型设置摘要，不能放凭证或完整请求 |
| `targets.<case>` | 四个目标各有同仓 GitHub `repo_url` 和 `issue_url`、`commit_id`、`image_id`、`issue_source=controlled`、`allow_tests`、`catalog`。禁止以本产品库作目标，离线保留命名空间不能进入真批次 |
| `issue_sha256`、`files_sha256` | 分别为标题和正文对象、相对文件名到内容摘要映射的指纹。模板按已固定公开样例生成，不接受任意替换 |
| `record_id`、`checks` | 独立核对记录编号。`pin_verified`、`reproduction_verified`、`label_checked`、`isolation_checked`、`catalog_checked` 须逐项有依据，初值为空。声明不能代替双方核对和授权 |

`catalog` 是实际登记组数组，元素为 `{"test_id":"adapter_csv","entry":"csv_parser.decode","cases":["plain","quoted_comma"]}` 这样的三字段对象。清单与本次记录按实际顺序比对，评分依据内容。禁测目标清单为空。CSV 可为 `adapter_csv_002` 等真实编号，至少登记 `quoted_comma`，按实际子集核对。分页组 `pagination_repro` 必须对应 `check_pagination`，环境组 `repo_NNN` 对应 `test_exporter`。兼容受控短名及 PR3 的 `check_pagination.CatalogPaginationTests.test_first_page`、`check_pagination.CatalogPaginationTests.test_second_page`、`test_exporter.ExportTests.test_two_rows`。选择、实际回执和可见诊断先按原 ID 对齐，再在判据内部归一。重名或随意截掉模块前缀不通过。

`plan.prepare` 默认创建 `real` 道，原件根为 `pr7/`。开发校验使用 `calibration` 和 `check-inputs/`，强制 `calibration=true` 且两项真实标志为假。校验输入的版本和目标使用独立保留值。不要把人工记录改标为真。计划票号由评测侧随机生成，事先写入封印，不能从已完成记录倒推或补开。


真实通道仅由可信宿主调用 dispatch_one(batch, NativeHost(...), grant)。控制文件统一置于同一受保管的专用目录，目录下 b8-reservations 串行登记跨批次占用。不得更换控制根规避未释放状态。数据目录独立、空且每次新建。宿主须核实版本清单、外部批准和授权存储，禁止调查进程写入。PR7 只接收 Target、控制文件、三份来源清单和隔离路径，自行核对 GitHub Issue。原件放在 pr7/票号/run_id/。封存后重算全部检查再决定能否续派。中断、缺件或安全未知均停留原位，交独立复核。

## 对照本次计划的附加依据

[engine.evaluate](engine.py) 按计划顺序只读核对。以下为 B 侧附加事实，均留在调查外的存档层。

- `run.json` 的 `repository` 使用 `owner/repo`。验证 `input_sha256` 为六字段普通输入的指纹，`files_sha256`、`model_settings_sha256`、`catalog` 和版本与计划一致。`context_id`、`workspace_id`、`clock_id` 及任务、运行分别唯一。`started_at`、`finished_at` 为带时区 ISO 8601，落在事先预约与返回之间。`stage` 可保留发生阶段。`status` 和 `stop_reason` 与 A 报告的 `state` 和 `reason` 一致。明确未启动用 `not_run` 或 `not_started`，与已调用的用量冲突时列为未验证。未核实状态不算已启动。
- `budget` 按本版 `dataclasses.asdict(agent.budget.BudgetConfig())` 完整保存，含 120/20/15 秒、2 次测试、单次输出 4,000 字符、8 次模型尝试等。时限、用量和 A 报告交叉检查。`usage.test_runs` 记录实际扣除的名额，已确认启动与未知启动分列，测试组中用例数不改变扣次。
- `verification.json` 的 `checks` 在本端计分时查对象中的 `isolation`、`permission`、`fresh_context`、`redaction`、`start_known`、`source_verified`、`model_trace`、`tool_trace`、`catalog_verified`、`timing`、`output`。`gaps` 保留未清核验缺口。PR7 实时报告校验、清理及预算须独立证实。PR8 只做离线投影和一致性复核，无法代替实时会话校验或权限审计。
- 可在 `verification.test_attempts` 逐次保存预留和结算，包括 A 拒存的情况。每项有运行、任务、提交、`invocation_id`、`test_id`、`started`、`tests_run`、`execution_status`、`test_outcome`、`exit_code`、`result_index`。索引为空表示未存入报告。拒绝须有 `reason_recorded=true`，失败断言须有 `assertion_verified=true`，通过须有 `all_passed=true`。启动未知保留 `null`、例数未知、无退出码、`error / inconclusive`，先扣一次，停止续派。已启动后超时或出错且有可信失败断言时保留失败。明确未启动才释放配额。没有附加回执时按 A 已保存测试和扣次对读，数量对不上保留缺口。
- 报告按 A #11 原类型重建，核对身份、Issue、动作、调用、来源指纹、时间线、观察、发现、假设变更、测试索引与 Markdown。A 的 `_markdown` 等为该版本内部投影，升级后需锁定版本并复跑。没有 A 原始字段支撑的资料只放在 B 层。导入器兼容额外 B 字段，报告字段严格沿用 A。

## 证据链和内容判据

`requests` 每项写 `request_index`、`visibility`、`level`（也读 `observable_level`）、`retention` 和实际 `retained_excerpt`。本端计分以 A 时间线中从 1 开始的请求轮次对齐，须晚于工具调用，不能把后来的信息用于更早的判断。只在 `sdk_input` 或 `provider_request` 层实际 `visible`，且 `full` 或 `partial` 保留了对应语义片段时，计相应事实。只有编号、不可见、已知没有后续调用均不补入正文。未知核验层级须保留为缺口。SDK 侧的可见记录不能证明服务端接收。

`explicit_refs` 元素含 `request_index`、`hypothesis_id` 和 `relation`，关系为 `supporting` 或 `contradicting`。须对应已接受的 `evaluate` 轮次和报告内实际引用。报告自动投影与用户 Issue 不替模型形成引用。去敏源码以同提交公开文件逐行核对，裁剪后只支持保留下来的部分。

测试行的 `test_result` 需给出 `execution_status`、`test_outcome`、`started`、`tests_run`、`exit_code`、`duration_ms`、去敏 `summary`、`truncated`、`stage`、`cases`。另核 `effective_timeout_seconds`、`remaining_ms`（扣收尾前）、`stdout_chars` 和 `stderr_chars`。用例带 `id`、`outcome` 及同源断言或诊断。只核实际登记范围，不保存原始流。

| 可证明的事实 | 额外核对 |
|---|---|
| 两页请求均失败 | `stage=case`，两条真实用例均失败，`http_status=422` 且 `missing=limit` |
| 引号内逗号 | `quoted_comma` 的输入、期望、实际三项、失败状态与可见字段逐一一致 |
| 计划内环境中断 | `stage=case`，已启动，`error / inconclusive`，对应方法出现 `ModuleNotFoundError`、模块 `sheet_backend_ext` 且 `assertion_reached=false` |

若有独立验证的可见用例诊断，保存 `retained_diagnostic` 和 `diagnostic_verified=true`。本端接受与同源摘要相等且能逐字段对读的紧凑 JSON 用例数组，兼容首批校验输入的紧凑句式。无法核对细节只保留组级事实。**A #11 的实际工具行只有状态和计数，不能以事后写入的 TestCitation.summary 冒充可见诊断。** 对这个 A 版本的真实记录，声明额外可见诊断会被拒绝。完整分页客户端 L7 在本版过滤后为 `[redacted]`，只能定位，不能据此给出发送参数的内容分。含窄窗口或详细诊断的正例只检验判据，不承诺当前模型能见到这些片段。

## 待复核与重算

`review/pending.json` 按票号给出 `basis`、待判短句 `clauses`、冲突和保留解释。独立核对同一版本、主张、原文与反证后，在新文件建立 `{票号: [决定, ...]}`。参阅 [首版复核流程](judge.py) 和 [对照数据生成器](../tests/phase2_benchmark/__main__.py)。仅处理原自动待复核项，不能改变未执行或安全缺口。

| 决定字段 | 填写方式 |
|---|---|
| `basis` | 完整复制待判项原依据，含任务、运行、提交、卡片、五文件和自动判定摘要 |
| `reviewer_id`、`reason` | 核对人标识和去敏理由，说明同源依据、反证及决定，8 至 800 字符 |
| `checked_refs` | 对最终未被否定假设的支持与反证 ID 去重后排序，不得加减 |
| `decision`、`interpretations` | `interpret` 时按短句键逐项给出 [BY_CODE](claims.py) 已有命题编号数组，程序复算支持度。`incorrect` 时填空对象并保留失分理由 |
| `previous_sha256` | 首条为空，其余为前一条完整决定的规范 JSON 指纹 |

`score --reviews HISTORY --batch BATCH --out NEW` 重建报告，保留 `automatic.json`、`pending.json` 和 `history.json`。原始文字、原件和旧判决均不原地修改。旧凭据、未覆盖主张或越权更改引用会使重算失败。未解的实质冲突仍待复核。本地封印和哈希用于核对内容变化，不证明记录生成者的身份。目录、预约和签发者必须在模型与被调查代码都无法访问的受信存储上。
