# S13 运行器升级与审计恢复（#13）

2026-12-16，隔离测试环境，应用 f8fa195，数据库 0058_synthesis_tasks。仅验证候选 pi 及注册表与运行时的衔接。测试模型及验证服务使用回环替身。未向测试站注册虚构的验证结果。

## S13-A1 至 A3

[前序记录](70-readiness.md)的 45 项后端和 19 项管理组件覆盖权限、模型探测、审计故障和观测中断。[权限矩阵](2-access.md)记录成员及降权后访问管理接口的结果。f8fa195 定向复验 test_chat_sandbox、test_agent_runners_and_probes、test_operations_audit_pg 共 49 项通过。另在测试站以不存在的合成账号发起登录，滚动更新 API 和 worker 前后均读到 req_89e0a6e3c1fb 对应的失败审计 aud_5191c73d7573。

## S13-A4

应用镜像 sha256:39915bba87d817a568b2dc666bf8265406f79ace59a65f1ebd596b87c4ee9057，pi 0.52.3 目标镜像 sha256:dca4a40afba773a103098df4a2eccbf89a38cf15d6b747935d2e1d1c96f839bd。

1. 新会话 Pod 运行实际 pi。首次未提供模型配置，进程以 No models available 退出。配合合成模型标识后，两次 get_state 成功，中间的未知命令返回失败。另以回环模型验证真实运行器发送并接收分块响应。
2. 在隔离库 sem13_probe 运行 Uvicorn 和 HTTP 验证替身。sem13-probe-2g97d 的替身报告启动和握手成功但缺三项能力，候选不可选，req_756c06e45bfe、aud_d96a4da583fa。保留该结果。下一 Pod sem13-probe-verify-vkxfg 通过正式管理 API 复验，替身返回完整能力，注册表版本 4，req_3bdbe76339c1、aud_226c9902ea50。再模拟 0.53.0 握手失败，req_d6e8685a58d7、aud_dda6eaf35403。版本计数到 6，仍可选 0.52.3，摘要未变。坏候选从未生效。
3. 另起 API Pod sem13-probe-read-s6m6b，读取同一库。当前版本、摘要及可选状态不变。管理台账回读历史初始化记录 aud_dc6f43560067。三条运行器事件属于 other，在库内按请求号逐条核对，未计作台账的 iam 或 query 事件。复验之间仅重设隔离库合成管理员口令并注销测试登录。
4. 用回读的摘要核对候选镜像，调用 PodSandbox.stream 创建本轮会话，Pod UID 010cab60-2e6c-458a-82ae-2aab075ae54d。实际 imageID 匹配。网关测试驱动通过受限身份调用集群，注入合成准入、证据与本轮授权，模型地址改为 Pod 内回环。真实 pi 与中继返回“有效订单”“必须已出票。”及 completed，模型收到一次请求。结束后 Pod、PVC、Role、RoleBinding 均为 0，临时身份不可创建 Pod 或执行命令。

本次验证了失败候选不替换旧版、重启后读回、新会话镜像和流式转发。MCP 与取消能力由验证替身声明，未实测外部模型、常驻模型代理或多种运行器全链路。未在共享测试站开放在线会话。完整 L10 归入 #70。
