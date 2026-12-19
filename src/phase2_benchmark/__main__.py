"""Offline entry points only. A real call requires the trusted PR7 host API."""
import argparse
import json
from pathlib import Path

from .storage import Invalid, load, write


def parser():
    root = argparse.ArgumentParser(prog="python -m phase2_benchmark",
                                   description="B-PR8 独立评测。所有 CLI 命令离线，不启动真实调查。")
    commands = root.add_subparsers(required=True, dest="command")
    sample = commands.add_parser("sample", help="在新目录准备独立的普通 Issue 与受控仓库文件")
    sample.add_argument("--case", required=True, choices=("api", "csv", "uncertain", "environment"))
    sample.add_argument("--out", required=True, type=Path)
    template = commands.add_parser("template", help="写入待核对的空配置，不授权运行")
    template.add_argument("--out", required=True, type=Path)
    new = commands.add_parser("plan", help="冻结 3/3/2/2 位置和输入，缺条件时保留未执行位置")
    new.add_argument("--batch", required=True, type=Path)
    new.add_argument("--config", type=Path)
    new.add_argument("--parent", type=Path, help="旧批次 plan 所在目录")
    new.add_argument("--kind", choices=("new_batch", "rerun"), default="new_batch")
    check = commands.add_parser("preflight", help="只读复验计划和登记条件")
    check.add_argument("--batch", required=True, type=Path)
    inspect = commands.add_parser("import", help="只读检查一份 PR7 v1 记录的传输结构，不计分")
    inspect.add_argument("--record", required=True, type=Path)
    score = commands.add_parser("score", help="从十个计划位置只读导入、核验和重建报告")
    score.add_argument("--batch", required=True, type=Path)
    score.add_argument("--out", required=True, type=Path, help="不存在的新目录")
    score.add_argument("--source", type=Path, help="另存的只读记录根目录")
    score.add_argument("--reviews", type=Path, help="独立复核历史 JSON")
    return root


def execute(args):
    from .plan import open_plan, preflight, prepare, template
    from .storage import fingerprint

    if args.command == "sample":
        from .samples import export_sample
        return export_sample(args.case, args.out)
    if args.command == "template":
        from .samples import check_destination
        check_destination(args.out)
        write(args.out, template())
        return {"created": True, "authorizes_execution": False}
    if args.command == "plan":
        parent = None
        if args.parent:
            old = open_plan(args.parent)
            parent = {"batch_id": old["batch_id"], "plan_sha256": fingerprint(old), "kind": args.kind}
        if args.kind == "rerun" and not parent:
            raise Invalid("rerun_requires_parent")
        return preflight(prepare(args.batch, load(args.config) if args.config else None, parent=parent))
    if args.command == "preflight":
        return preflight(open_plan(args.batch))
    if args.command == "import":
        from .records import import_record
        record = import_record(args.record)
        extra = {}
        if hasattr(record, "audit"):
            extra = dict(outcome=record.verification["outcome"], stage=record.run["failure_stage"],
                         gaps=record.verification["gaps"], report_present=record.report is not None)
        return {**extra, "wire_version": 1, "run_id": record.run["run_id"], "hashes": record.hashes,
                "evidence_count": len(record.rows), "scored": False}
    from .report import publish_local
    result = publish_local(args.batch, args.out, source=args.source,
                           reviews=load(args.reviews) if args.reviews else None)
    return {"lane": result["lane"], "real_performance": result["real_performance"],
            "summary": result["summary"]}


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        print(json.dumps(result, sort_keys=True, ensure_ascii=True))
        return 1 if args.command == "preflight" and result["blocked"] else 0
    except Invalid as exc:
        print(json.dumps({"error": str(exc)}))
    except (OSError, ValueError, TypeError, ImportError, KeyError):
        print('{"error":"local_io_dependency_or_format"}')
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
