# 日常改动选测

在仓库根目录运行 `python3 scripts/test_changes.py --plan` 查看选择依据和文件，去掉 `--plan` 执行。默认比较 HEAD 与工作区，包括暂存、未暂存及未跟踪文件。比较分支时可传 `--base <共同基线提交>`。执行的是当前文件内容。

- 脚本按模块、组件及已知消费者选择回归测试。数据库迁移和声明 ORM 表的模块同时选中 SQLite 与 PostgreSQL 迁移测试，接口路由与生成契约带上后端导出比对和前端契约检查，每次包含 AGENTS 大小守护。公共入口和未映射的后端或前端代码扩大到相应侧全量。新增模块时维护脚本中的映射和 `tests/test_change_selection.py`。
- 后端选测会合并模块、具体源文件和跨模块属性的规则，再扫描一次测试目录。修改 `scripts/bench_*.py` 会选中相关业务回归、夹具所在测试和仓库守护，修改 `bench_common.py` 则取这些回归的并集。基准计时与独立部署探针仍需按各文件说明单独运行。
- 修改 `backend/tests/test_*.py` 时，除改动文件本身，还会沿同目录的静态导入逐层选中使用它的测试。辅助模块也参与依赖传递。每轮读取当前内容，复用同一进程中内容完全相同的解析结果。无法读取的文件及其消费者会保留，运行时动态导入需另行核对。
- 更新 `docs/bug-properties.md` 会触发根目录守护。历史索引与测试名称的对应关系由 `tests/test_bug_properties.py` 检查，选测的模块导入和基准依赖由 `tests/test_change_selection.py` 检查。
- 局部 pytest 和 Vitest 可同时执行，Vitest 最多 4 个 worker。任一任务失败，命令返回非零。资源有限时加 `--serial`。触及任一侧全量时自动串行。发布级回归使用 `--full --build`，一次只运行一套。
- 修改 TypeScript 工程配置、类型回归脚本、前端包声明或锁文件时会运行 `pnpm check:typecheck`，覆盖两个子工程的四种错误组合及修复后恢复。`--full` 也会运行这项检查。
- WSL 的 Windows 挂载盘建议加 `--native`。它用锁文件从本机 uv 和 pnpm 缓存离线准备依赖，复用 `~/.cache/semantica-checks/`，每轮在临时目录重新复制需要的源码，保留 `backend/src` 与 `web` 的相对位置以校验 Ossie 契约。若本机缓存不齐，去掉此参数可用现有项目环境。临时副本中的构建只供验证，正式交付仍在 web 目录构建。
- 接口更新时在 `backend/` 运行 `uv run semantica-openapi`，再在 `web/` 运行 `pnpm types:gen` 和 `pnpm check:contract`。生成脚本将 `openapi-typescript` 的重复结构提取为私有类型。检查时会独立展开这些别名，逐字节比对原始生成结果。修改生成工具会选中契约检查和前端全量测试。
- `pnpm types:gen --check` 只核对默认生成结果。其他参数组合按原样交给 `openapi-typescript`，例如 `pnpm types:gen --immutable` 会写入未提取别名的自定义类型。需要提交默认类型时重新执行 `pnpm types:gen`。
- 选测不能识别所有间接依赖。涉及跨模块行为时补跑相关场景，前端票验收保留 `pnpm build`，时序场景对涉及的用例分别设置 `TZ=UTC` 和 `TZ=America/Los_Angeles`。生产构建、真实使用、回退和破坏性检查仍按本项目约定执行。

## 场景基准

每个 `bench_*.py` 的文件头说明运行方式。`warmup_ms` 单列该场景第一次调用，进程、连接或数据可能已被此前的场景使用。正式样本 `ms` 按每批 `batch` 次折算至一次，`median_ms` 仅取正式样本中位数。准备输入与结果校验均在计时区间外。结果摘要需在预热与正式轮次内一致。比较两个版本时也应核对摘要。没有摘要的场景只依据各自的断言判定。
