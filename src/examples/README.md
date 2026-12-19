# 第一次 SDK 工具调用验证

这里记录了仓库调查 Agent 使用 OpenMinion 调用本地 Python 工具的前置验证。

## 已完成的前置工作

- 已安装 OpenMinion。
- 已配置 DeepSeek，并通过连接测试。

## 运行

在项目根目录、已设置 DEEPSEEK_API_KEY 的 PowerShell 窗口中执行：

```powershell
.\.venv\Scripts\python.exe .\examples\first_tool_demo.py
```

运行会调用真实模型，并消耗 DeepSeek API 额度。

## 验证标准

- 出现 `[TOOL_CALLED]`，表示本地 Python 函数实际执行。
- `[MODEL_REPLY]` 展示模型最终回答；137 + 286 的正确结果是 423。
- `[TOOL_EXECUTION_OBSERVED]` 只表示本次运行观察到了函数执行，不代表模型正确使用或描述了工具结果。

只有模型给出答案，而没有工具执行记录时，示例会输出 `[NOT_VERIFIED]`。

共享结果时保留上述执行记录即可，密钥留在本机。

## 工具结果回传验证

首次加法测试出现了模型否认工具调用、执行记录却显示成功的情况。进一步验证时运行：

```powershell
.\.venv\Scripts\python.exe .\examples\tool_receipt_demo.py
```

工具会在执行时生成一个随机 receipt 编号。模型需要在最终回答中带回正确加法结果和完整编号，才会输出 `[VERIFIED]`。

该验证证明最终回答能够引用本次工具产生的信息；完整调用协议仍以 SDK 的事件和请求记录为依据。结果保存在本机 `.openminion/demo-checks/`，不包含 API 密钥。
