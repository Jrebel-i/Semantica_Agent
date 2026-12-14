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

## 3. 发布前带外准备（一次性）

在目标命名空间预先由密钥管理流程创建外部 `Secret`（模板见 `deploy/k8s/base/secret.example.yaml`，该文件不纳入 Kustomize）：

```bash
kubectl --context "<test-cluster-context>" create namespace semantica-agent-test --dry-run=client -o yaml | \
  kubectl --context "<test-cluster-context>" apply -f -

kubectl --context "<test-cluster-context>" -n semantica-agent-test create secret generic semantica-app-secrets \
  --from-literal=SEMANTICA_DATABASE_URL="postgresql+psycopg://<user>:<password>@<pg-host>:5432/<db>" \
  --from-literal=SEMANTICA_REDIS_URL="redis://:<password>@<redis-host>:6379/0" \
  --from-literal=SEMANTICA_AUTH_SECRET_KEY="<at-least-32-char-random-secret>"
```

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
6. 调用 `smoke.sh` 验证 `/healthz`、`/readyz`、`/api/v1/system/version`（`build_aligned: true`）、`/build-meta.json` 与 `/`、`/p/air-dw/knowledge/semantics` HTML `<meta name="semantica-bundle-hash">` 完全一致。

### 步骤 C：按运行编号清理临时资源

```bash
export RUN_ID="$(python3 -c 'import json; print(json.load(open("./release-reports/release-record.json"))["run_id"])')"
./deploy/scripts/cleanup.sh
```

`cleanup.sh` 仅删除本 `RUN_ID` 对应的远端临时目录与已完成的迁移 Job，不会触碰 Secret、PVC、命名空间或既有业务数据。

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
