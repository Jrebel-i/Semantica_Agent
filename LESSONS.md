<!-- retro-done: -->
# 教训

本项目的代码由 agent 编写、审查和合并。每个 spec 的票全部合并后，协调者复盘三个问题：哪些改完又返工了，哪些不该合进来，哪些验证做得太薄。这里只记录复盘得出、但还没有升级的教训。改代码之前先读这份文件，review 时逐条对照。

每条教训先写一句规则，再写证据和检查办法。Seen 统计这条教训在几个不同 spec 的复盘里出现过。出现在 3 个不同 spec 里的教训，会升级到 [docs/code-standards.md](docs/code-standards.md)，这里只保留一行指针。

<!--
条目格式（按主题分节，例如：## 读懂报告、## 修到同类、## 验证）：

**<一句话规则>**
- 证据：<票 / PR / commit>：<发生了什么，后果是什么>
- 修复：<commit / PR>
- 怎么提前发现：<下次用什么检查能拦住>
- Done right：<做对的例子>（可选）
- Seen 1× (spec <id> · YYYY-MM-DD)
-->

## 验证

**动手前先列出受影响的用例。开发中并行跑相互隔离的局部检查，发布时串行跑全量。**
- 证据　[#41](https://github.com/Jrebel-i/Semantica_Agent/issues/41) 沿用交接文件里的逐票双时区全量做法，UTC 和洛杉矶两轮后端分别用了 348 秒和 318 秒。前端等同一把锁，弹窗还在改动时又提前跑了一轮。
- 修复　[#99](https://github.com/Jrebel-i/Semantica_Agent/issues/99) 提供[选测命令](scripts/README.md)，列出模块、关联消费者和测试文件。任何一侧失败都要返回失败。
- 怎么提前发现　先用 `python3 scripts/test_changes.py --plan` 对照工单的跨模块影响，特别检查迁移、接口和下游消费者。改动稳定后再扩大覆盖。每票保留 AGENTS 大小守护，时序用例覆盖两个时区，前端交付保留生产构建。
- Seen 0×（S05.4 单票记录 · 2026-12-15，待 S05 整体复盘）

**测试慢时先区分排队、文件系统等待和用例本身的耗时，保留原超时门槛复验。**
- 证据　[#41](https://github.com/Jrebel-i/Semantica_Agent/issues/41) 在 WSL 共享盘执行时，pytest 多次等待 `p9_client_rpc`，测试计数仍在增长。一次前端全量耗时 155.79 秒，运行器用例耗时 5.189 秒，超过 5 秒上限。
- 修复　[#99](https://github.com/Jrebel-i/Semantica_Agent/issues/99) 增加 `--native`，用锁文件离线复用依赖，每轮复制当前源码。Vitest 并发上限为 4。
- 怎么提前发现　先用 `lslocks` 和测试日志定位排队，再用 `df -T .` 与 `ps -o pid,etime,pcpu,wchan -p PID` 核对挂载和等待位置。保留失败输出，核对版本和源码后复验。若仍超时，检查异步交互和等待条件。
- Done right　核对 91 个前端文件后，Linux 临时副本全量 93 项用时 19.53 秒，运行器用例 3.059 秒。两轮的代码和并发数也有变化，这组结果只说明组合措施的效果。
- Seen 0×（S05.4 单票记录 · 2026-12-15，待 S05 整体复盘）

## 已升级到 code-standards

<!-- - **<规则>**（spec <a>、<b>、<c>）→ docs/code-standards.md -->
