"""Create artificial scoring inputs, never an investigation. All outputs are new."""
import argparse
from pathlib import Path

from phase2_benchmark.metrics import results_by_group
from phase2_benchmark.report import publish_local
from phase2_benchmark.samples import ORDER, check_destination
from phase2_benchmark.storage import Invalid, fingerprint, new_directory, require, write

from .fixtures import ALTERNATE, WRONG, batch_at, insert
from .test_judgments import interpretation
from .test_metrics import example


def boundaries():
    result = []
    for hits, pending, expected in (
            ((2, 2, 2, 2), False, "met"), ((3, 1, 2, 2), False, "met"),
            ((3, 3, 2, 1), False, "missed"), ((2, 1, 2, 2), False, "missed"),
            ((3, 2, 2, 1), True, "pending")):
        inputs = example(hits, pending)
        observed = results_by_group(inputs)
        require(observed["b_target"] == expected, "wrong_threshold")
        result.append({"inputs": inputs, "expected": expected, "actual": observed})
    return result


def exercise(output):
    check_destination(output)
    root = new_directory(output)
    batch = root / "control"
    plan = batch_at(batch)
    for slot in plan["slots"]:
        name, n = slot["case"], slot["occurrence"]
        options = {}
        if n == 1:
            options["words"] = WRONG[name]
        elif n == 2:
            options.update(words=ALTERNATE[name], reverse=True)
        elif name == "csv":
            options["words"] = ("decode 逐一查找所有逗号并在那里断开", "引号中的逗号被误认作字段边界")
        insert(batch, plan, slot, **options)
    first = publish_local(batch, root / "automatic")
    checks = []
    for name in ORDER:
        sample = [r for r in first["tasks"] if r["case"] == name]
        for r, expected in zip(sample[:2], ("incorrect", "correct"), strict=True):
            require(r["state"] == expected, "wrong_example_result")
            checks.append({"case": name, "input": r["record_ref"], "expected": expected,
                           "actual": r["state"], "evidence": r["evidence_file"],
                           "reasons": r["reasons"]})
    unresolved, = [r for r in first["tasks"] if r["state"] == "pending_review"]
    # This is a test of the review reader, not a decision by a human or a review of the PR.
    change = interpretation(unresolved, ["splits_every_comma"])
    change["reviewer_id"] = "artificial-input-only"
    change["reason"] = "仅校验复核机制。此句描述逐一按所有逗号切分，对照指定行和本次用例。"
    history = {unresolved["ticket"]: [change]}
    second = publish_local(batch, root / "interpreted", reviews=history)
    require(second["summary"]["overall"]["pending_review"] == 0, "unresolved_example")
    require(first["real_sources"] == second["real_sources"] == 0, "mixed_sources")
    write(root / "examples.json",
          {"purpose": "calibration_only", "schema_version": 1,
           "plan_sha256": fingerprint(plan), "truth_checks": checks, "section_7_1": boundaries(),
           "automatic": first["summary"], "interpreted": second["summary"],
           "review_is_artificial": True, "real_calls": 0})
    return first, second


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅生成独立计分输入，禁止作为真实调查结果。")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        exercise(args.out)
    except (Invalid, OSError):
        print("校验输入或输出目录无效，请保留现场并使用独立新目录。")
        return 2
    print("计分输入校验完成。人工示例不计入真实调查。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
