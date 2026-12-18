import { AlertTriangle, Inbox, Loader2, Lock, ShieldAlert } from 'lucide-react';

type Feedback = {
  code?: string;
  message?: string;
  requestId?: string | null;
  onRetry?: () => void;
  onBack?: () => void;
};

export type RequestViewState = Feedback & (
  | { kind: 'loading'; label?: string }
  | { kind: 'empty'; title: string; description: string }
  | { kind: 'filtered-empty'; onClear: () => void }
  | { kind: 'unauthorized'; onReauth?: () => void }
  | { kind: 'forbidden' }
  | { kind: 'not-ready' }
  | { kind: 'archived-readonly' }
  | { kind: 'error' }
);

const feedback = {
  loading: [Loader2, '正在加载数据…', ''],
  empty: [Inbox, '暂无数据', ''],
  'filtered-empty': [Inbox, '没有匹配结果', '请更换关键词或清除筛选条件。'],
  unauthorized: [Lock, '登录态已失效', '请重新登录后继续操作。'],
  forbidden: [ShieldAlert, '无访问权限', '请切换到获授权的入口，或联系项目管理员。'],
  'not-ready': [AlertTriangle, '暂未就绪', '请稍后重试，或联系管理员检查依赖。'],
  'archived-readonly': [Lock, '项目已归档，当前只读', '请切换项目，或联系管理员恢复并重新核对授权。'],
  error: [AlertTriangle, '请求失败', '请稍后重试。'],
} as const;

export function RequestStateView({ state }: { state: RequestViewState }) {
  const [Icon, title, hint] = feedback[state.kind];
  const loading = state.kind === 'loading';
  const empty = state.kind === 'empty';
  const alert = ['unauthorized', 'forbidden', 'error', 'not-ready'].includes(state.kind);
  const action = state.kind === 'filtered-empty' ? state.onClear : state.kind === 'unauthorized'
    ? state.onReauth : state.onRetry;
  const button = 'mt-3 rounded-lg border border-[var(--line)] px-3 py-1.5 text-[var(--accent)] hover:bg-[var(--hover)]';
  return <div role={alert ? 'alert' : 'status'} data-testid={`state-${state.kind}`}
    className="flex items-start gap-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-5 text-sm">
    <Icon size={18} className={`mt-0.5 shrink-0 ${loading ? 'animate-spin' : ''}`}
      color={state.kind === 'error' ? 'var(--danger)' : alert ? 'var(--warning)' : 'var(--accent)'} />
    <div className="min-w-0">
      <strong>{loading ? state.label ?? title : empty ? state.title : title}{state.code && `（${state.code}）`}</strong>
      {!loading && <p className="mt-1 text-[var(--muted)]">{empty ? state.description : state.message || hint}</p>}
      {state.requestId && <div className="mt-1 font-mono text-xs">request_id: {state.requestId}</div>}
      {action && <button type="button" className={button} onClick={action}>
        {state.kind === 'filtered-empty' ? '清除筛选' : state.kind === 'unauthorized' ? '清除过期态并重试' : '重试'}
      </button>}
      {state.onBack && <button type="button" className={button} onClick={state.onBack}>返回</button>}
    </div>
  </div>;
}
