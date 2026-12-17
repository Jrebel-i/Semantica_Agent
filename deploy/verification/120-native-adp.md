# #120 · S17.1 本地开发验证

验证记录 @ 0853eae500810802358df7f1d8ed495b93612b59（基线 0853eae，含未提交工作树）。责任范围为 #120 开发自查，独立审校与集群验收另记。

## 第二轮双审返工 · 最新验证记录

验证记录 @ 0853eae（基线 0853eae，含未提交工作树）。本轮沿用临时 HOME、TMPDIR、离线依赖和隔离 SQLite。下方为最新统计，历史轮次与故障注入不累计。

### 运行了什么

后端在 backend 执行，前端在 web 执行。

| 命令 | 实测结果 |
| --- | --- |
| `uv run pytest tests/test_native_adp.py tests/test_builds.py tests/test_build_rollback.py tests/test_build_sources.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync tests/test_semantic_extensions.py::test_extension_templates_and_schema_match tests/test_scenarios.py::test_adp_closed_schema_and_original_layers -x -q --tb=short` | **131 passed**，140.42 秒，无跳过。Starlette TestClient 发出 1 条 httpx 弃用警告 |
| `uv run pytest tests/test_distillation_review.py tests/test_native_adp.py::test_alignment_uses_the_dataset_approval_for_a_shared_table -x -q --tb=short` | **2 passed**，18.47 秒。对齐测试已计入上一行 |
| `uv run pytest ../tests/test_agents_size.py -x` | **2 passed**，0.68 秒，AGENTS.md 5,599 字节 |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 457 files already formatted |
| `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx src/components/{ZoneCOssieExport,MappingLedgerFlow,ScenarioCatalog,DistillationGitCommitFlow,SemanticExtensions,ScenarioValidation}.test.tsx --maxWorkers=3 --minWorkers=1` | **7 文件、42 passed**，98.49 秒 |
| `pnpm check:contract` | 通过。OpenAPI 快照通过，接口类型未变，无需重新生成 |
| `pnpm typecheck` | tsc -b 通过 |
| `pnpm build` | 通过，Vite 耗时 61 秒。主 JS 1,022.43 kB、gzip 277.45 kB，超过默认 500 kB 警告线 |
| 仓库根目录 `git diff --check` | 通过 |

共 **176 项不同测试通过**。主命令含 test_native_adp.py 108 项、构建 5 项、回滚 7 项、构建来源 7 项、OpenAPI 1 项、旧模板拒绝与归档核对 1 项、归档 Schema 2 项。原生测试中仍有 8 项专门验证旧格式拒绝。另计审校生命周期 1 项、大小守护 2 项、前端 42 项。

### 四项复验与真实使用

- **B4** 两个语义模型各声明 orders，引用同一物理表 hive.air_dw.eligible_orders。第一个模型按 BIGINT 获批，第二个按 INT 获批。按 dataset 稳定引用分别取历史快照，交换第二个文件在排序中的位置后，原字段与原指标均为 incompatible，第二组均为 valid。两次本地发布回读均只出现 metric:second__gmv。加上第一轮四个发布测试，本轮原生套件覆盖 8 次成功发布、1 次失败作业及 1 次实际回滚。
- **B4 同一基线的消费者** 在后续 B1 将 paid_cny 改为 new_paid。对齐候选仅为类型匹配的数据集生成改列草稿，核对其语义模型文件和 expression.sql。开发中曾复现旧字段查找抛出 StopIteration，现复用台账的原生字段更新逻辑。
- **B9** 聚合名与括号间分别加入全角空格 U+3000 和细空格 U+2009。两个输入均被拒绝。公开字符串统一扫描，来源_doc_0123456789abcd 及含文档 ID 的概念、指标、字段、数据集、映射名称均定位拒绝，合同版本 v1.2.3 仍可通过。
- **N1** 直接调用严格加载器及经过单文件、批量、送审三条 HTTP 路径检查 `!!map [foo]`。返回 SEMANTIC_INVALID_YAML，无 500、无 Git 写入。
- **标题** 以 256 字展示名从工作台编辑现有指标，核对提案标题保留“修订 ”和前 253 字，提交的源 YAML 仍含完整展示名。使用 jsdom 组件交互和模拟 HTTP。
- **真实使用** 后端通过本地应用、迁移库、隔离 Git、B1 快照、审批、构建任务和发布回读验证。数仓元数据网关与索引使用测试实现。
- **存量基线** 项目表为空。所列命令无新增失败。
- **Not run** 本轮按指定选测执行。未运行发布级全量、依赖旧多表模板的全套下游测试、真实浏览器人工验收及 S17-A4 集群验证，包括 PostgreSQL/RLS、授权模型、DTB、Web/CLI、集群回滚与规模测试。

### 第二轮 Red check 与 Break check

在仓库外复制 backend 的 src、tests、migrations、alembic.ini、pyproject.toml 和共享样例。使用原虚拟环境 Python、PYTHONPATH=src、每轮全新的 PYTHONPYCACHEPREFIX，核实 ledger.__file__ 指向副本。从副本根使用 GNU patch -R -p1 撤销，patch -p1 恢复。下方补丁相互独立，均以本轮完成的源码为准。

- **Red check** `python -m pytest tests/test_native_adp.py -k 'shared_table or ontology_text or no_source or bad_scalar or invalid_explicit_map or alignment_uses' -q --tb=short`。撤销修复后 **13 failed、18 passed、77 deselected**。两种排序分别报错 `'incompatible' == 'valid'`、`'valid' == 'incompatible'`。错误模型获得改列建议，文档 ID 与 Unicode 空白反例漏过或定位错误，非法标签抛出 TypeError。恢复后 **31 passed**。
- **独立 Break check** 保留按数据集返回的基线，将物理校验和对齐候选分别改回按表名查找，并将非法 YAML 的错误码改错。执行 `python -m pytest tests/test_native_adp.py -k 'shared_table or invalid_explicit_map or alignment_uses' -q --tb=short`，**4 failed**。旧指标错误放行、正确模型未获得补丁、错误码为 SEMANTIC_SCHEMA_VIOLATION。恢复后 **4 passed**，副本源码与工作树一致。
- **前端 Red check** `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx --maxWorkers=2 --minWorkers=1` 在修复前 **1 failed、4 passed**，新用例捕获标题过长。修复后 7 文件回归中该文件 **5 passed**。

<details>
<summary>第二轮实现复验补丁</summary>

```diff
--- a/backend/src/semantica_agent/modules/semantics/ledger.py
+++ b/backend/src/semantica_agent/modules/semantics/ledger.py
@@ -78,0 +79 @@
+    # The same physical table can have independent approvals in different models.
@@ -80 +81,3 @@
-        a.table_ref: frozen.get(a.file_path) for a in items.values() if a.kind == "dataset"
+        ds.ref: (ds.table_ref, frozen.get(ds.file_path))
+        for ds in items.values()
+        if ds.kind == "dataset" and ds.table_ref in tables
@@ -82 +85,2 @@
-    imported = [fqn for fqn in tables if baselines.get(fqn) in (None, "b_snap_empty")]
+    imported = {name for name, batch in baselines.values() if batch in (None, "b_snap_empty")}
+    approved = {key for key in baselines.values() if key[1] not in (None, "b_snap_empty")}
@@ -102,2 +106,6 @@
-    rows = session.scalars(
-        select(table).where(
+    # Mark first-seen rows explicitly: one table may need both a frozen and an
+    # imported baseline. Never let a missing frozen row inherit another approval.
+    rows = session.execute(
+        select(table, first.c.position)
+        .outerjoin(first, first.c.snapshot_table_id == table.snapshot_table_id)
+        .where(
@@ -105,9 +113 @@
-            table.table_fqn.in_(tables.keys()),
-            (
-                tuple_(table.table_fqn, table.batch_id).in_(
-                    [(f, b) for f, b in baselines.items() if b and f not in imported]
-                )
-            )
-            | table.snapshot_table_id.in_(
-                select(first.c.snapshot_table_id).where(first.c.position == 1)
-            ),
+            tuple_(table.table_fqn, table.batch_id).in_(approved) | (first.c.position == 1),
@@ -116 +116,7 @@
-    return {row.table_fqn: row for row in rows}
+    snapshots = {}
+    for row, position in rows:
+        snapshots[row.table_fqn, row.batch_id] = row
+        if position == 1:
+            snapshots[row.table_fqn, None] = row
+            snapshots[row.table_fqn, "b_snap_empty"] = row
+    return {ref: snapshots[key] for ref, key in baselines.items() if key in snapshots}
@@ -276 +282 @@
-            _remap(doc, change.field, change.column)
+            remap_field(doc, change.field, change.column)
@@ -316 +322 @@
-def _remap(doc, field, column):
+def remap_field(doc, field, column):
@@ -345 +351 @@
-        _remap(expected, target.field, target.column)
+        remap_field(expected, target.field, target.column)
--- a/backend/src/semantica_agent/modules/semantics/physical.py
+++ b/backend/src/semantica_agent/modules/semantics/physical.py
@@ -281,3 +281 @@
-            schema = _check_dataset(
-                item, items, tables.get(item.table_ref), previous.get(item.table_ref)
-            )
+            schema = _check_dataset(item, items, tables.get(item.table_ref), previous.get(item.ref))
--- a/backend/src/semantica_agent/modules/semantics/native.py
+++ b/backend/src/semantica_agent/modules/semantics/native.py
@@ -191 +191 @@
-# Public descriptions cannot carry source evidence. Treat URL-encoded paths and
+# Public model strings cannot carry source evidence. Treat URL-encoded paths and
@@ -194,2 +194 @@
-    r"(?<![a-z0-9_])(?:a[_-]zone|zone[_-]a)\s*/|"
-    r"(?<![a-z0-9_])doc_[a-z0-9_]+|(?:https?|file)://",
+    r"(?<![a-z0-9])(?:(?:a[_-]zone|zone[_-]a)(?u:\s*)/|doc_[a-z0-9_]+)|(?:https?|file)://",
@@ -216,2 +215 @@
-        public_text = "ai_context" in path or (path and path[-1] in {"description", "display_name"})
-        if public_text and _SOURCE.search(unquote(node).replace("\\", "/")):
+        if _SOURCE.search(unquote(node).replace("\\", "/")):
@@ -266 +264 @@
-    r"(?:SUM|COUNT|AVG|MIN|MAX|AGG)\s*\(|SELECT(?![a-z0-9_]))",
+    r"(?:SUM|COUNT|AVG|MIN|MAX|AGG)(?u:\s*)\(|SELECT(?![a-z0-9_]))",
--- a/backend/src/semantica_agent/modules/semantics/validator.py
+++ b/backend/src/semantica_agent/modules/semantics/validator.py
@@ -212,0 +213 @@
+        TypeError,
--- a/backend/src/semantica_agent/modules/distillation/alignment_candidates.py
+++ b/backend/src/semantica_agent/modules/distillation/alignment_candidates.py
@@ -12 +12 @@
-from semantica_agent.modules.semantics.ledger import _current_files, _review_baselines
+from semantica_agent.modules.semantics.ledger import _current_files, _review_baselines, remap_field
@@ -47,2 +47 @@
-            ds = next(d for d in doc["datasets"] if d["name"] == self.dataset)
-            ds["fields"][self.field]["column"] = self.replacement
+            remap_field(doc, self.field, self.replacement)
@@ -107,2 +106,2 @@
-        name: {c["column_name"]: c for c in json.loads(t.columns_json)}
-        for name, t in previous.items()
+        ref: {c["column_name"]: c for c in json.loads(t.columns_json)}
+        for ref, t in previous.items()
@@ -117,2 +116,3 @@
-        before = previous.get(item.table_ref)
-        original = by_old.get(item.table_ref, {})
+        dataset_ref = f"dataset:{item.dataset}"
+        before = previous.get(dataset_ref)
+        original = by_old.get(dataset_ref, {})
@@ -337 +337 @@
-    previous = {name: t for name, t in previous.items() if t.batch_id in allowed}
+    previous = {ref: t for ref, t in previous.items() if t.batch_id in allowed}
--- a/web/src/components/NativeModels.tsx
+++ b/web/src/components/NativeModels.tsx
@@ -255 +255 @@
-        title: detail ? '修订 ' + detail.display_name : '导入 Ossie 原生模型',
+        title: detail ? ('修订 ' + detail.display_name).slice(0, 256) : '导入 Ossie 原生模型',
```

</details>

<details>
<summary>第二轮独立破坏基线消费者与 YAML 错误码的复验补丁</summary>

```diff
--- a/backend/src/semantica_agent/modules/semantics/physical.py
+++ b/backend/src/semantica_agent/modules/semantics/physical.py
@@ -281 +281 @@
-            schema = _check_dataset(item, items, tables.get(item.table_ref), previous.get(item.table_ref))
+            schema = _check_dataset(item, items, tables.get(item.table_ref), previous.get(item.ref))
--- a/backend/src/semantica_agent/modules/semantics/validator.py
+++ b/backend/src/semantica_agent/modules/semantics/validator.py
@@ -222 +222 @@
-            code="SEMANTIC_SCHEMA_VIOLATION",
+            code="SEMANTIC_INVALID_YAML",
--- a/backend/src/semantica_agent/modules/distillation/alignment_candidates.py
+++ b/backend/src/semantica_agent/modules/distillation/alignment_candidates.py
@@ -116 +116 @@
-        dataset_ref = item.table_ref
+        dataset_ref = f"dataset:{item.dataset}"
```

</details>

## 第一轮双审返工 · 历史运行结果

使用 Python 3.12.14、pytest 9.2.0、Vitest 2.1.9，临时 HOME 与 TMPDIR，离线复用锁定依赖。后端命令在 backend 运行，前端在 web 运行。仓库分支为 s17/ossie-native-models，未提交，以下统计不重复累计调试轮次。

| 命令 | 实测结果 |
| --- | --- |
| `uv run pytest tests/test_native_adp.py tests/test_builds.py tests/test_build_rollback.py tests/test_build_sources.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync tests/test_semantic_extensions.py::test_extension_templates_and_schema_match tests/test_scenarios.py::test_adp_closed_schema_and_original_layers -x -q --tb=short` | **118 passed**，132.66 秒，零跳过，Starlette 对 httpx TestClient 发出 1 条弃用警告 |
| `uv run pytest tests/test_distillation_review.py -x -q --tb=short` | **1 passed**，11.97 秒，覆盖手工草稿、跨文件审校、重开、过期基准与非手工澄清 |
| `uv run pytest ../tests/test_agents_size.py -x` | **2 passed**，AGENTS.md 5,599 字节 |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 457 files already formatted |
| `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx src/components/{ZoneCOssieExport,MappingLedgerFlow,ScenarioCatalog,DistillationGitCommitFlow,SemanticExtensions,ScenarioValidation}.test.tsx --maxWorkers=3 --minWorkers=1` | **7 文件、41 passed**，100.48 秒 |
| `pnpm check:contract` | 通过。后端 OpenAPI 快照测试也通过。本轮未修改 API 类型，沿用首轮导出的 openapi.json 与 schema.generated.ts |
| `pnpm typecheck` | tsc -b 通过 |
| `pnpm build` | 通过，Vite 6.4.6 耗时约 1 分钟。主 JS 1,022.41 kB，gzip 277.44 kB，超过默认 500 kB 警告线 |
| 根目录 `git diff --check` | 通过 |

### 验证口径

后端指定命令的 118 项按文件分为 95 项原生 ADP 测试、5 项构建、7 项回滚、7 项构建来源、1 项 OpenAPI、1 项旧扩展模板和 2 项归档 Schema。下表细分其证据，避免把归档校验计作运行时准入。

| 类别 | 范围与实测 |
| --- | --- |
| 归档校验 | test_scenarios.py 的 design 和 archived 两项只检查历史设计与归档 Schema。test_semantic_extensions.py 的一项同时核对旧模板原件并断言现行入口拒绝。三项均不能证明原生文档可发布 |
| 旧格式拒绝 | test_native_adp.py 中 6 个错误路径、1 个旧 layer 输入和 1 个旧转换入口用例。test_build_sources.py 另覆盖独立场景文件拒绝并核对构建输入不变 |
| 原生准入与治理 | test_native_adp.py 其余 87 项包括校验、物理类型、完整树、权限和下面 4 个真实驱动本地发布的测试。输入见 [ADP 样例](../../web/src/components/adp)和[测试夹具](../../backend/tests/native_adp_helpers.py) |
| 本地原生发布 | test_native_publication 首次批准后只产生 1 次业务 Git 提交，重放幂等，发布后读到 OrderCode、SUM(pay_amount)、orders.order_code，下一构建失败保留原版本。test_reviewed_second_snapshot 用第二批 B1 完成发布。test_published_isolation 两个项目各发布一次。test_revision_gate_and_superseded_release 连发两版并回滚。以上四项合计 6 次成功发布、1 次失败作业和 1 次实际回滚，不含其他套件的作业 |
| 来源与回滚 | 两个文件全部 14 项执行。来源用例将旧概念、未记账 Git、物理校验和独立场景输入改成原生文档或明确拒绝。首票在准入时拦截未经支持的 JOIN，未声称已完成 JOIN 质量证明。回滚用例通过 GMV 的物理列失效验证禁用保留、固定版本和待处理任务。无跳过或 xfail |

### B1–B9 与 N1/N2/N3/N5/N6 验证

- **B1** 数仓发布清单缺少或错配 ossie_revision 时，重算摘要后读取、回滚预览、回滚执行均返回 409 OSSIE_REVISION_MISMATCH。合法版本正常切换。纯知识项目不受此格式门禁影响。
- **B2** YAML 与表单分别在 ai_context 注入 semantica、nonportable_extensions、其他未知键，六种输入均定位拒绝，未生成候选资产。
- **B3** date、decimal、integer、pay_amount 与 STRING、BIGINT 交叉 8 例。STRING 均为 incompatible 且不可执行，BIGINT 均为 valid 且可执行。
- **B4** 先导入 STRING，后导入 BIGINT，按第二批审批并发布，回读 GMV 与证据均通过。模板影响核对确认 dataset、field 归 semantic。
- **B5、N1** 对键和值拦截 NUL。显式 !!bool abc、!!timestamp abc、!!int "" 和转义 NUL 均走单文件、批量、提案三个 HTTP 入口，错误可定位，没有 Git HEAD 前移。
- **B6** 仅 knowledge:assets 可手工预览和送审，非手工来源及裁决被拒。仅 distill:manage 可裁决，不能预览、提交手工稿、创建 C 区草稿或在队列中改写手工文件。异项目成员无权送审或裁决。
- **B7** 完整同版基线通过，改名破坏未编辑 Mapping 时返回该文件错误。缺路径、重复、空集合、提交不符、正文不符均返回 SEMANTIC_BASE_COMMIT_CONFLICT。
- **B8** 锁定上游 validate_ontology 离线验证合法样例、自继承。项目保留上游 8 个名称并额外保留 Timestamp、Double、Binary、Time。当前 extends 只允许 String，禁止重定义后无法形成继承环。
- **B9** 识别中文紧邻 SQL 聚合和物理表名，允许合同版本 v1.2.3。三类文档中的说明、展示名及 AI 上下文均检查 A 区路径、文档标识及链接，含反斜杠和 URL 编码路径。公开文本保守拒绝 HTTP(S) 与 file 链接。
- **N2** 两个数仓分别以 air__ 和 other__ 发布，作者只能读本项目。缺权限和跨项目访问 403，归档、纯知识、错误发布号与已被取代的旧发布号 409。拒绝响应未返回目标定义。
- **N3、N5** 先展示新项目 r2、metric:other__gmv、SUM(other_total)，再释放旧项目 r1、metric:air__gmv、SUM(pay_amount)，最终仅显示新项目数据。目录读取 503 清空旧结果、显示错误并可重试。
- **N6** 本记录分列归档、旧格式拒绝、原生准入及本地发布证据，列出修复前后实测及复验补丁。

### 真实使用、存量基线与 Not run

- 真实使用覆盖固定上游 git show、cmp 和三份 Schema 加 validate.py 的 SHA-256 核对，四文件一致。实际执行 sqlglot 30.30.0、离线 Ossie 校验、FastAPI TestClient、临时 SQLite 迁移库、真实隔离 Git 仓库、作业执行与发布切换。B1 元数据网关及索引使用本地测试实现。组件测试使用 jsdom 和模拟 HTTP。
- 存量失败基线表为空。上述命令无新增失败。实际运行的前端与后端测试共 162 项，含 2 项大小守护。
- Not run 项包括全量套件、真实浏览器浅深色和窄屏、隔离 K8s、真实 PostgreSQL 非所有者角色与 RLS、授权模型、DTB、Web/CLI 联测、集群回滚和规模验收。首票按指定选测执行，其他子票的旧生成器及依赖历史多表夹具的 test_distillation_scans.py 未纳入本次验证。全量及集群验收由 S17.13–14 汇总。本票不独立部署。

## 返工 Red check 与 Break check

副本放在仓库外，包含 backend/src、tests、migrations、alembic.ini、pyproject.toml 与 web/src/components/adp。原虚拟环境 Python 在副本 backend 下设置 PYTHONPATH=src，每轮设置新的空 PYTHONPYCACHEPREFIX，确认 native.__file__ 指向副本。复验补丁仅含实现，附在文末。以副本根为工作目录，先 patch -R -p1 撤销，再 patch -p1 恢复。已验证恢复后源码逐字节一致。

1. **Red check** 撤销本轮后端守卫，执行 `python -m pytest tests/test_native_adp.py -k 'closed_ai or numeric_column or semantic_template or ontology_matches or ontology_text or no_source or bad_scalar or nul_key or second_snapshot or complete_http or manual_review or published_isolation or revision_gate' -q --tb=short`，得到 **32 failed、8 passed、55 deselected**。摘要有效的旧发布错误返回 200，部分基线返回 valid=True，STRING 聚合返回 ('valid', True)，第二批审批后仍报“pay_amount 不可用于生成 SQL”。错挂扩展、来源泄漏、保留名、NUL 和版本号误判均触发断言。3 个显式标签在旧实现抛出异常，下面另做行为断言复验。恢复后 **40 passed、55 deselected**。
2. **独立 Break check** 保持发布读取门禁，仅移除回滚检查，破坏目录授权、手工授权和非法标签错误码。执行 `python -m pytest tests/test_native_adp.py -k 'revision_gate or published_isolation or bad_scalar or manual_review' -q --tb=short`，得到 **6 failed、1 passed、88 deselected**。回滚预览错误返回 200 而非 409，两处权限断言均显示 200/403 不符，三种非法标签均返回错误代码 SEMANTIC_SCHEMA_VIOLATION。恢复后 **7 passed、88 deselected**。
3. **前端 Break check** 在独立 web 副本撤掉项目 key、发布请求取消与代次检查，并恢复原目录失败分支。运行 `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx --maxWorkers=2 --minWorkers=1`，得到 **2 failed、2 passed**。旧响应使 r2 消失并展示 metric:air__gmv，503 时找不到“目录暂时不可读”。恢复后 **4 passed**。

## 首次交付 Red check 与 Break check（历史记录）

初始正例 `test_adp_without_iri` 在旧实现中因 semantic_models 目录不被接受而断言失败。初次发布测试在 S07 得到 BUILD_INPUT_INVALID，补齐构建后回读路由尚未实现，返回 404。前端初测缺少表单按钮及发布号输入。实现后复跑通过。

在工作树外复制 backend/src、backend/tests、backend/pyproject.toml 与共享 ADP 样例。以下补丁仅恢复四处行为。副本根执行 `patch -R -p1`，在副本 backend 下用原虚拟环境 Python、PYTHONPATH=src 和新建空 PYTHONPYCACHEPREFIX 运行 `python -m pytest tests/test_native_adp.py -k 'not publication' -q --tb=short`。已确认 native.__file__ 指向副本。反向应用时 9 failed、43 passed、1 deselected。正向恢复并换新缓存后 52 passed、1 deselected，源码 cmp 与工作树状态一致。此后新增的 HTTP 旧入口、严格 YAML 用例计入最终选测。

- 撤掉指标字段存在性检查，SUM(missing) 错误通过，断言报 `assert not True`。
- 撤掉原生映射字段检查，错误作用域和未改动 Mapping 断言失败。
- 撤掉绑定与原生表达式一致性检查，orders.unknown 和 orders.pay_amount 均被错误接受。
- 撤掉摘要检查，三份受损 Schema 均报 `DID NOT RAISE RuntimeError`。

```diff
--- a/backend/src/semantica_agent/modules/semantics/native.py
+++ b/backend/src/semantica_agent/modules/semantics/native.py
@@ -40,7 +40,7 @@
     registry = Registry()
     for layer, (path, digest) in SCHEMAS.items():
         raw = (ROOT / path).read_bytes()
-        if False:
+        if hashlib.sha256(raw).hexdigest() != digest:
             raise RuntimeError(f"Ossie {REVISION} digest mismatch: {path}")
         schema = schemas[layer] = json.loads(raw)
         resource = Resource.from_contents(schema)
@@ -226,5 +226,5 @@
                 raise Invalid(path, "表达式不是单列引用")
     except sqlglot.errors.SqlglotError as exc:
         raise Invalid(path, "无法解析标准 SQL") from exc
-    if False:
+    if metric and match[1] not in fields:
         raise Invalid(path, "指标只能引用本数据集的逻辑字段")
@@ -290,7 +290,7 @@
         if not ref or ref in targets:
             raise Invalid(prefix + ".concept", "概念不存在或重复映射")
         expression = cm.object_mappings[0].expression
-        if False:
+        if expression not in fields:
             raise Invalid(prefix + ".object_mappings[0].expression", "目标模型中不存在该逻辑字段")
         targets[ref] = expression
     for i, binding in enumerate(doc.nonportable_extensions[0].data.bindings):
@@ -299,7 +299,7 @@
         unique(bound, binding.concept_ref, prefix + ".concept_ref")
         if binding.concept_ref not in targets:
             raise Invalid(prefix + ".concept_ref", "未找到本体内的标准映射")
-        if not targets.pop(binding.concept_ref):
+        if binding.fields[0] != targets.pop(binding.concept_ref):
             raise Invalid(prefix + ".fields[0]", "字段不存在或与标准映射冲突")
     if targets:
         raise Invalid("nonportable_extensions[0].data.bindings", "标准映射缺少绑定")
```

## 返工复验补丁

以下零上下文补丁按本轮文件行号生成。对包含本票未提交文件的完整副本使用 GNU patch。两份分别相对修复后的源码，独立使用。

<details>
<summary>撤销本轮后端修复的复验补丁</summary>

```diff
--- a/backend/src/semantica_agent/modules/builds/views.py
+++ b/backend/src/semantica_agent/modules/builds/views.py
@@ -33,0 +34,12 @@
+def require_native_release(project: Project, manifest: dict) -> None:
+    """Only warehouse releases are tied to the pinned native model contract."""
+    from ..semantics.native import REVISION
+
+    if project.project_type == "warehouse" and manifest.get("ossie_revision") != REVISION:
+        raise AppError(
+            status_code=409,
+            code="OSSIE_REVISION_MISMATCH",
+            message="发布的 Ossie 修订缺失或不匹配，请重新构建",
+        )
+
+
@@ -105,0 +118 @@
+        require_native_release(project, inputs)
--- a/backend/src/semantica_agent/modules/builds/rollback.py
+++ b/backend/src/semantica_agent/modules/builds/rollback.py
@@ -25 +25 @@
-from .views import _runtime_blocks
+from .views import _runtime_blocks, require_native_release
@@ -83,0 +84 @@
+        require_native_release(project, after)
--- a/backend/src/semantica_agent/modules/semantics/native.py
+++ b/backend/src/semantica_agent/modules/semantics/native.py
@@ -9,0 +10 @@
+from urllib.parse import unquote
@@ -16,0 +18,2 @@
+from semantica_agent._vendor.ossie.validation.validate import BUILT_IN_CONCEPTS
+
@@ -131,0 +135,6 @@
+class AiContext(Closed):
+    synonyms: list[Label] | None = None
+    examples: list[Text] | None = None
+    instructions: Text | None = None
+
+
@@ -133 +142 @@
-    ai_context: dict | None = None
+    ai_context: AiContext | None = None
@@ -181,0 +191,9 @@
+# Public descriptions cannot carry source evidence. Treat URL-encoded paths and
+# Windows separators like their literal counterparts without resolving any URL.
+_SOURCE = re.compile(
+    r"(?<![a-z0-9_])(?:a[_-]zone|zone[_-]a)\s*/|"
+    r"(?<![a-z0-9_])doc_[a-z0-9_]+|(?:https?|file)://",
+    re.I | re.ASCII,
+)
+
+
@@ -188,0 +207,2 @@
+            if "\x00" in k:
+                raise Invalid(location(path), "键不能含 NUL")
@@ -192,0 +213,6 @@
+    elif isinstance(node, str):
+        if "\x00" in node:
+            raise Invalid(location(path), "字符串不能含 NUL")
+        public_text = "ai_context" in path or (path and path[-1] in {"description", "display_name"})
+        if public_text and _SOURCE.search(unquote(node).replace("\\", "/")):
+            raise Invalid(location(path), "公开文本禁止引用 A 区来源、文档标识或原文链接")
@@ -194,3 +220 @@
-        type(node) not in (str, int, float, bool)
-        or isinstance(node, float)
-        and not math.isfinite(node)
+        type(node) not in (int, float, bool) or isinstance(node, float) and not math.isfinite(node)
@@ -238,0 +263,10 @@
+_IDENT = r"[a-z_][a-z0-9_]*"
+_PHYSICAL_OR_FORMULA = re.compile(
+    rf"(?<![a-z0-9_])(?:{_IDENT}\.{_IDENT}\.{_IDENT}|"
+    r"(?:SUM|COUNT|AVG|MIN|MAX|AGG)\s*\(|SELECT(?![a-z0-9_]))",
+    re.I | re.ASCII,
+)
+# Additional SQL type names reserved by the warehouse subset.
+_RESERVED = BUILT_IN_CONCEPTS | {"Timestamp", "Double", "Binary", "Time"}
+
+
@@ -240 +274 @@
-    if re.search(r"\b\w+\.\w+\.\w+|\b(?:SUM|COUNT|AVG|MIN|MAX|AGG)\s*\(|\bSELECT\b", value, re.I):
+    if _PHYSICAL_OR_FORMULA.search(value):
@@ -249,0 +284,2 @@
+            if concept.concept in _RESERVED:
+                raise Invalid(prefix + ".concept", "不可将内置类型名重新定义为概念")
--- a/backend/src/semantica_agent/modules/semantics/validator.py
+++ b/backend/src/semantica_agent/modules/semantics/validator.py
@@ -211 +211,9 @@
-    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as exc:
+    except (
+        yaml.YAMLError,
+        ValueError,
+        RecursionError,
+        OverflowError,
+        KeyError,
+        AttributeError,
+        IndexError,
+    ) as exc:
@@ -239,0 +248,3 @@
+_SINGLE_SUM = re.compile(r"\s*SUM\s*\(\s*([a-zA-Z_]\w*)\s*\)\s*", re.I)
+
+
@@ -243 +254 @@
-    aggregate = re.fullmatch(r"\s*(?i:SUM)\s*\(\s*([a-zA-Z_]\w*)\s*\)\s*", sql_text)
+    aggregate = _SINGLE_SUM.fullmatch(sql_text)
@@ -302,0 +314,2 @@
+    if aggregate := _SINGLE_SUM.fullmatch(sql_text):
+        return {aggregate[1]}
--- a/backend/src/semantica_agent/modules/semantics/ledger.py
+++ b/backend/src/semantica_agent/modules/semantics/ledger.py
@@ -51 +51 @@
-    """Use the mapping revision's frozen B1. Imported files have only first-seen evidence.
+    """Use the semantic model revision's frozen B1. Imported files have only first-seen evidence.
@@ -76 +76 @@
-                .where(ZoneCFile.project_id == project_id, ZoneCFile.layer == "mapping")
+                .where(ZoneCFile.project_id == project_id, ZoneCFile.layer == "semantic")
--- a/backend/src/semantica_agent/modules/semantics/dependencies.py
+++ b/backend/src/semantica_agent/modules/semantics/dependencies.py
@@ -11,2 +11,2 @@
-    "mapping": {"mapping", "segment", "dataset", "field", "binding", "join"},
-    "semantic": {"metric"},
+    "mapping": {"mapping", "segment", "binding", "join"},
+    "semantic": {"dataset", "field", "metric"},
--- a/backend/src/semantica_agent/modules/semantics/usecases.py
+++ b/backend/src/semantica_agent/modules/semantics/usecases.py
@@ -750,0 +751,12 @@
+        file_rows = session.scalars(
+            select(ZoneCFile).where(ZoneCFile.project_id == project_id)
+        ).all()
+        baseline_map = {
+            row.file_path: BaselineFileRecord(
+                file_path=row.file_path,
+                yaml_content=row.yaml_content,
+                commit_sha=row.commit_sha,
+                structured_doc=parse_doc_safely(row.yaml_content),
+            )
+            for row in file_rows
+        }
@@ -752,6 +764,13 @@
-            baseline_map = {
-                validate_zone_c_path(entry.file_path): BaselineFileRecord(
-                    file_path=validate_zone_c_path(entry.file_path),
-                    yaml_content=entry.yaml_content,
-                    commit_sha=entry.commit_sha,
-                    structured_doc=parse_doc_safely(entry.yaml_content),
+            actual = {p: (row.commit_sha, row.yaml_content) for p, row in baseline_map.items()}
+            supplied = {f.file_path: (f.commit_sha, f.yaml_content) for f in payload.baseline_files}
+            if supplied != actual or len(supplied) != len(payload.baseline_files):
+                return ValidateZoneCBatchData(
+                    valid=False,
+                    issues=[
+                        BatchIssueModel(
+                            file_path="",
+                            path="baseline_files",
+                            code="SEMANTIC_BASE_COMMIT_CONFLICT",
+                            message="文件基准与当前项目的完整目录不一致，请刷新后重试",
+                        )
+                    ],
@@ -759,36 +778,16 @@
-                for entry in payload.baseline_files
-            }
-            # A caller-supplied historical tree is not proof of project membership.
-            if any(
-                item.file_path.strip().startswith("scenarios/")
-                for item in [*payload.files, *payload.baseline_files]
-            ):
-                actual = {
-                    row.file_path: (row.commit_sha, row.yaml_content)
-                    for row in session.scalars(
-                        select(ZoneCFile).where(ZoneCFile.project_id == project_id)
-                    )
-                }
-                supplied = {p: (f.commit_sha, f.yaml_content) for p, f in baseline_map.items()}
-                if supplied != actual or len(supplied) != len(payload.baseline_files):
-                    return ValidateZoneCBatchData(
-                        valid=False,
-                        issues=[
-                            BatchIssueModel(
-                                file_path="",
-                                path="baseline_files",
-                                code="SEMANTIC_BASE_COMMIT_CONFLICT",
-                                message="无法核对本项目的场景校验基准",
-                            )
-                        ],
-                    )
-            base_c_commit: str | None = (
-                hashlib.sha256(
-                    json.dumps(
-                        sorted((k, v.commit_sha or "") for k, v in baseline_map.items()),
-                        separators=(",", ":"),
-                    ).encode("utf-8")
-                ).hexdigest()[:16]
-                if baseline_map
-                else "empty_tree"
-            )
+        latest_commit = session.scalar(
+            select(ZoneCCommit)
+            .where(ZoneCCommit.project_id == project_id)
+            .order_by(ZoneCCommit.created_at.desc(), ZoneCCommit.commit_id.desc())
+        )
+        if project.git_head:
+            base_c_commit = project.git_head
+        elif latest_commit is not None:
+            base_c_commit = latest_commit.commit_sha
+        elif baseline_map:
+            base_c_commit = hashlib.sha256(
+                json.dumps(
+                    sorted((k, v.commit_sha or "") for k, v in baseline_map.items()),
+                    separators=(",", ":"),
+                ).encode("utf-8")
+            ).hexdigest()[:16]
@@ -796,30 +795 @@
-            file_rows = session.scalars(
-                select(ZoneCFile).where(ZoneCFile.project_id == project_id)
-            ).all()
-            baseline_map = {
-                row.file_path: BaselineFileRecord(
-                    file_path=row.file_path,
-                    yaml_content=row.yaml_content,
-                    commit_sha=row.commit_sha,
-                    structured_doc=parse_doc_safely(row.yaml_content),
-                )
-                for row in file_rows
-            }
-            latest_commit = session.scalar(
-                select(ZoneCCommit)
-                .where(ZoneCCommit.project_id == project_id)
-                .order_by(ZoneCCommit.created_at.desc(), ZoneCCommit.commit_id.desc())
-            )
-            if project.git_head:
-                base_c_commit = project.git_head
-            elif latest_commit is not None:
-                base_c_commit = latest_commit.commit_sha
-            elif baseline_map:
-                base_c_commit = hashlib.sha256(
-                    json.dumps(
-                        sorted((k, v.commit_sha or "") for k, v in baseline_map.items()),
-                        separators=(",", ":"),
-                    ).encode("utf-8")
-                ).hexdigest()[:16]
-            else:
-                base_c_commit = "empty_tree"
+            base_c_commit = "empty_tree"
--- a/backend/src/semantica_agent/modules/distillation/usecases.py
+++ b/backend/src/semantica_agent/modules/distillation/usecases.py
@@ -1519 +1519,2 @@
-    require_permission(actor, "distill:manage", project_id=project_id)
+    permission = "knowledge:assets" if payload.source == "manual" else "distill:manage"
+    require_permission(actor, permission, project_id=project_id)
@@ -1734,0 +1736,2 @@
+            if proposal.source == "manual":
+                require_permission(actor, "knowledge:assets", project_id=project_id)
@@ -1836 +1839 @@
-        if proposal.source == "manual" and any(f["layer"] == "scenario" for f in prepared_files):
+        if proposal.source == "manual" and payload.files is not None:
```

</details>

<details>
<summary>独立破坏回滚、权限与错误码的复验补丁</summary>

```diff
--- a/backend/src/semantica_agent/modules/builds/views.py
+++ b/backend/src/semantica_agent/modules/builds/views.py
@@ -88,2 +88 @@
-        if not export:
-            require_permission(actor, permission, project_id=pid)
+        require_permission(actor, permission, project_id=pid)
--- a/backend/src/semantica_agent/modules/builds/rollback.py
+++ b/backend/src/semantica_agent/modules/builds/rollback.py
@@ -83,0 +84 @@
+        require_native_release(project, after)
--- a/backend/src/semantica_agent/modules/semantics/validator.py
+++ b/backend/src/semantica_agent/modules/semantics/validator.py
@@ -221 +221 @@
-            code="SEMANTIC_SCHEMA_VIOLATION",
+            code="SEMANTIC_INVALID_YAML",
--- a/backend/src/semantica_agent/modules/distillation/usecases.py
+++ b/backend/src/semantica_agent/modules/distillation/usecases.py
@@ -1519 +1519 @@
-    permission = "distill:manage"
+    permission = "knowledge:assets" if payload.source == "manual" else "distill:manage"
```

</details>
