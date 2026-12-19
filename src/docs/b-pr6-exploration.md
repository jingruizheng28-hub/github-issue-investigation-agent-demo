# B-PR6 · 受控副本的只读探索

本实现面向 Phase 2 的 B 侧开发验证。Step 4B 前保持外部仓库自主调查关闭。没有远程调查入口，也不新增模型、Agent Loop、测试组或共享参数。原 [Phase 1 约定](phase-1.md) 仍适用。

## 接到已有任务

`environment.exploration.RepositoryExploration(workspaces)` 每个 `WorkspaceManager` 只装一次，在任务创建前初始化。使用专用、新建的 `WorkspaceConfig(data_dir=...)`，并把实际运行层的 `usable_seconds(task_id)`、`remaining_seconds(task_id)` 和同一个单调时钟交给管理器。不要连接历史用户库。

- 纯只读场景可以直接安装。构造时调用原 PR2 的三个 v7 离线自检，首次读取用已验的 general ID。单纯导入模块不启动 Docker。
- 已获准登记测试时先创建 `CatalogManager(workspaces)`，复用它的自检结果。按原流程完成发现后再开始读取。检索使用该任务账本已固定的镜像 ID。若先前纯只读任务固定了不同镜像，后续操作不能借机改绑。
- 在副本就绪后调用 `bind_issue(task_id, issue)`。允许 `None` 或完全不提供线索，顺序回到稳定路径排序。绑定不产生发现或模型调用。开始排序后禁止通过改绑改变页序。
- 把探索对象交给 A 的 `RepositoryExplorationPort`。原 `EnvironmentPort` 继续负责准备、清单、已登记测试和清理。下文的调用由可信代码给出标识及剩余时限。

```python
from environment.exploration import RepositoryExploration

reader = RepositoryExploration(workspaces)

async def cite(task):
    task_id = task.task_id
    commit = task.workspace.commit_id
    reader.bind_issue(task_id, task.issue)
    left = min(5.0, task.budget.usable_seconds())
    if left <= 0:
        raise TimeoutError
    return await reader.search_code(task_id, commit, query="page_size",
                                    limit=10, timeout_seconds=left)
```

在调用方完成授权、预算检查并准备派发时，同步执行 `reader.before_test(task_id)`。它必须正常返回。出现 `ExplorationError` 就终止本次派发，保留诊断，禁止继续调用测试。PR4 的 `CatalogManager.run_tests` 在验证登记后也会互斥切换并在整个测试期间阻止检索。真实测试仍由原 Runtime 预留名额、校验、结算和保存。释放失败时不会进入测试沙箱。

任务结束先 `reader.close_task(task_id)`，原 `cleanup_workspace(task_id)` 也会撤销并再次检查。两者都允许重复。无法确认释放时保留副本和执行记录，恢复后对同一任务重试清理。禁止删除待查目录、手改登记、按容器名强删或跳过错误。检索恢复须通过新的受信读取容器，沿用原任务时钟、镜像和仍有效的进度。

## 三个异步方法

前两项参数始终为 `task_id, commit_id`，其他均为关键字。`timeout_seconds` 必填、有限、严格为正，最多用 5 秒。超时抛出 `TimeoutError`，取消传递 `asyncio.CancelledError`，环境和参数错误用受控的 `ExplorationError(code, stage)`。A #11 保留其原有的校验和错误转换。

| 方法 | 业务参数 | 核对方式 |
| --- | --- | --- |
| `list_repository_files` | `path=None, limit=10` | 目录按完整分量匹配。只返回允许的相对文件名 |
| `search_code` | `query, limit=10` | 在可见文本中区分大小写做字面匹配。每个起始物理行至多一项，不解释正则或命令 |
| `read_file` | `path, start_line, end_line` | 从 1 开始的闭区间，最多 100 行，上限 1,000,000。优先合成一个连续片段 |

列表、搜索每次 1–20 条。查询 1–160 字符，拒绝空白、NUL 和无效 Unicode。证据不得跨越 100 行，超长跨行查询报 `SPAN_LIMIT`。路径最多 240 字符。空文件或越过末尾的内部原因为 `past_eof`。未登记文件和禁用路径分别拒绝，敏感路径在查询清单之前拒绝。

A #11 接收 `RepositoryPage(task_id, commit_id, items, truncated)`。条目仅含 `Source(path, start_line, end_line, text)`。列表行号为 `None`。片段缩短或屏蔽、未交付项、未查文件和覆盖缺口都会使旧页保守标记 `truncated=True`。A 还会清洗和裁剪，可能改变文字或删掉条目。`truncated` 无法单独确定是否能继续。

## B 内部进度试验

`list_batch`、`search_batch`、`read_batch`、`next_position` 仅供可信的 B 侧验证。前两者允许可选的 `position`。原三方法不接受这些新参数，A 的模型工具表没有改变。

| 内部事实 | 含义 |
| --- | --- |
| `scanned / total` | 已完整处理的候选数与全部候选数，包含已分类的二进制及有缺口的文件 |
| `next_line` | 下一起始行。大于 1 时当前文件尚未处理完 |
| `more_items` | 本批已排序的结果还有未交出的项目 |
| `more_files` | 仍有候选未处理完，可与 `more_items` 同时成立 |
| `text_clipped` | 本页有缩短或屏蔽。不能据此推断有下一页 |
| `gaps / excluded_binary` | 累计记录无法解码、文件超限、行数超限的数量，二进制另计 |
| `reason / no_match` | 记录停止原因。只有当前允许的可见范围查完、没有覆盖缺口、没有发现结果时才能判断无匹配 |

先用同一调用的 `receipt` 和实际留下的连续前缀长度 `kept` 调用 `next_position(task_id, commit_id, receipt=..., kept=...)`。若返回 `None` 就停止。有位置时原样携带相同工具、查询或目录和条数继续。首批给 20 条只留 8 条时，下一项是第 9 条。20 条都保留但最后一段变短时，若没有积压及待查文件，就没有下一页。空批次可以确认 0 条并继续已推进的扫描。非空批首项也留不下时报 `OUTPUT_LIMIT`。

相同位置重复调用重放原页。每个回执只接受一次一致的确认，不能改数。位置是随机 128 位能力值。键绑定任务、副本、提交、工具、参数、条数、策略版本及任务内随机盐。过期、逐出、换查询、损坏或换任务报 `INVALID_POSITION`。关闭即撤销。取消活动读取会清空可继续状态。超时不发布迟到结果，保留先前已确认的页。日志只写不可用于确认的回执摘要。

## 可信入口与文件范围

1. PR1 核实 Git 清单时同时保留 blob ID、目录身份、普通文件元数据和分离 HEAD 的身份。每次请求复查原清单对象、任务与登记状态、锁、工作区边界和固定 SHA。宿主对目标只核对元数据和有界的 Git 身份标记。文件正文只进容器。
2. 只在新建的 B 私有账本增加 `EXPLORE`，必须没有测试组。旧操作枚举、全局唯一未释放位、任务镜像 ID、引擎与执行标签约束仍生效。旧表不为 PR6 改建，安装时返回 `REGISTRY_UNSUPPORTED`。新操作的对外启用及历史迁移仍待双方评审。
3. 复用本地通过自检的 `issue-agent-bpr4/{general,data,web}:py312-v7` 镜像 ID，不拉取或改写标签。读取进程固定为隔离的 `python -I -B -S -u -c`，程序是 `reader.py` 按通用换行读取后与 `channel.READER_SHA256` 匹配的受信源码。参数只经带随机数和长度上限的 JSON 帧输入。修改受信程序必须重新核对摘要和测试。
4. 创建及复用时核对镜像、执行标识、挂载、用户、命令和隔离配置。读取容器附 `io.issue-agent.reader=b-pr6`。仅挂只读 `/workspace` 和遮挡 `.git` 的只读临时文件系统。禁网、只读根、无额外能力、固定非特权用户、禁提权、禁容器日志。原 PR2 自检与 PR4 测试有各自入口。
5. 文件按目录句柄逐层无跟随打开，校验普通文件、链接数、设备及前后身份，并在容器内重算 Git blob ID。先核验内容再解析。续页及重放复核已查路径的元数据及此前完整覆盖中打开过的 blob。与 Git 对象字节不符的工作树转换会被拒绝。
6. 仅接受 Python、存根、文档、配置、依赖文本、Dockerfile 和 Makefile。各目录分量和文件名先排除隐藏路径、凭证及疑似秘密、依赖缓存、构建产物和评测材料。允许 `.github` 目录，仍逐分量过滤。非法编码和资源超限形成覆盖缺口。二进制按 NUL 和控制字符策略排除。
7. 严格 UTF-8，可有 BOM。CRLF、CR、LF 按物理行计数，读取片段用 LF 连接，搜索按原文分隔符匹配，末尾分隔符归属前一行。Cookie 导出文件与 INI、TOML 的 Cookie 段也按敏感内容处理。先整文件识别敏感字段、常见凭证段、PEM、三引号和缩进块，再切片。引号内的 Cookie、Set-Cookie、授权等字段也按键和值整体屏蔽，涵盖换行分隔、数组和对象。能确定末端时保留同一行的普通字段，末端不明时保守屏蔽后文。混有隐藏内容的行不参与 AST。读取和摘录在输出时才显示 `[redacted]`，保持行号并标明裁剪。查询不能跨隐藏片段匹配，替换文字不进入索引、线索或排序。规则可能误屏蔽，也不承诺识别任意编码或拆分的秘密。未批准的真实外部仓库继续禁用。

## 排序和资源

`explore-2` 对标题前 512 字符和正文前 8192 字符使用相同的遮蔽规则，最多抽取 24 个线索。不保存原 Issue。按文件名命中加 4、父路径命中加 1、相对路径打破平局。先确定文件次序，再对本批可见匹配按路径相关性、真实命中所在定义、查询与路径关系、行内线索及路径行号排序。定义名含查询加 8，普通定义加 4，路径含查询加 2，行内线索至多加 3。AST 不可用时保留字面搜索。低分文件保留，已交付次序固定，不承诺全库全局最优。

| 来源 | 限制 |
| --- | --- |
| `config/defaults.toml` 与原 Runtime | 任务 120 秒，20 秒收尾。测试 15 秒、最多两次。只读工具最多 5 秒，排队、启动、传输、核验均计时 |
| 原沙箱 | 单执行位、2 CPU、1 GiB 内存及同值总交换上限、128 进程、64 MiB 临时盘、1 MiB 输出上限、2 秒容器清理上限 |
| `reader.py` | 至多 300 个文件、4 MiB 已读字节、单文件 1 MiB、131072 个换行、每文件每批最多检查 4096 个起始行、每批最多 64 条命中。可在文件边界提前返回 |
| 静态分析和输出 | AST 只尝试 64 KiB 以内 Python 文件，批内累计处理文本超过 512 KiB 后跳过。命中摘录 360 字符，连续读取 3400 字符。B 限路径及正文总长，A 再限制完整序列化结果 4000 字符 |
| `progress.py` | 每任务至多 32 批，按代码估算上限 4 MiB，最长 90 秒。该估算不含 PR1 清单、文件排序索引或 Python 进程总内存 |

工作预算取调用余量、单调时钟、任务可用余量和总剩余扣除预留的最早截止。原准备开始时间只提供额外上限。调用方仍须从受理时提供任务时钟。收尾使用总剩余，可能晚于工作截止返回。未确认的创建或释放保留登记并阻止新工作。重启时按原租约和账本恢复，禁止宿主读正文兜底。

新的 `EXPLORE` 登记先按创建待定处理。创建调用前的预算检查失败，或第二次读者校验、客户端路径解析、临时配置准备明确失败，或本次本地发起点确认找不到程序、启动进程前已截止、操作系统拒绝创建进程，才记录 `reader.not_sent.*`。只有本次挂载拒绝和客户端明确报告的名称冲突可按对应阶段核销。无明细 OSError 保持待定。清除创建待定位后仍须经过原有归属检查和释放程序。客户端已启动、异常发生位置不明、回执丢失、崩溃时都不能用耗时、错误码或查无对象证明未派发。历史 `CREATE_UNCONFIRMED` 不追溯改写。此区分仅用于新读取操作。

## 第三轮内部接入与覆盖

纯读的 PR7 在同一管理器装好全新 ApprovedEngine 后，用
`sandbox, reader = RepositoryExploration._with_approved_sandbox(workspaces)`
代替分别构造两者。它在管理器锁内创建一次原 Sandbox，核对 general 和批准、实际探测、可用 ID 集合，只给读取器保留 general。PR7 继续核对授权并负责在引擎内阻止未决后的探针，可用布尔 probe_unknown 标明未决。测试授权路径仍走原 catalog。独立入口按登记库拒绝占位和创建未决，探针无回执时锁住当前管理器。两条路径均不接受外传镜像表。

每次新扫描用本次读者核对新文件，续页额外复核先前覆盖，重放复核整段。按固定顺序分组，每组最多 300 项和 4 MiB，额外最多 4 组。超过复核能力返回 COVERAGE_GAP。单文件超限仍记缺口。私有帧的 sizes 由既有身份记录给出，每项限制读取长度，最多 12 个线程并行执行原路径与 Git 对象校验。总时限不变。发布时重新检查依赖位置或原回执是否仍在有效缓存中。

## 开发复跑

在获准组合的项目根使用 Python 3.12 和原依赖。测试构造独立 Git 对象摘要和分离 HEAD 标记，只替代传输，不克隆、不执行 Git 写操作。实际文件身份、SQLite、Docker、A 工具转换和选定的 PR4 测试各自有断言。测试源码和预期位于挂载副本外。依次运行。把 `$NewEvidence` 设为获准的项目树外目录内尚未使用的 JSON 文件路径。

```powershell
python -B -X utf8 -m tests.exploration --help
python -B -X utf8 -m tests.exploration --suite unit
python -B -X utf8 -m tests.exploration --suite unit --only 03 07 10 11 12
python -B -X utf8 -m unittest tests.exploration.test_fields tests.exploration.test_dispatch tests.exploration.test_interruption
python -B -X utf8 -m tests.exploration --suite docker --only 07 08
python -B -X utf8 -m tests.exploration --suite docker
python -B -X utf8 -m tests.exploration --suite regression --evidence $NewEvidence
```

`docker` 包括 `boundaries`。只有持有独占 Docker 时段并且 v7 镜像均在本地时才运行。`regression` 和 `all` 需指定项目树外获准的新证据文件，供 PR5 的临时输出使用。旧样例物理换行差异可能触发历史断言，保留原判据和实际失败。不要覆盖首跑或以脚本返回成功替代独立验收。

专用隔离用例在每类的第一项预检，逐个检查镜像。预检、管理器、执行或清理失败即停止本次套件。每次清理核对原执行记录是否仍在、释放是否确认、剩余登记、活动状态、目录、锁和执行位。清理前已观察到未确认时，即使随后查询为空也停止。已确认释放的正常用例可连续运行。直接用 `unittest` 运行这些类也会停止当前结果，同一进程换类或换结果仍受阻。这个进程内保护不负责跨进程恢复。发生中断须保留现场交独立复核，禁止另开进程、换账本或单凭空查询继续。

需完整记录时向专用命令提供 `--evidence`。查看 `first_failure`、`tests` 中的后续清理事实和 `unexecuted`。预检或初始化失败可计入 `summary.run`，因用例体尚未开始也会出现在未执行清单。正常完成返回 0，失败返回 1，捕获中断返回 130。只运行 `unit` 即可通过合成标记、内存账本和封闭替身验证这些反例，无需启动 Docker。
