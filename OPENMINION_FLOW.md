# OpenMinion 调查流程

OpenMinion 把调查上下文和工具定义转换为模型请求，再将模型返回的文本、工具提议和用量交回 Agent。调查循环决定哪些动作可以执行。本项目有两条使用同一适配器的路径。

| 观察项 | 双案受控实测 | Cortensor Portal 示例 |
| --- | --- | --- |
| 启动位置 | [controlled.py](src/demos/controlled_cases/driver/controlled.py#L99) 核验单次许可，进入 [session.execute](src/demos/controlled_cases/driver/session.py#L567) | [run_openminion_investigation.py](src/examples/run_openminion_investigation.py) 注入默认适配器 |
| 模型和环境 | DeepSeek 的 `deepseek-flash`，固定样例与隔离测试 | 默认 `oss-20b`，合成题面和内存环境，关闭测试执行 |
| SDK 的工作 | 组装消息和工具结构，调用提供方适配器，执行请求编码，解析回复 | 同一 SDK 调用链，使用 Cortensor Portal 的 OpenAI 兼容接口 |
| 网络边界 | 受控驱动核验 SDK 生成的请求，由独立发送进程发出 | 普通 SDK 传输。未提供凭据或未显式选择实测时拒绝发送 |
| 已核实的范围 | 两案实测共 13 次请求。另有本地模拟传输测试 | 本包核验离线适配与拒绝发送的条件，没有以本次双案结果宣称 Portal 实测 |

## 一轮调查怎样执行

```mermaid
sequenceDiagram
    participant A as AgentLoop
    participant M as InvestigationOrchestrator
    participant S as OpenMinion
    participant P as Model provider
    participant T as ToolExecutor
    participant E as Environment
    A->>M: Context, evidence and remaining budget
    M->>S: LLMRequest with allowed ToolSpec entries
    S->>P: Encoded request via the selected transport
    P-->>S: Text, usage or a tool proposal
    S-->>M: Normalized response
    M-->>A: Proposed decision
    alt Approved tool action
        A->>T: Validate action and scope
        T->>E: Read code or run a registered test
        E-->>T: Source lines or structured test result
        T-->>A: Evidence IDs and observations
    else Plan, evaluation or stop
        A->>A: Validate the decision and update state
    end
```

1. **构造上下文。** [investigate](src/agent/investigation.py#L79) 为当前任务组装会话、工具和上下文。[AgentLoop](src/agent/loop.py#L328) 控制轮次，[编排器](src/agent/orchestrator.py#L53) 把剩余预算、允许的动作和已见证据交给模型。
2. **调用 SDK。** [OpenMinionAdapter](src/agent/openminion_adapter.py#L124) 通过 `LLMCTL.from_config` 建立客户端，将工具描述映射为 `ToolSpec`，以 [client.call_sync](src/agent/openminion_adapter.py#L155) 发起生成。随后把 SDK 回复归一化，并关闭控制器。
3. **保留请求边界。** 双案的 [CheckedSDK](src/demos/controlled_cases/driver/boundary.py#L278) 在 SDK 编码后检查请求。[wire.py](src/demos/controlled_cases/driver/wire.py#L51) 校验最终字节，[sender.py](src/demos/controlled_cases/driver/sender.py#L297) 处理传输。`sdk` 离线模式使用替身，真实请求只在获准的受控路径发出。
4. **执行工具提议。** [ToolExecutor](src/agent/tools.py#L183) 检查参数、权限和任务版本。仓库读取通过只读接口完成。测试必须已登记，并由 [TaskRuntime](src/agent/runtime.py#L224) 检查配额。模型不能直接执行 shell 或修改仓库。
5. **评估和停止。** 工具返回的证据进入下一轮上下文。[ReportValidator](src/agent/report.py#L278) 验证引用并生成报告，不为排版额外调用模型。双案独立评分在任务结束、资源释放后进行。

## Cortensor 开发者如何使用

对收到新 Issue 的维护者，最有用的交接是知道先检查哪一行、如何复现，以及现有证据还缺什么。先用固定输入离线检查报告和工具约束，再按需把模型换成 Portal，保留相同的调查逻辑。对 SDK 开发者，工具提议、超时和错误格式都能用独立的离线用例复查。

按 [README](README.md) 在交付包根目录安装依赖，从根目录开始执行下面的步骤。先检查拒绝发送的保护条件。

```powershell
.\.venv\Scripts\Activate.ps1
Set-Location src
python -B -X utf8 -m examples.run_openminion_investigation
```

省略 `--live` 时退出码应为 2，并提示没有发出请求。该检查不需要密钥。**下面是单独的可选付费操作。** 由操作者通过受信任的密钥管理工具向当前进程注入 `CORTENSOR_API_KEY`，确认同意发送合成题面和最多 8 次可能计费的模型请求后，才运行这一条命令。

```powershell
python -B -X utf8 -m examples.run_openminion_investigation --live --format json
```

模型输出可能变化。检查 JSON 中的停止原因、证据与建议。退出码 0 表示正常结束，可能仍需用户补充资料。退出码 1 表示错误或达到上限，2 表示参数或配置问题。不要把密钥写入项目文件、命令参数、日志或屏幕演示。

双案受控模式还有独立的任务许可、路径绑定、模型请求检查、镜像和评分参考要求。上述 Portal 命令仅用于独立示例。实际调用证据见[脱敏记录](evidence/verified-runs.json)。
