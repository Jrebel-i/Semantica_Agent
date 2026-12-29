import { useRef, useState } from 'react';
import { Ellipsis, Plus, RefreshCw } from 'lucide-react';
import type { components } from '../../api/schema.generated';
import { Toolbar } from '../ui/Toolbar';
import { Button } from '../ui/Button';
import { IconButton } from '../ui/IconButton';

type Tool = '治理策略' | '演进漏斗' | '交互记录' | null;
export function WorkbenchHeader({
  history,
  toggleHistory,
  project,
  submitting,
  refreshQueue,
  canAlign,
  create,
  tool,
  setTool,
  setGovernanceOpened,
  canRetryFeedback,
  batchMode,
  setBatchMode,
  pending,
  assist,
  setAssist,
  showTools,
  focus,
  setFocus,
}: {
  history: boolean;
  toggleHistory: () => void;
  project: components['schemas']['ProjectItem'];
  submitting: boolean;
  refreshQueue: (reload: boolean) => void;
  canAlign?: boolean;
  create: () => void;
  tool: Tool;
  setTool: (value: Tool) => void;
  setGovernanceOpened: (open: boolean) => void;
  canRetryFeedback?: boolean;
  batchMode: boolean;
  setBatchMode: (enabled: boolean) => void;
  pending: boolean;
  assist: boolean;
  setAssist: (enabled: boolean) => void;
  showTools: () => void;
  focus: boolean;
  setFocus: (enabled: boolean) => void;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const [menu, setMenu] = useState(false);
  return (
    <Toolbar
      actions={
        <>
          <Button aria-pressed={history} disabled={submitting} onClick={toggleHistory}>
            历史提案查询
          </Button>
          <Button aria-expanded={tool === '交互记录'} onClick={() => setTool(tool === '交互记录' ? null : '交互记录')}>
            完整交互
          </Button>
          <Button data-testid="btn-refresh-distill-queue" disabled={submitting} onClick={() => refreshQueue(true)}>
            <RefreshCw size={16} />
            <span>刷新</span>
          </Button>
          <Button
            disabled={submitting || project.status !== 'active' || !canAlign}
            data-testid="btn-open-new-proposal"
            onClick={() => {
              create();
            }}
            variant="primary"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建提案</span>
          </Button>
          <div
            className="relative"
            onKeyDown={(event) => {
              if (menu && event.key === 'Escape') {
                event.preventDefault();
                setMenu(false);
                trigger.current?.focus();
              }
            }}
            onBlur={(event) => {
              if (!event.currentTarget.contains(event.relatedTarget)) setMenu(false);
            }}
          >
            <IconButton ref={trigger} variant="border" aria-expanded={menu} label="更多工具" onClick={() => setMenu(!menu)}>
              <Ellipsis size={18} aria-hidden />
            </IconButton>
            {menu && (
              <div className="absolute right-0 z-20 grid w-52 gap-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-2 shadow-lg">
                {(['治理策略', '演进漏斗'] as const).map((name) => (
                  <Button
                    variant="ghost"
                    key={name}
                    aria-expanded={tool === name}
                    onClick={() => {
                      if (name === '治理策略') setGovernanceOpened(true);
                      setTool(tool === name ? null : name);
                      setMenu(false);
                    }}
                  >
                    {name}
                  </Button>
                ))}
                {canRetryFeedback && project.status === 'active' && (
                  <a className="wb-btn" href={`/p/${encodeURIComponent(project.project_id)}/distillation/conversation`}>
                    提取完整交互
                  </a>
                )}
                <Button
                  variant="ghost"
                  aria-pressed={batchMode}
                  onClick={() => {
                    setBatchMode(!batchMode);
                    setMenu(false);
                  }}
                >
                  批量审校模式
                </Button>
                {pending && (
                  <Button
                    variant="ghost"
                    aria-expanded={assist}
                    onClick={() => {
                      setAssist(!assist);
                      setMenu(false);
                      if (!assist) showTools();
                    }}
                  >
                    AI 重生成 / 恢复初稿
                  </Button>
                )}
              </div>
            )}
          </div>
        </>
      }
    >
      <h2 className="text-xl font-semibold">演进工作台</h2>
      <Button size="sm" variant="ghost" aria-pressed={focus} onClick={() => setFocus(!focus)}>
        {focus ? '展开队列' : '专注模式'}
      </Button>
    </Toolbar>
  );
}
