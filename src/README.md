# GitHub Issue Investigation Agent

使用 OpenMinion 和 Python 构建代码问题调查 Agent。输入一个 Python 仓库和一条 Issue，Agent 通过搜索代码、读取片段和运行指定测试收集证据，输出可复核的调查报告与工具调用记录。

## Cortensor Hackathon 5

When page two repeats page one, which expression is worth inspecting? This Python agent follows
an issue through a pinned source snapshot, records the lines it reads, compares explanations and
produces a Markdown or JSON report. If the only evidence is an unrelated failing test, the report
asks for reproduction details. The agent cannot edit a repository or open a pull request.

**Demo scope** — The runnable commands use fixed, synthetic GitHub issues and an in-memory
Environment. You can choose scripted model replies or explicitly request live Cortensor inference
through OpenMinion 0.1.9. Arbitrary GitHub URLs are unavailable in the demo. Step 4B remains
pending. No live inference, public submission or sandbox acceptance is claimed.

## Quick start

Use Python 3.12 from the source root, including the tests directory for synthetic fixtures.
Create a virtual environment with `python3.12 -m venv .venv` on POSIX or
`py -3.12 -m venv .venv` on Windows. Activate with `source .venv/bin/activate`
or `.\.venv\Scripts\Activate.ps1` in PowerShell. If your console uses a legacy encoding,
set `$env:PYTHONUTF8 = "1"` in PowerShell before running Python.

```console
python -m pip install -r requirements.txt
python -m examples.run_fake_investigation
python -m examples.run_fake_investigation --fixture symbol --format json
python -m examples.run_fake_investigation --fixture baseline
```

After dependency installation the above investigations need no credentials or network.
The default pagination fixture takes six model decisions and two tool requests. Look for
these excerpts in the output.

```text
Page two repeats page one
pages.py lines 2–2
offset = (number - 2) * size
Page two may compute offset zero
sufficient_evidence
```

The offset is a provisional explanation. Follow each evidence link to the tool invocation
and compare it to the pinned commit. The baseline fixture instead records completed / failed
and asks which input triggers the crash.

## Explicit live inference

Use a secret manager to inject `CORTENSOR_API_KEY` into the process environment. Check presence
without displaying its value, then run the second command only when you authorize spending.

```console
python -c "import os; print('configured' if os.getenv('CORTENSOR_API_KEY') else 'missing')"
python -m examples.run_openminion_investigation --live
```

This sends synthetic pagination data to Cortensor Portal through the installed SDK.
It can use up to eight billable calls. Tests are disabled in live mode. No scripted model
fallback is used. Responses, latency and stop reason may vary. Omit `--live` to check the
guard without sending a request. Both runners support `--format json`. Stdout is the report
and stderr identifies the mode. Exit 0 means a normal triage stop, including uncertainty,
1 a failure or limit and 2 a configuration or argument error.

## Architecture and safety

TaskRuntime initializes one session, deadline and pin. InvestigationOrchestrator builds a
bounded context. The adapter returns typed proposals. AgentLoop validates the plan and
decides whether to dispatch. ToolExecutor checks the task, commit, schema and permissions.
Only Runtime can authorize a registered test. Evidence goes back into context, and the
report validator checks citations against stored records without an extra model call.

The six tools cover listing, literal search, bounded reading, metadata, catalog and
registered tests. There is no shell, unrestricted file reader or write tool. Never run
untrusted repository code on the host. Actual discovery, checkout verification, symlink
confinement, resource limits, process termination and cleanup require Developer B's
reviewed service. Prompt injection and redaction remain areas for adversarial testing.

## Verification

```console
python -m unittest discover -v
python -m unittest tests.test_report tests.test_evaluation tests.test_delivery -v
python -m evaluation.run_benchmarks
python -m evaluation.run_benchmarks --format json
```

Each benchmark command runs 30 offline cases twice. Passing means matching an expected
outcome, including controlled failure. These scripts measure orchestration behavior with
known proposals. They cannot measure live reasoning accuracy. Next work includes the
real Environment gate, independent benchmark ground truth and live-model evaluation.

- [OpenMinion call sequence](OPENMINION_FLOW.md) and [SDK verification](BUILDING_BLOCKS_TESTED.md)
- [Investigation decisions](INVESTIGATION.md) and [tool schemas](TOOLS_AND_CONTEXT.md)
- [Report and metric definitions](EVALUATION.md)
- [Engineering lessons](WHAT_WE_LEARNED.md) and [demo recording guide](docs/DEMO_SCRIPT.md)

## 早期独立示例

以下 API 兼容性示例和 DeepSeek 工具示例用于早期验证。上方调查流程使用 Cortensor Portal。

## 本地运行

在 Windows PowerShell 进入仓库根目录，使用 Python 3.12 创建虚拟环境并安装示例依赖。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\examples\api_repair_effect_demo.py
```

这个离线示例会分别验证旧客户端、错误补丁和正确补丁。输出中的旧版和错误补丁应显示 `FAIL`，正确补丁应显示 `PASS`。

要运行真实模型的工具回执示例，先在本机通过 OpenMinion `setup` 配置模型，并设置相应环境变量。现有示例使用 DeepSeek，从 `DEEPSEEK_API_KEY` 读取密钥。运行步骤见 [工具调用示例](examples/README.md)。

## 两人协作

- Agent 运行侧负责 OpenMinion 接入、任务与报告格式、工具调用记录。
- 仓库与验收侧负责代码搜索和读取、受控测试执行、可复现案例和独立验收。
- 各自在功能分支提交，开 Pull Request 合入 `main`。第一次联调先验证真实模型是否能调用多个工具、引用执行证据并提交可复核的报告。
