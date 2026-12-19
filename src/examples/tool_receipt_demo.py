"""Verify that a model reply contains information produced only by a tool."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from openminion import Agent, ProviderError, __version__, tool


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / ".openminion" / "agents.json"
observations: list[dict] = []


@tool(idempotent=False)
def add_numbers_with_receipt(a: int, b: int) -> str:
    """Add integers and return JSON with sum and a fresh receipt identifier."""
    item = {"a": a, "b": b, "sum": a + b, "receipt": uuid4().hex}
    observations.append(item)
    print(f"[TOOL_CALLED] {json.dumps(item)}", flush=True)
    return json.dumps({"sum": item["sum"], "receipt": item["receipt"]})


def main() -> int:
    if not CONFIG_PATH.is_file():
        print("找不到项目配置，请先完成 setup。")
        return 1
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        print("请先在当前 PowerShell 窗口设置 DEEPSEEK_API_KEY。")
        return 1
    observations.clear()
    os.environ.setdefault("OPENMINION_HOME", str(PROJECT_ROOT))
    os.environ.setdefault("OPENMINION_DATA_ROOT", str(PROJECT_ROOT / ".openminion"))
    print("[START] 让模型读取工具生成的随机回执。", flush=True)
    try:
        with Agent(
            config_path=str(CONFIG_PATH),
            tools=[add_numbers_with_receipt],
            instructions=(
                "请通过工具完成用户的任务，并根据实际收到的工具结果回答。"
                "receipt 是工具在运行时生成的编号，必须从工具结果中原样复制。"
                "如果没有收到结果，请如实说明。"
            ),
        ) as agent:
            result = agent.run(
                "调用 add_numbers_with_receipt，参数 a=137、b=286。"
                "最终回答请包含工具返回的 sum 和完整 receipt 编号。"
            )
    except ProviderError as exc:
        print(f"[FAILED] 模型调用失败：{exc}")
        return 1

    print(f"[MODEL_REPLY] {result.text}")
    matching = [
        item for item in observations
        if (item["a"], item["b"]) in ((137, 286), (286, 137))
        and item["receipt"] in result.text
        and "423" in result.text
    ]
    report = {
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "sdk_version": __version__,
        "run_id": result.run_id,
        "session_id": result.session_id,
        "tool_observations": observations,
        "model_reply": result.text,
        "passed": bool(matching),
    }
    report_dir = PROJECT_ROOT / ".openminion" / "demo-checks"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"receipt-{uuid4().hex}.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[REPORT] {report_path}")
    if matching:
        print("[VERIFIED] 函数已执行，且模型回答包含本次工具返回的结果与完整回执。")
        return 0
    print("[NOT_VERIFIED] 工具调用与回答未形成完整证据，请保留输出继续排查。")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
