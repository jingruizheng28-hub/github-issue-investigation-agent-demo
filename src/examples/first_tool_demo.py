"""Verify one real OpenMinion model run and an observable Python tool call."""

import os
from pathlib import Path

from openminion import Agent, ProviderError, tool


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / ".openminion" / "agents.json"
tool_calls: list[tuple[int, int]] = []


@tool(idempotent=True)
def add_numbers(a: int, b: int) -> int:
    """Add two integers and return their exact sum."""
    result = a + b
    tool_calls.append((a, b))
    print(f"[TOOL_CALLED] add_numbers(a={a}, b={b}) -> {result}", flush=True)
    return result


def main() -> int:
    if not CONFIG_PATH.is_file():
        print("找不到项目配置，请先完成 OpenMinion setup。")
        return 1
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        print("当前窗口未设置 DEEPSEEK_API_KEY，请先在本机输入密钥。")
        return 1

    os.environ.setdefault("OPENMINION_HOME", str(PROJECT_ROOT))
    os.environ.setdefault("OPENMINION_DATA_ROOT", str(PROJECT_ROOT / ".openminion"))
    print("[START] 请求真实模型调用 add_numbers，计算 137 + 286。", flush=True)
    try:
        with Agent(
            config_path=str(CONFIG_PATH),
            instructions=(
                "你正在测试 Python 工具调用。计算加法时必须调用 add_numbers，"
                "收到工具结果后，再用一句中文回答。"
            ),
            tools=[add_numbers],
        ) as agent:
            result = agent.run("请调用 add_numbers 计算 137 加 286，并告诉我结果。")
    except ProviderError as exc:
        print(f"[FAILED] 模型服务调用失败：{exc}")
        return 1

    print(f"[MODEL_REPLY] {result.text}")
    if not tool_calls:
        print("[NOT_VERIFIED] 未观察到 Python 工具执行；仅有模型回答还未完成验证。")
        return 2
    print(f"[TOOL_EXECUTION_OBSERVED] 已观察到 {len(tool_calls)} 次本地 Python 工具调用。")
    print("此标记只确认函数执行；模型是否正确使用结果，需要进一步核对。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
