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
| `APP_VERSION` | 可选，版本号（默认读取 `backend/pyproject.toml`） | `0.1.0` |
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

迁移 Job 使用独立的 `semantica-migrate-secrets`，含迁移角色的 `SEMANTICA_DATABASE_URL` 及独立的 `SEMANTICA_AUTH_SECRET_KEY` 和 `SEMANTICA_CREDENTIAL_MASTER_KEYS`（含 v1）。迁移前只安装服务账号及按 RUN_ID 隔离的 ConfigMap。API 和 worker 的 `semantica-app-secrets` 只含运行角色，另外向 worker 注入 `semantica-builder-secrets` 中的 `SEMANTICA_BUILDER_DATABASE_URL`。预先授予迁移所有者创建新表和序列时的运行角色默认权限，升级后复核检索表及构建角色的最小授权。

首次空库部署完成后，通过一次受控 Job 或运维会话执行管理员初始化（无默认口令）：

```bash
printf '%s\n' "<strong-passphrase>" | semantica-init-admin --username "<admin-user>" --display-name "Platform Admin" --password-stdin
```

## 4. 标准发布流程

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

检查 `./release-reports/preflight.json` 中的 `expected_migration_head`、`remote_docker_version` 与 `previous_api_image`（回滚基线）。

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

### 步骤 C：按运行编号清理临时资源

```bash
export RUN_ID="$(python3 -c 'import json; print(json.load(open("./release-reports/release-record.json"))["run_id"])')"
./deploy/scripts/cleanup.sh
```

`cleanup.sh` 仅删除本 `RUN_ID` 对应的远端临时目录、迁移配置和已完成的迁移 Job，不会触碰 Secret、PVC、命名空间或既有业务数据。

## 5. 故障定位与回滚

- **远端构建预检失败**：确认本机 SSH 免密认证、远端 `sudo -n docker version` 权限以及 `BUILD_HOST` 磁盘空间，禁止在本地运行 `docker`。
- **迁移 Job 失败**：通过 `kubectl --context "<test-cluster-context>" -n semantica-agent-test logs job/semantica-migrate-<RUN_ID>` 排查；`Deployment` 不会被更新，可安全保留旧版本。
- **应用 Rollout 或 Smoke 失败**：读取 `release-reports/preflight.json` 中的 `previous_api_image`，切回上一版不可变镜像摘要并重新等待 rollout 与冒烟：

```bash
kubectl --context "<test-cluster-context>" -n semantica-agent-test set image \
  deployment/semantica-api api="<previous-api-image-digest>"
kubectl --context "<test-cluster-context>" -n semantica-agent-test set image \
  deployment/semantica-worker worker="<previous-api-image-digest>"
kubectl --context "<test-cluster-context>" -n semantica-agent-test rollout status deployment/semantica-api --timeout=600s
```

若发生非兼容数据库结构变更，必须按关系库备份流程恢复至升级前快照再切回上一应用摘要。

## 6. 脱敏验收记录模板

| 字段 | 填报内容 |
| --- | --- |
| Run ID / 日期 / 提交 | `<RUN_ID>` / `<YYYY-MM-DD>` / `<GIT_SHA>` |
| 目标与摘要 | context=`<ctx>`, ns=`<ns>`, app=`<repo@sha256:...>`, runner=`<repo@sha256:...>` |
| 预期结果 | 迁移头 `<head>`、pod `imageID` 匹配、`/readyz` HTTP 200、`build_aligned: true` |
| 实测输出 | 附脱敏 `release-record.json`、`smoke-result.json` 与浏览器检查结果 |
| 清理与回滚状态 | `cleanup.sh` 已执行，回滚基线 `<previous_api_image>` 已登记 |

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

1. 沿用第 7 节的共享 PVC 和 `ZONE_A_STORAGE=pvc`。带外预建卷内 `zone_b` 子目录，属主 10003、组 10001、权限 0750。存储须支持同目录原子重命名与目录 fsync。预建禁用令牌挂载的 `semantica-zone-b-importer` ServiceAccount，及只含 `SEMANTICA_DATABASE_URL` 的 `semantica-zone-b-reader` Secret。数据库账号仅授予 `projects`、`dtb_pull_configs`、`dtb_pull_batches`、`zone_b_table_snapshots` 的查询权。限制可创建 Job 的身份。B 区导入作业仅以可写方式挂载该子目录，API 和 worker 保持全卷只读。
2. 从本次发布渲染的 `k8s/zone-b-import-job.yaml` 复制一份，核对命名空间、镜像摘要。将 args 依次替换为成功且处于 `staged_readonly` 的项目编号、批次编号和 `manifest_sha256`。由发布身份执行 `kubectl --context "$CLUSTER_CONTEXT" -n "$APP_NAMESPACE" create -f "$IMPORT_JOB_FILE"`，留存作业输出的批次和摘要。等价独立入口为 `python -m semantica_agent.modules.warehouse.snapshot_store PROJECT_ID BATCH_ID MANIFEST_SHA256`。作业不执行 B3，不持有拉取凭据，也不修改数据库。
3. 核对作业成功且摘要相同后，具备 `builds:manage` 权限的维护者向 `POST /api/v1/builds/{project_id}/dtb-pull/batches/{batch_id}/confirm-import` 发送空请求。检查只读端核验结果、候选构建状态和任务编号。另在 S07 确认生效版本。旧批次无清单时需重新拉取。
4. 测试环境从 API、worker 验证无法在子目录写入，跨节点核对 `zone_b/<manifest_sha256>/manifest.json` 和表文件。文件名前缀是完整三段表名 UTF-8 字节的 SHA-256。导入中断后用原参数重放，已交付目录仅复核。确认导入作业均已退出后可清理其未发布的隐藏临时目录。遇到冲突保留现场，核对暂存记录与卷备份，禁止覆盖历史快照。

## 9. 全量、增量构建与发布

1. 升级至 0028，核对 API、worker 的项目 Git 仓库与只读快照根目录一致。原有自动构建请求保留待处理，首次在「构建与同步 → 双轨构建」手动提交全量。数仓项目先完成第 8 节，纯知识项目跳过 B 区。
2. 在平台基础设施配置中登记受信的 Neo4j、Milvus、embedding 服务根地址和各自的独立平台凭据。Neo4j 使用 Basic 认证，凭据格式为用户名和密码以英文冒号连接。Milvus 与 embedding 使用 Bearer 认证。embedding 须支持 `/v1/embeddings`，参数中填入 `model`、`dim` 和 `batch_size`。仅开发或测试环境的 SQLite 在未配置服务时使用本地替身。
3. 按项目预置独立图库及已加载的强一致向量集合。图库对 KnowledgeItem 的 (version, ordinal) 和 (version, item_id) 建索引。向量集合使用非自增主键 pk VARCHAR(64)、version VARCHAR(32)、ordinal INT64、payload VARCHAR(65535)、vector FLOAT_VECTOR(dim)。两库的 ordinal = -1 保存完整性标记，业务查询限定版本且 ordinal ≥ 0。启用前核对实例支持项目资源名、Neo4j 事务 HTTP 接口和 Milvus v2 读写接口。
4. 启动 Celery worker 后，使用 [构建调度模板](k8s/build-dispatch.yaml) 配置命名空间、镜像摘要和 Git 卷 `semantica-zone-c`，核对只读挂载的仓库和 `semantica-zone-a` 与 worker 一致。模板默认暂停且独立于基础部署。核对数据库及 Redis 连接后解除暂停，每分钟合并已确认的数仓导入及审批提交请求，扫描全量和增量构建、本人已确认的查询及过期租约。也可单次运行 `python -m semantica_agent.modules.builds.dispatch`。只向队列传递作业编号。
5. 有基线后可手动增量构建。范围、解析器或索引配置变化时重新全量构建。数仓项目从作业进入「查看快照差异」，按风险等级核对证据与影响路径。来源未核验时不得推断删除。
6. 默认允许隔离已定位的受损引用。严格模式下在 API、调度器和 worker 统一设置 `SEMANTICA_BUILD_STRICT_ISOLATION=true`。若出现 `BUILD_POLICY_BLOCKED`，检查影响范围和隔离清单，修复来源并重建。旧发布仍受运行时禁用约束。
5. 在隔离环境记录提交前后生效版本、两库数量、阶段、耗时和资源峰值。首库写完中断 worker 时旧指针应保留，租约过期后接管应使用全新版本。发布事务提交后重启不得重复发布。若输入已变更或核验失败，检查授权、来源交付和平台配置，再提交全量。失败的候选不参与检索，保留现场待排查。

### 恢复历史发布

在双轨构建历史中选择「对比并回滚」，核对 A、B、C、Mapping 摘要、依赖、禁用项及两侧索引版本。当前指针变更后需重新预览。目标索引不完整时禁止切换。若恢复后需要重新应用较新发布，也从历史中选择该版本。回滚不会恢复已撤销的权限或解除较新的禁用项。

核对当前版本和 `knowledge_rollbacks` 的前后版本记录。保留全部发布及其索引，使用旧发布的请求可继续读取。旧自动请求暂停为 `ROLLBACK_PAUSED`，新来源仍能触发构建。确认需发布已保留的新来源时，按当前基线手动构建。

## PostgreSQL 项目开通验证（S02.5）

升级顺序为迁移、客户端、受限账号核验、隔离项目试开通。历史项目和省略
`storage_backend` 的请求继续使用 `legacy`。选择 `postgresql` 仅供新项目隔离验证。
此阶段尚未开放 PG 构建和检索，不会自动切流。已有 PG 项目时禁止降级到要求
旧库字段非空的版本。保留旧后端与已有发布，切换前须完成 L15。

1. 在隔离业务库由数据库管理员将 vector、pg_trgm 安装到 public。独立迁移账号
   拥有业务表和新建 schema。运行和构建分别以 semantica_runtime、semantica_builder
   直接登录。两者均不得加入其他角色、拥有表、创建角色或库、复制、绕过 RLS
   或拥有超级权限。禁止对应用开放任意 SQL 或自行设置授权上下文。
2. 迁移账号在线升级至 head 后执行 [检索授权](postgres/search-grants.sql)。
   另按职责配置 public 业务表权限。运行账号需要项目、成员及审计等业务读写，
   构建授权核验需要读取用户、角色、项目、成员和发布记录。禁止应用使用迁移凭据。
3. 工作台选择 PostgreSQL。若扩展、身份、策略或权限不符，修正配置后用原 ID 续建。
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

0032 在 0031 后执行。升级后由迁移所有者重新运行 [授权脚本](postgres/search-grants.sql)。
前述 S02.5 的构建限制仅适用于升级前。PG 新项目可在隔离环境验证构建、发布和回滚。
旧项目仍走原后端，线上检索、双轨对照与切换另行验收。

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
  当前指针已变更时重新预览。没有已审批关联证明时保持 JOIN 隔离。
- 在 S02.5 的隔离实例测试条件下，运行
  `python -m pytest tests/test_pg_store.py tests/test_pg_publication.py tests/test_postgres_projects.py -q`。
  模型输出使用测试替身。真实嵌入服务、集群故障和容量验证见 L15。

### 旧项目对照与保留

默认不双写。仅在隔离环境由运行端和 worker 同步配置
`SEMANTICA_PG_SHADOW_PROJECT_IDS`（项目 ID 的 JSON 数组），在已核对的 Git、
只读快照和相同 A 策略上执行全量。该项目仍用旧后端读，PG 影子候选与原索引
都验证成功才切换发布指针。关闭对照后重新全量。切换检索后端须另行完成 L15。

#### 单项目试切

独立测试实例可在 `SEMANTICA_APP_ENV=test` 显式配置 `SEMANTICA_LEGACY_TEST_PROJECT_ID`，仅支持 `test_` 开头的单个项目。另以 `SEMANTICA_LEGACY_TEST_ENDPOINTS` 指定 neo4j、milvus、embedding 三个独立集群内服务的完整来源，每项包含协议、短服务名和端口，主机还须列入基础设施白名单。新建项目时将下划线替换为连字符用作独立图数据库名，集合名为项目 ID 加 `_chunks`。旧绑定不自动重命名。使用全新测试库和凭据，避免在共享数据上切换此配置。

1. 按 L15 冻结问题、模型、范围、预算、质量门槛与回退点。指定同一发布 ID 分别调试 legacy 和 postgresql，检查权限、引用、禁用项及差异。当前接口只核验版本与完整性，质量和资源门槛须在操作前另行复核。
2. 仅在 test 环境对同时匹配独立试点项目 ID 和影子名单的项目提交构建，`mode` 取 `full`，`promote_shadow_release` 取当前双轨发布 ID，`trigger_reason` 填写依据。操作者需项目管理授权、知识资产与构建权限。源文件、模型或 A 策略有变化时先重新对照。首切期间不提交策略变更。确认构建完成和新发布号，核对 `backend_promoted` 审计。
3. 以构建历史中当前发布的后端为准。项目保留旧物理绑定供旧读者与回退使用。后续构建继承当前后端。失败保留旧指针。回退按第 9 节操作，跨后端要求三项权限，重新转向 PG 还需试点名单。不可仅通过移除试点配置实施回滚。保留当前禁用、归档与实时权限。

`pg_retention.retire_release` 仅供显式运维，默认不调度。保留最近十个 PG 发布，
未明确正保留时长、仍有事务读者、活跃未归档会话或构建及历史引用时不回收。
跨事务会话、批准、回答、导出、构建和回滚交付前由调用方通过 `hold_release`
登记，结束后由同一身份 `release_hold`。启用前须确认全部持有方完成登记。
仅释放已过期、无引用的版本成员和孤立内容，保留原始证据和发布清单。
旧后端及影子版本不参与此操作。回收验证见 `tests/test_pg_retention.py`。

### S11 批量审校与恢复

迁移至 0048 后同步更新 API、周期派发器与 worker。周期派发包含 feedback.draft、distillation.regenerate 与 zone_c_commit。重生成失败保留原稿，先核对权限、原反馈及当前发布，再从待审修订重新申请。对齐扫描单批最多 100 个目标，按剩余数继续同一范围。仅持有审校与资产权限的成员可扫描。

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
