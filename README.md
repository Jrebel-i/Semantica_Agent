# Semantica_Agent

智能问数与知识演化平台（模块化单体架构，ADR 0001）。

工作台前端设计见[定稿原型](init/Semantica-S18-Prototype.html)、[页面设计](docs/frontend-design.md)、[S18 实施规格](docs/specs/18-workbench-ui.md)与 [L17 验收](docs/specs/acceptance.md#l17)。下载 HTML 后可离线查看。

## 目录结构

- `backend/`：单一 Python 3.12+ 后端包（FastAPI + SQLAlchemy 2.0 + Alembic），按业务模块拆分在 `backend/src/semantica_agent/modules/`。
- `web/`：React + TypeScript + Tailwind CSS + Vite 工作台前端，构建时产出 `dist/build-meta.json` 与 HTML 构建标识。
- `deploy/`：应用与隔离执行器容器构建文件、K8s 清单模板、仅经 SSH 的远端构建发布脚本及运维手册（[RUNBOOK.md](deploy/RUNBOOK.md)）。
- `scripts/`、`tests/`：仓库级工程守护脚本与测试（如 `AGENTS.md` 16,000 字节上限检查）。
- `docs/`：架构决策（ADR）、模块设计 spec、接口归属与业务链路验收清单。

## 环境前提

- 后端：Python 3.12+、`uv`
- 前端：Node 20+、`pnpm`
- 容器与集群：本地开发直接启动进程，无需安装本地 Docker；所有 Docker 构建与推送通过 SSH 在获授权的远程构建节点执行。

## 空库启动步骤

1. 安装依赖（均使用仓库锁文件）：
   ```bash
   cd backend && uv sync --frozen --python 3.12
   cd ../web && pnpm install --frozen-lockfile
   ```

2. 构建前端静态资源并生成构建清单（传入与后端一致的版本与提交 SHA）：
   ```bash
   cd web
   SEMANTICA_APP_VERSION=0.1.0 SEMANTICA_GIT_SHA=$(git rev-parse --short HEAD) pnpm build
   ```

3. 从空库初始化数据库迁移并写入唯一引导状态：
   ```bash
   cd backend
   export SEMANTICA_DATABASE_URL="sqlite:///./semantica_dev.sqlite3"
   # 生产或测试 PostgreSQL 示例（切勿把真实凭据写入仓库）：
   # export SEMANTICA_DATABASE_URL="postgresql+psycopg://<user>:<password>@<host>:5432/<db>"
   uv run semantica-migrate
   ```

4. 启动服务（同一进程托管 API、探针与前端 SPA 静态资源）：
   ```bash
   cd backend
   SEMANTICA_APP_VERSION=0.1.0 \
   SEMANTICA_GIT_SHA=$(git rev-parse --short HEAD) \
   SEMANTICA_STATIC_DIR=../web/dist \
   SEMANTICA_DATABASE_URL="sqlite:///./semantica_dev.sqlite3" \
   uv run semantica-serve
   ```

5. 验证探针与前后端版本一致性：
   - 存活探针：`GET /healthz`（依赖中断时仍返回 `200`）
   - 就绪探针：`GET /readyz` 与 `GET /api/v1/system/readiness`（依赖或迁移未就绪时返回 `503 SERVICE_NOT_READY`，恢复后自动返回 `200`）
   - 版本对齐：`GET /api/v1/system/version`（核对 `build_aligned: true`、`migration_head` 与 `web_build.bundle_hash`）

## 版本升级步骤

1. 备份当前关系库与配置；禁止修改任何已应用的 `backend/migrations/versions/*.py` 文件，只允许新增迁移版本。
2. 构建新版本前端静态产物（保持 `SEMANTICA_APP_VERSION` 与 `SEMANTICA_GIT_SHA` 一致）。
3. 在目标库运行单头检查并执行升级（确认仅存在唯一 Alembic head）：
   ```bash
   cd backend && uv run semantica-migrate
   ```
4. 启动或滚动升级应用进程后，核对 `/readyz` 返回 `200`，以及 `/api/v1/system/version` 中 `build_aligned` 为 `true` 且 `migration_head` 等于最新版本。

## 规范检查与测试命令

```bash
# 后端格式、Lint 与单元测试（含根目录 AGENTS.md 大小守护）
cd backend && uv run ruff check . && uv run ruff format --check . && uv run pytest -v

# 前端测试、类型检查与全量构建
cd web && pnpm vitest run && pnpm check:contract && pnpm typecheck && pnpm build
```
