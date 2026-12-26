# 会话管理容器

供 Linux 测试集群使用。先完成[运行环境准备](../README.md)，核对独立会话命名空间、资源配额、受限 Pod 安全标准、唯一网络策略、不可变规则、模型代理与证书。不要在混用其他工作负载或含有应用 Secret 的命名空间部署。管理容器按当前版本的 pi 清单核验创建请求，集群侧仍需独立的准入与隔离措施。

1. 在授权构建机使用当前 API 的摘要作为 Dockerfile 的 API_IMAGE 参数。构建上下文只放 Dockerfile 和已核对架构、版本和 SHA-256 的静态 kubectl。推送到测试仓库并记录管理镜像摘要。
2. 在仓库根目录渲染，先审阅资源和 API 的战略合并补丁。渲染文件含内部镜像地址，保存在受限目录。

```bash
umask 077
python3 deploy/runner/manager/render.py "$APP_NAMESPACE" "$SESSION_NAMESPACE" \
  "$MANAGER_IMAGE_DIGEST" "$RUNNER_IMAGE_DIGEST" > "$PLAN"
```

若还要放行已审批的运行器，将附加镜像作为第五个参数传入，例如：

```bash
python3 deploy/runner/manager/render.py "$APP_NAMESPACE" "$SESSION_NAMESPACE" \
  "$MANAGER_IMAGE_DIGEST" "$RUNNER_IMAGE_DIGEST" \
  "$CLAUDE_IMAGE_DIGEST,$CODEX_IMAGE_DIGEST" > "$PLAN"
```

`RUNNER_IMAGE` 必须保留默认镜像。第五个参数和管理容器的 `ADDITIONAL_RUNNER_IMAGES` 都接受逗号分隔的引用或 JSON 字符串数组。渲染器去掉空项、重复项和默认镜像，并将结果始终以 JSON 数组写入管理容器（无附加镜像时为 `[]`，因此恢复单镜像部署应用同一补丁即可通过战略合并自动清空历史附加镜像）。每个引用须包含合法仓库名（允许 registry 端口，禁止末段带 tag 或为空）和 `@sha256:` 后的 64 位小写十六进制摘要。任一无效项都会阻止创建。主容器和 `inputs` 必须使用同一条获准引用，其他 Pod 字段仍按当前版本完整核验。

此参数仅设置管理容器白名单。多运行器部署还须在补丁的 `SEMANTICA_CHAT_SANDBOX` 中保留经审批的 `runner_images` 完整配置（含包名、版本和协议），逐项核对镜像。预检将两处附加镜像合并记入 `previous_additional_runner_images`，多运行器或存在间接 `envFrom` 时标记 `manual` 人工核对。恢复单镜像并应用补丁后，仍需核对最终 Deployment 和新副本的实际环境变量。

3. 确认 API 的 UID 和 fsGroup 都是 10001，原服务账号无额外依赖。管理容器使用 API 同版本的后端包。逐项按资源自己的命名空间对 resources 执行服务端 dry run，再创建。对应用命名空间的 semantica-api 使用 patch 字段执行战略合并，保留 API、代理及其他配置。不要将授权绑定到通用应用身份。若现有发布流程重置服务账号，需在发布中重用补丁，按新版本重新生成管理镜像和配置。
4. 等待就绪后核对 API 无集群凭据、管理容器只能在会话命名空间执行所列操作、会话无法读取应用密钥。用合成附件验证创建、只读挂载、执行及回收。仅当运行器和个人模型通过正式验证后才允许问数。不得修改注册表绕过验证。
5. 回滚时先停止新会话并等待运行结束，撤销本次补丁，恢复原 API 服务账号和镜像配置。确认新副本就绪并回收本次会话 Pod 后，删除本次独占的 RoleBinding、Role、服务账号和版本化 ConfigMap。保留结果卷。

API 内仅将客户端挂载至 kubectl 路径。客户端用 Unix 套接字传递请求及标准输入输出文件描述符。服务端只接受固定的命名空间、Pod 规格及 RPC 命令。管理容器单独挂载短期服务账号令牌。此方案不提供网络隔离，也不用于加载其他版本的运行器。
