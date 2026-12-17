# #123 · S17.4 专题验证记录

验证基线与 HEAD 均为 `f2588a3`，分支 `s17/ossie-native-models`。本次改动在工作树中。项目仓库未提交或推送。

## 定向命令

| 目录 | 命令 | 本地结果 |
| --- | --- | --- |
| backend | `uv run pytest tests/test_native_knowledge_topics.py tests/test_native_adp.py tests/test_native_scenarios_pending.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py -x -q --tb=short` | 160 passed，124.72 秒。含 AGENTS.md 5,599 字节守护。Starlette 测试客户端有一条 httpx 弃用提示 |
| backend | `uv run ruff check .` | 通过 |
| backend | `uv run ruff format --check .` | 464 个文件通过 |
| backend | `uv run python -m semantica_agent.openapi_export` | 已导出 web/contract/openapi.json |
| web | `pnpm types:gen` | 已同步 src/api/schema.generated.ts |
| web | `pnpm vitest run src/components/ZoneCSemanticsFlow.test.tsx src/components/ScenarioCatalog.test.tsx src/components/DistillationReviewFlow.test.tsx src/components/ReviewBatch.test.tsx` | 4 个文件，59 passed，39.11 秒 |
| web | `pnpm check:contract` | 通过 |
| web | `pnpm typecheck` | 通过 |
| web | `pnpm build` | 通过。Vite 提示主 JS 分块 1,034.46 kB，gzip 281.63 kB |
| 仓库根目录 | `git diff --check` | 通过 |

## 业务证据与真实使用

- S17-A1、A3 使用本地 FastAPI TestClient、迁移后的隔离 SQLite、临时项目 Git 和文件快照，模型和 DTB 采用测试替身。临时业务仓库走实际 Git 写入和恢复路径。
- L16-01 用三份确认导入的测试材料绑定同一专题段落，审校入口回读三处原文。无审校权限返回 403。场景、概念、GMV 和待绑定指标共用专题，反向引用共四项。三类 YAML 与 Markdown 在 Git 写入后、数据库落账前中断，恢复后业务仓库只有一次提交。迁移路径漏改引用时拒绝，同批改齐后可发布。
- L16-02 从无 C 区文件和无 B 区快照的数仓项目开始，只审校和发布一篇流程。未确认或无法脱敏返回 409。固定发布回读只含该篇公开定义。核对发布清单的修订、路径、摘要及分片锚点和行范围。相同正文与证据复用原提案。缺失正文和排队后破坏修订证据均未切换原指针。
- L16-16 插入前言后旧段从第 3 行移至第 5 行。改写、重复和拆分均须重绑，修订 2 重绑后可提交。CRLF、多级标题和未以换行结束的文本按原文保留。禁止向 YAML 解析器传递 Markdown。非法路径、文档头、脚本、嵌入资源、来源路径、文档标识、重复和悬空引用被拒绝。
- S17-A2 使用组件测试模拟 HTTP，覆盖独立专题编辑与差异、无活动内容预览、按需对照原文和显式披露确认。同步 REST 契约，十项 MCP 工具输入输出未改。

## Red 与 Break

- Red 在基线实现上运行 `cd backend && uv run pytest tests/test_native_knowledge_topics.py -xq --tb=short`，首条 `test_flow_only` 在 `assert result['valid']` 失败，返回 `SEMANTIC_INVALID_PATH`，拒绝 `knowledge/air/adp_flow.md`。实现后相同断言通过。
- Break 在 `/tmp/redcheck-123.T9f3Kv/backend` 副本中分别把披露检查改为 `if False`、将新旧两侧唯一性判定改为只检查旧侧。用原虚拟环境和空缓存执行 `HOME=$PWD PYTHONPATH=src PYTHONPYCACHEPREFIX=$PWD/cache "$p" -m pytest tests/test_native_knowledge_topics.py::test_flow_only tests/test_native_knowledge_topics.py::test_relocation -q --tb=short`，其中 `$p` 为工作树 `backend/.venv/bin/python` 的绝对路径。两项均失败，未确认披露得到 `assert (200 == 409)`，歧义段落 `all(r["needs_rebind"] for r in rows[1:])` 为 False。正常工作树两项通过。临时副本及缓存已删除。
- 存量基线对照 `docs/code-standards.md`，所跑范围无新增失败。双审修复并定向复验了 5 项问题（锁后重验 `knowledge:assets`、单文件 `/zone-c/drafts` 无变化返回 `409 TOPIC_NO_CHANGE`、纯专题项目删除末篇专题发布空树、工作台移动专题并同批更新引用文件、`metadata:` 正文误拒正则边界），定向回归 `test_native_knowledge_topics.py` + `test_agents_size.py`（32 passed）与 `ZoneCSemanticsFlow.test.tsx`（9 passed）+ `typecheck` + `build` 全部通过。

## Not run

- 按任务书未跑无关后端、前端全量套件。已完成主控与独立只读复审。
- S17-A4 的隔离 K8s、实际 PostgreSQL 非所有者角色与 RLS、真实模型和数仓、Web 与 CLI 全链路及规模验收留待集群验证。未运行浏览器视觉矩阵。证据单独发布、自动跨篇迁移与 MCP 章节精读分别在 #124、#125、#127 跟踪。
