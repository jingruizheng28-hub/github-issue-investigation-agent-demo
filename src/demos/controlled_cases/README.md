# 受控双案离线复验

Windows x64，CPython 3.12.10 官方用户安装布局。将干净检出目录命名为 src，在它的父目录打开 PowerShell。检出前设置 core.autocrlf=false，保持原字节，不用编辑器批量转换换行。除本目录和检出元数据外只允许底本 277 项，禁止缓存、重解析点和额外模块。交付清单须由独立人员先核对，不能用待测副本重新生成信任依据。

底本 c800be7ea9da4dbcdecb74a418c0da39bfebf72f，树 31cb2a2669b680f2afbb9252e2f786efc381e89d。CSV 63f783bbf63c3a999d596b3395d6bc89a2c92ca1，分页 19d0a58d4422cfc8a32c27bbef461e0d7f703886。提交标识来自封存映射。程序按 base.json 核验字节并重建树，另验公开 issue、文件名和样例树。没有远程查询或重建提交对象。结果中的 external_provenance_checked 指这套本地来源核验。

## 离线准备

python.exe 和 649 项运行库按 run.py、python.json 固定。packages 是独立只读目录，使用已审核的 Windows CPython 3.12 wheel 集合，包括 OpenMinion 0.1.9。按 driver/deps.json 逐路径从离线 wheel 取同名成员，核对 SHA-256 的无填充 URL-safe Base64，只复制匹配的 3101 项到空目录，保持层级。缺项或冲突就停止。不要复制 dist-info、脚本、缓存或 .pth。精确字节清单为准，未随包分发 wheel。unit 不加载外部依赖。

```powershell
$py = (Get-Command python.exe).Source
$d = 'src/demos/controlled_cases'
$deps = (Resolve-Path ./packages).Path
New-Item -ItemType Directory -Force work,proof
foreach ($case in 'csv','pagination') {
  & $py -I -B -S "$d/grading/$case/selftest.py"
  if ($LASTEXITCODE) { throw 'grading' }
  foreach ($mode in 'unit','sdk') {
    & $py -I -B -S "$d/driver/run.py" $case $deps $mode
    if ($LASTEXITCODE) { throw $mode }
  }
}
```

最后一参省略即 unit。两种模式共用调查循环及工具注册，以模拟测试结果验证流程。sdk 使用真实编码及离线发送替身。核对 proof/offline-*.json 中 offline_complete、dispatch 为 0、cleanup 为 true。离线模拟不代表独立调查成功。

## 隔离登记测试

仅在已有许可、Docker Desktop Linux 引擎及 local.py 固定的二进制和镜像均就绪时，继续在同一窗口执行。DockerDesktop 与 Python 文件夹同处 Programs。禁止拉取、构建、挂载和联网。驱动检查单槽，首案异常或未确认回收时停止。

```powershell
foreach ($case in 'csv','pagination') {
  & $py -I -B -S "$d/driver/run.py" $case $deps docker
  if ($LASTEXITCODE) { throw $case }
  $file = Get-ChildItem proof/offline-*.json | Sort-Object LastWriteTime -Descending | Select-Object -First 1
  $r = Get-Content -Raw $file.FullName | ConvertFrom-Json
  if ($r.mode -ne 'docker' -or $r.cleanup -ne $true -or $r.dispatch -ne 0) { throw 'stop' }
}
```

检查登记失败及回收记录。CSV 保留逐例状态，分页登记 pagination_repro 两例、adapter_pagination 五例。宿主不执行目标。开发环境未验证容器。

## 授权与评分

Step 4B 关闭。离线入口不接受 live。独立主管 controlled.py 仅供未来另行授权，须重新审核入口摘要、按案按目录计算的 scope（对 driver.sha256 原始字节、案名 UTF-8、单个零字节和目录摘要的 ASCII 小写十六进制串依次拼接后取 SHA-256。目录摘要取 STATE.resolve(strict=True) 转字符串后经 os.path.normcase 规范化的 UTF-8 字节的 SHA-256，迁移后须重新审批，通知与日志不记录明文目录） 和单次通知，reviews 在检出外。任务 controlled-v1-加案名，work 下的消费目录不可重置或复用。禁止以自测通知授权。

调查结束并确认清理后，独立评审才能在检出外 labels 目录提供对应参考。独立调用 grading/案名/grade.py，使用相同 Python 隔离参数，依次传入结果摘要、参考摘要、任务 ID、scope、参考文件名。退出码 0 为成功，1 为有效未成功，2 为拒绝。只有执行失败已在评估前可见、同一有效假设直接引用全部要求位置且无反证等原条件齐备才计成功。虚拟自测不需要参考。未做真实发送、真实评分或独立验收。
