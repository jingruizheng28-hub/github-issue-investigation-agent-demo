# 全仓文件导航

清单按源码快照 `3f22436e` 的 297 个路径编排，含 260 个 Python 文件。只把原件放在 `src/`，不会为不同视图再复制一套。按文件名查找可用 `Ctrl+F`。

[先看调查流程和目录职责](ARCHITECTURE.md) · [根目录十个入口](README.md)

## 00 入口与根目录文件 · 10 项

### `src/` · 10 项

- [.gitignore](../src/.gitignore)
- [BUILDING_BLOCKS_TESTED.md](../src/BUILDING_BLOCKS_TESTED.md)
- [EVALUATION.md](../src/EVALUATION.md)
- [INVESTIGATION.md](../src/INVESTIGATION.md)
- [OPENMINION_FLOW.md](../src/OPENMINION_FLOW.md)
- [PHASE2.md](../src/PHASE2.md)
- [README.md](../src/README.md)
- [TOOLS_AND_CONTEXT.md](../src/TOOLS_AND_CONTEXT.md)
- [WHAT_WE_LEARNED.md](../src/WHAT_WE_LEARNED.md)
- [requirements.txt](../src/requirements.txt)

## 01 双案演示与独立评分 · 20 项

### `demos/controlled_cases/` · 2 项

- [README.md](../src/demos/controlled_cases/README.md)
- [driver.sha256](../src/demos/controlled_cases/driver.sha256)

### `demos/controlled_cases/driver/` · 14 项

- [base.json](../src/demos/controlled_cases/driver/base.json)
- [boundary.py](../src/demos/controlled_cases/driver/boundary.py)
- [controlled.py](../src/demos/controlled_cases/driver/controlled.py)
- [deps.json](../src/demos/controlled_cases/driver/deps.json)
- [doubles.py](../src/demos/controlled_cases/driver/doubles.py)
- [gate.py](../src/demos/controlled_cases/driver/gate.py)
- [local.py](../src/demos/controlled_cases/driver/local.py)
- [negatives.py](../src/demos/controlled_cases/driver/negatives.py)
- [python.json](../src/demos/controlled_cases/driver/python.json)
- [run.py](../src/demos/controlled_cases/driver/run.py)
- [sender.py](../src/demos/controlled_cases/driver/sender.py)
- [session.py](../src/demos/controlled_cases/driver/session.py)
- [supervise.py](../src/demos/controlled_cases/driver/supervise.py)
- [wire.py](../src/demos/controlled_cases/driver/wire.py)

### `demos/controlled_cases/grading/csv/` · 2 项

- [grade.py](../src/demos/controlled_cases/grading/csv/grade.py)
- [selftest.py](../src/demos/controlled_cases/grading/csv/selftest.py)

### `demos/controlled_cases/grading/pagination/` · 2 项

- [grade.py](../src/demos/controlled_cases/grading/pagination/grade.py)
- [selftest.py](../src/demos/controlled_cases/grading/pagination/selftest.py)

## 02 调查循环与工具 · 16 项

### `agent/` · 16 项

- [__init__.py](../src/agent/__init__.py)
- [budget.py](../src/agent/budget.py)
- [context.py](../src/agent/context.py)
- [decisions.py](../src/agent/decisions.py)
- [exploration.py](../src/agent/exploration.py)
- [github.py](../src/agent/github.py)
- [investigation.py](../src/agent/investigation.py)
- [loop.py](../src/agent/loop.py)
- [model.py](../src/agent/model.py)
- [openminion_adapter.py](../src/agent/openminion_adapter.py)
- [orchestrator.py](../src/agent/orchestrator.py)
- [ports.py](../src/agent/ports.py)
- [report.py](../src/agent/report.py)
- [runtime.py](../src/agent/runtime.py)
- [session.py](../src/agent/session.py)
- [tools.py](../src/agent/tools.py)

## 03 工作区、检索与执行 · 31 项

### `environment/` · 10 项

- [__init__.py](../src/environment/__init__.py)
- [catalog.py](../src/environment/catalog.py)
- [checkout.py](../src/environment/checkout.py)
- [config.py](../src/environment/config.py)
- [diagnostics.py](../src/environment/diagnostics.py)
- [process.py](../src/environment/process.py)
- [registry.py](../src/environment/registry.py)
- [results.py](../src/environment/results.py)
- [storage.py](../src/environment/storage.py)
- [workspace.py](../src/environment/workspace.py)

### `environment/discovery/` · 6 项

- [__init__.py](../src/environment/discovery/__init__.py)
- [events.py](../src/environment/discovery/events.py)
- [groups.py](../src/environment/discovery/groups.py)
- [reader.py](../src/environment/discovery/reader.py)
- [scan.py](../src/environment/discovery/scan.py)
- [structure.py](../src/environment/discovery/structure.py)

### `environment/exploration/` · 6 项

- [__init__.py](../src/environment/exploration/__init__.py)
- [channel.py](../src/environment/exploration/channel.py)
- [progress.py](../src/environment/exploration/progress.py)
- [reader.py](../src/environment/exploration/reader.py)
- [scope.py](../src/environment/exploration/scope.py)
- [service.py](../src/environment/exploration/service.py)

### `environment/sandbox/` · 9 项

- [__init__.py](../src/environment/sandbox/__init__.py)
- [attempt.py](../src/environment/sandbox/attempt.py)
- [cases.py](../src/environment/sandbox/cases.py)
- [docker.py](../src/environment/sandbox/docker.py)
- [images.py](../src/environment/sandbox/images.py)
- [lifecycle.py](../src/environment/sandbox/lifecycle.py)
- [model.py](../src/environment/sandbox/model.py)
- [protocol.py](../src/environment/sandbox/protocol.py)
- [service.py](../src/environment/sandbox/service.py)

## 04 容器内执行与测试模板 · 19 项

### `sandbox_images/` · 16 项

- [.dockerignore](../src/sandbox_images/.dockerignore)
- [Dockerfile](../src/sandbox_images/Dockerfile)
- [README.md](../src/sandbox_images/README.md)
- [__init__.py](../src/sandbox_images/__init__.py)
- [adapters.py](../src/sandbox_images/adapters.py)
- [data.lock](../src/sandbox_images/data.lock)
- [discover_worker.py](../src/sandbox_images/discover_worker.py)
- [discovery.py](../src/sandbox_images/discovery.py)
- [general.lock](../src/sandbox_images/general.lock)
- [probe.py](../src/sandbox_images/probe.py)
- [redaction.py](../src/sandbox_images/redaction.py)
- [rules.py](../src/sandbox_images/rules.py)
- [runner.py](../src/sandbox_images/runner.py)
- [scope.py](../src/sandbox_images/scope.py)
- [web.lock](../src/sandbox_images/web.lock)
- [worker.py](../src/sandbox_images/worker.py)

### `sandbox_images/templates/` · 3 项

- [__init__.py](../src/sandbox_images/templates/__init__.py)
- [csv_row.py](../src/sandbox_images/templates/csv_row.py)
- [pagination.py](../src/sandbox_images/templates/pagination.py)

## 05 共享契约 · 4 项

### `shared/` · 4 项

- [__init__.py](../src/shared/__init__.py)
- [config.py](../src/shared/config.py)
- [contracts.py](../src/shared/contracts.py)
- [display.py](../src/shared/display.py)

## 06 默认配置 · 1 项

### `config/` · 1 项

- [defaults.toml](../src/config/defaults.toml)

## 07 受控任务与回执 · 15 项

### `phase2_runtime/` · 15 项

- [README.md](../src/phase2_runtime/README.md)
- [__init__.py](../src/phase2_runtime/__init__.py)
- [__main__.py](../src/phase2_runtime/__main__.py)
- [admission.py](../src/phase2_runtime/admission.py)
- [control.example.json](../src/phase2_runtime/control.example.json)
- [explorer.py](../src/phase2_runtime/explorer.py)
- [lifecycle.py](../src/phase2_runtime/lifecycle.py)
- [observer.py](../src/phase2_runtime/observer.py)
- [record-v1.md](../src/phase2_runtime/record-v1.md)
- [reports.py](../src/phase2_runtime/reports.py)
- [resources.py](../src/phase2_runtime/resources.py)
- [runner.py](../src/phase2_runtime/runner.py)
- [safety.py](../src/phase2_runtime/safety.py)
- [trace.py](../src/phase2_runtime/trace.py)
- [verification.py](../src/phase2_runtime/verification.py)

## 08 批次评测与公开样例 · 27 项

### `phase2_benchmark/` · 20 项

- [README.md](../src/phase2_benchmark/README.md)
- [RECORDS.md](../src/phase2_benchmark/RECORDS.md)
- [__init__.py](../src/phase2_benchmark/__init__.py)
- [__main__.py](../src/phase2_benchmark/__main__.py)
- [audit.py](../src/phase2_benchmark/audit.py)
- [cards.json](../src/phase2_benchmark/cards.json)　批次评测的样例卡，独立于本次双案评分。
- [claims.py](../src/phase2_benchmark/claims.py)
- [dispatch.py](../src/phase2_benchmark/dispatch.py)
- [engine.py](../src/phase2_benchmark/engine.py)
- [evidence.py](../src/phase2_benchmark/evidence.py)
- [journal.py](../src/phase2_benchmark/journal.py)
- [judge.py](../src/phase2_benchmark/judge.py)
- [metrics.py](../src/phase2_benchmark/metrics.py)
- [native.py](../src/phase2_benchmark/native.py)
- [plan.py](../src/phase2_benchmark/plan.py)
- [projection.py](../src/phase2_benchmark/projection.py)
- [records.py](../src/phase2_benchmark/records.py)
- [report.py](../src/phase2_benchmark/report.py)
- [samples.py](../src/phase2_benchmark/samples.py)
- [storage.py](../src/phase2_benchmark/storage.py)

### `phase2_benchmark/public/t2/` · 1 项

- [issue.md](../src/phase2_benchmark/public/t2/issue.md)

### `phase2_benchmark/public/t2/repo/` · 1 项

- [csv_parser.py](../src/phase2_benchmark/public/t2/repo/csv_parser.py)

### `phase2_benchmark/public/t3/` · 1 项

- [issue.md](../src/phase2_benchmark/public/t3/issue.md)

### `phase2_benchmark/public/t3/repo/` · 1 项

- [preferences.py](../src/phase2_benchmark/public/t3/repo/preferences.py)

### `phase2_benchmark/public/t4/` · 1 项

- [issue.md](../src/phase2_benchmark/public/t4/issue.md)

### `phase2_benchmark/public/t4/repo/` · 2 项

- [exporter.py](../src/phase2_benchmark/public/t4/repo/exporter.py)
- [test_exporter.py.txt](../src/phase2_benchmark/public/t4/repo/test_exporter.py.txt)

## 09 分页任务与源码 · 4 项

### `cases/pagination/` · 1 项

- [issue.md](../src/cases/pagination/issue.md)

### `cases/pagination/repo/` · 3 项

- [catalog_client.py](../src/cases/pagination/repo/catalog_client.py)
- [catalog_service.py](../src/cases/pagination/repo/catalog_service.py)
- [check_pagination.py](../src/cases/pagination/repo/check_pagination.py)

## 10 离线评估 · 4 项

### `evaluation/` · 4 项

- [__init__.py](../src/evaluation/__init__.py)
- [cases.py](../src/evaluation/cases.py)
- [harness.py](../src/evaluation/harness.py)
- [run_benchmarks.py](../src/evaluation/run_benchmarks.py)

## 11 示例程序 · 7 项

### `examples/` · 7 项

- [README.md](../src/examples/README.md)
- [api_repair_effect_demo.py](../src/examples/api_repair_effect_demo.py)
- [first_tool_demo.py](../src/examples/first_tool_demo.py)
- [investigation_turn.py](../src/examples/investigation_turn.py)
- [run_fake_investigation.py](../src/examples/run_fake_investigation.py)
- [run_openminion_investigation.py](../src/examples/run_openminion_investigation.py)
- [tool_receipt_demo.py](../src/examples/tool_receipt_demo.py)

## 12 分层测试 · 138 项

### `tests/` · 56 项

- [__init__.py](../src/tests/__init__.py)
- [fake_exploration.py](../src/tests/fake_exploration.py)
- [fake_model.py](../src/tests/fake_model.py)
- [fakes.py](../src/tests/fakes.py)
- [investigation_cases.py](../src/tests/investigation_cases.py)
- [local_objects.py](../src/tests/local_objects.py)
- [real_environment.py](../src/tests/real_environment.py)
- [test_ab.py](../src/tests/test_ab.py)
- [test_ab_pages.py](../src/tests/test_ab_pages.py)
- [test_agent_loop.py](../src/tests/test_agent_loop.py)
- [test_b02e.py](../src/tests/test_b02e.py)
- [test_b03a.py](../src/tests/test_b03a.py)
- [test_b03b.py](../src/tests/test_b03b.py)
- [test_b03c.py](../src/tests/test_b03c.py)
- [test_b03d.py](../src/tests/test_b03d.py)
- [test_b03e.py](../src/tests/test_b03e.py)
- [test_b03f.py](../src/tests/test_b03f.py)
- [test_b04a.py](../src/tests/test_b04a.py)
- [test_b04a2.py](../src/tests/test_b04a2.py)
- [test_b04b.py](../src/tests/test_b04b.py)
- [test_b04b2.py](../src/tests/test_b04b2.py)
- [test_b04c.py](../src/tests/test_b04c.py)
- [test_b04d.py](../src/tests/test_b04d.py)
- [test_b04markup.py](../src/tests/test_b04markup.py)
- [test_b04proof.py](../src/tests/test_b04proof.py)
- [test_b04schemes.py](../src/tests/test_b04schemes.py)
- [test_b04unicode.py](../src/tests/test_b04unicode.py)
- [test_budget.py](../src/tests/test_budget.py)
- [test_confirmed.py](../src/tests/test_confirmed.py)
- [test_context.py](../src/tests/test_context.py)
- [test_delivery.py](../src/tests/test_delivery.py)
- [test_dev10_offline.py](../src/tests/test_dev10_offline.py)
- [test_dev11_offline.py](../src/tests/test_dev11_offline.py)
- [test_dev12_offline.py](../src/tests/test_dev12_offline.py)
- [test_dev13_offline.py](../src/tests/test_dev13_offline.py)
- [test_dev14_offline.py](../src/tests/test_dev14_offline.py)
- [test_dev15_offline.py](../src/tests/test_dev15_offline.py)
- [test_dev16_offline.py](../src/tests/test_dev16_offline.py)
- [test_dev17_offline.py](../src/tests/test_dev17_offline.py)
- [test_dev19_offline.py](../src/tests/test_dev19_offline.py)
- [test_dev6_offline.py](../src/tests/test_dev6_offline.py)
- [test_dev7_offline.py](../src/tests/test_dev7_offline.py)
- [test_dev8_offline.py](../src/tests/test_dev8_offline.py)
- [test_dev9_offline.py](../src/tests/test_dev9_offline.py)
- [test_evaluation.py](../src/tests/test_evaluation.py)
- [test_execution.py](../src/tests/test_execution.py)
- [test_github.py](../src/tests/test_github.py)
- [test_integration_fake.py](../src/tests/test_integration_fake.py)
- [test_investigation.py](../src/tests/test_investigation.py)
- [test_openminion_adapter.py](../src/tests/test_openminion_adapter.py)
- [test_orchestrator.py](../src/tests/test_orchestrator.py)
- [test_report.py](../src/tests/test_report.py)
- [test_runtime.py](../src/tests/test_runtime.py)
- [test_session.py](../src/tests/test_session.py)
- [test_shared_contracts.py](../src/tests/test_shared_contracts.py)
- [test_tools.py](../src/tests/test_tools.py)

### `tests/exploration/` · 11 项

- [__init__.py](../src/tests/exploration/__init__.py)
- [__main__.py](../src/tests/exploration/__main__.py)
- [boundaries.py](../src/tests/exploration/boundaries.py)
- [docker.py](../src/tests/exploration/docker.py)
- [fixture.py](../src/tests/exploration/fixture.py)
- [regression.py](../src/tests/exploration/regression.py)
- [support.py](../src/tests/exploration/support.py)
- [test_dispatch.py](../src/tests/exploration/test_dispatch.py)
- [test_fields.py](../src/tests/exploration/test_fields.py)
- [test_interruption.py](../src/tests/exploration/test_interruption.py)
- [test_policy.py](../src/tests/exploration/test_policy.py)

### `tests/phase1_acceptance/` · 15 项

- [README.md](../src/tests/phase1_acceptance/README.md)
- [__init__.py](../src/tests/phase1_acceptance/__init__.py)
- [__main__.py](../src/tests/phase1_acceptance/__main__.py)
- [contract.py](../src/tests/phase1_acceptance/contract.py)
- [controlled.py](../src/tests/phase1_acceptance/controlled.py)
- [driver.py](../src/tests/phase1_acceptance/driver.py)
- [judge.py](../src/tests/phase1_acceptance/judge.py)
- [observe.py](../src/tests/phase1_acceptance/observe.py)
- [plan.py](../src/tests/phase1_acceptance/plan.py)
- [report.py](../src/tests/phase1_acceptance/report.py)
- [samples.py](../src/tests/phase1_acceptance/samples.py)
- [test_evidence.py](../src/tests/phase1_acceptance/test_evidence.py)
- [test_judge.py](../src/tests/phase1_acceptance/test_judge.py)
- [test_offline.py](../src/tests/phase1_acceptance/test_offline.py)
- [test_report.py](../src/tests/phase1_acceptance/test_report.py)

### `tests/phase2_benchmark/` · 14 项

- [__init__.py](../src/tests/phase2_benchmark/__init__.py)
- [__main__.py](../src/tests/phase2_benchmark/__main__.py)
- [fixtures.py](../src/tests/phase2_benchmark/fixtures.py)
- [support.py](../src/tests/phase2_benchmark/support.py)
- [test_boundaries.py](../src/tests/phase2_benchmark/test_boundaries.py)
- [test_export.py](../src/tests/phase2_benchmark/test_export.py)
- [test_judgments.py](../src/tests/phase2_benchmark/test_judgments.py)
- [test_metrics.py](../src/tests/phase2_benchmark/test_metrics.py)
- [test_native.py](../src/tests/phase2_benchmark/test_native.py)
- [test_plan.py](../src/tests/phase2_benchmark/test_plan.py)
- [test_provenance.py](../src/tests/phase2_benchmark/test_provenance.py)
- [test_records.py](../src/tests/phase2_benchmark/test_records.py)
- [test_round2.py](../src/tests/phase2_benchmark/test_round2.py)
- [test_serial.py](../src/tests/phase2_benchmark/test_serial.py)

### `tests/phase2_runtime/` · 10 项

- [__init__.py](../src/tests/phase2_runtime/__init__.py)
- [support.py](../src/tests/phase2_runtime/support.py)
- [test_binding.py](../src/tests/phase2_runtime/test_binding.py)
- [test_boundaries.py](../src/tests/phase2_runtime/test_boundaries.py)
- [test_control.py](../src/tests/phase2_runtime/test_control.py)
- [test_ledger.py](../src/tests/phase2_runtime/test_ledger.py)
- [test_lifecycle.py](../src/tests/phase2_runtime/test_lifecycle.py)
- [test_records.py](../src/tests/phase2_runtime/test_records.py)
- [test_round2.py](../src/tests/phase2_runtime/test_round2.py)
- [test_verification.py](../src/tests/phase2_runtime/test_verification.py)

### `tests/phase2_runtime/fixtures/` · 1 项

- [import_probe.py.txt](../src/tests/phase2_runtime/fixtures/import_probe.py.txt)

### `tests/sandbox/` · 20 项

- [__init__.py](../src/tests/sandbox/__init__.py)
- [catalog_support.py](../src/tests/sandbox/catalog_support.py)
- [discovery_docker.py](../src/tests/sandbox/discovery_docker.py)
- [docker_checks.py](../src/tests/sandbox/docker_checks.py)
- [fixtures.py](../src/tests/sandbox/fixtures.py)
- [interrupt.py](../src/tests/sandbox/interrupt.py)
- [pr4_docker.py](../src/tests/sandbox/pr4_docker.py)
- [round2_docker.py](../src/tests/sandbox/round2_docker.py)
- [round3_docker.py](../src/tests/sandbox/round3_docker.py)
- [support.py](../src/tests/sandbox/support.py)
- [test_discovery_contract.py](../src/tests/sandbox/test_discovery_contract.py)
- [test_discovery_scan.py](../src/tests/sandbox/test_discovery_scan.py)
- [test_legacy_runtime.py](../src/tests/sandbox/test_legacy_runtime.py)
- [test_results.py](../src/tests/sandbox/test_results.py)
- [test_round2.py](../src/tests/sandbox/test_round2.py)
- [test_round3.py](../src/tests/sandbox/test_round3.py)
- [test_round4.py](../src/tests/sandbox/test_round4.py)
- [test_runtime_results.py](../src/tests/sandbox/test_runtime_results.py)
- [test_sandbox_config.py](../src/tests/sandbox/test_sandbox_config.py)
- [test_sandbox_execution.py](../src/tests/sandbox/test_sandbox_execution.py)

### `tests/workspaces/` · 11 项

- [__init__.py](../src/tests/workspaces/__init__.py)
- [github_checks.py](../src/tests/workspaces/github_checks.py)
- [support.py](../src/tests/workspaces/support.py)
- [test_workspace_delivery.py](../src/tests/workspaces/test_workspace_delivery.py)
- [test_workspace_failures.py](../src/tests/workspaces/test_workspace_failures.py)
- [test_workspace_integration.py](../src/tests/workspaces/test_workspace_integration.py)
- [test_workspace_ownership.py](../src/tests/workspaces/test_workspace_ownership.py)
- [test_workspace_pending.py](../src/tests/workspaces/test_workspace_pending.py)
- [test_workspace_recovery.py](../src/tests/workspaces/test_workspace_recovery.py)
- [test_workspace_runtime.py](../src/tests/workspaces/test_workspace_runtime.py)
- [test_workspace_units.py](../src/tests/workspaces/test_workspace_units.py)

## 13 仓库探索说明 · 1 项

### `docs/` · 1 项

- [b-pr6-exploration.md](../src/docs/b-pr6-exploration.md)
