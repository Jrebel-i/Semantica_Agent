# 旧系统接入手册

## 参考范围

先从[当前工程约束](../AGENTS.md)、[架构设计](../init/Semantica%20System%20Architecture.md)和[接口契约](../init/Semantica%20Api%20And%20Mcp%20Contracts.md)确定本次要实现的行为。正式契约迁入 `docs/` 后以新版正式契约为准。以下对照表用于选择旧代码的参考范围。设计变更后，应重新核对相应条目。

| 场景 | 可以参考 | 新版实现时要避免 |
| --- | --- | --- |
| AI Gov 与 DTB | 请求头、报文层级、查询标识、轮询及下载错误样例 | 用项目 Pull Key 读取业务行，个人密钥缺失时用后台凭据代查，或把旧默认地址当作当前环境配置 |
| 任务与血缘 | 导出文件格式、任务类型、变量与临时视图解析、异常样例 | 直接运行任务脚本，按任务名合并不同来源，或将旧拉取器的维表行写入共享快照 |
| 问数与 MCP | 查询计划认领、结果归属、取消与重试场景 | 照搬旧工具签名，绕过项目路径绑定、三重 SQL 校验或用户确认 |
| Web 与钉钉 | 登录换签、流式分块、引用定位和切换项目的回归用例 | 继承旧会话、默认角色和授权规则，或把旧版实时会话分享当成固定快照 |
| 知识治理与评测 | 任务互斥、差异展示、提案去重和评测泄漏检查 | 改写 A/B 区，跳过 C 区人工审校与 Git 提交，或沿用共享图库的隔离方式 |
| K8s 发布 | SSH 分工、按提交打包、核对镜像与回滚步骤 | 直接运行旧发布脚本，复用旧应用的命名空间、存储卷或密钥 |

**落地时验证行为。** 先选一个旧样例验证需要保留的细节，再加一个能暴露新旧差异的反例。例如，任务解析能读出重复编码的 `task_conf`，同时元数据同步全程没有发起维表业务行查询。测试输入放在新项目内并脱敏，避免测试或运行时从同级旧仓库加载文件。

## 旧版源码入口

依据同级仓库 `Semantica_DataAgent` 提交 `299ae82`。下列路径相对旧仓库，Python 模块名相对 `backend/src/semantica_dataagent/`。内容来自源码、测试与部署清单的静态核对，环境地址是该版本的默认配置，未在内网验证。新版取舍见 [重构建议与实施顺序](refactor-plan.md)。

| 要查什么 | 先读 | 对照测试或手册 |
| --- | --- | --- |
| 使用哪个 DTB 入口 | `backend/pyproject.toml` 的 executors、pullers 与 task_parsers，`dtb_ai_gateway.py` | `backend/tests/test_dtb_ai_gateway.py`、`backend/tests/test_dtb_direct_request_guard.py` |
| 用户确认、执行、下载、取样 | `query_api.py` 的 `_create_plan`、`_execute`、`download`，`sample_api.py` | `backend/tests/test_dtb_executor.py`、`backend/tests/test_dtb_sample.py`、`backend/tests/test_sql_validation.py` |
| 快照与任务解析 | `dtb_snapshot.py`、`dtb_tasks.py`、`sql_tasks.py`、`dtb_ossie.py` | `backend/tests/test_dtb_tasks.py`、`backend/tests/test_column_lineage.py`、`backend/tests/test_dtb_ossie.py` |
| 钉钉登录与 SA | `auth_api.py`、`web/src/Login.tsx`、`web/src/App.tsx` | `backend/tests/test_dingtalk_and_mcp_sa.py` |
| SSH 发布与会话 Pod | `deploy/k8s/app/release.sh`、`k8s_sandbox.py` | `docs/infrastructure.md`、`docs/dev-acceptance.md`、`backend/tests/test_k8s_sandbox_spec.py` |

## 1. AI Gov 到 DTB 的查询协议

旧版执行器和拉取器都注册为 `dtb_ai_gateway`。个人设置的 `dtb-token` 名称沿用旧版，实际保存 AI Gov Dev Key。默认地址以 `DEFAULT_AI_GOV_DTB_URL` 与 `test_default_gateway_url_uses_corporate_domain` 为准。历史迁移 `0049_switch_dtb_to_ai_gateway.py` 写过另一个域名，迁移现有实例时核对实际配置，不要覆盖用户设置。

- 从受信任的部署配置读取 `DTB_BASE_URL`，网关路径为 `/api/v1/gateway/call/ai-dtb`。在线配置字段是 `base_url`，拉取配置是 `url`。新版建议统一成受信任的部署配置。
- 三步都使用请求头 `X-Agent-Key`，只允许非空、无空白的 ASCII Key。Web JWT、MCP SA、LiteLLM SK 和钉钉令牌均不发给 DTB。旧代码未证明新版项目 Service Pull Key 的开通方式和权限，接入前应以独立测试凭据核实。
- 仅允许下面三种请求。查询标识必须匹配 `[A-Za-z0-9_-]+`，将返回的标识与项目、调用人和执行编号关联，禁止把用户提供的任意路径拼入网关地址。

| 步骤 | 相对路径 | 读取与判定 |
| --- | --- | --- |
| 提交 | `POST /async-execute` | JSON 体包含 `env`、`dataSource`、`sql`、`defaultLimit`。默认环境编号 2，引擎为 `doris_ai` 或 `presto`。先读响应 `data`，若含 `status` 则校验为 200 并优先读下一层对象 `data`。取非空 `queryKey`，兼容 `queryId` |
| 轮询 | `GET /result/{key}` | `data.status` 转字符串后必须为 `200`。查看 `data.data.errorMessage`，非空即失败。否则 `data.data.progress >= 1.0` 表示完成。读取内部 `columns`、`data` 及可选的 `totalCount` |
| 下载 | `GET /download/{key}?format=csv` | 旧实现也使用 `json`、`xlsx`。确认存在 `Content-Disposition` 和非空附件，排除错误 JSON。只有 HTTP 200 不足以判定成功 |

旧测试 `test_gateway_executor_protocol_headers_envelopes_and_download` 的报文节选如下。此例只说明协议，业务 SQL 还需走校验和用户确认。

```json
{"env":2,"dataSource":"presto","sql":"SELECT 42","defaultLimit":500}
```

```json
{"data":{"queryKey":"gw-q1"}}
```

```json
{"data":{"status":"200","data":{"progress":1,"columns":[{"name":"c","type":"bigint"}],"data":[[42]]}}}
```

**容易遗漏的行为**

- Gov 执行器将 HTTP 或业务状态 401、403、503 归为认证或托管授权错误，含 HTTP 200 包裹的失败。不套用旧直连接口 `dtb_auth.py` 的 415 规则。只记录阶段、类别、执行编号和耗时等必要字段。
- 旧在线执行器默认每 2 秒轮询，调用方另设超时。新版应设置整次操作的截止时间，区分提交结果未知与已取得标识的可恢复轮询。旧版仅在 Doris 轮询报 `table_or_catalog` 时尝试一次 Presto，下载使用最终的标识。新版首期建议固定用户确认的引擎，避免隐式改变 SQL 语义。
- 旧版 `query_api.py` 将执行上限同时放到外层 SQL 和 `defaultLimit`，预览另行截取。旧下载函数读取 `response.content`，无法据此推断支持流式 Parquet。将附件行数、可用的总数与上限一起核对，命中上限又无法判明完整性时标明不确定。预览行数不能代替总数。
- 旧版 `sample_api.py` 按最新分区构造取样，限制 1 至 20 行并记审计。新版同样只能使用个人 Dev Key。个人密钥与项目拉取密钥分别由服务端按用途解析，均不下发沙箱。

## 2. 从 DTB 任务生成 B 区证据

旧流程为 `DtbAiGatewayPuller.pull` → `DtbPluginPuller.pull` → `DtbAiGatewayFetcher.fetch` → `DtbSnapshotReader` 与 `convert_dtb_to_ossie`。旧输出含 Ossie 模型、任务和维度值，不能直接视作新版要求的每表三件套。

### 拉取时保留的规则

1. `dtb_ai_gateway.py` 的 `TASK_SQL` 从 `mysql.data_tool_box_emr.task_version` 排除 `status=1` 和类型 4，按任务 ID 分组、修改时间倒序取 `rank()=1`，随后筛 `status=2` 并关联 `project`。先筛 2 再排名会改变含义。相同修改时间可能并列，应记录版本 ID 并报告冲突。类型 1、2、3 分别是 shell、merge onself、spark sql。下载为 `任务信息.json`。
2. `TABLE_SQL` 从同库 `metadata_table` 取 HIVE 且在用的表，按 `table_id` 左连 `metadata_column`，下载为 `表信息.xlsx`。旧 SQL 的来源范围并不等于新版项目授权范围。同步前显式限定已映射的项目、catalog 和库表范围，拉取后再次校验，无法归属的记录不发布。
3. 旧元数据调用以 `row_limit=0` 换用 `metadata_row_limit`，后者默认 0。实际完整性要用测试网关核实。旧 `max_tables` 会限定到选中的维表并影响任务筛选，不能用来代表全库。不要原样调用旧 `fetch`，它还会查分区统计与 `hive.dimensions` 业务行。
4. 新版可从两个导出文件开始离线转换。保留源批次、文件摘要、任务 ID 和版本 ID，清点异常后才发布。不要执行任务脚本或向数仓提交其中的写入 SQL。

### 解析时保留的规则

| 产物 | 解析办法 | 需要防止的误判 |
| --- | --- | --- |
| B1 `*.ossie.yaml` | Excel 按表头取 `database_name`、`table_name`、`column_name`，每行一个字段。优先 `column_comment`，再取 `column_business_comment`。旧分区标记为 `seq_no >= 10001` | 缺失或非法序号不能证明非分区。按来源补全 catalog，避免不同 catalog 的同名表合并 |
| B2 `lineage.json` | 声明依赖由 `upstream_tasks` 拆出的 ID 关联产出表。优先 Excel 的 `output_task_id`，其次任务的 `output_table_name`。SQL 推导的表依赖和字段映射另记来源、任务版本与解析状态 | 表级成功不能代表字段级成功。解析失败、缺 schema、自依赖和声明冲突分别保留。上游依赖不能直接用作 JOIN 外键 |
| B3 `etl_task.sql` | JSON 用 UTF-8 BOM 兼容解码。按 `columns[].name` 映射 `data` 中的位置数组，至少检查 `task_name` 与 `task_src`。保留多任务多语句顺序及对应来源，输出经脱敏的 SQL 片段 | 原脚本可能含敏感参数。解析占位符替换值不能当真实业务常量。旧查询未显式选择 Cron 字段，无法证明调度时间时留空 |

- **Spark SQL** 先把 `spark sql`、`spark_sql` 归一为 `spark`。按方言解析多语句，结合 B1 解析字段。参考 `SQLTaskParser` 与 `extract_task_sql_statements`。
- **Shell** 静态处理续行、赋值、变量递归和临时视图的 `dbtable` 映射。轻量提取函数只收集 Livy 的 `submit_sql_and_wait` 和 `beeline -e`，分别按 Spark 和 Hive 处理。完整 `DtbTaskParser._shell` 还识别 MySQL 的 `-e` 和 heredoc。新版应共享一份语句提取结果，避免 B2 能看到的语句在 B3 丢失。
- **Merge onself** 将 `task_conf` 最多解码四层，兼容重复 JSON 编码。优先读 `params.table`，其次顶层 `table`。它描述同表读写，缺少列结构时不能声称完成字段映射，也不能生成虚构 SQL。
- **身份与缺失值** 旧快照会按名称关联部分任务，新版建议以来源、项目、任务 ID 和版本定位。短行、未知类型、缺 ID、未解变量与坏配置要有诊断，不能将未解析解释为没有上游。

离线样本见 `backend/tests/fixtures/dtb_source/README.md`。本次直接读取两个合成快照。较新批次 `20260202T000000Z-bbbb` 有 10 条任务，14 列中有一行仅 11 项，包含 5 个 shell、2 个 Spark SQL、2 个 merge onself、1 个 Python。Excel 有 16 行字段数据，2 行序号达到分区阈值。较早批次仅 1 条任务和 1 行字段。适合做格式回归，真实联调仍需脱敏导出与原始网关响应。

## 3. 钉钉登录与平台准入

旧版是钉钉网页登录。以下路径与字段描述该版本代码，不能据此认定已接入群机器人。配置来自 `deploy/k8s/app/application.yaml` 的 `dataagent-dingtalk` Secret，分别映射 `DINGTALK_CLIENT_ID`、`DINGTALK_CLIENT_SECRET`、`DINGTALK_REDIRECT_URI` 和 `DINGTALK_ALLOWED_CORP_IDS`。按 [ADR 0001](adr/0001-modular-monolith.md) 沿用原钉钉应用，为新环境单独登记回调，回归验证新旧环境登录。

1. `web/src/Login.tsx` 请求 `GET /api/v1/auth/dingtalk/start`。后端生成随机 state，旧有效期为 600 秒。用 `redirect_uri`、`response_type=code`、`client_id`、`scope=openid corpid`、`prompt=consent`、`state` 组装 `https://login.dingtalk.com/oauth2/auth` 跳转地址。
2. `web/src/App.tsx` 在浏览器路由 `/login/callback` 读取 `authCode` 或 `code` 以及 `state`，提交 `{auth_code, state}` 到 `POST /api/v1/auth/dingtalk/callback`。浏览器回调和后端换签是两个地址。新版服务端应将 state 与发起登录的浏览器绑定，校验有效期并原子消费。
3. `auth_api.py` 的 `_exchange_dingtalk_access_token` 向 `https://api.dingtalk.com/v1.0/oauth2/userAccessToken` POST `clientId`、`clientSecret`、`code`、`grantType=authorization_code`。取 `accessToken` 后由 `_fetch_dingtalk_profile` 用 `x-acs-dingtalk-access-token` 请求同域 `GET /v1.0/contact/users/me`。
4. 旧版按 `unionId` 查人，另存 `openId` 和 `corpId`。配置企业允许列表时，缺失或不匹配的企业都拒绝。新版按准入状态和项目成员关系授权，未批准的用户只返回待准入状态。不要继承旧版可配置的默认角色或直接照搬旧 Cookie 会话，新契约采用 Web JWT 与项目 SA。

新版契约 §2.1 已列 callback，缺少发起登录与生成 state 的约定。建议补充 start 或等价流程。联调覆盖授权码缺失、state 超时与重放、跨企业、首次待准入、授权后登录和撤权后 SA 失效。

## 4. SSH 构建与 K8s 测试发布

旧脚本将构建机和部署机分开。构建机、部署机与镜像仓库地址由仓库外的本地配置提供。示例仅作只读预检，需要已授权的 SSH 身份和对应网络。不要将 SSH 私钥、kubeconfig 或业务密钥复制到仓库。

```bash
: "${BUILD_HOST:?}" "${DEPLOY_HOST:?}"
ssh -o BatchMode=yes -o ConnectTimeout=5 "$BUILD_HOST" 'sudo -n docker version'
ssh -o BatchMode=yes -o ConnectTimeout=5 "$DEPLOY_HOST" 'kubectl config current-context'
```

| 步骤 | 旧脚本的实际行为 | 新项目测试时的处理 |
| --- | --- | --- |
| 打包 | 本地 `git archive` 导出 HEAD，标签默认取提交短 SHA。未提交代码不进镜像 | 先记录目标提交、当前部署摘要与数据库版本。在独立测试目录构建，清单和镜像都来自同一提交 |
| 构建 | 经 SCP 把归档传到构建机 `~/sda-release/`，SSH 解压，再用 `deploy/k8s/app/Dockerfile` 构建并推送到 `${IMAGE_REGISTRY}/${APP_IMAGE}`。runner 由 `deploy/agent-runner/Dockerfile` 单独构建 | 首次上传前先创建专用远程目录。旧仓库是内网 HTTP registry，需核实目标环境。使用独立镜像名，构建和推送失败都应阻断发布。核对 registry 摘要 |
| 部署 | 本地替换 `application.yaml` 镜像行，连同 `kustomization.yaml`、`network-policy.yaml`、`rbac.yaml`、`session-namespace.yaml` 传至部署机 `~/sda-deploy/`，执行 `kubectl apply -k` | 在临时目录渲染完整测试清单。核对应用和会话命名空间、ServiceAccount、RoleBinding、PVC、Secret、镜像、NodePort、网络策略和测试数据库。先看差异，再发布 |
| 验收 | 等待 `rollout status` 最多 600 秒，查看 Pod、迁移日志、`/healthz` 与首页状态码 | 检查实际 imageID、前端 bundle 哈希、迁移版本和 HTTP 200，再做登录、跨项目拒绝、已确认取数与下载。失败回退上一镜像，跨不兼容迁移时按已演练的备份恢复方案处理 |

**不能直接把旧脚本当成新版测试发布器。** 默认命名空间、Deployment 和 NodePort 都指向旧应用。只改 `NAMESPACE` 或 `NODE_PORT` 不会重写清单。旧脚本还会清理远端旧目录，`--no-deploy` 仍会推镜像。旧健康检查只打印状态码。新项目尚无可发布的 Dockerfile 或清单。

以下命令供**已有独立测试部署**核验，变量需指向测试环境。旧脚本会修改集群，本手册不调用它。

```bash
: "${DEPLOY_HOST:?}" "${TEST_NAMESPACE:?}" "${TEST_DEPLOYMENT:?}" "${TEST_URL:?}"
ssh "$DEPLOY_HOST" "kubectl -n '$TEST_NAMESPACE' rollout status deployment/'$TEST_DEPLOYMENT' --timeout=600s"
ssh "$DEPLOY_HOST" "kubectl -n '$TEST_NAMESPACE' get pods -o custom-columns=NAME:.metadata.name,IMAGE:.status.containerStatuses[*].imageID"
curl --fail --silent --show-error --max-time 10 "${TEST_URL%/}/healthz"
```

会话 Pod 的 `/workspace` 在旧版 `k8s_sandbox.py` 中使用 `emptyDir`，每轮传入与回收工作文件。复用时重点检查会话归属、Pod 重建和文件完整性。新集群能否满足项目库隔离还要单独核对，旧版 `deploy/k8s/dev.yaml` 使用 `neo4j:5.26-community` 与 `milvusdb/milvus:v2.5.27`。
