# B-PR4 测试发现、执行和结果交付

从项目根目录运行。准备 Python 3.12、Git 和使用 WSL 2 的 Docker Desktop，切到本机 Linux 引擎。目标平台为 `linux/amd64`。构建阶段需要访问 Docker Hub 和 PyPI。应用启动和任务执行只使用本机镜像。

## 构建与自检

```powershell
foreach ($role in @('general', 'data', 'web')) {
    docker build --platform linux/amd64 --target $role --tag "issue-agent-bpr4/${role}:py312-v7" sandbox_images
    if ($LASTEXITCODE -ne 0) { throw "Image build failed for $role" }
}
python -B -c "from environment.sandbox import check_images; print(check_images())"
```

Dockerfile 固定 Python 3.12.10 基础镜像摘要。三个锁文件列出直接和间接依赖的版本及 Linux wheel 的 SHA-256，Data 和 Web 分别继承 General。构建上下文只包含锁文件、受信脚本和两个模板。自检禁网，递归核对脚本与模板的相对路径、文件摘要、包版本及直接依赖的实际导入。更新锁文件或脚本后重新构建三个目标。

## B 侧复验

```powershell
python -B -m unittest discover -s tests -p 'test_sandbox*.py' -v
python -B -m unittest discover -s tests -p docker_checks.py -v
python -B -m unittest discover -s tests -p 'test_discovery*.py' -v
python -B -m unittest discover -s tests -p discovery_docker.py -v
python -B -m unittest discover -s tests -p test_round2.py -v
python -B -m unittest discover -s tests -p round2_docker.py -v
python -B -m unittest discover -s tests -p test_round3.py -v
python -B -m unittest discover -s tests -p round3_docker.py -v
```

奇数行不需要 Docker。偶数行显式运行真实容器，要求三个镜像均已构建。只看分页可在第二条命令末尾加 `-k S06`。测试独立创建临时 Git 来源和应用目录，只复制可信样例。缺少 A 的模块时，测试替代固定 URL 与版本校验、异常类型和结果构造。Git 检出、文件锁、SQLite 和工作副本回收均使用 PR1。S10 在独立子进程中故意中断，并检查无关对照容器和活动任务。

## 使用约束

- 在接收任务前复用 `WorkspaceManager` 与 `Sandbox(manager)`。从 `sandbox.images` 选择已通过检查的实际镜像 ID。PR2 固定模块回归可以单独使用显式计划。接入清单的服务只接受当前任务已登记的计划。两次操作各调用一次 `sandbox.execute(task_id, operation, image_id, execution_plan, timeout_seconds)`。
- 调用方传入已扣预留的有效时限。清理通过管理器的 `remaining_seconds(task_id)` 取得含预留的真实余量。未接入时仅执行 B 自己的硬上限。操作返回后由可信任务关闭路径调用 `manager.cleanup_workspace(task_id)`。
- 一个应用库同时只允许一条未释放的执行记录，同一 Docker 引擎还使用固定容器名互斥。启动自检持有原任务锁后核对引擎、执行编号、工作副本、镜像和容器身份。未确认释放时保留现场。恢复本机引擎后可再次调用清理或重新运行管理器自检。
- 仅创建结果未定且从未发出启动请求时，关闭阶段确认原引擎上查无匹配项后可释放执行位和副本。此时记录仍带有 `create_pending=1`，归档后再次关闭或启动自检继续按原执行标签查找。找到后核对归属，按完整 ID 移除并确认不存在才解除跟踪。
- 使用 v7 镜像时，PID 1 先请求剩余预算，目标进程的标准输入仍为 DEVNULL。容器侧从请求前的单调时间起算，失联时也能到期退出并终止进程树。宿主只按已核实的身份清理。
- 输出在进入限长缓冲区前按通道遮盖敏感字段，测试详情在截取前脱敏。测试方法的跳过数与子测试事件分开，部分跳过的方法计入 `partial`，模块和夹具跳过单列。
- `started` 的三种值分别表示已确认启动、已确认未启动和证据不足。调用方应使用 `is True`、`is False`、`is None` 分别判断。沙箱只报告运行事实。ID 映射留在任务内存中。B 根据逐例证据判断测试结论，A 结算名额并校验、保存共享结果。
- 运行器分离普通输出和测试事件，保留有限的用例名及诊断样本。这个设计防止日志文字伪造结果。运行器与被测 Python 代码共享解释器的部分仍依赖 unittest 行为，不能证明蓄意篡改测试框架的代码给出了真实结论。

## PR4 正式执行

在含 A 运行层和共享定义的组合检出运行。B 的入口为 `CatalogManager.run_tests(task_id, test_id, timeout_seconds)`，应用经 `TaskRuntime.run_registered_test(task, test_id)` 调用。任务内共用同一个管理器，收尾在调用方的 `finally` 中执行 `cleanup_workspace`。关闭先撤销授权，再尝试物理回收。

- 接入方可向 `WorkspaceManager` 注入按任务查询的 `usable_seconds` 和 `remaining_seconds`。前者已扣收尾预留。准备、发现和启动检查只会缩短时限。A #11 未提供准备前登记和关闭后注销的查询服务，缺少接入时只执行 B 的阶段上限和 A 实传时限。
- v4 协议保留 `start_test`、有限预览和诊断。每个实际调用产生 `terminal`，首次非预期断言失败另发 `assertion`。宿主关联本次执行、计划、启动序号、完整方法名及接收时刻。批量阻断按夹具覆盖的连续登记位置归类。明细缓存的原因文字另限 256 Ki 个字符，超限仍核对身份和类别。
- `SandboxResult` 保持六字段。只有按时收齐、范围及计数核对成功、退出码为零且全组逐例通过，才给出通过结论。中断前已核实的断言可与超时或运行错误并存。未知启动或未知最终运行数按空值交付。A #11 会拒绝这些组合，不能用默认值绕过校验。
- 普通日志、清单描述和模型参数不参与判定。摘要优先失败、异常和跳过，之后是未确认和通过。三段文本合计最多 4,000 字符。交付方应当对测试输出作为不可信文本处理。
- 离线检查使用 `python -B -m unittest -v tests.sandbox.test_results tests.sandbox.test_runtime_results tests.sandbox.test_legacy_runtime`。最后一组是 A #11 行为记录，受控输入不代表真实联调。
- 获准使用真实执行位并完成三镜像构建后，运行 `python -B -m unittest -v tests.sandbox.pr4_docker`。该模块不参与默认发现。使用可信临时 Git 来源和受控 Issue，显式调用 A #11、工作副本、建表、容器和清理。日志记录器 `tests.pr4` 在 INFO 级别提供复核数据。该入口不运行公开仓库检查或模型。

## PR3 独立验收入口

服务启动时先创建 `workspaces = WorkspaceManager(...)`，再创建并复用 `catalog = CatalogManager(workspaces)`。需使用 A 的共享类型和异常定义。缺少这些导入时，独立测试只在自身进程中提供替身。

```python
workspace = catalog.prepare_workspace(task_id, repo_url, version)
try:
    entries = catalog.build_test_catalog(task_id, issue)
    # Only the trusted independent test driver selects an existing ID here.
    group = catalog.lookup(task_id, selected_id)
    result = catalog.sandbox.execute(task_id, RUN_TESTS, group.image_id, group.plan, seconds)
finally:
    catalog.cleanup_workspace(task_id)
```

- 一次任务只建一张表，空清单也已经建表。不能从公开条目反推模块或向执行器提交自行拼装的计划。独立验收的查表和复跑不能替代 PR4 的对外接口与 A 的名额结算。
- 宿主从核验清单单向筛选候选，用独立 Python 进程做静态解析。默认每文件 256 KiB、累计 2 MiB。单份结构摘要限 64 KiB，计划限 2 MiB。启动时只传固定入口、操作、版本标记及摘要。剩余时限和带长度的 JSON 通过受控输入传给 PID 1。
- 容器内一个起点或一个业务模块对应一个进程。仓库发现与适配验证可重叠，各自串行调度。只接收完整、顺序正确、有归属的记录。结构化记录限 256 KiB，含完整仓库用例身份的部分限 240 KiB。执行器保留的前 100 条名称只用于预览。
- 模板注册在镜像内。先根据明确的单行 CSV 或可注入客户端的分页约定选择有依据的场景，再校验实际来源和参数。运行前复核文件摘要、导入位置、完整用例范围或目标绑定。无法复原的动态套件、包级选择钩子和来源不明的入口留诊断。
- 在 Windows 检出目录构建和验收时保持同一换行格式。修改受信脚本后需要重建全部目标。Docker Desktop 应保持运行，主机需允许本地 Git 子进程。只运行团队授权的本地样例。

## 发现与复跑的核验范围

- v7 标签使用 `_issue_agent_runtime` 包，使用 v4 计划握手和逐例回执。镜像内相对导入，仓库可使用自己的 `templates`、`scope`、`adapters` 和 `rules`。启动探针同时检查固定包和模板类的真实路径。
- 模块钩子可返回嵌套的标准 `unittest.TestSuite`。发现和复跑都拒绝自定义套件。宿主逐次核对 `startTest` 身份和顺序，`ran_case_ids` 记录实际序列。只有对应的 `setUpClass` 或 `setUpModule` 事件能解释未运行的范围，另记 `fixture_omissions`。用例身份沿用 ASCII 限制。
- 分页入口需有独立请求和响应依据。除已核验的目录服务外，首版识别明确的 `GET /items`、`Query: page, limit.`、页码起点、升序 ID 和返回 ID 约定。支持 `Response JSON: ids array.` 或 `Response contains results as objects with id.`。可声明 `Use base URL https://api.example.test.` 和 `Query: page, limit, sort. Always request sort=asc.`。HTTPX 只走进程内传输。模板按实际请求校验，缺少响应依据或其他不支持的约定会在发现时说明。CSV 组合场景还需明确保留前导零、尾部空字段和 Unicode。
- 读取子进程只接收本次已核验的路径子集。依赖声明和标准测试前缀优先，AST 的文件检查、打开、读取和解析共用一次 500 ms 时限，全部工作受 1,000 ms 与任务余量约束。静态处理按文件回传完整事实。终止并确认读进程退出后才释放使用权，迟到启动不传路径。显式候选有未知基类时，即使只继承外部测试，也交给仓库分支核实。无本地测试且仅继承 object 的普通类不触发加载。
- `receipt_ms` 记录宿主从本次操作开始到读齐结束帧和退出帧的时间。两帧必须在截止前且通过协议校验。客户端收尾与回收耗时见 `timings_ms.client_teardown` 和 `timings_ms.cleanup`。

- v7 构建时预编译固定 Python 标准库，保留独立的隔离进程、动态份额、单次模块导入和 1 秒总窗。模板计划携带已核实的定义行。复跑核对源码摘要、模块、路径、函数及定义行，变化时在组装套件前报告 SCOPE_CHANGED。
- 分页模拟端在分发时保存请求值，调用返回后再次核对方法、约定来源、路径、全量参数和次数。函数返回约定独立于响应 JSON。仅识别有限的中英文约定，保留原先约定中 Returns IDs 的列表含义。明确的元组等不兼容限定会阻止套用列表模板。CSV 按受支持的肯定短句提取能力，否定与冲突优先排除受影响场景。超过 4096 字符的说明不取前缀推断承诺。
