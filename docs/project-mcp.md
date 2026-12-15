# 从本地 CLI 核对项目证据

在个人工作空间为目标项目签发本人 SA，选择仅知识检索权限。复制一次性密钥到客户端的凭据保管功能。使用工作空间提供的接入模板替换站点和项目标识，按客户端说明注入密钥。请勿把密钥写入项目仓库、命令历史或工单。

| 客户端设置 | 值 |
| --- | --- |
| 服务地址 | `https://<工作台域名>/mcp/<project_id>` |
| 传输 | Streamable HTTP，POST 返回 JSON，服务端不主动发事件 |
| 每次请求的认证头 | `Authorization: Bearer <本人项目 SA>` |
| POST 内容协商 | `Content-Type: application/json` 与 `Accept: application/json, text/event-stream` |

## 一次会话

1. 通过 POST 发送下文的 `initialize`。保存响应头 `Mcp-Session-Id`。自下一次请求起发送该头及 `MCP-Protocol-Version`，版本值取返回的 `result.protocolVersion`。支持 [2025-11-25 会话协议](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 及 2025-06-18、2025-03-26。CLI 入口拒绝携带浏览器 Origin 的请求。单次 POST 最多 64 KiB。
2. 发送初始化通知，成功返回 202。通过 `tools/list` 核对工具列表。以下各行均为独立请求。将示例中的文档路径和锚点替换成此次搜索返回的同一项 `file_path` 和 `anchor`。
3. 用 `tools/call` 调用 `search_knowledge`。第一次成功检索固定发布和存储后端。A 区用已发布的真实路径与版本化章节标识回读，行号从 1 开始且包含首尾。C 区传 `zone=C` 和命中的 `yaml_file`，整份文件须仍可见。空路径、根目录和未在本会话命中的文件不可读。没有可核实路径的旧发布需要重新构建。检索结果有数量上限，未命中不能证明知识缺失。A 在线召回关闭时只可按先前已授权的锚点复核。
4. 对同一地址发送 DELETE，成功返回 204。切换项目或发布需重新初始化。撤销 SA 或项目权限后，即使保留会话标识也无法继续访问。404 表示原会话不可用。GET 返回 405。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"local-reader","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_knowledge","arguments":{"query":"有效订单","top_k":8}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read_knowledge_doc","arguments":{"zone":"A","path":"quick_base/orders.md","anchor":"<搜索返回的锚点>"}}}
```

## 工具范围与部署

十项工具沿用[契约 §3](../init/Semantica%20Api%20And%20Mcp%20Contracts.md)。#48 开放检索与原文阅读，历史工单尚未接通。其他工具返回 `TOOL_UNAVAILABLE`，纯知识项目的五项物理工具返回 `PROJECT_NO_WAREHOUSE_ZONE`。会话工具错误在 `result.isError` 及其文本中说明。来源不可用时应检查授权、发布保留与快照完整性。

先应用 0033 迁移，再按[权限脚本](../deploy/postgres/search-grants.sql)配置 PostgreSQL 运行和维护角色。会话表只保存会话标识摘要、主体与项目、协商版本、发布和已返回引用，不保存密钥与文档正文。维护任务在回收前检查活跃 SA 的会话。关闭会话会删除相应记录。
