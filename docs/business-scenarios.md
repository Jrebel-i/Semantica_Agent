# 业务场景与语义资产如何关联

## 从机票 ADP 的两个问题出发

“ADP 如何结算”需要流程、适用范围和例外。“上月 ADP 成交额多少”还需要可执行的指标、经核验的物理绑定和查询确认。场景把这些入口组织在一起，场景成员关系本身不提供筛选条件、表权限或取数资格。

## 建议的数据结构

在 `c_zone/ontology/air.ontology.yaml` 的本体根加入下列扩展。片段依赖同项目的成交额、待绑定利润率和已审结算专题。完整模型和联合校验见 [ADP 三文件](../web/src/components/adp)与[专题集成测试](../backend/tests/test_s17_integration.py)。

```yaml
annotations:
  semantica:
    schema_version: 1
    scenarios:
      - ref: scenario:air__adp
        display_name: 机票 ADP
        description: 机票业务的交易与结算分析
        knowledge_refs:
          - ref: knowledge:air__adp_flow
            purpose: background
        metric_groups:
          - name: 经营
            metrics: [metric:air__gmv, metric:air__profit_rate]
        overview_metrics: [metric:air__gmv, metric:air__profit_rate]
```

### 引用与校验

`metric_groups` 和每个分组的 `metrics` 均须非空。组名唯一，同组内不能重复引用指标。概览按展示顺序列出已分组指标的无重复子集。`concept_refs`、`knowledge_refs` 和 `ai_context` 可选。引用按稳定标识在同项目完整候选树内核对，不能按名称猜测。多个场景可共享同一指标，场景、概念与指标也能复用同一专题。

## 场景归属与取数范围

业务流程写入 `c_zone/knowledge/air/adp_flow.md`。专题可独立发布。来源文档的版本、段落摘要与行号保存在受限审校台账。线上精读使用本次授权的 C 区章节，不能沿场景读取 A 区原文。撤回后对历史发布重新检查可见性。

正式指标、字段、数据集与关联归语义模型。概念绑定、角色和切片归独立 Mapping。缺少物理来源的指标留在所属本体的 `pending_metrics` 中。概览标记待绑定项未取数，已绑定项仍逐项核验。纯知识项目可审校专题和本体，隐藏数仓与取数入口。

## 按版本浏览业务场景

工作台按名称、同义词或标识搜索。从专题、概念或指标用 `target_ref` 反查场景。`commit_sha` 和 `a_snapshot_ref` 固定浏览基准。点击场景时重新核对权限。返回时保留原分页、筛选与焦点。切项目时清空旧选择并忽略迟到响应。权限或引用失效时不得自动展示其他版本。

## 从场景草稿到发布

在「语义资产」的「业务场景」中选择所属本体。表单和 YAML 编辑同一份内容。局部编辑只改指定场景，删除最后一项也保留本体及其余定义。共同调整指标和场景时，在同一修订中预览完整差异。基准或审批摘要变化返回 409，保留人工输入，重新加载、核对并送审。

裁决需要 `distill:manage`。批准后按修订原子提交，构建成功才切换发布。失败时原发布继续服务。场景随本体进入固定发布的检索图，Ossie 导出在损失报告列出不能独立表示的场景扩展。回滚只在两份原生发布间执行，已固定会话继续使用原版本并受当前权限与禁用状态约束。

详见[接口契约](specs/contracts.md)、[S17](specs/17-ossie-native-models.md)和 [L16 验收](specs/acceptance.md)。
