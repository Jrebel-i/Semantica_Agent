# S15.5 场景管理浏览器与数据库复验（#76）

以下记录对应 S15.5 的独立场景文件。在当时的提交上使用原步骤，最近一次更新旧脚本的提交为 `6679b4ba64b637170a8b215fcc6ec9b0da8d8a08`。当前版本的场景保存在所属本体中，请按[发布手册](../RUNBOOK.md#可选的工作台场景回环)运行。

2026-12-16，候选 `e0960dc12e99076cecebe9924cdf3686f730071c`。Linux 原生独立副本，Python 3.12.14，PostgreSQL 18.7，Chromium 131.0.6778.33，Playwright 1.49.1。页面实际读取 `build-meta.json`，提交号 `e0960dc`，本次本地 bundle 摘要 `cbbeafcfc311`。数据库从含旧项目的 `0029_chat_sessions` 升至 `0058_synthesis_tasks`。另在 `649886c` 和迁移 0057 上预跑，以下记录取自 0058 复验。

## 范围与步骤

[浏览器脚本](scenario_browser.py)使用私有 Unix socket 创建临时 PostgreSQL 实例，运行真实迁移和 Git 仓库。Chromium 直连回环地址随机端口上的 Uvicorn，不拦截工作台请求。使用测试管理员的有效会话，登录页与外部身份提供方另验。合成文档沿用测试双模型客户端生成迁移候选，真实完成快照交付和版本确认。权限夹具在测试库中更改角色与成员关系。故障通过提交用例的 Git 写入后钩子注入。

以非 root 用户在干净副本运行，准备带 vector、pg_trgm 的 PostgreSQL 和项目锁定的前后端依赖。配置 `SEMANTICA_TEST_PG_BIN` 为含 initdb、pg_ctl、psql 的绝对目录。变量缺失、目录非绝对路径或缺少可执行工具时，浏览器测试会直接报错。使用测试专用 Python 环境，额外安装 Playwright 1.49.1 及对应 Chromium。以下命令从仓库根目录运行。

```sh
set -eu
: "${SEMANTICA_TEST_PG_BIN:?请指定 PostgreSQL 工具目录}"
sha="$(env -i PATH="$PATH" git rev-parse --short=7 HEAD)"
(cd web && env -i PATH="$PATH" HOME="$HOME" VOLTA_HOME="${VOLTA_HOME:-$HOME/.volta}" \
  SEMANTICA_GIT_SHA="$sha" SEMANTICA_BUILD_ID="0.1.0+$sha" \
  sh -ec 'pnpm typecheck && pnpm build && pnpm test Scenario --maxWorkers=1 --minWorkers=1')
env -i PATH="$PATH" LANG=C.UTF-8 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" SEMANTICA_TEST_PG_BIN="$SEMANTICA_TEST_PG_BIN" STATIC="$PWD/web/dist" \
  PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" \
  PYTHONPATH="$PWD/backend/src:$PWD/backend/tests" python - <<'PYTEST'
import os, subprocess, sys, tempfile
from pathlib import Path

root = Path.cwd()
with tempfile.TemporaryDirectory() as home:
    os.environ.update(HOME=home, KUBECONFIG=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    run = [sys.executable, "-m", "pytest", "-q"]
    tests = sorted((root / "backend/tests").glob("test_*scenario*.py"))
    subprocess.run([*run, *tests], cwd=home, check=True)
    subprocess.run([*run, "-s", "deploy/verification/scenario_browser.py"], check=True)
PYTEST
```

浏览器测试的模块级自动夹具先于 PostgreSQL 夹具执行。它禁用应用的 `.env` 读取，清除继承的 `SEMANTICA_*` 和 `GIT_*`，只传回校验过的 PostgreSQL 工具目录，使用临时 HOME 并禁用默认集群配置。用合成沙箱配置和本地 `kubectl` 记录器复验，修复前触发三次调用，修复后即使同时注入错误的 Git 路径与配置也为零。未调用真实集群。

本次使用与候选 `package.json` 和 `pnpm-lock.yaml` 一致的本机依赖缓存。首次离线安装缺包，联网重试超时，未更改锁文件。

## L13 实测

|步骤|预期|实测|
|---|---|---|
|S15-A1，普通问数成员尝试编辑与提交草稿，授维护者权限后打开编辑器，再撤销项目成员资格并复用原会话|未授权和撤权后操作被拒，正式数据不变|首次编辑、写草稿均 403，授权后编辑器 200，撤权后写草稿和浏览均 403。Git 提交、构建请求、提案、修订和裁决计数不变|
|创建 ADP 和机票大盘，表单分组并上移 GMV，切换 YAML，依次尝试未分组概览、其他项目文档、悬空概念|精确定位、保留输入且无写入|两次创建均定位到对应字段，错误 YAML 逐字保留，上述五项计数不变。有效 YAML 修改后回到表单显示新说明|
|S15-A3，ADP 送审、驳回、重开、修改重提，同版复验时两组视口各浅深色窗口分别提交旧稿，另尝试旧裁决|拒绝旧修订，保留双方文本|送审修订 1，重提后修订 3。四组旧稿各返回 409，另一次旧裁决请求也返回 409，显示当前输入和最新修订，五项计数不变|
|批准 ADP 并提交，刷新回读|只新增一次提交和一次构建请求|显示提交号和 pending_dispatch，刷新可见修订说明。驳回、重开、批准三条裁决保留。项目 Git 提交数 3→4，S07 构建请求 0→1|
|批准机票大盘，Git 写后中断，调用恢复接口再重放提交|恢复原提交，无重复请求|中断后新增一次 Git 提交，无新增构建。恢复识别 Git 中原提交，重放返回同一构建编号。最终 Git 提交 5、S07 构建请求 2、提案 2、修订 4、裁决 4|
|按 GMV 反查并核对场景和原三层文件，切换纯知识与旧项目|GMV 只定义一次，跨项目不可见，旧发布保留|两场景概览均按 GMV、单量、利润排序，原三层文件与场景创建前逐字一致。纯知识项目按同一 GMV 反查为 0，读取外项目提交和修订均 404。旧项目恢复为 active，保留 legacy 与 old_v1，显示无场景|

S15-A2 的四组组合均通过。每组以键盘打开 ADP 与指定版本文档，返回时焦点回到原文按钮。输入长名称，故意追加第二份 YAML 文档，错误后保留内容，修正后双向切换成功。Esc 确认放弃后焦点回到编辑按钮，返回列表回焦原场景。通过页面导航切至纯知识项目可查看关联概念并返回，不显示数仓绑定。再通过页面导航切至旧项目，确认无场景。页面运行时异常为零，浏览后五项持久化计数不变。

|CSS 视口|浅色|深色|
|---|---|---|
|1366 × 800|通过|通过|
|390 × 844|通过|通过|

页面根元素宽度不超过视口，编辑器横向溢出不超过 1 CSS 像素。仅验证桌面 Chromium 的 CSS 视口，未做真机触屏验证。

后端场景专项 26 项、前端组件 12 项、浏览器集成 1 项和 AGENTS 大小检查 2 项通过。类型检查与前端构建通过。构建提示单块超过 500 kB，测试提示 Starlette TestClient 的依赖弃用。浏览器退出、Uvicorn 停止，临时 PostgreSQL 由夹具关闭。仅合成数据，未连接外部业务服务。

首次浏览器执行不覆盖 S15-A4。未在此运行中消费构建请求，未实测真实进程终止、Pod 重建、全量与增量对比、失败保留或发布回滚。集群镜像摘要和发布号应以对应部署记录为准。

## S15-A4 独立发布与回退演练

与浏览器记录对应的 e0960dc 在测试 K8s 发布，运行号 s14-release-e0960dc，迁移 0058_synthesis_tasks，应用摘要 `sha256:91f53d211d391c168f5fe97379cadb499c8b12a6578b327e18be45ecb66ce438`。集群内 HTTP 检查与本机浏览器读取的静态摘要相同。浏览器连接的是本地独立数据库，未将其结果当作集群场景构建。

1. 经 SSH 在授权远端构建 62c35f8，再以 s15-release-b65ba2c 发布 b65ba2c。第二次 pnpm、uv 两阶段和运行器 PyArrow 安装均命中构建缓存。没有使用本地 Docker。
2. 新版本的应用摘要为 `sha256:d07070d4d29d81dee581a325cffc49e3e2f9b8789df7dfe274f87a4b95823edc`，运行器为 `sha256:2f0eb06c3e6acbc04eb5f43b9fe17e58d4ffa7ab4f483540e3253ee28b804bd2`，迁移头和静态摘要与上述 e0960dc 一致。核对两版副本集镜像后，同步更新应用配置中的提交、构建标识和运行器摘要，回退 API、worker 到 e0960dc，再恢复 b65ba2c。未降级数据库。
3. 两次均等待新 Pod 就绪，再查健康、就绪、版本、前端元数据、首页和深层路由。两次 6 项全通过。包含 SSH、滚动与检查的实测耗时分别为 58.93 秒和 37.62 秒。按运行标识清理临时构建、发布目录及终态 Job。复核 API、worker 均为 1/1，保留测试服务和卷。

## 同版复验

2026-12-16 以 `7c279f8` 重复上述浏览器验证和集群场景构建。独立数据库与浏览器使用合成数据。若 PostgreSQL 工具依赖独立目录中的动态库，运行前还需指定该目录的 LD_LIBRARY_PATH，否则 initdb 会退出。

- 运行号 s108-release-7c279f8，应用 `sha256:d55a34554eedbde2b531a590e36cc3ade198761b07492470a51810b216f858c5`，运行器 `sha256:b8055a9417540b0f52bc496f490056b3a1ddb08388a89faf0e23190c106a3fa6`。迁移 0058_synthesis_tasks。浏览器实读构建版本 7c279f8、静态摘要 cbbeafcfc311，与集群一致。后端 26 项、组件 12 项、类型、构建、浏览器四组组合均通过，旧项目和终态计数与前述一致。
- 独立 K8s Job 以运行和构建身份使用独立 PostgreSQL 测试库及真实向量与重排服务。测试项目只含六个合成概念及场景，不在真实业务项目写入。通过应用用例在同一进程领取任务并运行。Git 仅使用该 Pod 的临时目录，非跨节点共享卷验证。

|操作|预期|实测|
|---|---|---|
|全量发布|生成完整基线|发布 0726ffbedbca486a81d82d5c32316f66，图节点和切片各 6|
|场景审批后暂不提供构建身份|失败保留旧版本|返回 BUILD_ROLE_UNAVAILABLE，仍为原发布|
|恢复身份，重试增量|与全量编译一致|发布 95c285b8c0394b02a2c4570fadaa3443，复用 6 个切片，同输入逐项重编译一致|
|仅修改场景说明并审校，执行新全量|检索内容不变|发布 f0e8ddfb852e433899829b515aa65f18，复用 6 个切片，索引、证据等投影相同|
|回退至增量再恢复全量|绑定版本和 Git 版本均匹配|先回到 e27d53e，再恢复 c047bdb，核对检索无降级。进程峰值 RSS 132532 KiB|

终态验收、迁移、检查 Job 和对应远端临时目录已回收，API 和 worker 均为 1/1。保留隔离库、镜像和服务，未删除卷或触碰旧集群。前述应用回退演练覆盖 Pod 重建，本组数据回退仅覆盖项目发布，不验证会话网络或真实用户问答。

### 同版跨 Pod 恢复和联合变更

另用迁移至 0058 的独立库和 256 MiB RWO Git 卷，顺序启动两个同摘要的 Job Pod。运行和构建账号均无超级用户和绕过 RLS 权限。首个 Pod 在 Git 提交后、数据库记账前直接退出。12 秒后第二个 Pod 读到 Git 已前移，数据库仍指向旧头。核对恢复和重复提交均返回同一提交 `a92dab1f28ee25e32f9c3ed1975c2a570f14d620` 和同一构建 `job_ec299527f9d0`。包括基线在内共两个提交、两个构建请求。

- 基线 `eb6543a3a01844aaa7918b692363f243` 无场景。增量发布 `2ea7092ae2f5435fbfe6d1f5f39295fb`、回滚、恢复后场景数依次为 1、0、1，提案生效标志同步变化。固定旧发布仍可读，最终向量检索和重排无降级。保留测试卷，本次未模拟节点掉电和跨节点调度。
- 本地 `backend/tests/test_scenario_combined.py` 从批准提交后、派发前的同一 SQLite 快照和 Git 版本分别执行全量和增量。仅增加场景和同时改指标显示名两组的发布清单、向量、调试命中与归一化 OSSIE 预览均一致。暂移 B 快照后构建失败，旧发布可用，恢复后重试成功。回滚保留后续提交，待派发请求转为 needs_reconcile。该补充用例使用模拟 DTB 和本地索引，未访问实际数仓。

### 旧项目集群升级和旧稿冲突复验

同一镜像另用全新独立 PostgreSQL 库。在 0029_chat_sessions 导入合成旧知识项目，升级到 0058_synthesis_tasks 并重复迁移，两次都保留 init_failed、legacy、图和向量库绑定、old_v1 指针及清单摘要。另一 Pod 以运行身份通过应用恢复并重放，两次均为 active，目录 empty_tree、0 场景。构建总数保持 1，提案保持 0。两个 Pod 均零重启，没有连接外部旧索引。保留测试库。恢复演练和升级演练的 Job 分别配置 1800 秒、900 秒自动回收。

浏览器另以四个窗口同时打开重提之前的修订。重提后分别保存，各自收到 409，保留各自输入且可见最新修订，每次冲突后五项持久化计数均不变。完整回放 196.22 秒通过。移动尺寸使用 Chromium 视口模拟。
