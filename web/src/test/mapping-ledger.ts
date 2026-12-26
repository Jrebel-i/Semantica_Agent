import type { MappingAsset, MappingLedger } from '../lib/semanticsApi';
import capturedYaml from './mapping-ledger-yaml.json';

// Captured with the S06 air model after B1 renamed refund_ticket_cnt. The wire
// order and the YAML (including anchors) are independent parts of the fixture.
const project = 'proj_air';
const batch = 'b2';
const commit = 'b4952757c7b46eef91846c8b6c77a4f3ce9db6bf';
const mappingFile = 'mappings/air.mapping.yaml';
const modelFile = 'semantic_models/air.semantic_model.yaml';
const mappingRef = 'mapping:air.air';
const joinRef = 'join:air__ticket_terminal';

const code = 'concept:air__carrier_code';
const plating = 'concept:air__plating_carrier';
const main = 'concept:air__main_carrier';
const android = 'concept:channel__android_native_client';
const salesAndroid = 'binding:air__sales_android';
const salesPlating = 'binding:air__sales_plating';
const salesMain = 'binding:air__sales_main';
const terminalAndroid = 'binding:air__terminal_android';
const netSales = 'metric:air__net_sales_amt';
const netTickets = 'metric:air__net_ticket_cnt';
const issued = 'metric:air__raw_issue_ticket_cnt';
const refunded = 'metric:air__refund_ticket_cnt';
const ratio = 'metric:air__refund_ticket_ratio';
const directMetrics = [netSales, netTickets, issued, refunded];
const allMetrics = [...directMetrics, ratio];

type Asset = Required<MappingAsset>;
type Entry = Pick<Asset, 'ref' | 'kind' | 'name' | 'file_path' | 'payload'>
  & Partial<Omit<Asset, 'yaml_content' | 'join_proof'>>;
type Links = Pick<MappingAsset, 'sources' | 'reverse_refs' | 'affected_metrics'>;
type State = Partial<Pick<Asset, 'status' | 'sql_eligible' | 'issues'>>;
const yaml: Record<string, string> = capturedYaml;

function asset(row: Entry): Asset {
  if (!Object.hasOwn(yaml, row.ref)) throw Error('Missing captured YAML for ' + row.ref);
  return {
    ref: row.ref,
    kind: row.kind,
    name: row.name,
    file_path: row.file_path,
    yaml_content: yaml[row.ref],
    payload: row.payload,
    dataset: row.dataset ?? null,
    field: row.field ?? null,
    table_ref: row.table_ref ?? null,
    column: row.column ?? null,
    columns: [...(row.columns ?? [])],
    status: row.status ?? 'valid',
    sql_eligible: row.sql_eligible ?? true,
    issues: [...(row.issues ?? [])],
    sources: [...(row.sources ?? [])],
    reverse_refs: [...(row.reverse_refs ?? [])],
    affected_metrics: [...(row.affected_metrics ?? [])],
    schema_core_hash: row.schema_core_hash ?? null,
    join_proof: null,
    join_scope: row.join_scope ?? null,
  };
}

interface Table {
  name: string;
  source: string;
  hash: string;
  columns: string[];
  grain: string[];
  fields: Record<string, string>;
}

const sales: Table = {
  name: 'sales',
  source: 'hive.air_dw.dws_air_ticket_sales_1d',
  hash: '15e684c1b010e6626b2cd06634c15fdf6efcbb69990dd7450c420bdef52b4207',
  columns: [
    'plating_carrier', 'main_carrier', 'os_type', 'net_sales_amt',
    'issue_ticket_cnt', 'refund_ticket_num', 'day_num',
  ],
  grain: ['day_num', 'plating_carrier', 'main_carrier', 'os_type'],
  fields: {
    day_num: 'day_num',
    plating_carrier: 'plating_carrier',
    main_carrier: 'main_carrier',
    os_type: 'os_type',
    net_amount: 'net_sales_amt',
    issued: 'issue_ticket_cnt',
    refunded: 'refund_ticket_cnt',
  },
};

const tickets: Table = {
  name: 'tickets',
  source: 'hive.air_dw.dwd_air_order_issue_di',
  hash: '2511353b4e862f09ff2da57d5c8f6417b97d22490305e7b65eaec6f77274f55c',
  columns: ['order_id', 'ticket_no', 'terminal_id', 'day_num'],
  grain: ['order_id', 'ticket_no'],
  fields: {
    order_id: 'order_id',
    ticket_no: 'ticket_no',
    terminal_id: 'terminal_id',
    day_num: 'day_num',
  },
};

const terminals: Table = {
  name: 'terminals',
  source: 'hive.air_dw.dim_client_terminal',
  hash: '495c48e8ac999d4acdf6f0ed1604f39feb1544f089819a365113ebdaa28727e3',
  columns: ['terminal_id', 'os_platform_code', 'day_num'],
  grain: ['day_num', 'terminal_id'],
  fields: { day_num: 'day_num', terminal_id: 'terminal_id', os: 'os_platform_code' },
};

function mapping() {
  return asset({
    ref: mappingRef, kind: 'mapping', name: 'air_mapping', file_path: mappingFile,
    payload: {
      name: 'air_mapping',
      ontology_ref: { name: 'air' },
      semantic_model_ref: { name: 'air' },
    },
    sql_eligible: false,
    reverse_refs: [salesAndroid, salesMain, salesPlating, terminalAndroid],
    affected_metrics: allMetrics,
  });
}

interface Binding extends Links {
  ref: string;
  concept: string;
  table: Table;
  field: string;
  rule: { filter_predicate: string } | { composite_keys: string[] };
}

function binding({ ref, concept, table, field, rule, ...links }: Binding) {
  const dataset = 'air.' + table.name;
  return asset({
    ref, kind: 'binding', name: ref, file_path: mappingFile,
    payload: {
      ref, concept_ref: concept, ...rule, fields: [table.name + '.' + field],
      dataset, field, ontology: 'air', model: 'air',
    },
    dataset, field, table_ref: table.source, column: table.fields[field],
    schema_core_hash: table.hash,
    sources: [concept, 'dataset:' + dataset, 'field:' + dataset + '.' + field, mappingRef],
    ...links,
  });
}

type Relation = { name: string; target: string; concept: string; type: string; text: string };
interface Concept extends Links, State {
  ref: string;
  name: string;
  display_name: string;
  description: string;
  type: 'ValueType' | 'EntityType';
  relations?: Relation[];
}

function concept({
  ref, name, display_name, description, type, relations = [], ...links
}: Concept) {
  const stamp = { schema_version: 1, ref, display_name };
  return asset({
    ref, kind: 'concept', name: display_name, file_path: 'ontology/air.ontology.yaml',
    payload: {
      concept: name, type, description,
      annotations: { semantica: stamp },
      ...(type === 'EntityType' ? {
        identify_by: ['carrier_code'],
        relationships: relations.map(r => ({
          name: r.name,
          roles: [{ concept: r.concept }],
          verbalizes: [r.text],
          annotations: { semantica: { schema_version: 1, type: r.type } },
        })),
      } : { extends: ['String'] }),
      ...stamp,
      ontology: 'air',
      relations: relations.map(r => ({ name: r.name, target: r.target, type: r.type })),
    },
    ...links,
  });
}

function fieldPayload(table: Table, name: string) {
  const column = table.fields[name];
  return { name, expression: { sql: column }, column };
}

function dataset(table: Table, links: Links) {
  const { name, source, columns, grain } = table;
  const fields = Object.fromEntries(
    Object.keys(table.fields).map(key => [key, fieldPayload(table, key)]),
  );
  return asset({
    ref: 'dataset:air.' + name, kind: 'dataset', name, file_path: modelFile,
    payload: { model: 'air', name, source, fields, table_ref: source, grain: [...grain] },
    dataset: 'air.' + name, table_ref: source, columns, schema_core_hash: table.hash,
    ...links,
  });
}

function dangling(issue: string): State {
  return { status: 'dangling', sql_eligible: false, issues: [issue] };
}

function field(table: Table, name: string, links: Omit<Links, 'sources'> & State) {
  const dataset = 'air.' + table.name;
  return asset({
    ref: 'field:' + dataset + '.' + name, kind: 'field', name, file_path: modelFile,
    payload: fieldPayload(table, name),
    dataset, field: name, table_ref: table.source, column: table.fields[name],
    columns: table.columns, schema_core_hash: table.hash,
    sources: ['dataset:' + dataset],
    ...links,
  });
}

interface Metric extends Links, State {
  name: string;
  description: string;
  display_name: string;
  sql: string;
  dimensions: string[];
  synonyms?: string[];
  variants?: Array<{ name: string; sql: string }>;
  derived?: { depends_on_metrics: string[]; expression_dependencies: string[] };
}

function metric({
  name, description, display_name, sql, dimensions, synonyms, variants, derived, ...links
}: Metric) {
  const ref = 'metric:air__' + name;
  const metadata = {
    schema_version: 1, ref,
    ...(!derived && { required_filters: ['day_num BETWEEN :start_day AND :end_day'] }),
    supported_dimensions: dimensions,
    ...(variants && { metric_variants: variants }),
    ...(derived && { depends_on_metrics: derived.depends_on_metrics }),
  };
  return asset({
    ref, kind: 'metric', name: display_name, file_path: modelFile,
    payload: {
      name, description, display_name, expression: { sql },
      ...(synonyms && { ai_context: { synonyms } }),
      nonportable_extensions: [{ vendor_name: 'SEMANTICA', data: structuredClone(metadata) }],
      ...metadata,
      model: 'air',
      ...(derived
        ? { scope: 'derived', expression_dependencies: derived.expression_dependencies }
        : { scope: 'dataset', dataset: 'air.sales' }),
    },
    dataset: derived ? null : 'air.sales',
    ...links,
  });
}

function join() {
  return asset({
    ref: joinRef, kind: 'join', name: 'ticket_terminal', file_path: modelFile,
    payload: {
      schema_version: 1, ref: joinRef,
      partition_alignment: { from: 'day_num', to: 'day_num' },
      is_default_join: true, name: 'ticket_terminal', model: 'air', cardinality: 'ManyToOne',
      join_keys: [{ from: 'terminal_id', to: 'terminal_id' }],
      from: 'air.tickets', to: 'air.terminals',
    },
    status: 'unverified', sql_eligible: false,
    issues: ['B1 缺少右侧关联键唯一性证明，待核验'],
    sources: [
      'dataset:air.terminals', 'dataset:air.tickets',
      'field:air.terminals.day_num', 'field:air.terminals.terminal_id',
      'field:air.tickets.day_num', 'field:air.tickets.terminal_id',
    ],
    join_scope: {
      project_id: project, batch_id: batch, source_sha256: null,
      mapping_sha256: '1215c38565223d23941ec54b4e97530d49a96e1907cfc7e2300b11df45db02ec',
      ref: joinRef,
      direction: ['air.tickets', 'air.terminals'],
      tables: [tickets.source, terminals.source],
      keys: [['terminal_id', 'terminal_id']],
      alignment: ['day_num', 'day_num'],
      cardinality: 'ManyToOne',
    },
  });
}

export function createMappingLedger() {
  const carrierBindings = { reverse_refs: directMetrics, affected_metrics: allMetrics };
  const salesRef = 'dataset:air.sales';
  const ticketRef = 'dataset:air.tickets';
  const terminalRef = 'dataset:air.terminals';
  const day = 'field:air.sales.day_num';
  const carriers = [salesMain, salesPlating, main, plating];
  const channels = [salesAndroid, ...carriers, android];
  return {
    project_id: project, commit_sha: commit, batch_id: batch, read_only: false,
    items: [
      mapping(),
      binding({
        ref: salesAndroid, concept: android, table: sales, field: 'os_type',
        rule: { filter_predicate: "os_type = 'android'" },
        reverse_refs: [netSales, netTickets], affected_metrics: [netSales, netTickets],
      }),
      binding({
        ref: salesPlating, concept: plating, table: sales, field: 'plating_carrier',
        rule: { composite_keys: ['plating_carrier'] },
        ...carrierBindings,
      }),
      binding({
        ref: salesMain, concept: main, table: sales, field: 'main_carrier',
        rule: { composite_keys: ['main_carrier'] },
        ...carrierBindings,
      }),
      binding({
        ref: terminalAndroid, concept: android, table: terminals, field: 'os',
        rule: { filter_predicate: "os = 'android' AND day_num = 1" },
        sources: [android, terminalRef, 'field:air.terminals.day_num', 'field:air.terminals.os', mappingRef],
      }),

      concept({
        ref: code, type: 'ValueType', name: 'CarrierCode', display_name: '航司二字码',
        description: '业务中用于识别航空公司的两位大写字母或数字编码。',
        status: 'unbound', sql_eligible: false,
        reverse_refs: [main, plating], affected_metrics: allMetrics,
      }),
      concept({
        ref: plating, type: 'EntityType', name: 'PlatingCarrier', display_name: '出票承运人',
        description: '按票证签发方归集销售与结算，代码共享时仍按签发航司统计。',
        sources: [code, main], reverse_refs: [salesPlating, ...allMetrics], affected_metrics: allMetrics,
        relations: [
          {
            name: 'carrier_code', target: code, concept: 'CarrierCode', type: 'identified-by',
            text: '出票承运人由航司二字码标识。',
          },
          {
            name: 'alternative', target: main, concept: 'MainCarrier', type: 'mutually-exclusive',
            text: '同一次归属统计只能选择一种承运人口径。',
          },
        ],
      }),
      concept({
        ref: main, type: 'EntityType', name: 'MainCarrier', display_name: '主飞承运人',
        description: '按实际执飞航司统计运营表现，不用于票证结算归属。',
        sources: [code], reverse_refs: [salesMain, plating, ...allMetrics], affected_metrics: allMetrics,
        relations: [{
          name: 'carrier_code', target: code, concept: 'CarrierCode', type: 'identified-by',
          text: '主飞承运人由航司二字码标识。',
        }],
      }),
      concept({
        ref: android, type: 'ValueType', name: 'AndroidNativeClient', display_name: '安卓端',
        description: '只统计安卓原生客户端产生的交易，排除浏览器和其他操作系统。',
        reverse_refs: [salesAndroid, terminalAndroid, netSales, netTickets],
        affected_metrics: [netSales, netTickets],
      }),

      dataset(sales, {
        sources: [day, 'field:air.sales.main_carrier', 'field:air.sales.os_type', 'field:air.sales.plating_carrier'],
        reverse_refs: [
          salesAndroid, salesMain, salesPlating, day, 'field:air.sales.issued',
          'field:air.sales.main_carrier', 'field:air.sales.net_amount', 'field:air.sales.os_type',
          'field:air.sales.plating_carrier', 'field:air.sales.refunded', ...directMetrics,
        ],
        affected_metrics: allMetrics,
      }),
      field(sales, 'day_num', { reverse_refs: [salesRef, ...directMetrics], affected_metrics: allMetrics }),
      field(sales, 'plating_carrier', { reverse_refs: [salesPlating, salesRef], affected_metrics: allMetrics }),
      field(sales, 'main_carrier', { reverse_refs: [salesMain, salesRef], affected_metrics: allMetrics }),
      field(sales, 'os_type', { reverse_refs: [salesAndroid, salesRef], affected_metrics: allMetrics }),
      field(sales, 'net_amount', { reverse_refs: [netSales], affected_metrics: [netSales] }),
      field(sales, 'issued', { reverse_refs: [netTickets, issued], affected_metrics: [netTickets, issued, ratio] }),
      field(sales, 'refunded', {
        ...dangling('B1 未找到原物理列，请核对映射'),
        reverse_refs: [netTickets, refunded], affected_metrics: [netTickets, refunded, ratio],
      }),

      metric({
        name: 'net_sales_amt', display_name: '机票净销售额',
        description: '按票面销售扣减退票金额，剔除机场建设费与燃油附加费，单位为元。',
        sql: 'ROUND(SUM(net_amount), 2)', synonyms: ['净票款'], dimensions: [plating, main, android],
        sources: [...channels, salesRef, day, 'field:air.sales.net_amount'],
      }),
      metric({
        name: 'raw_issue_ticket_cnt', display_name: '原始出票张数',
        description: '按签发日期汇总当期出票张数，不扣除当期退票。',
        sql: 'SUM(issued)', dimensions: [plating, main],
        sources: [...carriers, salesRef, day, 'field:air.sales.issued'],
        reverse_refs: [ratio], affected_metrics: [ratio],
      }),
      metric({
        name: 'refund_ticket_cnt', display_name: '当期退票张数',
        description: '按退票发生日期汇总当期退票张数，包含往期签发客票。',
        sql: 'SUM(refunded)', dimensions: [plating, main], ...dangling('refunded 不可用于生成 SQL'),
        sources: [...carriers, salesRef, day, 'field:air.sales.refunded'],
        reverse_refs: [ratio], affected_metrics: [ratio],
      }),
      metric({
        name: 'net_ticket_cnt', display_name: '净出票量',
        description: '汇总统计期内的签发张数并扣减退票张数，单位为张。',
        sql: 'SUM(issued) - SUM(refunded)', dimensions: [plating, main, android],
        variants: [
          { name: '扣除退票', sql: 'SUM(issued) - SUM(refunded)' },
          { name: '原始出票', sql: 'SUM(issued)' },
        ],
        ...dangling('refunded 不可用于生成 SQL'),
        sources: [...channels, salesRef, day, 'field:air.sales.issued', 'field:air.sales.refunded'],
      }),

      dataset(tickets, {
        sources: ['field:air.tickets.order_id', 'field:air.tickets.ticket_no'],
        reverse_refs: [
          'field:air.tickets.day_num', 'field:air.tickets.order_id',
          'field:air.tickets.terminal_id', 'field:air.tickets.ticket_no', joinRef,
        ],
      }),
      field(tickets, 'order_id', { reverse_refs: [ticketRef] }),
      field(tickets, 'ticket_no', { reverse_refs: [ticketRef] }),
      field(tickets, 'terminal_id', { reverse_refs: [joinRef] }),
      field(tickets, 'day_num', { reverse_refs: [joinRef] }),

      dataset(terminals, {
        sources: ['field:air.terminals.day_num', 'field:air.terminals.terminal_id'],
        reverse_refs: [
          terminalAndroid, 'field:air.terminals.day_num', 'field:air.terminals.os',
          'field:air.terminals.terminal_id', joinRef,
        ],
      }),
      field(terminals, 'day_num', { reverse_refs: [terminalAndroid, terminalRef, joinRef] }),
      field(terminals, 'terminal_id', { reverse_refs: [terminalRef, joinRef] }),
      field(terminals, 'os', { reverse_refs: [terminalAndroid] }),

      metric({
        name: 'refund_ticket_ratio', display_name: '当期退票张数率',
        description: '当期退票张数除以当期出票张数，按百分数展示，分母为零时留空。',
        sql: 'ROUND(100.0 * AGG(sales.refund_ticket_cnt) / NULLIF(AGG(sales.raw_issue_ticket_cnt), 0), 2)',
        dimensions: [plating, main],
        derived: { depends_on_metrics: [refunded, issued], expression_dependencies: [issued, refunded] },
        ...dangling('当期退票张数 不可用于生成 SQL'),
        sources: [main, plating, issued, refunded],
      }),
      join(),
    ],
    impact_refs: [] as string[],
  };
}

export default createMappingLedger() satisfies MappingLedger;
