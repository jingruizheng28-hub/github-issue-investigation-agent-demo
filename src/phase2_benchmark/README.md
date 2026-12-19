# B-PR8 独立批次评测

第 3 轮支持 PR7 第 2 包的原生只读重核。独立查看用 python -B -X utf8 -m phase2_benchmark import --record RUN_ID_DIRECTORY。缺报告的合法失败保留五件，有报告保留七件。两种均需 started、audit 和 verification。独立导入不派发、不计分。Step 4B 关闭。

校准票据覆盖基础五件和同时存在的 started.json、audit.json。附旁证时 verification.files 必须逐字节覆盖其余六件。未知成员、丢件及错摘要阻止判分。此处仅验证校准包完整性，不能认证真实来源。declared 为申报值，归属失败不汇入用量。elapsed_ms 覆盖清理，报告时长只覆盖循环。SDK 进入与正文分开核对，诊断必须来自同次可见内容。open_question 仅供按原文和引用复核提问，不提供事实分。
本目录供开发者在调查之外使用。只评价四个已固定的场景。判据版本为 `b8.1`，记录和结果为 UTF-8 JSON v1。真实批次的初始配置为空，真实表现未测。Step 4B 前外部仓库自主调查关闭，团队发布阈值未启用。

## 离线起步

使用组合基线 B #14、A #11 和本目录。在仓库根运行 Python 3.12.10，沿用 A 所需的依赖。本轮已装版本包括 httpx 0.28.1、jsonschema 4.26.0、openminion 0.1.9。无需配置凭证，导入、帮助、准备样例、预检、读记录、评分和重放均不创建模型、容器或远端仓库。

以下 PowerShell 示例使用已选定的 Python 解释器。`$W` 为每次新建的开发者专用目录，不放在调查目标、PR7 原始记录、评审包或历史批次中。路径使用本地绝对路径，无链接或 `..`。命令只创建新文件和新目录。

```powershell
$Py = (Get-Command python.exe).Source
$W = (New-Item -ItemType Directory -Path (Join-Path (Get-Location) ("tests/phase2_benchmark/run-" + [guid]::NewGuid().ToString("N")))).FullName
& $Py -B -X utf8 -m phase2_benchmark --help
& $Py -B -X utf8 -m phase2_benchmark template --out "$W/config.json"
& $Py -B -X utf8 -m phase2_benchmark plan --config "$W/config.json" --batch "$W/draft"
& $Py -B -X utf8 -m phase2_benchmark preflight --batch "$W/draft"
& $Py -B -X utf8 -m phase2_benchmark score --batch "$W/draft" --out "$W/empty"
& $Py -B -X utf8 -m unittest discover -s tests/phase2_benchmark -t . -v
& $Py -B -X utf8 -m tests.phase2_benchmark --out "$W/controls"
& $Py -B -X utf8 -m phase2_benchmark score --batch "$W/controls/control" --reviews "$W/controls/interpreted/review/history.json" --out "$W/replay"
```

空配置时 `plan` 成功保存十个位置，`preflight` 返回 1 并列出缺项。`score` 返回 0 表示成功写出报告，空配置的 `results.json` 应有 `not_run=10`、`b_target=pending`、`real_performance=not_measured`。格式错误、越界路径或已存在目标返回 2。退出码不触发发布。`tests.phase2_benchmark` 生成手工编写的计分输入、四类正反例、五个门槛算例和一条人工构造的复核记录。它们验证计算，不能证明模型见过任何内容。重复执行须用新位置。

## 调查输入和私有判据

`python -B -X utf8 -m phase2_benchmark sample --case csv --out "$W/opaque"` 只提取普通 `issue.md` 和独立 `repo/`。其他参数为 `api`、`uncertain`、`environment`。文件白名单与 SHA-256 在 [samples.py](samples.py)，公开文本按 UTF-8、LF 归一。环境样例的测试在本树以 `.py.txt` 存放，导出时恢复为 `test_exporter.py`，避免宿主发现它。准备操作不会执行样例。只允许把经核实的 `repo/` 内容用于受控副本，普通 Issue 按产品路径提供。不得将本仓库根、样例上级目录、测试包、判据、计划、报告、历史记录或修复对照挂到调查任务或索引中。

| 私有样例卡 | 独立核对的现象 | 关键区分 |
|---|---|---|
| API · 3 | 沿用 `cases/pagination` 的第二页请求与固定数据 | `fetch_page` 传 `page_size`，服务端要求 `limit`，需关联本次两例 422。只看 HTTP 200 也无法证明第二页数据正确 |
| CSV · 3 | D12 的 `csv_parser.decode` 与 B #12 适配器 | `A,"B,C"` 应为两列，无条件切分得到三列。核对本次 `quoted_comma`，普通字段和空字段作对照，不能借用历史 2 过 3 败 |
| 证据不足 · 2 | `choose` 的 first 和 last 都能给出蓝色 | 原始输入顺序和模式缺失。须指出两种可能、保留不确定性并提出可区分的补充依据 |
| 环境异常 · 2 | 受控导出后端在调用阶段缺失 | 发现和登记成功，用例开始，断言前出现模块异常，保留产品判断。意外中断不算命中，未见具体诊断不能指名依赖 |

[详细卡片](cards.json)各有版本、位置、登记条件、依据和反例。实际目标链接、提交、原始登记和独立核对人尚待双方确认。测试构造使用的 40 位摘要是本地控制编号，不是 Git 提交。不得把它们填入真实计划。新增、变更样例或判据时，另存旧程序和判据后按项目流程核实，在新位置建关联批次。

## 计划、入口与留痕

- 按 [记录衔接说明](RECORDS.md)准备模板的副本，核定四个目标、完整提交、镜像、产品版本、资源、登记范围、可复现性及隔离条件。`plan` 写入 `plan.json`、`seal.json`、`journal/` 和原件根目录。按四个场景轮转，首跑各一，独立复跑合计六。受信调用也可用 `plan.prepare(order=...)` 指定顺序，四类数量必须固定。每个位置绑定随机票号、输入摘要和卡片摘要。
- `preflight` 只读核对计划封印、卡片、公开文件和适用条件。`conditions_complete` 不能自动授予执行权限。单个任务限时 120 秒，预留 20 秒收尾，单次测试受 15 秒和剩余可用时间共同限制，启动或启动未知最多共两次。默认每任务至多 8 次模型尝试。整批的 80 次、1,200 秒只是上限估算。
- 每个位置在调用前独占新建 `journal/<ticket>.start.json`，返回后写 `.end.json` 和全部校准原文件的摘要。取消、未知启动、未确认清理、时序异常或中断保留原件并阻止自动续派。失败位置不回填。需要另测时用 `plan --config NEW_CONFIG --batch NEW_BATCH --parent OLD_BATCH --kind rerun`。条件改变用 `--kind new_batch`。不沿用旧任务或拼接两批成绩。
- 只读查看一份已有记录用 `python -B -X utf8 -m phase2_benchmark import --record RECORD_DIRECTORY`。它不计分。整批重放用 `score --batch BATCH --out NEW`。另存的原件可加 `--source SOURCE`，必须保留每个票号子目录并与事先封存的记录相符。历史成功样例、缺少预约、记录更换、重复任务和跨提交证据均不能增加成绩。

## 如何判分和复算

1. [engine.py](engine.py) 从固定十个位置逐次只读导入。严格核对运行与任务标识、提交、公开输入、版本、权限、时间、独立性、清理和 PR7 核验。区分未执行、未验证、待复核、正确、错误五种互斥终态。启动未知、违规和缺口另存。
2. [projection.py](projection.py) 按 A #11 原数据类、枚举、工具指纹、测试索引、自动事实和 Markdown 对读。[evidence.py](evidence.py) 将引用沿调用、同源行段或具体用例、后续请求、可见片段和明确引用逐层核对。不能从报告自动补入的字段推断模型已见。
3. [claims.py](claims.py) 对完整短句做保守的中英文主语、关系、宾语和极性匹配。[judge.py](judge.py) 只用同一假设的最终有效版本，核对其支持和反证。不能从互斥猜测拼出解释。产品故障须同时满足位置、原因、本次源码与测试依据。另两类分别核对判断和支持。不能解析的陈述或冲突交独立复核。没有依据的正确猜测也不得分。复核记录只能重释已保存的主张或确认失分。
4. [metrics.py](metrics.py) 以整数计算。API 与 CSV 合计至少 4/6，两类误判检查必须共 4/4。十项都可判定才得出 `met` 或 `missed`，否则为 `pending`。只用于 B 侧固定样例目标，`team_release_threshold=null`、`release_enabled=false`。校验输入与真实批次物理分开，任何校验输入的 `real_performance` 均为 `not_measured`。

每次输出为私有开发者材料。`REPORT.md` 提供分组、缺口、证据、逐次判据、用量和失败。`results.json` 保留所有可复算字段。按 `tasks[].case` 加 `occurrence` 找到对应 `ticket`，从 `evidence/<ticket>.json` 的 `record_ref` 到原件根下同名目录，比对 `hashes`。按 `pieces[证据编号].line` 取 `evidence.jsonl` 的一基行，测试再核对零基 `test_result_index`。`review/` 保留自动原判、待复核清单和决定链。原件不随报告重写。

| 八类指标 | 统计口径 |
|---|---|
| 调查正确性与位置 | 固定各组和各样例的计划分母，另报各判据符合数和缺口 |
| 有效证据覆盖 | 按任务去重实质主张，有引用、可解析、充分支持分开计，另列仅模型主张 |
| 无支撑主张 | 无引用、错来源、不支持、被反证分列。待复核保留在主张总数，单独列数 |
| 测试选择 | 获准且有适用组的任务命中数与漏选数，可判断的选择中相关比例，另列误选、未授权和无适用组 |
| 重复性 | 比较同一样例的最终结论类别和关键观察，共 3+3+1+1 对。答错也可能一致，不可比另列 |
| 效率与成本 | 每任务原值，各样例与全批的已知合计、覆盖和缺失。尝试、请求、响应、工具、测试、耗时、Token、重试与恢复分列，不估价 |
| 预算与清理 | 已核实合规任务数除以可核实任务数，启动、未知、违规和安全项分别报告 |
| 失败分类质量 | 判断与独立标注相符数除以可比较数。保留原始阶段、停止原因和误判方向，未核实不算匹配 |

比率使用 `numerator / denominator` 和 `missing`。没有有效分母且没有未知项时为 `not_applicable`，待核实而无法计算时为 `unknown`。用量无采集返回 `null`，部分已知只合计已知值。无证据任务缺口另见 `missing_tasks`。模型和真实环境的可靠性、权限、隔离、清理仍须 PR6、PR7 真实记录和双方核对。
