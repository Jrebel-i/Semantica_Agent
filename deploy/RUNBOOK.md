# Semantica Agent 发布与运维手册（S14.1）

本文档说明如何在未安装本地 Docker 的开发机上，通过受控 SSH 远端构建节点和部署节点完成 `Semantica_Agent` 测试命名空间的最小工作台与运行镜像发布。所有示例均使用占位符，真实主机、密钥和数据库口令一律通过外部注入，禁止写入仓库或镜像。

## 1. 设计约束

1. **禁止本地 Docker**：构建与推送必须在获授权的 `BUILD_HOST` 上通过 SSH 执行；远端 SSH 或 `docker version` 预检失败时立即停止，禁止回退到本地构建。
2. **禁止复用旧系统资源**：目标命名空间不得为 `default`、`kube-*`、`dataagent`、`semantica-dataagent` 或 `semantica-legacy`。
3. **仅按不可变摘要部署**：Deployment 与 Migration Job 必须使用带 `@sha256:...` 的完整镜像摘要，拒绝 `:latest` 或可变 tag。
4. **先迁移后发布**：单次 Migration Job（`backoffLimit: 0`）成功完成后才允许执行 `kubectl apply -k`，迁移失败立即阻断发布。

## 2. 必填目标参数

| 参数名 | 说明 | 示例占位符 |
| --- | --- | --- |
| `CLUSTER_CONTEXT` | 目标 Kubernetes kubeconfig context | `<test-cluster-context>` |
| `APP_NAMESPACE` | 独立测试命名空间（与旧应用隔离） | `semantica-agent-test` |
| `BUILD_HOST` | 获授权的远端 Docker 构建机 SSH 目标 | `<build-user>@<build-host>` |
| `DEPLOY_HOST` | 拥有目标集群 `kubectl` 权限的部署机 | `<deploy-user>@<deploy-host>` |
| `IMAGE_REGISTRY` | 镜像仓库前缀 | `<registry.example.invalid/semantica>` |
| `APP_IMAGE_NAME` | 工作台应用镜像名（同版含 Web+API+Worker） | `semantica-agent` |
| `RUNNER_IMAGE_NAME` | 隔离执行器镜像名 | `semantica-agent-runner` |
| `TEST_DOMAIN` | 测试域名（纯主机名，无协议与路径） | `<test.semantica.example.invalid>` |
| `TARGET_COMMIT` | 可选，要打包发布的提交（默认 `HEAD`） | `<git-commit-sha>` |
| `APP_VERSION` | 可选，版本号（默认读取目标提交的 `backend/pyproject.toml`） | `0.1.0` |
| `RUN_ID` | 可选，本次发布唯一编号（默认 `<utc>-<sha>`） | `20261214120000-485c9dc` |
| `REMOTE_DOCKER_CMD` | 可选，远端 Docker 命令前缀（默认 `sudo -n docker`） | `sudo -n docker` |
| `TEST_URL` | 可选，冒烟地址（默认 `https://$TEST_DOMAIN`） | `https://<test.semantica.example.invalid>` |

首装迁移前创建应用服务账号并单独发布当前迁移 Job 的 ConfigMap。升级仅在迁移成功后替换工作负载配置。worker 至少连续就绪 30 秒，随后分别核对 API 与 worker 镜像摘要。

## 3. 发布前带外准备（一次性）

在目标命名空间预先由密钥管理流程创建外部 `Secret`（模板见 `deploy/k8s/base/secret.example.yaml`，该文件不纳入 Kustomize）：

```bash
kubectl --context "<test-cluster-context>" create namespace semantica-agent-test --dry-run=client -o yaml | \
  kubectl --context "<test-cluster-context>" apply -f -

kubectl --context "<test-cluster-context>" -n semantica-agent-test create secret generic semantica-app-secrets \
  --from-literal=SEMANTICA_DATABASE_URL="postgresql+psycopg://<user>:<password>@<pg-host>:5432/<db>" \
  --from-literal=SEMANTICA_REDIS_URL="redis://:<password>@<redis-host>:6379/0" \
  --from-literal=SEMANTICA_CREDENTIAL_MASTER_KEYS="v1:<external-key-material>" \
  --from-literal=SEMANTICA_AUTH_SECRET_KEY="<at-least-32-char-random-secret>"
```

部署前先核对下文「PostgreSQL 项目开通验证」的扩展、角色和升级条件。迁移 Job 使用独立的 `semantica-migrate-secrets`，含迁移角色的 `SEMANTICA_DATABASE_URL` 及独立的 `SEMANTICA_AUTH_SECRET_KEY` 和 `SEMANTICA_CREDENTIAL_MASTER_KEYS`（含 v1）。迁移前只安装服务账号及按 RUN_ID 隔离的 ConfigMap。API 和 worker 的 `semantica-app-secrets` 只含运行角色，另外向 worker 注入 `semantica-builder-secrets` 中的 `SEMANTICA_BUILDER_DATABASE_URL`。预先授予迁移所有者创建新表和序列时的运行角色默认权限，升级后复核检索表及构建角色的最小授权。

首次空库部署完成后，通过一次受控 Job 或运维会话执行管理员初始化（无默认口令）：

```bash
printf '%s\n' "<strong-passphrase>" | semantica-init-admin --username "<admin-user>" --display-name "Platform Admin" --password-stdin
```

## 4. 标准发布流程

### 可选的本机离线验证

用普通 Linux 用户在仓库根目录运行 `python3 deploy/verification/test_production.py`。本机需有 Bash、Git、uv、Python 3.12、已缓存的锁定依赖和已构建的 `web/dist`。可用 `SEMANTICA_TEST_WEB_DIST` 指定其他前端构建目录。

该命令在临时目录分步安装生产依赖，验证 Celery 注册与 Redis 传输加载、Git 写入、SQLite 迁移、回环地址上的六条路由和静态文件摘要，再检查仅修改项目源码后的依赖版本。

要复验真实队列，运行 `SEMANTICA_TEST_REDIS_SERVER="$(command -v redis-server)" python3 deploy/verification/test_production.py`，需先确认变量指向可执行文件的绝对路径。脚本在随机回环端口启动临时 Redis，关闭持久化并生成一次性口令。第一个单进程 worker 领取合成任务后被终止，替代 worker 消费停机期间排队的任务。调用应用恢复流程重派待派发任务和已过期的租约，核对重复投递后每项业务结果只写入一次。未设置该变量时跳过真实队列。

如需对比发布脚本耗时，请在包含 `5cfc21b` 的 Git 工作区进入 `backend/`，用测试环境运行 `PYTHONPATH=src:tests:.. python -m pytest -q -s ../scripts/bench_release.py`。基线脚本与当前脚本打包相同的 HEAD，复用一个 Uvicorn 服务，每版预热一次、测量五次，并逐项对比四份 JSON 报告的原有字段。当前脚本新增的回滚字段另按上版模拟清单校验。Git 归档、清单渲染和 HTTP 检查实际执行，SSH 与 SCP 由本机测试程序记录，镜像构建和集群发布耗时不在统计范围内。

### 可选的工作台场景回环

使用普通 Linux 用户、项目测试环境和已构建的工作台。另需 Playwright 1.49.1 和配套 Chromium，以及装有 vector、pg_trgm 的 PostgreSQL。将 `SEMANTICA_TEST_PG_BIN` 设为包含 initdb、pg_ctl、psql 的绝对目录。从仓库根目录运行以下命令。

```bash
STATIC="$PWD/web/dist" TMPDIR=/tmp PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  PYTHONPATH="$PWD/backend/src:$PWD/backend/tests:$PWD" \
  python -m pytest -q -s deploy/verification/scenario_current.py
```

浏览器仅访问回环地址。测试通过私有 Unix socket 启动临时数据库，用合成账号和临时 Git 仓库复验本体内场景的编辑、权限、送审和冲突恢复。旧入口 `deploy/verification/scenario_browser.py::test_browser` 运行同一流程。[S15.5 验收记录](verification/76-browser.md)保留原版独立场景文件的操作步骤。

以上检查均不访问现有 Redis、远程主机或集群，也不构建镜像。正式发布仍需完成下面的预检与验收。

### 步骤 A：只读预检

```bash
export CLUSTER_CONTEXT="<test-cluster-context>"
export APP_NAMESPACE="semantica-agent-test"
export BUILD_HOST="<build-user>@<build-host>"
export DEPLOY_HOST="<deploy-user>@<deploy-host>"
export IMAGE_REGISTRY="<registry.example.invalid/semantica>"
export APP_IMAGE_NAME="semantica-agent"
export RUNNER_IMAGE_NAME="semantica-agent-runner"
export TEST_DOMAIN="<test.semantica.example.invalid>"
export REPORT_DIR="./release-reports"

./deploy/scripts/preflight.sh
```

单独运行预检或构建脚本时，默认从 `TARGET_COMMIT` 的 Git 归档读取版本和所需的迁移文件。未提交的改动不会进入默认报告。显式设置 `APP_VERSION` 可覆盖版本。预检脚本也接受仅含 `backend/migrations` 的 `RELEASE_SNAPSHOT`，此时沿用 `REPO_ROOT` 的版本或显式传入的 `APP_VERSION`。一键发布会同时传入本次提交的归档和解析后的版本。

预检按仓库约定静态读取 `backend/migrations/versions/*.py` 中的 `revision` 和 `down_revision` 字面量，忽略以 `__init__` 或 `.#` 开头的文件。首个迁移也要显式声明 `down_revision = None`。迁移 Job 会实际执行 Alembic。

检查 `preflight.json` 中的迁移头、远端 Docker 版本和上版镜像。预检按名称只读查询两个 Deployment 和 `semantica-app-config`。客户端还可能核对命名空间，不读取 Secret。查询失败或响应无效会停止发布，保留上次报告。成功发布时，`release-record.json` 也保留以下信息。

- `previous_api_image`、`previous_worker_image` 按主容器名记录。旧版仅有一个业务容器时保留该引用。缺失或无法确定时为空。
- `previous_runner_sources` 分列配置中的 `SEMANTICA_RUNNER_IMAGE_DIGEST`、API 的 `SEMANTICA_CHAT_SANDBOX.image` 和管理容器的 `RUNNER_IMAGE`。可见的默认镜像摘要一致时写入 `previous_runner_image`，分歧或无法解析时为空。其他运行器单列在 `previous_additional_runner_images`。
- `previous_image_status` 为 `absent` 表示三个对象均未找到，首次安装可继续。`declared` 表示清单中的应用与默认运行器摘要齐全一致，仍需验证实际运行版本。旧版仅装 API、组件缺失、使用间接配置或多运行器时，可能显示 `manual`。这条提示不会自动暂停后续步骤。请先用只读预检比对上次留档、已审批配置和运行中的 Pod，核实兼容组合后再开始发布。不可将空值用本次构建结果补齐。

按 [S14](../docs/specs/14-release.md) 将上次已核验的发布单、原始清单、可选会话补丁和恢复点另存于受限目录。脱敏样例不能用于部署。

### 步骤 B：一键远端构建、迁移、部署与冒烟验收

```bash
./deploy/scripts/release.sh
```

脚本按顺序执行以下闸门，任何一步失败即中止：
1. 调用 `preflight.sh` 校验目标参数、命名空间白名单、单迁移头、远端 SSH Docker 与集群连通性。
2. 调用 `remote-build.sh` 用 `git archive` 导出目标提交并上传至 `BUILD_HOST` 的独立目录，远端构建并推送 `app` 与 `runner` 镜像，校验双方 `@sha256:<64位>` 摘要。
3. 调用 `render-manifests.sh` 生成渲染清单并做静态校验（无残留占位符、无 `:latest`/可变 tag、无明文 `Secret`）。
4. 确认命名空间内已存在带外 `semantica-app-secrets`，先执行 `semantica-migrate-<RUN_ID>` Job 并等待 `condition=complete`。
5. 执行 `kubectl diff -k` 与 `kubectl apply -k`，等待 `semantica-api` 和 `semantica-worker` 就绪，并逐 Pod 核对运行容器 `imageID` 与发布摘要一致。
6. 按排序后的 `entry_files` 逐项读取 JS、CSS，将每个文件名的 UTF-8 字节和响应原始字节依次送入 SHA-256，前 12 位十六进制必须与 `bundle_hash` 相同。回退到 #113 之前的制品时，使用该版本配套的检查脚本，旧标签不代表最终文件摘要。调用 `smoke.sh` 验证 `/healthz`、`/readyz`、`/api/v1/system/version`（`build_aligned: true`）、`/build-meta.json` 与 `/`、`/p/air-dw/knowledge/semantics` HTML `<meta name="semantica-bundle-hash">` 完全一致。

各阶段成功后，脚本依次将 `preflight.json`、`build-result.json` 和 `smoke-result.json` 原子替换到 `REPORT_DIR`。全部通过后才更新 `release-record.json`。失败时，已完成阶段的报告仍可查看。发布只读取本轮私有副本。各文件分别保留最后一次成功写入的内容。并发共用目录或单进程复用目录后中途失败，都可能让四份文件来自不同轮次。成功时可从同一份 `release-record.json` 核对该轮的镜像、迁移头和内嵌的冒烟结果。清理或回滚前请核对本轮编号与提交。如果需要完整留档，为每次发布指定独立的 `REPORT_DIR`。

### 步骤 C：按运行编号清理临时资源

```bash
export RUN_ID="$(python3 -c 'import json; print(json.load(open("./release-reports/release-record.json"))["run_id"])')"
./deploy/scripts/cleanup.sh
```

`cleanup.sh` 仅删除本 `RUN_ID` 对应的远端临时目录、迁移配置和已完成的迁移 Job，不会触碰 Secret、PVC、命名空间或既有业务数据。

## 5. 故障定位与回滚

- **远端构建预检失败**：确认本机 SSH 免密认证、远端 `sudo -n docker version` 权限以及 `BUILD_HOST` 磁盘空间，禁止在本地运行 `docker`。
- **迁移 Job 失败**：通过 `kubectl --context "<test-cluster-context>" -n semantica-agent-test logs job/semantica-migrate-<RUN_ID>` 排查；`Deployment` 不会被更新，可安全保留旧版本。
- **应用 Rollout 或 Smoke 失败**　暂停新任务和会话，等待在途任务安全结束，保存未结查询和知识发布指针。先核实本轮 `preflight.json` 的运行编号、目标环境与提交。失败时目录中的成功记录可能属于其他轮次。

### 按上次已验证的版本成组回滚

1. 从本环境上次验收通过的 `release-record.json` 取 `app_image_digest`、`runner_image_digest`，与本轮预检和上版清单交叉核对。核对上版发布单自身的目标、提交、构建号和迁移头。首次安装没有上版可切回。缺失或冲突时先定位已验证的恢复点。
2. 确认旧应用能读当前数据。若不兼容，按演练恢复关系库、Git 引用和索引，核实三者与知识指针一致。仅知识版本故障按 S07 处理。
3. 使用上版留档清单。需重现清单时，从上版 `commit` 的 Git 归档运行配套 `render-manifests.sh`，将上版应用与 runner 摘要传给 `APP_IMAGE_DIGEST` 和 `RUNNER_IMAGE_DIGEST`，一并恢复 `APP_VERSION`、`GIT_SHA`、`BUILD_ID` 和 `RUN_ID`，核对原命名空间和域名。已启用快照的环境保留 `ZONE_A_STORAGE=pvc` 与 `zone-a` 覆盖层。
4. 在授权部署机用原 context 审阅并执行上版工作负载覆盖层的 `kubectl diff -k` 和 `kubectl apply -k`。同时恢复两个 Deployment、版本配置和 runner 摘要，不重跑迁移 Job。已启用会话时，按[会话管理手册](runner/manager/README.md)恢复同版审批过的管理镜像和补丁，逐一核对各运行器配置。
5. 分别等待 `deployment/semantica-api` 和 `deployment/semantica-worker` 的 `rollout status` 成功。逐 Pod 核对主容器 `ready` 和 `imageID`。按 S13 用合成会话验证实际 runner 摘要和回收。以上版的提交短码、应用版本、构建号及迁移头运行配套 `smoke.sh`。复验 [L02、L03、L05、L12](../docs/specs/acceptance.md) 并留存脱敏结果后恢复流量。

## 6. 脱敏验收记录模板

| 字段 | 填报内容 |
| --- | --- |
| Run ID / 日期 / 提交 | `<RUN_ID>` / `<YYYY-MM-DD>` / `<GIT_SHA>` |
| 目标与摘要 | context=`<ctx>`, ns=`<ns>`, app=`<repo@sha256:...>`, runner=`<repo@sha256:...>` |
| 预期结果 | 迁移头 `<head>`、pod `imageID` 匹配、`/readyz` HTTP 200、`build_aligned: true` |
| 实测输出 | 附脱敏 `release-record.json`、`smoke-result.json` 与浏览器检查结果 |
| 清理与回滚状态 | `cleanup.sh` 已执行，已核对上版应用和 runner 摘要及回滚演练结果 |

## 7. A 区只读快照与独立导入

最小启动环境默认使用 `ZONE_A_STORAGE=disabled`，API、worker 各自挂载只读空目录，无法交付或确认快照。已启用快照的环境在每次发布、回滚时都要保留 `ZONE_A_STORAGE=pvc`，避免旧版证据暂时不可用。

1. 在目标命名空间带外预置独立的 `semantica-zone-a` 共享 PVC，要求跨节点可见、支持 POSIX 硬链接、目录 fsync 和独立备份。根目录属主设为 10002，组为 10001，权限 0750。限制可创建 Pod 或 Job 的身份，仅允许导入作业以可写方式挂载该卷。通过密钥服务创建 `semantica-zone-a-reader`，仅含 `SEMANTICA_DATABASE_URL`，使用只允许查询 `zone_a_migration_tasks`、`zone_a_document_versions` 和 `zone_a_concept_mentions` 的数据库账号。
2. 导出 `ZONE_A_STORAGE=pvc` 后执行标准发布。核对 `overlays/zone-a` 渲染结果中两个 Deployment 的卷源与挂载点均为只读。API、worker 的 `SEMANTICA_ZONE_A_SNAPSHOT_ROOT` 均应指向 `/snapshots/zone-a`。在隔离环境尝试从两个 Pod 在挂载点新建文件，均应因只读文件系统失败。
3. 使用本次发布生成的 `k8s/zone-a-import-job.yaml` 副本。该作业不参与应用滚动发布。将 args 三项依次替换为阶段为 `staged_candidate` 的项目编号、任务编号及 `candidate_manifest_sha256`。核对镜像摘要和命名空间后，由发布身份执行 `kubectl --context "$CLUSTER_CONTEXT" -n "$APP_NAMESPACE" create -f "$IMPORT_JOB_FILE"`。等作业成功，留存输出的任务编号与摘要。等价入口为 `python -m semantica_agent.modules.documents.snapshot_store PROJECT_ID TASK_ID MANIFEST_SHA256`，仅在独立导入环境运行。
4. 有权限的维护者使用同一个任务编号向 `POST /api/v1/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/confirm` 提交 `{"manifest_sha256":"<导入作业返回的摘要>"}`。确认成功才算同步。S07 生效另行核对。作业中断时可按原参数重试，已存在的文件逐字节核对，清单最后可见。遇到摘要冲突应保留现场，核查暂存版本与卷备份，禁止覆盖历史快照。恢复后从另一节点按旧版本号核验原文行号。

### 从 0022 及更早版本升级

迁移前暂停新上传并排空旧版迁移任务。0023 会清除未经过只读交付核对的同步指针，保留原文、生成检查点和原先指针所指的版本。旧进程如果在迁移后仍尝试直接写入已同步状态，数据库约束会拒绝该事务。切换完成后检查并重试中断的任务。

在文档阅读器选择待重新核验的版本，执行“重新核验并暂存”。系统复用生成结果，重新调用独立核验模型。新版本有警告或失败时，可先选中原先通过的版本完成核验与交付。按上文第 3、4 步导入并核对清单。旧版恢复不会覆盖新版的警告或失败状态。只有收到交付确认的版本可供后续构建选用，生效版本由 S07 发布链路提供。

## 8. B 区批次只读交付

**自动流程（Phase 1–3 目标）**　先核对部署版本是否支持自动交付、对账与轻量发布。完成下方存储准备和第 9 节构建配置后，按 [DTB 定时拉取](DTB-SCHEDULE.md)核验全量清单完整性，以及表数、总列数、单表列数相对同范围上次成功交付的比例。任一低于配置下限即熔断。保留旧交付和发布，排查授权、分页、附件及上游异常，核实后重拉。不得用手动确认跳过熔断。

通过检查后由[自动导入 CronJob](k8s/zone-b-auto-import.yaml)交付，只读端核验清单。先按[三项调度配置](DTB-SCHEDULE.md#从拉取到生效)核对导入卷、服务账号和各自的暂停开关。核对 `B_latest` 与 `C_head`、`C_live` 的扫描记录，重试应幂等 upsert，同指纹保持忽略，完整扫描才自动关闭已消失的问题。随后检查自动轻量构建及实际生效的 `release_id`。扫描中断时按同一输入续扫，发布失败按第 9 节处理，无需重复导入。

**存储准备与异常恢复**　自动流程只需预置第 1 步并按第 4 步验证。导入中断时按第 2 步重放，已交付但确认遗漏时按第 3 步恢复。尚未部署自动流程的版本仍按第 1 至 4 步操作。

1. 沿用第 7 节的共享 PVC 和 `ZONE_A_STORAGE=pvc`。带外预建卷内 `zone_b` 子目录，属主 10003、组 10001、权限 0750。存储须支持同目录原子重命名与目录 fsync。预建禁用令牌挂载的 `semantica-zone-b-importer` ServiceAccount，及只含 `SEMANTICA_DATABASE_URL` 的 `semantica-zone-b-reader` Secret。数据库账号仅授予 `projects`、`dtb_pull_configs`、`dtb_pull_batches`、`zone_b_table_snapshots` 的查询权。限制可创建 Job 的身份。B 区导入作业仅以可写方式挂载该子目录，API 和 worker 保持全卷只读。
2. 从本次发布渲染的 `k8s/zone-b-import-job.yaml` 复制一份，核对命名空间、镜像摘要。将 args 依次替换为成功且处于 `staged_readonly` 的项目编号、批次编号和 `manifest_sha256`。由发布身份执行 `kubectl --context "$CLUSTER_CONTEXT" -n "$APP_NAMESPACE" create -f "$IMPORT_JOB_FILE"`，留存作业输出的批次和摘要。等价独立入口为 `python -m semantica_agent.modules.warehouse.snapshot_store PROJECT_ID BATCH_ID MANIFEST_SHA256`。作业不执行 B3，不持有拉取凭据，也不修改数据库。
3. 核对作业成功且摘要相同后，具备 `builds:manage` 权限的维护者向 `POST /api/v1/builds/{project_id}/dtb-pull/batches/{batch_id}/confirm-import` 发送空请求。检查只读端核验结果、候选构建状态和任务编号。另在 S07 确认生效版本。旧批次无清单时需重新拉取。
4. 测试环境从 API、worker 验证无法在子目录写入，跨节点核对 `zone_b/<manifest_sha256>/manifest.json` 和表文件。文件名前缀是完整三段表名 UTF-8 字节的 SHA-256。导入中断后用原参数重放，已交付目录仅复核。确认导入作业均已退出后可清理其未发布的隐藏临时目录。遇到冲突保留现场，核对暂存记录与卷备份，禁止覆盖历史快照。

## 9. 全量、增量构建与发布

1. 完成下文 PostgreSQL 项目开通验证，核对 API、worker 的项目 Git 仓库与只读快照根目录一致。数仓项目先完成第 8 节，纯知识项目跳过 B 区。
2. 在平台基础设施配置中登记受信的 Embedding 服务根地址和独立平台凭据。服务须支持 Bearer 认证和 `/v1/embeddings`，返回模型版本及指定维度的向量。参数要求见下文「PostgreSQL 候选发布」。
3. 核对管理页 PostgreSQL 预检及 Embedding 探测结果。在「构建与同步」手动提交首次全量构建，核对生效版本。
4. 启动 Celery worker 后，使用 [构建调度模板](k8s/build-dispatch.yaml) 配置命名空间、镜像摘要和 Git 卷 `semantica-zone-c`，核对只读挂载的仓库和 `semantica-zone-a` 与 worker 一致。模板默认暂停且独立于基础部署。核对数据库及 Redis 连接后解除暂停，每分钟合并已确认的数仓导入及审批提交请求，扫描全量和增量构建、本人已确认的查询及过期租约。也可单次运行 `python -m semantica_agent.modules.builds.dispatch`。只向队列传递作业编号。

   启用前对照 worker 核查快照子目录、只读 Git 卷、构建所需的配置引用和信任目录，并按下文将同一结果卷读写挂载到派发器。派发器会清理过期结果，目录不一致可能留下无法访问的文件。每次发布同步更新独立 CronJob 的镜像摘要。检查最近一次 Job 的完成状态，再用已确认的单行测试计划验证自动派发。若任务持续处于 `pending_dispatch`，先核对 CronJob 的存在、暂停状态和最近一次日志，避免重新提交取数。
5. 有基线后可手动增量构建。范围、解析器或索引配置变化时重新全量构建。数仓项目在 B-C 持续对齐工作台按根因核对受影响资产、证据和路径，区分已提交修复与当前线上影响。
6. 按 [ADR 0005](../docs/adr/0005-pure-index-build-and-live-sql-schema.md) 执行全量构建，核对来源快照、入图和向量化进度、索引完整性及生效发布。构建失败时保留上一版，检查来源和索引写入。B-C 差异及粒度、JOIN 证明交由「B-C 持续对齐工作台」审校。问数按最新已交付的可查询表结构复核，缺表或缺列时检查 DTB 交付，恢复后重新校验 SQL 并确认执行。回滚窗口内保留 `knowledge_disables`、`knowledge_builds.report_json` 及配套授权，新版应用停止读写这两项。
7. 在隔离环境记录提交前后生效版本、检索条目数、阶段、耗时和资源峰值。候选写入后、发布前中断 worker 时旧指针应保留，租约过期后接管应使用全新版本。发布事务提交后重启不得重复发布。若输入已变更或核验失败，检查授权、来源交付和平台配置，再提交全量。失败的候选不参与检索，保留现场待排查。

### 恢复历史发布

在构建历史中选择「对比并回滚」，核对 A、B、C、Mapping 摘要、依赖及目标发布的索引版本。当前指针变更后需重新预览。目标索引不完整时禁止切换。若恢复后需要重新应用较新发布，也从历史中选择该版本。回滚不会恢复已撤销的权限或已撤回的来源。

核对当前版本和 `knowledge_rollbacks` 的前后版本记录。保留全部发布及其索引，使用旧发布的请求可继续读取。旧自动请求暂停为 `ROLLBACK_PAUSED`，新来源仍能触发构建。确认需发布已保留的新来源时，按当前基线手动构建。

## PostgreSQL 项目开通验证（S02.5）

新系统只使用 PostgreSQL 检索。使用独立业务库，禁止指向旧站数据库。迁移 0059
遇到非 PostgreSQL 项目、非 PostgreSQL 构建或非空旧资源表时会停止。保留原数据和
旧站服务，核对部署目标，禁止通过修改后端标记或清空资源表绕过检查。
预发布与生产环境的数据库连接必须指向 PostgreSQL。

**0058 升至 0059 需要维护窗口。** 新版本移除了旧 ORM 读取的列。构建制品后、
启动迁移 Job 前，停止接入新请求和任务，确认没有活动会话和未完成作业，
排空 API 与 worker 并停止两个工作负载。记录原副本数、镜像摘要、服务账号和发布指针，
备份关系库和 Git 引用并验证可恢复。运行迁移和运行身份检查，使用新镜像恢复副本，
确认就绪、版本、项目及凭据状态后恢复流量。如果运行检查或新部署失败，保持停服，
先修复授权或新镜像并复验。必须退回旧镜像时，先恢复已验证的升级前数据库快照，
核对迁移版本和发布指针，最后恢复旧镜像和流量。不要让旧实例连接已升级的数据库。

**首次安装或授权不全时**，在执行 `release.sh` 前先独立完成下列第 1、2 步。
脚本中的迁移 Job 会重复检查版本，随后直接检查运行权限，期间不会等待手工授权。

1. 在隔离业务库由数据库管理员将 vector、pg_trgm 安装到 public。独立迁移账号
   拥有业务表和新建 schema。运行和构建分别以 semantica_runtime、semantica_builder
   直接登录。两者均不得加入其他角色、拥有表、创建角色或库、复制、绕过 RLS
   或拥有超级权限。禁止对应用开放任意 SQL 或自行设置授权上下文。
2. 迁移账号在线升级至 head 后执行 [检索授权](postgres/search-grants.sql)。
   另按职责配置 public 业务表权限。运行账号需要项目、成员及审计等业务读写，
   构建授权核验需要读取用户、角色、项目、成员和发布记录。禁止应用使用迁移凭据。
3. 即使尚无生效发布，`/readyz` 也会预检 PostgreSQL 检索能力。核对就绪后从工作台创建项目。
   若扩展、身份、策略或权限不符，修正配置后用原 ID 续建。
   归属冲突时核查原项目，禁止重写归属或关闭策略绕过核验。
4. 本地用非 root 账号指定 `SEMANTICA_TEST_PG_BIN` 为含 initdb、pg_ctl 和 psql
   的绝对目录，确保对应服务器已安装上述扩展文件。在 backend 运行
   `python -m pytest tests/test_postgres_projects.py -q`。用例创建独立临时实例，
   仅用私有 Unix socket，未指定工具目录时跳过。此检查不替代隔离集群演练。

## A 区长文档迁移（S04.4）

升级至 0031 前排空旧任务，保留历史原文与快照。后台生成和核验沿用平台凭据。
API 和 worker 使用相同的 `SEMANTICA_PLATFORM_MODEL_BUDGETS` 配置。配置为以模型名
为键的 JSON 对象，逐个填写整数 `window`（上下文总量）、`output`（输出预留）、
`margin`（含网关封装的安全余量）。仅在确认模型分词的 token 数不超过请求 UTF-8
字节数时使用。按部署实际限额填写，缺少可信窗口会在请求前停止。

K8s 测试部署通过 `SEMANTICA_ZONE_A_MODEL_BUDGETS` 单独配置迁移。两个阶段首次请求就使用路由对应的输出上限。其他模型仍按平台配置校验。API 与 worker 使用相同配置，切换路由前用短合成输入检查参数兼容性。不要仅凭模型名推断其他网关的能力。

| 测试网关别名 | 迁移窗口 | 单次输出上限 | 安全余量 |
|---|---:|---:|---:|
| deepseek-v4.1-flash#claude | 1000000 | 393216 | 8192 |
| glm-5.3-flash#claude | 262144 | 131072 | 8192 |

输出上限依据 [DeepSeek 规格](https://api-docs.deepseek.com/quick_start/pricing/) 和 [智谱规格](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash)。GLM 窗口按网关登记值保守取值。上限包括推理消耗，短请求成功不能证明整段极限输出可在网关超时前完成。

当两个阶段都配置了迁移专用预算且网关明确返回输出超限时，每次执行最多自动恢复一次。单片生成无可复用结果时，将原文行字节上限减半，仅在能分成 2 到 4 片时继续。核验模型在 `SEMANTICA_ZONE_A_RETRY_LOW_EFFORT_MODELS` 名单内时，可复用原生成结果并以低推理强度再核验一次。再次超限、不能安全重分片或已有多片生成进度时保留失败状态。超时或回执未知需先核对请求编号。已冻结的平台预算仍须保留供旧任务恢复。

以下选项分别控制新迁移的请求。

- `SEMANTICA_ZONE_A_DISABLE_THINKING_MODELS` 是模型名称的 JSON 数组。仅匹配的阶段会发送 `{"thinking":{"type":"disabled"}}`。网关可能仍计入推理用量，应核对实际回执。请求不兼容时保留失败状态，避免静默换参数和重复计费。
- `SEMANTICA_ZONE_A_MAX_BATCH_BYTES` 限制单片带行号的原文行列表序列化后的 UTF-8 字节数，最小 1024。密集规则可先试 8192。分片会增加请求数，另按完整请求校验上下文、输出和安全余量。该值不能保证输出不会截断。
- `SEMANTICA_ZONE_A_NAVIGATION_CONTEXT=true` 提醒两阶段把目录导航与来源标识作为上下文，保留目录中的显式条件、公式和例外。未决歧义、矛盾和遗漏仍阻止导入。

新选项纳入分片计划摘要。已冻结的旧请求沿用原计划。切换前保存原配置，遇到 `BATCH_PLAN_CHANGED` 时恢复匹配的配置。首片生成截断且没有可复用结果的单片任务，可显式重试并重新规划。核验阶段失败应保留已有生成结果，避免修改被冻结的请求。
以下数值仅演示结构。

```json
{
  "generator-example": {"window": 32000, "output": 4096, "margin": 1024},
  "verifier-example": {"window": 64000, "output": 4096, "margin": 2048}
}
```

阅读器按原文行、字符范围及页码或段落核对失败片段。重试沿用已冻结计划和成功阶段。
网关超时或执行结果未知时，先按调用号核对网关记录和费用，再决定是否重新发起。
活跃调用有 120 秒保护期。超过保护期只允许人工核对，不代表上游已停止。
模型、提示、解析器、窗口或端点变更后须先恢复原配置才能复用旧检查点。
跨片否定、例外、覆盖缺口和证据冲突会阻止整篇交接，保留上一已同步版本。

## PostgreSQL 候选发布（S07.4）

- API 和作业控制面使用运行账号。仅给构建 worker 注入
  `SEMANTICA_BUILDER_DATABASE_URL`，用 semantica_builder 直接连接同一主机、端口和业务库。
  构建身份另需读取 public 中项目、成员、用户与角色、作业和发布、快照版本与范围、
  服务配置、禁用及提交事件等控制面记录。禁止向 API 分发构建登录凭据。
- 配置平台 embedding 服务及平台密钥，参数中提供 `model`、固定的实际模型版本
  `model_version`、`dim` 和 `batch_size`。部署变更同步更新版本。维度须在 1–16000，
  单批上限 64。更换模型或预处理版本后执行全量构建。禁止把浮动别名当成版本。
- 按工作台构建历史核对后端、校验状态及复用条目。发布失败时核对当前指针，
  按原 Git 和 A/B 快照重新提交。仅可回收已失败或失去租约且已被下一次尝试取代的
  未发布候选。已发布历史及共享缓存保留。回滚先核对目标和受影响依赖，
  当前指针已变更时重新预览。SQL 执行按已声明的唯一 JOIN 路径与最新交付物理表列核验。
- 在 S02.5 的隔离实例测试条件下，运行
  `python -m pytest tests/test_pg_store.py tests/test_pg_publication.py tests/test_postgres_projects.py tests/test_pg_admin.py -q`。
  模型输出使用测试替身。真实嵌入服务、集群故障和容量验证见 L15。

### 历史发布保留

`pg_retention.retire_release` 仅供显式运维，默认不调度。保留最近十个 PG 发布，
未明确正保留时长、仍有事务读者、活跃未归档会话或构建及历史引用时不回收。
跨事务会话、批准、回答、导出、构建和回滚交付前由调用方通过 `hold_release`
登记，结束后由同一身份 `release_hold`。启用前须确认全部持有方完成登记。
仅释放已过期、无引用的版本成员和孤立内容，保留原始证据和发布清单。
回收验证见 `tests/test_pg_retention.py`。

### S11 批量审校与恢复

迁移至 0048 后同步更新 API、周期派发器与 worker。周期派发包含 feedback.draft、distillation.regenerate 与 zone_c_commit。重生成失败保留原稿，先核对权限、原反馈及当前发布，再从待审修订重新申请。人工补扫单批最多 100 个目标，按剩余数继续同一范围。仅持有审校与资产权限的成员可发起人工补扫。

提交中断时按提案号和修订号核对 Git 提交尾注、提交作业与 S07 构建请求，恢复原作业。避免手工重复提交。以当前发布对应的 C 提交核验生效，构建失败或回滚后重新核对线上引用。

### 个人取数结果

升级至 0049，API、周期派发器与 worker 同步更新依赖。SEMANTICA_QUERY_RESULT_ROOT 指向三者可用的独立私有目录，默认位于 C 仓库根目录旁的 .query_results。禁止静态目录映射，避免挂入共享会话。SEMANTICA_QUERY_RESULT_TTL_SECONDS 默认 86400，可设 60 至 2592000。到期即拒绝下载，周期派发每轮清理至多 100 项。删除会话时登记清理任务并立即尝试删除。存储暂不可写时保留任务供周期派发器重试。写文件前登记临时目录，只有执行与清单提交成功才撤销回收任务。任务中断后等待租约到期及五分钟宽限期再回收。

为私有目录和临时盘预留 CSV、Parquet 及并发导出的空间。使用 HTTPS 或 localhost。下载代理保留 Content-Disposition、Content-Length、X-Query-Exec-Id 与 X-Content-SHA256，禁用下载路径的动态压缩和缓存。浏览器核验完整文件后再保存。旧执行只有上游行数时不可恢复下载。

### 全量分析运行器

迁移至 0051 后确认受控 pi 镜像含 /opt/analyze_result.py 与固定版 PyArrow，通过运行器就绪检查后按摘要启用。每次分析使用一次性 Pod，沿用会话命名空间的网络策略、只读根目录与独立工作卷。API 和脚本分别核验文件摘要。标准输入只传执行编号、摘要、行数和 Parquet 文件，不下发模型或数仓凭据。脚本按批统计，向 API 返回小于 1 MiB 的聚合结果。

分析进程最多运行五分钟，Pod 最长存活十分钟。中断时先确认 API 能读取已发布文件，并核对已验证的运行器摘要、临时卷容量和网络策略。使用原执行的重试按钮恢复，避免重复取数。归档或删除后核对对应 Pod 已回收。异常退出遗留 Pod 由现有过期回收流程处理。

### 隔离评测（S12）

只在已核实的隔离测试环境使用测试身份和个人测试凭据。为两次对照分别固定发布、数据快照和业务日期窗口。由测试数仓保证快照只读、相对日期基准固定。应用无法由版本标签验证底层数据。不得切换在线指针或接入生产身份及数据。

API、派发器和 worker 使用同一配置。将 `SEMANTICA_EVALUATION_USER_ID` 设为指定测试用户，`SEMANTICA_EVALUATION_GATEWAY_URL` 和 `SEMANTICA_EVALUATION_GATEWAY_ENV` 必须与已核准的测试 DTB 网关地址、环境号完全一致，`SEMANTICA_EVALUATION_DATA_VERSION` 填脱敏快照版本。缺少任一项时不授权双 SQL。配置变化后重新发起。凭据仍走本人保险箱。

按 S14 核实 worker 可通过隔离沙箱启动运行器、访问模型网关和专属结果目录。基础部署未授予 worker 管理 Pod 的权限，验收前需按 #21 配齐受限的运行环境。检查周期派发、确认前零提交、重启后同一上游编号继续轮询，留存脱敏版本、运行号、分母和执行审计。

### 核验警告复查

配置双阶段迁移专用预算后，新任务按不同来源区分业务定义、动态筛选、概览链接和来源元数据。概览只提供导航和消歧依据，不能补全省略的公式或推断物理字段。核验只接受当前原文范围内、章节匹配的定位。回执中的纯文本差异保留为警告，重复记录按完整内容去重。

对于最新、未发布、可写且有校验警告的文档，显式重试会保留旧任务和回执、返回新的任务编号，并重新调用两阶段模型。客户端必须使用重试响应中的任务编号执行。旧任务不能再次派发。超时、未知回执或部分完成的失败任务不走此分支。核验差异仍阻止整份快照导入。完成提取不代表批准写入语义资产。

测试网关的两个 `#claude` 别名首轮发送关闭思考请求。此行为仅适用于已实测的代理，不能据此判断原生模型支持此选项或推理用量为零。若核验明确达到输出上限且配置了低强度重试，第二次请求改用 `reasoning_effort=low`，不同时发送两个推理参数。回执未知时仍需核对后再决定是否重试。

### 通用提取规则与旧任务

执行时区分业务定义、场景条件、文档元数据、讨论及历史变化。文档标题、行业、目录和文件名不参与规则选择。仅按链接与省略标识、来源段落、时间标签和参数占位符等结构提供行号提示。原文仍完整送检，不自动访问链接或采信外部内容。具体生效时间、例外、缺失条件和冲突仍需检查。只有独立的文档生成或导出时间戳与原文完全一致时，才将该提及归为不参与提炼的元数据。

标准平台预算和独立迁移预算都可使用通用规则。任一模型扣除输出和余量后不足 8192 时，保留紧凑指令。旧规则仅参与历史摘要核对和已冻结请求的恢复，不用于新提取。新规则上线后应以不同领域的独立示例复验，不能通过匹配项目名称、指标名、业务常量或文件名放行警告。
