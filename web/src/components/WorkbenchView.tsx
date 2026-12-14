import { CheckCircle2, RefreshCw, ShieldAlert } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import {
  buildWorkbenchPath,
  getViewDefinition,
  type ParsedWorkbenchRoute,
} from '../lib/routes';
import {
  compareBuildIdentity,
  type ReadinessData,
  type SystemResult,
  type VersionData,
  type WebBuildMeta,
} from '../lib/systemApi';
import type { SessionData } from '../lib/authApi';
import { SystemEventsPanel } from './SystemEventsPanel';
import { SystemJobsPanel } from './SystemJobsPanel';
import { useTheme } from './ThemeProvider';

interface WorkbenchViewProps {
  route: ParsedWorkbenchRoute;
  session: SessionData | null;
  clientBuild: WebBuildMeta | null;
  versionState: SystemResult<VersionData> | null;
  readinessState: SystemResult<ReadinessData> | null;
  isRefreshingStatus: boolean;
  onRefreshStatus: () => void;
  onLogout?: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function WorkbenchView({
  route,
  session,
  clientBuild,
  versionState,
  readinessState,
  isRefreshingStatus,
  onRefreshStatus,
  onLogout,
  onUnauthorized,
}: WorkbenchViewProps) {
  const { theme, setTheme } = useTheme();
  const [govTab, setGovTab] = useState<'events' | 'jobs'>('events');
  const viewDef = getViewDefinition(route.view);
  const apiVersion = versionState?.data ?? null;
  const readiness = readinessState?.data ?? null;
  const isReady = Boolean(readinessState?.ok && readiness?.ready);
  const buildComparison = compareBuildIdentity(clientBuild, apiVersion);

  if (route.isUnknownPath) {
    return (
      <div className="mx-auto max-w-2xl rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-6">
        <div className="flex items-start gap-3">
          <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
          <div className="min-w-0">
            <h1 className="text-[22px] font-semibold lg:text-[26px]">未找到工作台路径</h1>
            <p className="mt-2 text-[14px] leading-relaxed text-[var(--muted)]">
              当前访问的深链不存在或项目标识无效，可返回工作台首页继续操作。
            </p>
            <div className="mt-4">
              <Link
                to="/"
                className="inline-flex items-center rounded-[9px] bg-[var(--primary)] px-4 py-2 text-[14px] font-medium text-white hover:bg-[var(--primary-hover)]"
              >
                回到工作台首页
              </Link>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const containerClass = route.view === 'settings' ? 'mx-auto max-w-[836px]' : 'mx-auto max-w-5xl';

  return (
    <div className={`${containerClass} space-y-5`}>
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--line)] pb-4">
        <div className="min-w-0">
          <h1 className="text-[22px] font-semibold tracking-tight lg:text-[26px]">
            {viewDef.label}
          </h1>
          <p className="mt-1 text-[14px] text-[var(--muted)]">{viewDef.description}</p>
        </div>

        <button
          type="button"
          onClick={onRefreshStatus}
          disabled={isRefreshingStatus}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRefreshingStatus ? 'animate-spin' : ''}`} />
          <span>刷新环境状态</span>
        </button>
      </div>

      {viewDef.subViews && (
        <div className="flex flex-wrap gap-2" role="navigation" aria-label={`${viewDef.label}子视图`}>
          {viewDef.subViews.map((sub) => {
            const active = route.subView === sub.id;
            return (
              <Link
                key={sub.id}
                to={buildWorkbenchPath({
                  projectId: route.projectId,
                  view: viewDef.id,
                  subView: sub.id,
                })}
                aria-current={active ? 'page' : undefined}
                className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                  active
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--ink)]'
                }`}
              >
                {sub.label}
              </Link>
            );
          })}
        </div>
      )}

      {route.view === 'governance' ? (
        <div className="space-y-4">
          <div
            role="tablist"
            aria-label="权限与运维子模块"
            className="flex flex-wrap gap-2 border-b border-[var(--line)] pb-3"
          >
            <button
              type="button"
              role="tab"
              aria-selected={govTab === 'events'}
              onClick={() => setGovTab('events')}
              className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                govTab === 'events'
                  ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
              }`}
            >
              运行事件
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={govTab === 'jobs'}
              onClick={() => setGovTab('jobs')}
              className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                govTab === 'jobs'
                  ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
              }`}
            >
              后台任务与恢复
            </button>
          </div>

          {govTab === 'events' ? (
            <SystemEventsPanel projectId={route.projectId} onUnauthorized={onUnauthorized} />
          ) : (
            <SystemJobsPanel projectId={route.projectId} onUnauthorized={onUnauthorized} />
          )}
        </div>
      ) : route.view === 'settings' ? (
        <section className="space-y-4">
          {session && (
            <div
              data-testid="settings-identity-card"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="text-[16px] font-semibold">当前登录身份</h2>
                  <p className="mt-1 text-[13px] text-[var(--muted)]">
                    {session.user.display_name}（@{session.user.username}）· 角色{' '}
                    <span className="font-mono">{session.user.role_id}</span>
                  </p>
                </div>
                {onLogout && (
                  <button
                    type="button"
                    onClick={onLogout}
                    className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
                  >
                    退出登录
                  </button>
                )}
              </div>
              <dl className="mt-4 grid gap-2 border-t border-[var(--line)] pt-3 text-[12px] sm:grid-cols-2">
                <div>
                  <dt className="text-[var(--muted)]">会话编号</dt>
                  <dd className="mt-0.5 font-mono">{session.session_id}</dd>
                </div>
                <div>
                  <dt className="text-[var(--muted)]">有效期至 (UTC)</dt>
                  <dd className="mt-0.5 font-mono">{session.expires_at_utc}</dd>
                </div>
              </dl>
            </div>
          )}

          <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5">
            <h2 className="text-[16px] font-semibold">外观与工作台偏好</h2>
            <p className="mt-1 text-[13px] text-[var(--muted)]">
              切换暖白浅色与松绿深色界面主题，配置保存在当前浏览器。
            </p>
            <div className="mt-4 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => setTheme('light')}
                className={`rounded-[9px] border px-3.5 py-2 text-[13px] font-medium ${
                  theme === 'light'
                    ? 'border-[var(--primary)] bg-[var(--primary)] text-white'
                    : 'border-[var(--line)] bg-[var(--paper)] hover:bg-[var(--hover)]'
                }`}
              >
                暖白浅色 (#fffefa)
              </button>
              <button
                type="button"
                onClick={() => setTheme('dark')}
                className={`rounded-[9px] border px-3.5 py-2 text-[13px] font-medium ${
                  theme === 'dark'
                    ? 'border-[var(--primary)] bg-[var(--primary)] text-white'
                    : 'border-[var(--line)] bg-[var(--paper)] hover:bg-[var(--hover)]'
                }`}
              >
                松绿深色 (#191e1a)
              </button>
            </div>
          </div>

          <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5">
            <h2 className="text-[16px] font-semibold">个人凭据与本地 MCP（待 S02 / S03 接入）</h2>
            <p className="mt-1 text-[13px] leading-relaxed text-[var(--muted)]">
              个人 LiteLLM SK、个人 DTB Dev Key、个人 Skill 与项目级 Service Account
              将在身份与凭据模块完成后启用，前端永不回显明文密钥。
            </p>
          </div>
        </section>
      ) : (
        <section
          data-testid="environment-verification-card"
          className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-[16px] font-semibold">环境启动与版本核验</h2>
            <span
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                isReady && buildComparison.status === 'aligned'
                  ? 'bg-[var(--tint)] text-[var(--accent)]'
                  : 'bg-[var(--rail)] text-[var(--muted)]'
              }`}
            >
              {isReady && buildComparison.status === 'aligned' && (
                <CheckCircle2 className="h-3.5 w-3.5" />
              )}
              <span>
                {isReady ? '依赖就绪' : '依赖未就绪'} ·{' '}
                {buildComparison.status === 'aligned' ? '前后端版本一致' : buildComparison.reason}
              </span>
            </span>
          </div>

          <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5">
              <div className="text-[12px] text-[var(--muted)]">API 构建版本</div>
              <div className="mt-1 break-all font-mono text-[13px] font-semibold">
                {apiVersion?.build_id ?? '加载中'}
              </div>
              <div className="mt-1 text-[12px] text-[var(--muted)]">
                迁移头：{apiVersion?.migration_head ?? '—'}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5">
              <div className="text-[12px] text-[var(--muted)]">浏览器静态资源</div>
              <div className="mt-1 break-all font-mono text-[13px] font-semibold">
                {clientBuild?.bundle_hash ?? '未注入'}
              </div>
              <div className="mt-1 break-all text-[12px] text-[var(--muted)]">
                构建标识：{clientBuild?.build_id ?? '—'}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5">
              <div className="text-[12px] text-[var(--muted)]">数据库就绪探针</div>
              <div className="mt-1 text-[13px] font-semibold">
                {isReady
                  ? '正常 (database=ok, migrations=ok)'
                  : readiness?.detail ?? readinessState?.message ?? '等待响应'}
              </div>
              <div className="mt-1 break-all font-mono text-[12px] text-[var(--muted)]">
                request_id: {readinessState?.requestId ?? versionState?.requestId ?? '—'}
              </div>
            </div>
          </div>

          <div className="mt-4 rounded-xl border border-dashed border-[var(--line)] bg-[var(--rail)] p-4 text-[13px] text-[var(--muted)]">
            <span className="font-medium text-[var(--ink)]">当前状态：</span>
            {route.view === 'ask'
              ? '空工作台与版本核验已上线，问数会话与流式对话将在 S10 接入。'
              : `「${viewDef.label}${route.subView ? ` / ${route.subView}` : ''}」页面路由已就绪，业务数据与操作入口随所属模块接入。`}
          </div>
        </section>
      )}
    </div>
  );
}
