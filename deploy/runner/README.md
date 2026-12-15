# #51、#53 问答运行时与本轮文件

本地开发默认关闭。使用仓库根目录作构建上下文，由授权构建节点按 S14 构建 `deploy/runner/Dockerfile`。在 S13 验证 pi 0.52.3 的启动和 RPC 握手，激活本次镜像摘要。构建会从 npm 安装固定版本的 pi，验收以实际构建摘要为准。

会话管理进程配置 `SEMANTICA_CHAT_SANDBOX` 为 JSON 对象。四项必填，以下仅为格式示例。

```json
{
  "context": "<隔离集群上下文>",
  "namespace": "<会话命名空间>",
  "app_namespace": "<应用命名空间>",
  "image": "<仓库地址>/runner@sha256:<64位小写十六进制摘要>"
}
```

## 部署前准备

- 管理进程需要提供 kubectl 和受限的 kubeconfig，基础应用镜像没有附带 kubectl。仅授权会话命名空间的 Pod 创建、查询、列举、监视、删除和 pods/exec，以及 NetworkPolicy 列表读取。使用专用身份、ResourceQuota 和集群准入规则，限制镜像、卷、服务账号和 Pod 安全配置，禁止额外注入容器。不要把集群授权挂入 runner。
- 使用独立会话命名空间，预置不可变 ConfigMap `semantica-agent-rules`。键 `AGENTS.md` 取本次提交的 `init/Agents.md`，键 `ca.crt` 存放模型代理的公开 CA 证书。确保命名空间内没有应用凭据。部署前核对规则版本。
- 在应用命名空间提供 `semantica-model-proxy` Service，目标 Pod 标签 `app=semantica-model-proxy`，服务端口和目标端口均为 TCP 443。证书覆盖 `semantica-model-proxy.<应用命名空间>.svc`。仅转发 POST `/internal/chat/projects/{project_id}/runs/{run_id}/model/v1/chat/completions` 到网关同路径。保留 Authorization 和流式响应，禁用缓存、缓冲及请求体和授权头日志。
- 会话命名空间只预置一条 NetworkPolicy。用后端环境运行以下命令渲染后，按发布流程审阅并安装到会话命名空间。策略允许访问上述模型代理及 kube-system 中标签为 k8s-app=kube-dns 的 DNS 服务。先验证集群 CNI 确实执行策略，检查 DNS 与代理证书，再开放问答。

```bash
python -c 'import json,sys; from semantica_agent.modules.chat.sandbox import network_policy; print(json.dumps(network_policy(sys.argv[1])))' '<应用命名空间>'
```

## 生命周期与复验

每轮使用独立 Pod，名字为 `pi-` 加 run_id 的 SHA-256 前 48 位。网关在 Pod Ready 后调用 search_knowledge，检索成功才通过 exec 标准输入发送本轮问题、证据和短期模型授权。MCP 短授权留在网关。pi 禁用本地工具和扩展，按 [RPC](https://github.com/badlogic/pi-mono/blob/v0.52.3/packages/coding-agent/docs/rpc.md) 发送提示，使用[自定义模型](https://github.com/badlogic/pi-mono/blob/v0.52.3/packages/coding-agent/docs/models.md)连接代理。候选 SQL 经独立帧提交服务端校验。

结束、失败和停止会请求删除 Pod，最长运行 600 秒。创建超时时按本次创建标记核对归属。网关每分钟清理创建超过 12 分钟、名称和标记均符合本适配器约束的残留 Pod。网关持续离线时由集群运维按运行编号核对终态并回收。Pod 限时只负责终止执行。重建后的历史从服务端读取。已执行结果文件的重新挂载待集群联验。

按 S10-A4 验证双用户并行、跨会话文件不可读、越权出站失败、撤权和取消后代理拒绝、Pod 销毁及临时卷回收。核对实际 pi 消息体、中文流、工具轨迹和引用。当前离线测试仅使用本地进程替身，无真实集群验收结论。


## 本轮文件投递

带附件或个人技能时，Pod 增加使用同一镜像的 `inputs` 容器。集群准入规则需允许该容器以 UID 10003、GID 10002 运行，不挂载系统配置和 pi 的可写工作区。资源配额额外计入 250m CPU、128 MiB 内存、16 MiB 临时存储上限。两个各限 8 MiB 的内存 emptyDir 挂到以下位置。

- `/workspace/attachments/<attachment_id>/<filename>` 存放按本轮授权读取的文本和 PNG。
- `/workspace/skills/personal/<skill_id>/` 存放所选版本的 SKILL.md 与包内 UTF-8 文件。技能按编号隔离，同名技能不能互相覆盖。

网关验证轮次、本人权限与快照摘要后，通过 exec 标准输入投递内容。写入容器只创建新文件，权限为 0440。pi 容器只读挂载，重读文件并核对完整摘要后才启动 RPC。pi 禁用本地工具、扩展和自动技能发现。所选文件会随本轮问题发送给本人绑定的模型，技能作为文本偏好，上传脚本没有执行入口。PNG 使用 [pi 0.52.3 的 images 字段](https://github.com/badlogic/pi-mono/blob/v0.52.3/packages/coding-agent/docs/rpc.md)，保留原图以便代理核对摘要。Pod 回收时销毁两个卷，下一轮不复用。

按 S03-A3、S10-A4 和 L07 在隔离集群复验。两人启用同名不同版本技能，确认每个 Pod 只见本人内容，pi 侧无法写入，上传脚本无副作用。更换不支持图片的模型后，确认请求被拒绝且草稿仍在。检查取消和删除后卷已释放、代理拒绝旧授权，下一轮不带前轮文件。核对 Pod 描述、exec 参数和日志不含内容与凭据。联验时不保存真实文件或授权值。

## #57 多运行器与回退

S14 按构建参数 `RUNNER_KIND` 分别产出 pi、claude、codex 三个独立镜像。构建使用固定 npm 包，禁用安装脚本。每个镜像仅含一个命令入口。Claude Code 1.0.24 的包有安全公告，进入批准清单前须复核漏洞、依赖和隔离效果。自定义包由受控构建节点审阅后在对应家族的构建分支固定包和版本，并把兼容入口链接到同一固定文件名。运行器管理接口只接收元数据，禁止将其直接传给构建命令。运行时不安装包。

保留原 image 指向 pi 0.52.3。将额外批准的构建逐项加入同一 JSON 的 runner_images，所有 API 副本使用相同清单。例如下面是一项配置，需替换摘要。

```json
{
  "agent_id": "codex",
  "npm_package": "@openai/codex",
  "pinned_version": "0.19.0",
  "protocol_family": "openai_codex",
  "image": "registry.invalid/runner@sha256:<64位小写十六进制摘要>"
}
```

每项摘要唯一，升级时保留旧项。验证服务须确认指定摘要对应的包、版本与协议，实测启动、握手和能力后返回 startup_ok、handshake_ok 和 protocol_capabilities 下的 streaming、mcp_http、tool_cancel，五项均为布尔真才能激活。失败保留旧版，回退时重新验证旧版与原摘要。禁用后禁止新建和下一轮。0041 迁移允许旧 pi 轮次继续核验，新轮次将构建信息写入短授权范围，建 Pod 和传递证据前重验。会话命名空间标签和容器名沿用 pi 以沿用原隔离策略。

Claude Code 和 Codex 仅接收本轮回环标记。桥接层使用独立临时 HOME、单次回调和固定协议，将网关检索结果、附件、用户问题直接提交给受限的个人模型代理。丢弃 CLI 本地工具声明，尤其是 Codex 0.19.0 自动声明的 shell。增量文本仅取自受控代理。CLI 正常退出且最终消息与代理全文一致后才能结束轮次和释放候选 SQL。兼容 pi_rpc 的自定义包和内置 pi 同样持有本轮模型短授权，只能批准经审查的包。取消时删除整个 Pod。工具调用由网关完成，禁止向 CLI 注入 MCP 授权或真实模型密钥。

S13-A4 / L10 仍须在授权隔离集群逐个复验镜像与探针、对话及 MCP 首调、取消后进程和 Pod 消失、坏版本升级、回退、禁用与 API 重启后审计留存。只记录脱敏请求号、摘要和结果。
