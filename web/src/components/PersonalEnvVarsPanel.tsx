import { CheckCircle2, KeyRound, Lock, Pencil, Plus, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  fetchPersonalEnvVars,
  savePersonalEnvVars,
  type PersonalEnvVarItem,
} from '../lib/workspaceApi';
import { useUnsavedChanges } from './UnsavedChanges';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

interface PersonalEnvVarsPanelProps {
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function PersonalEnvVarsPanel({ onUnauthorized }: PersonalEnvVarsPanelProps) {
  const [items, setItems] = useState<PersonalEnvVarItem[]>([]);
  const [reservedPrefixes, setReservedPrefixes] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [banner, setBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  // Add / Edit Modal
  const [formOpen, setFormOpen] = useState(false);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [keyInput, setKeyInput] = useState('');
  const [valueInput, setValueInput] = useState('');
  const [secretInput, setSecretInput] = useState(true);
  const [keyError, setKeyError] = useState<string | null>(null);

  // Delete Confirm Modal
  const [deleteTarget, setDeleteTarget] = useState<PersonalEnvVarItem | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const editing = items.find(item => item.key === editingKey);
  const dirty = formOpen && (!!valueInput || keyInput !== (editingKey ?? '') || secretInput !== (editing?.secret ?? true));
  useUnsavedChanges(dirty);
  function requestClose() {
    if (!submitting && (!dirty || window.confirm('放弃未保存的变量更改？'))) closeForm();
  }
  function closeForm() {
    setFormOpen(false);
    setValueInput('');
  }

  const guardRef = useRef(new RequestGenerationGuard());

  const loadEnvVars = useCallback(async () => {
    const { generation, signal } = guardRef.current.next();
    setLoading(true);
    setLoadError(null);
    const res = await fetchPersonalEnvVars(signal);
    if (!guardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    setLoading(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data || !Array.isArray(res.data.items)) {
      setLoadError({
        code: res.code || 'ENV_VAR_LOAD_FAILED',
        message: res.message || '无法加载个人环境变量',
        requestId: res.requestId,
        isForbidden: res.kind === 'forbidden',
      });
      return;
    }
    setItems(res.data.items);
    setReservedPrefixes(res.data.reserved_prefixes ?? []);
  }, [onUnauthorized]);

  useEffect(() => {
    void loadEnvVars();
  }, [loadEnvVars]);

  const openAddModal = () => {
    setEditingKey(null);
    setKeyInput('');
    setValueInput('');
    setSecretInput(true);
    setKeyError(null);
    setFormOpen(true);
  };

  const openEditModal = (item: PersonalEnvVarItem) => {
    setEditingKey(item.key);
    setKeyInput(item.key);
    setValueInput('');
    setSecretInput(item.secret);
    setKeyError(null);
    setFormOpen(true);
  };

  const handleSaveEnvVar = async (e: FormEvent) => {
    e.preventDefault();
    const cleanedKey = keyInput.trim();
    if (!cleanedKey) {
      setKeyError('请输入变量名。');
      return;
    }

    // Check duplicate key on client before round-trip when creating or renaming
    const dupConflict = items.some(
      (it) =>
        it.key.toUpperCase() === cleanedKey.toUpperCase() &&
        (!editingKey || it.key !== editingKey),
    );
    if (dupConflict) {
      setKeyError(`ENV_VAR_DUPLICATE_KEY: 变量名「${cleanedKey}」已存在，请更换名称。`);
      return;
    }

    const nextPayload = editingKey
      ? items.map((it) => {
          if (it.key !== editingKey) {
            return { key: it.key, value: it.secret ? undefined : it.value, secret: it.secret };
          }
          return {
            key: cleanedKey,
            value: valueInput || (it.secret || secretInput ? undefined : it.value),
            secret: secretInput,
          };
        })
      : [
          ...items.map((it) => ({
            key: it.key,
            value: it.secret ? undefined : it.value,
            secret: it.secret,
          })),
          { key: cleanedKey, value: valueInput, secret: secretInput },
        ];

    setSubmitting(true);
    setKeyError(null);
    const res = await savePersonalEnvVars(nextPayload);
    setSubmitting(false);

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      // Preserve form inputs and display reserved/duplicate error in-place at key field
      setKeyError(`${res.code} · 保存失败，请检查名称和新值。请求号 ${res.requestId ?? '未知'}`);
      return;
    }
    setItems(res.data.items);
    setFormOpen(false);
    setValueInput('');
    setBanner({
      kind: 'ok',
      text: editingKey
        ? `已更新环境变量「${cleanedKey}」（仅注入后续新启动的会话）。`
        : `已新增环境变量「${cleanedKey}」。`,
    });
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) {
      return;
    }
    const remaining = items
      .filter((it) => it.key !== deleteTarget.key)
      .map((it) => ({
        key: it.key,
        value: it.secret ? undefined : it.value,
        secret: it.secret,
      }));
    setSubmitting(true);
    const res = await savePersonalEnvVars(remaining);
    setSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({ kind: 'error', text: `${res.code}: ${res.message}` });
      setDeleteTarget(null);
      return;
    }
    const deletedKey = deleteTarget.key;
    setDeleteTarget(null);
    setItems(res.data.items);
    setBanner({ kind: 'ok', text: `已移除环境变量「${deletedKey}」，新会话生效。` });
  };

  return (
    <section data-testid="personal-env-vars-section" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        <div>
          <h2 className="text-[17px] font-semibold">个人环境变量配置</h2>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">
            敏感变量使用 AES-GCM 加密保存，编辑时不回显旧明文且仅支持替换；系统保留变量（如{' '}
            <span className="font-mono">
              {reservedPrefixes.slice(0, 4).join(', ') || 'SEMANTICA_, AUTH_'}
            </span>{' '}
            与 PATH/鉴权变量）禁止覆盖。
          </p>
        </div>

        <button
          type="button"
          data-testid="btn-open-add-env"
          onClick={openAddModal}
          className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
        >
          <Plus className="h-3.5 w-3.5" />
          <span>新增变量</span>
        </button>
      </div>

      {banner && (
        <div
          data-testid="env-action-banner"
          role={banner.kind === 'error' ? 'alert' : 'status'}
          className={`flex items-center gap-2 rounded-xl border px-3.5 py-2.5 text-[13px] ${
            banner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
          }`}
        >
          <CheckCircle2 className="h-4 w-4 shrink-0 text-[var(--accent)]" />
          <span>{banner.text}</span>
        </div>
      )}

      {loading ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载环境变量…' }} />
      ) : loadError ? (
        <RequestStateView
          state={{
            kind: loadError.isForbidden ? 'forbidden' : 'error',
            code: loadError.code,
            message: loadError.message,
            requestId: loadError.requestId,
            onRetry: () => void loadEnvVars(),
          }}
        />
      ) : items.length === 0 ? (
        <RequestStateView
          state={{
            kind: 'empty',
            title: '暂无个人环境变量',
            description: '点击「新增变量」添加明文参数或加密敏感变量（如第三方只读端点 Token）。',
          }}
        />
      ) : (
        <div data-testid="env-vars-list" className="divide-y divide-[var(--line)] rounded-2xl border border-[var(--line)] bg-[var(--sheet)]">
          {items.map((item) => (
            <div
              key={item.env_var_id}
              data-testid={`env-row-${item.key}`}
              className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5"
            >
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="flex items-center gap-2">
                  <span className="font-mono text-[13px] font-semibold">{item.key}</span>
                  <span
                    className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium ${
                      item.secret
                        ? 'bg-[var(--tint2)] text-[var(--ink)]'
                        : 'bg-[var(--rail)] text-[var(--muted)]'
                    }`}
                  >
                    {item.secret && <Lock className="h-3 w-3" />}
                    <span>{item.secret ? '敏感加密' : '明文'}</span>
                  </span>
                </div>
                <p className="text-xs text-[var(--muted)]">{item.has_value ? '已设置' : '未设置'}</p>
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  data-testid={`btn-edit-env-${item.key}`}
                  onClick={() => openEditModal(item)}
                  className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
                >
                  <Pencil className="h-3.5 w-3.5" />
                  <span>编辑</span>
                </button>
                <button
                  type="button"
                  data-testid={`btn-delete-env-${item.key}`}
                  onClick={() => setDeleteTarget(item)}
                  className="inline-flex items-center gap-1 rounded-[9px] border border-red-500/30 px-2.5 py-1.5 text-[12px] text-red-700 hover:bg-red-500/10 dark:text-red-300"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  <span>删除</span>
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Add / Edit Env Var Modal */}
      <AccessibleModal
        open={formOpen}
        title={editingKey ? `编辑变量 · ${editingKey}` : '新增个人环境变量'}
        description={
          editingKey
            ? '已保存的值不回显。留空保留原值，变更加密方式或敏感变量名时请重新输入。'
            : '请勿使用系统/鉴权/项目保留前缀（如 SEMANTICA_、AUTH_、LITELLM_、DTB_、MCP_、PATH）。'
        }
        onClose={requestClose}
      >
        <form
          data-testid="env-var-form-modal"
          onSubmit={(e) => void handleSaveEnvVar(e)}
          className="space-y-3.5"
        >
          <div>
            <label htmlFor="env-key-input" className="block text-[12px] font-medium">
              变量名 (Key)
            </label>
            <input
              id="env-key-input"
              data-testid="input-env-key"
              type="text"
              value={keyInput}
              onChange={(e) => setKeyInput(e.target.value)}
              placeholder="例如 CUSTOM_REPORT_TAG"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[13px]"
            />
            {keyError && (
              <p
                role="alert"
                data-testid="env-key-error"
                className="mt-1 text-[12px] text-red-700 dark:text-red-300"
              >
                {keyError}
              </p>
            )}
          </div>

          <label className="flex items-center gap-2 text-[13px]">
            <input
              type="checkbox"
              data-testid="checkbox-env-secret"
              checked={secretInput}
              disabled={!!editing?.secret}
              onChange={(e) => setSecretInput(e.target.checked)}
            />
            <span className="inline-flex items-center gap-1">
              <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" />
              <span>标记为敏感变量（AES-GCM 加密，不回显明文）</span>
            </span>
          </label>

          <div>
            <label htmlFor="env-value-input" className="block text-[12px] font-medium">
              {editingKey && secretInput ? '新变量值（留空保持原加密值不变）' : '变量值'}
            </label>
            <input
              id="env-value-input"
              data-testid="input-env-value"
              type={secretInput ? 'password' : 'text'}
              autoComplete="off"
              value={valueInput}
              onChange={(e) => setValueInput(e.target.value)}
              placeholder={
                editingKey && secretInput ? '留空保持原值，或输入新敏感值替换' : '输入变量值'
              }
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[13px]"
            />
          </div>

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              disabled={submitting}
              onClick={requestClose}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={submitting}
              data-testid="btn-submit-env-var"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white"
            >
              {submitting ? '保存中…' : '保存变量'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Delete Impact Confirmation Modal */}
      <AccessibleModal
        open={deleteTarget !== null}
        title={`确认删除变量「${deleteTarget?.key ?? ''}」？`}
        description="取消将保留原变量值与加密记录；确认删除后新建的问数会话将不再注入此变量。"
        onClose={() => !submitting && setDeleteTarget(null)}
      >
        <div data-testid="env-delete-confirm-modal" className="space-y-4 text-[13px]">
          <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3">
            影响说明：删除环境变量 <span className="font-mono font-semibold">{deleteTarget?.key}</span>{' '}
            不影响当前进行中的历史轮次，但新开启的会话与工具沙箱将无法读取该变量。
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              data-testid="btn-cancel-delete-env"
              disabled={submitting}
              onClick={() => setDeleteTarget(null)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5"
            >
              取消保留
            </button>
            <button
              type="button"
              data-testid="btn-confirm-delete-env"
              disabled={submitting}
              onClick={() => void handleConfirmDelete()}
              className="rounded-[9px] bg-red-600 px-4 py-1.5 font-medium text-white"
            >
              {submitting ? '删除中…' : '确认删除'}
            </button>
          </div>
        </div>
      </AccessibleModal>
    </section>
  );
}
