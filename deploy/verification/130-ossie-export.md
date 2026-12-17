# #130 · S17.11 已发布 Ossie 模型导出

验证记录基于 `s17/ossie-native-models` 分支 `e5e00a14f6f432212340ae049eabc6fc384a64b2` 的未提交工作区。接口见 [S17.11 契约](../../docs/specs/contracts.md#s1711-原生-ossie-导出--130)。未改动数据库迁移和十项 MCP 工具。

## 本地验证范围

| 范围 | 正反例和脱敏证据 |
| --- | --- |
| S17-A1 · L16-13 | 通过本地 HTTP 提案、审批、Git 测试仓库和构建取得固定发布。原生 ADP 整包有 1 个概念、1 个绑定、1 个数据集、3 个字段和 1 个指标。待绑定利润只出现在损失报告。整包与独立 Mapping 均保留健康绑定和指标，排除带过滤和角色的绑定、切片、复合键、带必选条件、维度限制、角色、单位和变体的指标及其派生项。核对方言阻断、非默认关联、证明缺失、分区对齐、已核验关联及撤销后的变化。分别注入概念和字段不可见，两种范围都不再包含失去目标的映射。独立 Mapping 随附引用的本体和语义模型，空范围只有报告。 |
| S17-A1 · 归档 | 从发布的 `c_commit` 读树并比对文件集合和每个 `c_file_sha256`。对裁剪后的树重新解析名称、标识关系、有序字段和公式。按名称引用时上游会跳过部分 Mapping 校验，由本地完整树校验补足。逐份回读归档 YAML，复验锁定修订 `f215e7758e62353d44f76c88f92343f33fbce4eb` 的三份 Schema 和上游 `validate_document`。模拟文件丢失、校验器不可用均返回 503，上游拒绝 Mapping 返回 409。比对预览与 `report.json`、完整路径集合、各文件 SHA-256 和整包摘要。逐文件检查无测试来源 ID、版本 ID、原文标记、专题正文和证据字段。 |
| S17-A2 | 从本地测试发布捕获整包、空发布、独立 Mapping 的报告、摘要及 ZIP。组件覆盖归档和纯知识项目、切换范围后清除旧预览、键盘输入历史版本并回车、稳定标识与原因、文件与专题、空包、409 后重试、跨项目预览、切项目迟到下载及 Esc。替换响应摘要与只篡改 ZIP 字节两种情况均未触发保存。 |
| S17-A3 · L16-05、L16-22 | 新提交未发布前导出结果不变。发布后旧版保留旧标题，新版使用新标题。撤项目成员或收回角色权限后，两个身份的旧版预览和下载均为 403，测试网关提交次数增量为零。撤专题依据后新旧版都隐藏专题，独立指标保留。再撤指标必要来源，4 个指标仅剩健康的 `profit`，`gmv` 和两级派生项均排除。另验审批损坏、业务禁用、跨项目发布号、归档及无效认证。相同发布内容变化后旧预览摘要返回 409。 |
| S17-A4 | 未运行集群验收。本地 SQLite、测试网关和临时 Git 仓库只验证业务逻辑。 |

## 定向命令和结果

测试使用临时 HOME 和已安装的锁定依赖，后端 `UV_OFFLINE=1`。以下命令按工作目录执行。

| 目录 | 命令 | 实测 |
| --- | --- | --- |
| `backend/` | `uv run --offline semantica-openapi ../web/contract/openapi.json` | 成功生成 |
| `backend/` | `uv run pytest -q --tb=short tests/test_ossie_export.py tests/test_semantic_extensions.py::test_ossie_reports_unrepresentable_assets tests/test_native_adp.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py` | 125 passed，132.40 秒。FastAPI TestClient 有一条依赖弃用提示。`AGENTS.md` 为 5,599 字节，低于 16,000 字节 |
| `backend/` | `uv run --offline ruff check .` | 通过 |
| `backend/` | `uv run --offline ruff format --check .` | 484 个文件格式一致 |
| `web/` | `pnpm types:gen` | 成功生成 |
| `web/` | `pnpm vitest run src/components/ZoneCOssieExport.test.tsx src/lib/semanticsApi.test.ts` | 2 个文件，12 passed |
| `web/` | `pnpm check:contract` | 通过 |
| `web/` | `pnpm typecheck` | 首次发现空夹具数组推断为 `never[]`，显式声明三种响应夹具的联合类型后通过 |
| `web/` | `pnpm build` | 通过。Vite 提示压缩前的主 JS 分包 1,056.53 kB，高于 500 kB 提示阈值 |
| 根目录 | `git diff --check` | 通过 |

存量基线对照 [项目规则](../../docs/code-standards.md#存量失败基线)，本次定向范围无新增失败。未运行基线表中的无关用例。

## Red 与 Break

在仓库外分别保存基线和破坏版 `backend/src`，保留工作区新测试。首次 Break 仅设 `PYTHONPATH` 时，`pyproject.toml` 的 `pythonpath = ["src"]` 优先，加载了工作区实现，结果作废。复验另设 `-o pythonpath="$COPY/src"` 和每轮独立空 `PYTHONPYCACHEPREFIX`，核对副本的编译缓存路径。以下命令在 `backend/` 下执行，`COPY` 分别指向两份临时目录。复验后清理副本和缓存。

```sh
PYTHONPATH="$COPY/src" PYTHONPYCACHEPREFIX="$CACHE" .venv/bin/python -m pytest -o pythonpath="$COPY/src" -q --tb=short tests/test_ossie_export.py -k 'empty_release or native_bundle'
PYTHONPATH="$COPY/src" PYTHONPYCACHEPREFIX="$CACHE" .venv/bin/python -m pytest -o pythonpath="$COPY/src" -q --tb=short tests/test_ossie_export.py tests/test_semantic_extensions.py::test_ossie_reports_unrepresentable_assets -k 'native_bundle or missing_target or constraints or unrepresentable'
```

Red 使用基线的 `semantics/ossie.py` 和 `semantics/router.py`，等效于只回退这两个实现文件。2 failed。`test_empty_release` 对 `report.get("files")` 得到 `AssertionError: assert None == []`。`test_native_bundle_and_scopes` 在旧单模型转换时抛出 `KeyError: 'air_order'`，仅作附加故障证据。工作区恢复后两项通过。

Break 在同一个独立副本中注入以下三处改动，5 failed。工作区未注入破坏，以上 125 项包含这 5 项恢复后的通过结果。

| 人为破坏 | 捕获结果 |
| --- | --- |
| 跳过下载 `expected_sha256` 比对 | `test_native_bundle_and_scopes` 得到 `assert 200 == 409` |
| 将第二次 `downstream(items, losses)` 替换为 `set(losses)` | `test_mapping_and_bundle_share_constraints` 与 `test_missing_target_removes_mapping` 两种目标共 3 项得到 `OSSIE_MODEL_INVALID`。裁剪后的引用复验阻止了不完整模型下载 |
| 跳过 `role_alias` 损失登记 | `test_ossie_reports_unrepresentable_assets` 的 `any(...)` 得到 `assert False` |

可单独复验下载一致性保护的最小回退补丁如下，在副本中应用后只运行 `test_native_bundle_and_scopes`。

```diff
--- a/backend/src/semantica_agent/modules/semantics/router.py
+++ b/backend/src/semantica_agent/modules/semantics/router.py
@@ -538,3 +538,3 @@
     digest = sha256(content).hexdigest()
-    if expected_sha256 is not None and digest != expected_sha256:
+    if False and expected_sha256 is not None and digest != expected_sha256:
         raise AppError(status_code=409, code="EXPORT_CHANGED", message="导出内容已变化，请重新预览")
```

## Not run

- 任务书禁止全量测试、Docker、仓库提交和推送。未运行无关模块测试。
- 未在真实浏览器走查深浅色、1366 × 800 与 390 × 844 视口，组件结果来自 jsdom。
- 未运行真实 PostgreSQL 非所有者角色、RLS、连接复用、集群撤权与回滚、真实模型和只读数仓、K8s 部署、规模及恢复验收。未据本地结果推断集群行为或性能。
