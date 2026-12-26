import { useLayoutEffect, useRef, useState } from 'react';
import { apiRequest, RequestGenerationGuard } from '../lib/apiClient';
import { isClarification, type Clarification } from '../lib/chatRun';
import { AccessibleModal } from './AccessibleModal';
import { useChatSessions } from './ChatSessions';
import { CliBusinessPurpose, isBusinessRequest, matchesPurpose, matchesSqlDigest, type BusinessRequest } from './CliBusinessPurpose';
import { CliPlans, type Plan } from './CliPlans';

const titles = {
  clarification: 'CLI 口径澄清', metric_purpose: '确认 CLI 业务目的',
  physical_request: 'CLI 物理核查声明', query_plan: '确认 CLI 取数计划',
};
export type CliAction = keyof typeof titles;
type Props = { projectId: string; action: CliAction; bound: boolean; onClose: () => void };

export function CliActionHost(props: Props) {
  return <ActionDialog key={`${props.projectId}:${props.action}`} {...props} />;
}

function ActionDialog({ projectId, action, bound, onClose }: Props) {
  const [plan, setPlan] = useState<Plan>();
  const step = plan ? 'query_plan' : action;
  return <AccessibleModal open title={titles[step]} maxWidthClass="max-w-2xl" onClose={onClose}
    description={step === 'query_plan' ? '请核对规范 SQL、表列、分区、方言和有效期。确认后仅授权原 MCP 会话执行一次。' : undefined}>
    {step === 'query_plan' || step === 'physical_request'
      ? <CliPlans key={step} projectId={projectId} bound={bound} embedded={step} initialPlan={plan} onPlan={setPlan} />
      : <PurposeList projectId={projectId} action={step} onPlan={setPlan} />}
  </AccessibleModal>;
}

type ListProps = { projectId: string; action: 'clarification' | 'metric_purpose'; onPlan: (plan: Plan) => void };
type Selection = { item: Clarification; key: string } | { card: BusinessRequest; decision: 'confirm' | 'cancel' };

// The keyed dialog gives each category its own guard and synchronous write lock.
function PurposeList({ projectId, action, onPlan }: ListProps) {
  const { onUnauthorized } = useChatSessions();
  const guard = useRef(new RequestGenerationGuard());
  const inFlight = useRef(false);
  const [busy, setBusy] = useState(true);
  const [problem, setProblem] = useState('');
  const [notice, setNotice] = useState('');
  const [cards, setCards] = useState<BusinessRequest[]>([]);
  const [questions, setQuestions] = useState<Clarification[]>([]);
  const business = action === 'metric_purpose';
  useLayoutEffect(() => {
    const requests = guard.current;
    void load();
    return () => { requests.abort(); inFlight.current = false; };
  }, [projectId, action]);

  async function load(selection?: Selection) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setProblem('');
    setNotice('');
    const { signal, generation } = guard.current.next();
    let path = business ? 'business-requests' : 'clarifications';
    let body;
    if (selection && 'card' in selection) {
      path += `/${selection.card.request_id}/${selection.decision}`;
      body = { sha256: selection.card.sha256 };
    } else if (selection) {
      path += `/${encodeURIComponent(selection.item.clarification_id)}/resolve`;
      body = { selected_option_key: selection.key, expected_revision: selection.item.revision };
    }
    const query = new URLSearchParams({ project_id: projectId });
    const result = await apiRequest<unknown>(`/api/v1/chat/${path}?${query}`, {
      signal, cache: 'no-store', onUnauthorized, ...(body && { method: 'POST', body }),
    });
    if (!guard.current.isCurrent(generation)) return;
    const data = result.data;
    if (result.ok && selection && 'card' in selection && selection.decision === 'confirm') {
      if (matchesPurpose(data, selection.card)) {
        try {
          const digestOk = await matchesSqlDigest(data, signal);
          if (!guard.current.isCurrent(generation)) return;
          if (digestOk && matchesPurpose(data, selection.card, Date.now())) {
            inFlight.current = false;
            setBusy(false);
            return onPlan(data);
          }
        } catch {
          if (!guard.current.isCurrent(generation)) return;
        }
      }
      inFlight.current = false;
      setBusy(false);
      setCards([]);
      setQuestions([]);
      return setProblem(`响应内容不完整或与当前请求不符，请重新加载。 request_id=${result.requestId ?? '未知'}`);
    }
    inFlight.current = false;
    setBusy(false);
    if (result.ok) {
      if (!selection) {
        if (!business && Array.isArray(data) && data.every(isClarification)) {
          return setQuestions(data.filter(item => !item.selected_option_key));
        }
        const items = business && data && typeof data === 'object' && 'items' in data && data.items;
        if (Array.isArray(items) && items.every((c): c is BusinessRequest => isBusinessRequest(c, projectId)) &&
          new Set(items.map(c => c.request_id)).size === items.length) return setCards(items);
      } else if ('card' in selection) {
        if (selection.decision === 'cancel' && data === null) {
          setCards(prev => prev.filter(c => c !== selection.card));
          return setNotice('已取消请求，未提交查询。');
        }
      } else if (isClarification(data) && data.clarification_id === selection.item.clarification_id &&
        data.revision > selection.item.revision && data.selected_option_key === selection.key) {
        setQuestions(prev => prev.filter(q => q !== selection.item));
        return setNotice('已确认口径，未授权执行。请返回原 MCP 会话继续。');
      }
    }
    setCards([]);
    setQuestions([]);
    const message = [409, 410, 422].includes(result.httpStatus) ? '请求已过期或状态已变化，请重新加载核对。'
      : result.ok ? '响应内容不完整或与当前请求不符，请重新加载。' : '无法确认请求状态，请重新加载。';
    setProblem(`${message} request_id=${result.requestId ?? '未知'}`);
  }

  return <div className="space-y-3 [overflow-wrap:anywhere]">
    <p>当前项目 · {projectId}</p>
    {busy && <p role="status">正在同步待办…</p>}
    {problem && <div role="alert">{problem} <button autoFocus className="underline" onClick={() => void load()}>重新加载</button></div>}
    {notice && <p role="status" tabIndex={-1} ref={node => node?.focus()}>{notice}</p>}
    {!busy && !problem && !notice && !cards.length && !questions.length && <p>暂无待处理事项。</p>}
    {cards.map(card => <CliBusinessPurpose key={card.request_id} card={card} busy={busy} reload={() => void load()}
      decide={decision => void load({ card, decision })} />)}
    {questions.map(item => <section key={item.clarification_id} className="space-y-2">
      <h3 className="font-semibold">{item.question}</h3>
      <p>仅确认业务口径，不授权执行。</p>
      {item.options.map(option => <button key={option.key} disabled={busy} onClick={() => void load({ item, key: option.key })}
        className="block w-full rounded-lg border border-[var(--line)] p-3 text-left enabled:hover:bg-[var(--hover)] disabled:opacity-50">
        <strong>{option.title}</strong> {option.badge}
        <span className="block">{option.description}</span><code>{option.evidence_ref}</code>
      </button>)}
    </section>)}
  </div>;
}
