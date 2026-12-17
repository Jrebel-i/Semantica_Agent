# #121 · S17.2 作用域、映射与派生口径

验证记录 @ `3fc129b`（基线 `3fc129b`，分支 `s17/ossie-native-models`，本次改动未提交）。

## 双审返工 · 第 1 轮

同一基线，以下为修复后重新运行的定向检查。后文保留首轮记录。

- backend `uv run pytest tests/test_native_scoped_metrics.py tests/test_native_adp.py -x -q --tb=short` 共 129 项通过。仅有 Starlette 的 httpx 弃用提示。
- backend `uv run ruff check .`、`uv run ruff format --check .` 通过，459 个文件格式正确。
- web `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx && pnpm typecheck` 共 7 项通过，类型检查通过。
- 根目录 `git diff --check` 通过。沿用开放字典字段，OpenAPI 结构不变。本轮未另跑契约检查、生产构建、AGENTS 守护、破坏性复验或其他套件，依照返工清单限定范围。

B1 和 B2 覆盖未选指标时使用错误角色、附加分组或过滤，以及两个逻辑键指向同一物理列。B3 覆盖硬错误拒绝、手工提案留审、服务端重新生成待核实项、两次批准返回 409 和修订后批准发布。B4 和 N2 在无关字段带 Presto 受阻表达式的条件下完成 Doris 关联审批与查询，先调用 `/revalidate-sql` 获取版本和摘要，撤销证明后再携原版本和摘要请求 `/execute-query`，收到 `409 QUERY_PLAN_STALE`，数据库中无 Execution 记录。B5 覆盖 Presto NVL、Doris IFNULL。N1 覆盖删除末端指标时仅显示影响列表。

### 首轮四项 Red / Break 的可复验回退补丁

以下补丁针对当前源码行号，只替换四处守卫。将代码块保存为 `guards.patch`。在包含本次未提交文件的独立副本根目录运行 `git apply --unidiff-zero -R guards.patch`，再在副本 backend 下执行下文四个用例的筛选命令，使用原环境解释器并以 `PYTHONPATH=$PWD/src`、`-o pythonpath=$PWD/src` 和空缓存固定副本路径。预期四项断言失败。运行 `git apply --unidiff-zero guards.patch` 恢复后复验，最后删除副本及缓存。不要在开发工作树应用。

```diff
--- a/backend/src/semantica_agent/modules/query/mapping.py
+++ b/backend/src/semantica_agent/modules/query/mapping.py
@@ -68 +68 @@
-        if self.index["by_ref"][ref] != [scope, key]:
+        if self.index["by_ref"][ref] != [scope, key] or self.index[scope][key] != ref:
--- a/backend/src/semantica_agent/modules/query/metrics.py
+++ b/backend/src/semantica_agent/modules/query/metrics.py
@@ -203 +203 @@
-        for i, predicate in enumerate([]):
+        for i, predicate in enumerate(data.get("required_filters", [])):
--- a/backend/src/semantica_agent/modules/semantics/native.py
+++ b/backend/src/semantica_agent/modules/semantics/native.py
@@ -452 +452 @@
-        if False:
+        if binding.relationship_path and binding.relationship_path != path:
--- a/backend/src/semantica_agent/modules/semantics/scoped.py
+++ b/backend/src/semantica_agent/modules/semantics/scoped.py
@@ -346 +346 @@
-        if False:
+        if not _matches_expansion(tree, nested, direct, dialect):
```

## 首轮本地定向验证

| 目录 | 命令 | 结果 |
| --- | --- | --- |
| backend | `HOME=/tmp/s172-home .venv/bin/python -m pytest tests/test_native_scoped_metrics.py tests/test_native_adp.py ../tests/test_agents_size.py -q --tb=short --show-capture=no` | 130 通过，含新增 20 项。AGENTS.md 为 5,599 字节。Starlette 提示 TestClient 的 httpx 依赖将弃用 |
| backend | `uv run ruff check .` | 通过 |
| backend | `uv run ruff format --check .` | 459 个文件通过 |
| web | `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx` | 1 个文件，6 项通过 |
| web | `pnpm check:contract` | 通过。沿用 impact_summary、catalog_schema.detail，无 OpenAPI 结构变化 |
| web | `pnpm typecheck` | 通过 |
| web | `pnpm build` | 通过，Vite 提示主 JS 块 1,023.56 kB 超过 500 kB |
| 根目录 | `git diff --check` | 通过 |

存量基线对照 `docs/code-standards.md` 空表，本轮所测范围无新增失败。

## 真实使用与边界

- S17-A1 / A3 使用隔离 FastAPI、SQLite、临时 Git 仓库、DTB 测试网关和实际 B1 解析、交付、审校、构建任务、固定发布读取与 S09 校验。测试内的提交只发生在临时项目。安卓切片和角色拒绝用例核对网关提交次数不变。
- L16-11 验证映射与根绑定重排、错模型、逐项错挂、角色歧义、实体标识顺序和复合键缺项。核对缺列、粒度、分区、默认路径、关联键、双侧预聚合。新报告须由语义模型审批覆盖，撤销后原发布的关联与下游指标均不可执行。
- L16-12 同模型 `orders.gmv`、`other_orders.gmv` 分别解析到 `metric:air__gmv` 和 `metric:air__other_gmv`。错用 `other_orders.other_gmv` 定位至 `metrics[0].expression.sql`。跨模型共用物理表时核对命中引用和目标方言隔离。
- L16-13 分别记录切片、起降机场绑定和日期窗口。只选切片不会自动选角，漏日期、无效日历日、错角色或漏谓词均拒绝。
- L16-14 以利润、利润率和百分比派生链验证展开前后依赖。缺失、待绑定、成环、跨模型、粒度不明、过滤不同、变体、空值或舍入变化均阻断。验证已展开标准式及原业务依赖，不生成自定义公式。留审理由经批量预览返回，待绑定指标的本体生命周期归 #122。
- S17-A2 在组件环境验证同名 GMV 选择、角色与切片、影响范围、留审阻断、输入保留和项目切换。未连接外部服务。

## Red / Break

基线先跑 `tests/test_native_scoped_metrics.py::test_scoped_names`，得到 `AssertionError`，提示 `List should have at most 1 item after validation, not 2`。实现后通过。

将 backend/src 复制到独立临时目录，以 `PYTHONPATH=$tmpdir/src`、空 `PYTHONPYCACHEPREFIX` 及 `pytest -o pythonpath=$tmpdir/src` 固定导入，确认 native.py 来自副本。仅在副本移除以下四处判断，运行 `tests/test_native_scoped_metrics.py -k 'model_namespaces or separate_selection or entity_referents or (reject_unproven and round)'`，结果 4 failed，15 deselected。副本和缓存已清理，正常实现复跑全部四项通过。

| 移除的判断 | 捕获错误的测试与摘要 |
| --- | --- |
| Mapping.metric 正向索引比对 | `test_model_namespaces_and_release_index` 损坏索引仍放行，`assert not True` |
| Review.formula 必选过滤遍历 | `test_separate_selection_and_date_window` 缺日期仍放行，`assert not True` |
| relationship_path 顺序比对 | `test_entity_referents_and_composite_order` 反序路径无错误，`assert ([])` |
| 展开子树等价核验 | `test_reject_unproven_expansion[round]` 舍入位数改变仍无错误，`AssertionError: round` |

## Not run

按任务书未跑无关全量套件。未进行浏览器实机、完整 MCP / CLI 会话、真实外部取数或 S17-A4 隔离 K8s、PostgreSQL 非所有者、真实模型及规模验收。本地结果只覆盖上述链路。当前工具没有并行子代理，自查按规范和验收两方面进行，独立双审待安排。
