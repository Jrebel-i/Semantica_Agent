# C 区结构化资产设计

[ADR 0002](../../docs/adr/0002-pg-hybrid-retrieval.md) 的 S06.5 扩展沿用原三层模板版本。原样例保留，独立的[角色模板](templates/roles/)演示新字段。关联质量报告的授权、核验和撤销见[关联质量证明](../../docs/join-proofs.md)。

本目录是 [S06](../../docs/specs/06-semantics.md) 的设计样例。以[讨论稿](../semantica_ontology_semantic_spec_and_optimization.md)为输入，以 [ADR 0001](../../docs/adr/0001-modular-monolith.md) 的隔离、审批及凭据边界为前提。样例引用原型 B1，`example:` 是演示锚点。没有真实审批、数仓验证或发布效力。

| 资产 | 负责的事实 | 不应出现的内容 |
| --- | --- | --- |
| [本体 v3](ontology/air.yaml) | 概念、标识、同义词、关系句和适用边界 | 库表列、过滤 SQL、聚合公式 |
| [Mapping v1](mappings/air.mapping.yaml) | 逻辑数据集与字段到 B1 的绑定、粒度、维值条件和定向关联 | 指标聚合、样本值、作者自行声明的验证结论 |
| [语义 v2](semantic/air.yaml) | 原子和派生指标、必选过滤、口径变体、可用维度 | 物理表名、临时推测的关联路径 |
| 可选的 [scenario v1](../../docs/business-scenarios.md) | `scenarios/` 下按稳定键引用同项目可见文档、概念和指标，约束组内唯一与概览范围 | 业务定义、物理映射和计算规则 |
| [三层及场景清单共用的 JSON Schema](templates/assets.schema.yaml) | 按 `layer` 和 `template_version` 分支校验，递归拒绝未声明字段 | 审批决定、运行态证明 |

采用现有 `ontology/`、`semantic/`、`overrides/`、`templates/` 并新增 `mappings/*.mapping.yaml`。文件可以按域分目录。Mapping 是 S06 内一种资产，沿用 S11 审校、S07 发布和现有 10 个 MCP 工具。B1 记录源结构和候选关系，B2 表达加工血缘，B3 保存脱敏 ETL SQL。个人取样不得进入共享快照。

关于一篇场景说明与多个 QBI 指标的组织方式，见[业务场景关联设计（机票 ADP 示例）](../../docs/business-scenarios.md)。场景清单只参与引用校验和影响分析。

## 业务规则、筛选和分组

[本体模板](templates/roles/ontology/air.yaml)将中转机场认定写入 `rules`。每条规则使用稳定的 `rule:<domain>__<name>`、名称、说明和概念引用。可另填范围、例外及带引号的起止日期（YYYY-MM-DD）。纯知识项目可单独维护本体。业务规则只供解释，来源、证据和审批依据由 S11 保存。

[映射模板](templates/roles/mappings/air.mapping.yaml)为机场设置 `departure` 和 `arrival` 两个角色。`role_alias` 缺省为 `default`。安卓切片用 `segment:air__android` 引用销售数据集，`filter_predicate` 只比较该数据集声明的逻辑字段。旧绑定上的同名谓词继续有效。

[指标模板](templates/roles/semantic/air.yaml)按到达机场汇总销售额。`supported_dimensions` 只列可分组概念，多角色时须在 `dimension_roles` 中按概念稳定键选择角色。派生指标须与各依赖的角色选择一致。`unit` 为展示单位，必选日期仍放在 `required_filters`。选择分组不会自动追加安卓筛选。

## 覆盖与废弃

1. 在已提交的实体详情复制 `definition_sha256`。它是原条目的 UTF-8 JSON 摘要，按键名排序，非 ASCII 字符不转义，分隔符为逗号和冒号且无额外空格。
2. 在 `overrides/` 下用相同模板写入完整替代条目，保留原 `ref`，并声明 `overrides.target_ref` 等于该键、`overrides.base_sha256` 等于原条目摘要。可覆盖概念、规则、指标、绑定、切片和关联。映射文件本身使用独立的 Mapping 键。原条目变动后重新核对基准。每个键只允许一次覆盖。
3. 用 `deprecated.reason` 记录废弃原因，可填 `deprecated.replacement_ref` 指向仍有效的同类定义。先消除有效条目及场景对废弃项的引用，必要时同批调整。原文件及审批历史保留，发布编译排除已废弃定义。
4. 在工作台核对有效定义的来源路径、差异和影响后送审。S11 批准并由 S06 提交 Git 后，S07 才会构建该版本。Ossie 报告逐项列出无法无损导出的规则、切片、角色、单位及其他约束。

## 一次问数怎样用三层

“按出票承运人统计上月安卓端净销售额”先定位签发方与安卓端概念，选 `metric:air__net_sales_amt`。在同次发布中解析 `sales` 的两个绑定，保留安卓谓词和必选日期，再把 `net_amount` 解析为 `net_sales_amt`。该问题只读一张表。若只说“承运人”，先澄清出票或主飞。另一数据集的同名概念不能替换当前绑定。

终端维表演示另一条路径。`tickets.terminal_id` 与 `terminals.terminal_id` 相等且 `day_num` 对齐，右侧在该快照粒度必须唯一。销售汇总表没有 `terminal_id`，严禁从 ETL 血缘复制这条路径。按 `os_type` 关联多个终端可能使金额翻倍。

## 校验和编译顺序

1. **结构**　每文件一个 YAML 文档，拒绝重复键和未知版本，再按 Schema 校验。`ref` 是项目内稳定键，`__` 后的标识作短名，文件移动不改引用。`ai_context` 仅供召回与描述，不能替代可执行约束。来源是迁移或蒸馏时核实原始证据是否可定位。所有修改均经人工审批，双模型一致只产生候选。
2. **引用**　合并已审批的完整条目覆盖后检查唯一性。关系指向已定义概念，`identify_by` 按序列出指向值类型的标识关系。数据集名在一次有效发布内唯一。字段、粒度键、分区和列类型逐项对照固定 B1。每个数据集、概念和角色组合最多一个绑定，实体的 `composite_keys` 与标识关系按序一一对应。值类型可用字段及可选谓词。多个仓库通过不同数据集名绑定同一概念，禁止按名称猜测默认仓库。
3. **表达式**　仅解析当前数据集的逻辑字段。条件为布尔表达式，参数有类型，禁止子查询、注释拼接、跨集引用和未批准函数。变量由查询计划绑定。代码与标识字段默认不聚合。优先使用主表达式，方言覆写须同口径、同过滤、同空值语义，每方言最多一条。多变体未指定先澄清。金额、比例的单位和精度须明确，百分数不得二次乘百。
4. **派生**　`AGG(dataset.short_name)` 只指向唯一原子指标，解析出的引用集合须与 `depends_on_metrics` 完全相同。拒绝重名歧义、环、嵌套派生和裸列。派生可选维度限于依赖的交集，禁用维度优先，白黑名单重叠报错。各依赖先应用自身强制过滤，再按一致的时间和维度键聚合，每个键至多一行。跨事实表仅组合聚合结果，缺失侧、时间窗口或对齐规则不明确则拒绝。比率分母为零返回 NULL。
5. **关联**　`joins` 是待核验声明。每个有向数据集对至多一个默认路径。所有列对和分区键均要匹配。按方向检查多对一右键唯一、一对一两侧唯一。需要可信唯一性约束或经授权、覆盖查询范围的完整核验。采样有交集不能证明唯一。无证据、反向一对多、漏键、桥表或多个路径无唯一选择时禁止自动拼接。禁止用项目拉取 Key 探查业务行。
6. **发布与执行**　S07 按项目、C 提交、B 快照和规则版本保存绑定状态 `current / dangling / incompatible / unverified` 及关联证明，单独记录审批状态。只有已批准且已发布的内容可在线检索。无效物理依赖向上传播，隔离相关 SQL 能力，保留业务解释。新 B 导致在用映射失效时展示影响清单。按[发布条件](../../docs/snapshot-alignment.md)隔离可穷尽的受损路径，全局条件不满足时保留旧指针。回滚和旧计划均受即时禁用与执行前重验约束。纯知识项目只构建业务定义，无 B、无映射入口，无 SQL。S09 在现有 `catalog_schema` 内核对粒度、必要谓词和关联证明，错误明细标记 `fanout_grain_check`，保持三项顶层检查及 MCP 签名。Web 编辑重验、CLI 与执行前复核遵循同一规则。

## 迁移、导出及范围

- 旧 `model/concepts`、`model/metrics` 作为导入路径。保留原 ref、证据、覆写优先级和历史提交。旧 `synonyms` 去重合入 `ai_context.synonyms`。旧 `maps_to_b_zone`、`certification.binding`、`base_table_refs` 生成待审 Mapping 和字段对照，旧认证不继承。仅自然语言描述的条件、无标识关系的实体、未匹配列和多表公式标记待核对，禁止凭空补键。
- `dialect_expressions` 逐项对照后提取主表达式和必要的方言差异。保留变体、必选过滤和排除维度。先生成只读差异和反向影响，迁移同一批文件共用基准、内容清单摘要、一次批准和一次 Git 提交。重跑无重复条目，冲突重新审校。构建失败保留旧发布，可按整份发布清单回滚。禁止新旧两种来源同时生效。
- 参考 [Apache Ossie 本体与映射](https://github.com/apache/ossie/blob/main/ontology/ontology.md)和[指标作用域](https://github.com/apache/ossie/blob/main/core-spec/spec.md)。内部文件采用更窄的表达式集合，独立版本管理。Ossie 导出固定上游版本和校验器，将跨表关系放入同一模型的已声明数据集与逻辑字段间。业务过滤或映射无法无损表达时逐项报告，禁止静默放宽。通过上游验证后才标记兼容。
- [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) 用作关联与质量检查参考。首期采用显式映射、保守的粒度校验和缺失项提示。自动采样、空列判断、表家族、覆盖率阈值及多对多桥表等有真实场景、权限与评测结果后再扩展。
