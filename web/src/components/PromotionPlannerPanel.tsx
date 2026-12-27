import { useEffect, useRef, useState } from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import { RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { planPromotion, registerPromotion, type PromotionPreview, type PromotionRequest } from '../lib/promotionApi';
import type { ProjectItem } from '../lib/projectsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { StatusBadge } from './ui/StatusBadge';

const checks = [
  ['formula_equivalence', '公式与字段来源'], ['unit_equivalence', '计量单位'],
  ['scope_equivalence', '业务范围与实体'], ['time_window_and_validity', '统计窗口与有效期'],
  ['required_filters_equivalence', '必选过滤条件'], ['exceptions_equivalence', '例外与排除'],
  ['dependencies_equivalence', '依赖指标及顺序'], ['null_and_rounding_semantics', '空值、舍入与精度'],
] as const;
const badges = {
  pass: ['green', '通过'], fail: ['danger', '未通过'], unknown: ['amber', '未知'],
} as const;

// Fail-closed: only explicit boolean passed === true with verified/pass status counts as pass.
function readCheck(value: unknown) {
  const row = value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
  const detail = [row.detail, row.reason, row.note].find((text): text is string => typeof text === 'string' && !!text.trim());
  const status = typeof row.passed !== 'boolean' ? 'unknown'
    : (row.status === 'verified' || row.status === 'pass') && row.passed === true ? 'pass'
    : row.status === 'fail' || row.status === 'unverified' || row.passed === false ? 'fail' : 'unknown';
  return { status, detail: detail ?? (status === 'unknown' ? '核验结果缺失或无法确认' : '服务端未提供说明') } as const;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function verifyPlanTarget(preview: PromotionPreview | undefined, request: PromotionRequest | undefined) {
  if (!preview || !request) return { ok: false, reason: '请先生成转正规划。' as string };
  const op = request.operation;
  if (preview.ref !== op.ref) return { ok: false, reason: '原指标 ref 未保留，禁止登记。' };
  const orig = asRecord(preview.original);
  if (!orig || orig.ref !== op.ref || orig.file_path !== op.ontology_file_path) {
    return { ok: false, reason: '服务端返回的原本体来源与当前输入不一致，禁止登记。' };
  }
  const diffs = Array.isArray(preview.semantic_diffs) ? preview.semantic_diffs : [];
  const promotedForRef = diffs.map(asRecord).filter(
    item => item && item.ref === op.ref && item.change === 'promoted',
  );
  if (promotedForRef.length !== 1 || promotedForRef[0]?.file_path !== op.semantic_model_file_path) {
    return { ok: false, reason: '服务端未返回唯一且匹配目标模型的转正语义变更，禁止登记。' };
  }
  const promoted = promotedForRef[0]!;
  return {
    ok: true,
    reason: '',
    sourcePath: String(orig.file_path),
    targetPath: String(promoted.file_path),
  };
}

interface Props {
  project: Pick<ProjectItem, 'project_id' | 'status' | 'type'>;
  initialRef?: string;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}

type Plan = { request: PromotionRequest; preview: PromotionPreview };
const input = 'mt-1 block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2';

export function PromotionPlannerPanel(props: Props) {
  const { project, initialRef } = props;
  return <Planner key={JSON.stringify([project.project_id, project.type, project.status, initialRef])} {...props} />;
}

function Planner({ project, initialRef = '', onUnauthorized }: Props) {
  const inRouter = useInRouterContext();
  const [fields, setFields] = useState({ ref: initialRef, ontology: '', model: '', dataset: '', metric: '',
    sql: '', field: '', column: '', unit: '', dependencies: '', filters: '', meaning: '{}', scope: 'dataset' });
  const [plan, setPlan] = useState<Plan | null>(null);
  const [busy, setBusy] = useState<'planning' | 'registering' | null>(null);
  const [error, setError] = useState('');
  const [proposal, setProposal] = useState('');
  const guard = useRef(new RequestGenerationGuard());
  useEffect(() => {
    const requests = guard.current;
    return () => requests.abort();
  }, []);

  const projectId = project.project_id;
  const archived = project.status !== 'active';
  const dataset = fields.scope === 'dataset';
  const preview = plan?.preview;
  const rows = checks.map(([key, label]) => ({ key, label, ...readCheck(preview?.equivalence_checks?.[key]) }));
  const targetCheck = verifyPlanTarget(preview, plan?.request);
  const blocked = archived ? '项目已归档，只读状态下无法规划或登记转正提案。'
    : !preview ? '请先生成转正规划。'
    : !targetCheck.ok ? targetCheck.reason
    : rows.some(row => row.status !== 'pass') ? '八项等价性校验尚未全部通过，禁止登记。'
    : !Array.isArray(preview.blockers) || preview.blockers.length !== 0 || preview.ready !== true
      ? '规划仍有阻断项或尚未就绪，禁止登记。' : '';

  function reset() {
    guard.current.abort();
    setBusy(null);
    setPlan(null);
    setError('');
    setProposal('');
  }

  function control(key: keyof typeof fields) {
    return { value: fields[key], onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => {
      reset();
      setFields({ ...fields, [key]: event.target.value });
    } };
  }

  function formatError(prefix: string, result: { httpStatus: number; code: string; message: string; requestId: string | null }) {
    const trace = result.requestId ? ` (request_id: ${result.requestId})` : '';
    if (result.httpStatus === 401) return `登录已失效，请重新登录。${trace}`;
    if (result.httpStatus === 403) return `权限不足，请核对知识审校与资产权限。${trace}`;
    return `${prefix}（${result.httpStatus}）· ${result.message || result.code}${trace}`;
  }

  async function generate() {
    if (archived || busy) return;
    reset();
    let meaning: unknown;
    try { meaning = JSON.parse(fields.meaning); } catch { meaning = null; }
    if (!meaning || typeof meaning !== 'object' || Array.isArray(meaning)) {
      setError('业务口径须为 JSON 对象。');
      return;
    }
    const model = fields.model.trim();
    const name = fields.dataset.trim();
    const request: PromotionRequest = {
      operation: {
        op: 'promote_pending_metric', ref: fields.ref.trim(), ontology_file_path: fields.ontology.trim(),
        semantic_model_file_path: model, metric_name: fields.metric.trim(),
        target_scope: dataset ? 'dataset' : 'derived', dataset_name: dataset ? name : null,
        expression: { sql: fields.sql.trim(), nonportable_dialects: [] },
        unit: fields.unit.trim() || undefined,
        depends_on_metrics: dataset ? [] : fields.dependencies.split(',').map(item => item.trim()).filter(Boolean),
        required_filters: dataset ? fields.filters.split('\n').map(item => item.trim()).filter(Boolean) : [],
        dimension_roles: {}, metric_variants: [], supported_dimensions: [], unsupported_dimensions: [],
      },
      meaning: { ...meaning },
      setup: dataset && fields.field.trim() ? [{
        op: 'ensure_logical_field', file_path: model, dataset_name: name,
        field_name: fields.field.trim(), column: fields.column.trim(),
      }] : [],
    };
    setBusy('planning');
    const { generation, signal } = guard.current.next();
    const result = await planPromotion(projectId, request, signal, { onUnauthorized });
    if (!guard.current.isCurrent(generation)) return;
    setBusy(null);
    if (result.ok && result.data) setPlan({ request, preview: result.data });
    else setError(formatError('规划失败', result));
  }

  async function register() {
    if (archived || !plan || blocked || busy || proposal) return;
    setBusy('registering');
    setError('');
    const { generation, signal } = guard.current.next();
    const result = await registerPromotion(projectId, plan.request, signal, { onUnauthorized });
    if (!guard.current.isCurrent(generation)) return;
    setBusy(null);
    if (result.ok && result.data?.project_id === projectId && result.data.proposal_id) {
      setProposal(result.data.proposal_id);
    } else {
      setPlan(null);
      if (result.httpStatus === 409) {
        const trace = result.requestId ? ` (request_id: ${result.requestId})` : '';
        setError(`登记冲突（409）· ${result.message}，请重新生成转正规划。${trace}`);
      } else {
        setError(formatError('未能确认登记结果，请先核对审校队列', result));
      }
    }
  }

  if (project.type !== 'warehouse') return null;
  const valid = [fields.ref, fields.ontology, fields.model, fields.metric, fields.sql].every(value => value.trim()) &&
    (!dataset || (fields.dataset.trim() && !!fields.field.trim() === !!fields.column.trim()));
  const reviewPath = buildWorkbenchPath({ projectId, view: 'distillation', subView: 'all' });
  return (
    <section aria-label="指标原地转正" className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-[13px] [overflow-wrap:anywhere]">
      <h3 className="text-[15px] font-semibold">指标原地转正</h3>
      <fieldset disabled={archived || busy === 'registering'} className="grid min-w-0 gap-3 disabled:opacity-70 sm:grid-cols-2">
        <label>待转正指标 ref<input className={input} {...control('ref')} required /></label>
        <label>本体文件路径<input className={input} {...control('ontology')} required /></label>
        <label>目标语义模型文件路径<input className={input} {...control('model')} required /></label>
        <label>指标名称<input className={input} {...control('metric')} required /></label>
        <label>目标范围<select className={input} {...control('scope')}>
          <option value="dataset">数据集指标</option><option value="derived">派生指标</option>
        </select></label>
        {dataset && <label>数据集名称<input className={input} {...control('dataset')} required /></label>}
        <label>指标表达式 SQL<input className={input} {...control('sql')} required /></label>
        <label>计量单位（留空沿用原值）<input className={input} {...control('unit')} /></label>
        {dataset && <>
          <label>补充逻辑字段（可选）<input className={input} {...control('field')} required={!!fields.column.trim()} /></label>
          <label>绑定物理列（与逻辑字段成对填写）<input className={input} {...control('column')} required={!!fields.field.trim()} /></label>
        </>}
        {dataset ? <label>必选过滤条件（每行一项）<textarea className={input} {...control('filters')} /></label>
          : <label>依赖指标 ref（英文逗号分隔）<input className={input} {...control('dependencies')} /></label>}
        <label className="sm:col-span-2">业务口径 JSON<textarea rows={4} className={`${input} font-mono`} {...control('meaning')} /></label>
        <p className="sm:col-span-2 text-[var(--sub)]">按已审定义填写 entity、scope、business_formula、time_window、effective_from、effective_to、exceptions、null_handling、rounding 和 precision。不适用项请提供 status 为 not_applicable 的对象并填写 reason。</p>
      </fieldset>
      <button type="button" className="wb-btn wb-btn-border" disabled={archived || !!busy || !valid} onClick={() => void generate()}>
        {busy === 'planning' ? '规划中…' : '生成转正规划'}
      </button>
      {plan && preview && <div className="space-y-3">
        <p>{preview.ref === plan.request.operation.ref ? '原地保留 ref' : 'ref 不匹配'} · {preview.ref}</p>
        <h4 className="font-semibold">形式化等价性校验 · {rows.filter(row => row.status === 'pass').length} / 8 通过</h4>
        <ul className="grid gap-2 sm:grid-cols-2">
          {rows.map(row => <li key={row.key} className="rounded-lg bg-[var(--paper)] p-2">
            <StatusBadge tone={badges[row.status][0]}>{badges[row.status][1]}</StatusBadge> {row.label}
            <p className="text-[var(--sub)]">{row.detail}</p>
          </li>)}
        </ul>
        <h4 className="font-semibold">阻断项 · {Array.isArray(preview.blockers) ? preview.blockers.length : '未知'}</h4>
        <ul>{Array.isArray(preview.blockers) && preview.blockers.map((item, index) => <li key={index}>{item}</li>)}</ul>
        {targetCheck.ok && <p>已核验目标文件 · {targetCheck.sourcePath} → {targetCheck.targetPath}</p>}
        <details><summary className="cursor-pointer">原定义与语义变更预览</summary>
          <pre className="max-h-80 overflow-auto whitespace-pre-wrap">{JSON.stringify({ original: preview.original, semantic_diffs: preview.semantic_diffs }, null, 2)}</pre>
        </details>
      </div>}
      {blocked && <p className="text-[var(--sub)]">{blocked}</p>}
      {error && <p role="alert">{error}</p>}
      <button type="button" className="wb-btn wb-btn-primary disabled:opacity-50" disabled={!!blocked || !!busy || !!proposal}
        onClick={() => void register()}>{busy === 'registering' ? '登记中…' : '登记转正提案'}</button>
      {proposal && <p role="status">提案 {proposal} 已登记，等待 S11 审校。{' '}
        {inRouter ? <Link className="text-[var(--accent)] underline" to={reviewPath}>前往知识审校 · 全部提案</Link>
          : <a className="text-[var(--accent)] underline" href={reviewPath}>前往知识审校 · 全部提案</a>}</p>}
    </section>
  );
}
