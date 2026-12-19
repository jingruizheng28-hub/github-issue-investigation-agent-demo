# Phase 1 开发验收

此模块只给开发者使用。以下命令从本轮独立组合副本根目录运行。输出父目录和所有外部输入都由调度方指定。运行结束以当轮 `results.json` 的实际证据为准。全程不调用模型。普通测试发现、模块导入、帮助和只读核验均不会启动 Docker 或访问 GitHub。

## 离线开发自测

使用 Python 3.12 和 Git。将本次进程的 TEMP 和 TMP 指向有写权限的独立临时区。真实入口依赖 A 所需的 httpx 0.28.1，工具观察还需要 jsonschema。模块不会安装依赖。

```powershell
python -B -m unittest discover -s tests/phase1_acceptance -t . -v
python -B -m tests.phase1_acceptance --help
python -B -m tests.phase1_acceptance --scope all --baseline $InitialCombined --out $OfflineSelftest
```

最后一行不传执行时段确认和仓库授权，只核验依赖、可独立运行的契约反例和报告链路。选中项不全通过时退出码 1。缺依赖保留未验证行。退出码 2 表示输入、输出或完整性检查失败。退出码 0 仅表示选中范围符合预期或只读核验成功。

* `test_offline.py` 使用实际安装的 httpx 和 jsonschema。缺依赖的相关检查跳过。真实 WorkspaceManager 在专有目录检出源码，B 静态扫描之后受控中止，核对回滚。禁止把这些结果当成容器发现、正式运行或公开取数。
* `test_judge.py` 的虚构记录只用于验证判断逻辑。`test_report.py` 的记录只用于验证分类、重跑、输入和完整性。两者不生成正式验收证据。
* `contract.py` 用隔离的固定输入观察真实 A 校验、结算、预算和工具行。反例与目标冲突会列出，纯受控正例仍需真实链路补验。它不提供可替换 PR4 的环境服务。
* `controlled.py` 只在经过逐文件校验、包含 PR4 临时实现的独立组合副本中显式调用。普通测试发现和验收入口都不调用它。给 `lifecycle` 传入本任务新建的私有空目录（Path）。用本地 Git、httpx.MockTransport、合成发现记录和协议帧，经过实际 TaskRuntime、CatalogManager.run_tests、Attempt、Transcript、结果转换、工具与回滚。返回的字典只作离线开发诊断。没有容器、真实发现或进程终止证明。最后一项将预算耗尽，预期发生待清理锁和安全中止，单独记录，禁止延长时间掩盖残留。仅在此隔离自测中随临时目录结束回收。
* 离线结果使用独立标题和 `versions.offline_only`。新记录格式为 2，独立保留 E25、E26 的受控输入和真实场景。只读核验仍支持格式 1。验收入口只记录传入的 PR4 包摘要，组合方须另行校验压缩包、变更清单、重建后的每个文件和实际导入文件。
* 生成样例的 Git 进程只使用临时仓库的索引和引用。默认分支 acceptance 指向原始版。各提交仅含本组源码，判定定义保存在验收程序内。宿主只读文件内容、对象、摘要和静态结构。严禁将检出目录加到 Python 路径或在宿主加载其中的模块。

## 经授权的后续联调

以下命令需要调度方另行安排独占时段，确认正式调查、其他测试和评审均已结束或暂停。没有已共享的正式任务空闲查询接口，故显式确认是前置条件。运行前和创建新任务前还会核对 PR2 共享容器名，复用 B 的真实执行登记和启动保护。遇到占用时停止，不清理其他执行者。不要在并行离线阶段使用这些命令。

```powershell
python -B -m tests.phase1_acceptance --scope local --idle-confirmed --baseline $InitialCombined --pr4-sha256 $Pr4Digest --out $Runs
python -B -m tests.phase1_acceptance --scope all --idle-confirmed --baseline $InitialCombined --pr4-sha256 $Pr4Digest --fixture $PublicJson --approved-repo $ApprovedRepoUrl --out $Runs
```

`--baseline` 默认指向组合副本上级 INITIAL-COMBINED.json。它固定 A #11、B2 提交和 B3 包，B3 第四轮状态仍待独立复核。PR4 包摘要由组合负责人按实际交付提供，报告另计实际程序文件集合摘要与导入来源。使用与代码匹配且已预建的镜像。镜像脚本、版本和可用性由 B 的启动检查核对。缺少 `CatalogManager.run_tests` 时只尝试已具备依赖的检查。无沙箱直调执行退路。

本地使用受控 Issue 传输和映射至临时远端的 Git 源。F15 将时钟前移到派发边界，单列真实单调时间和受控余量。其余任务保留真实时钟。单线程作用域内只读观察 A 自建的 TaskSession 和 run_registered_test 进出，按任务将原 BudgetState 两个只读方法接给 B。关闭与回滚期间保持关联。此桥接由 PR5 完成，E27 仍待 A 正式提供方。正常收尾由驱动调用 cleanup_workspace，原套件或 A 初始化回滚触发的关闭另外标记。

公开配置只能来自已授权的独立自建公开仓库，确认两版已预检且发现阶段无耗时或异常副作用后才传 `--approved-repo`。其值须逐字等于 repo_url。配置为单个 UTF-8 JSON 对象，字段全部为字符串。缺部分字段仅影响相应场景。拒绝未知或重复字段、认证信息、命令、非同仓链接、缩写提交和重复组。不自动发布仓库、Issue 或尝试第三方。

|字段|预期|
|---|---|
|repo_url、issue_url|规范的 https GitHub 仓库与同仓 issues 链接，无查询串或认证信息|
|commit、other_commit|两个不同的 40 位小写完整 SHA，依次是故障、修复|
|passing_group|两版同 ID、同计划和方法的稳定通过组|
|failing_group|故障断言组，公开分页对照目前要求 pagination_repro|
|timeout_group|仅执行时超过有效时限，先前没有失败|
|error_group|运行器异常，普通用例错误不算|
|verbose_group|通过且实际输出超过 4000 字符|

先核对实际清单与上述映射。A01 至 A05 需要完整 RealFixture，直接按原方法名调用 tests.real_environment.real_environment_suite，记录原套件与独立核查。无相应组时不猜序号、不替换。P01 单列公开分页对照和稳定组。Issue 正文、标题只留摘要。两版提交分别核对首次远端解析、实际 HEAD、工作文件与 Git blob。分页成功的数据按固定源码和已通过的实名断言推断，不当作网络抓包。只有源码与独立样例一致时才采用这种推断。

## 证据与复验

每次在输出父目录创建一个新编号。REPORT.md、results.json、evidence/ 和 checkpoints/ 在该目录下。按场景完成顺序先写证据再写断点。两份视图的分类、选中编号、观察和证据摘要均可核对。被强制终止时只读最后一份完整断点及引用文件，未落盘的请求不重放。旧包可读且核验一致时才允许作为分项复验来源。证据摘要检测内容变化，不能代替独立签名。

```powershell
python -B -m tests.phase1_acceptance --verify $PreviousResults
python -B -m tests.phase1_acceptance --scope local --only F14,F16 --previous $PreviousResults --after repair --idle-confirmed --baseline $InitialCombined --pr4-sha256 $Pr4Digest --out $NewRuns
```

仅整改完成、补齐依赖或安全恢复后才能分别使用 repair、dependency、recovery。保持此前范围和目标身份，按影响选择原记录内编号，关联的前置任务自动重新创建。若改动涉及共用转换或生命周期，应同时选择受影响的其他编号。程序只比较前次摘要和分类，不复用旧结果或执行旧指令。

PR5 运行状态根 pr5-state-* 独立于报告和调查副本，含本次 B 私有数据库。不要把整个父目录或数据库打包。身份、容器消失或资源所有权不可信时停止依赖该资源的调度，保留待核实对象，按本轮任务和执行编号复核。不得用全局删除或清理命令。

## 尚须真实组合核对

* 冻结 PR4 到位后重新核对逐例终态。按临时实现使用 `case_results`、登记计划摘要、实名开始、断言及终态时刻、最终计数与类级阻断。日志和预览不作断言证据。F16 用独立短输出测量固定开销，再分别构造三个边界和超长失败组，需核实真实脱敏、裁剪和上游标志。
* 核对 E25 已知和未知最终计数、独立回收警告，E26 先失败后超时、迟到或失效事件。E26 的超时失败组合以及 E27 的真实登记、回滚、注销和错误查询待与 A 确认。
* 核对 A 现有校验对未知值及中断后失败的处理、E28 实际工具响应与报告字段集合。未取得真实自建仓库、授权、完整配置和对应镜像前，公开链路与五个原方法不宣称已验。
