import { KeyRound, Lock, Plus } from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { reportUnauthorized, RequestGenerationGuard } from '../lib/apiClient';
import {
  fetchPersonalEnvVars,
  savePersonalEnvVars,
  type PersonalEnvVarItem,
  type PersonalEnvVarsData,
} from '../lib/workspaceApi';
import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';
import { FormActions, TextField } from './ui/FormControls';
import { useUnsavedChanges } from './UnsavedChanges';
import { PersonalDeleteDialog, PersonalItemActions } from './PersonalDeleteDialog';
import { AccessibleModal } from './AccessibleModal';
import { ActionBanner, RequestStateView, toErrorState, usePanelFeedback } from './RequestStateView';

interface PersonalEnvVarsPanelProps {
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

function unchangedVariable({ key, value, secret }: PersonalEnvVarItem) {
  return { key, value: secret ? undefined : value, secret };
}

function isValidEnvVarsSnapshot(
  data: unknown,
  expectedKeys?: ReadonlySet<string>,
): data is PersonalEnvVarsData {
  if (!data || typeof data !== 'object') return false;
  const snap = data as Partial<PersonalEnvVarsData>;
  if (
    typeof snap.version !== 'string' ||
    snap.version.trim().length === 0 ||
    !Array.isArray(snap.items) ||
    typeof snap.total !== 'number' ||
    !Number.isInteger(snap.total) ||
    snap.total !== snap.items.length
  ) {
    return false;
  }
  const seenUpper = new Set<string>();
  const exactKeys = new Set<string>();
  for (const it of snap.items) {
    if (
      !it ||
      typeof it !== 'object' ||
      typeof it.env_var_id !== 'string' ||
      it.env_var_id.trim().length === 0 ||
      typeof it.key !== 'string' ||
      it.key.trim().length === 0 ||
      typeof it.secret !== 'boolean' ||
      (!it.secret && typeof it.value !== 'string')
    ) {
      return false;
    }
    const upper = it.key.trim().toUpperCase();
    if (seenUpper.has(upper)) return false;
    seenUpper.add(upper);
    exactKeys.add(it.key);
  }
  if (expectedKeys) {
    if (exactKeys.size !== expectedKeys.size) return false;
    for (const k of expectedKeys) {
      if (!exactKeys.has(k)) return false;
    }
  }
  return true;
}

export function PersonalEnvVarsPanel({ onUnauthorized }: PersonalEnvVarsPanelProps) {
  const [snapshot, setSnapshot] = useState<PersonalEnvVarsData | null>(null);
  const items = snapshot?.items ?? [];
  const reservedPrefixes = snapshot?.reserved_prefixes ?? [];
  const [conflict, setConflict] = useState(false);
  const [conflictRequestId, setConflictRequestId] = useState<string | null>(null);
  const { loading, setLoading, loadError, setLoadError, banner, setBanner } = usePanelFeedback();

  // Add / Edit Modal
  const [formOpen, setFormOpen] = useState(false);
  const [target, setTarget] = useState<PersonalEnvVarItem | null>(null);
  const editingKey = target?.key ?? null;
  const [keyInput, setKeyInput] = useState('');
  const [valueInput, setValueInput] = useState('');
  const [secretInput, setSecretInput] = useState(true);
  const [keyError, setKeyError] = useState<string | null>(null);

  // Delete Confirm Modal
  const [deleteTarget, setDeleteTarget] = useState<PersonalEnvVarItem | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const editing = items.find(item => item.env_var_id === target?.env_var_id);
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
    if (!guardRef.current.isCurrent(generation)) {
      return;
    }
    setLoading(false);
    if (res.aborted) {
      setLoadError({
        ...toErrorState(res),
        code: res.code || 'ENV_VAR_LOAD_ABORTED',
        message: res.message || '刷新环境变量列表已中断，请重试。',
      });
      return;
    }
    if (reportUnauthorized(res, onUnauthorized)) return;
    if (!res.ok) {
      setLoadError({ ...toErrorState(res), code: res.code || 'ENV_VAR_LOAD_FAILED',
        message: res.message || '无法加载个人环境变量' });
      return;
    }
    if (!isValidEnvVarsSnapshot(res.data)) {
      setConflict(true);
      setConflictRequestId(res.requestId);
      setKeyError(`环境变量快照不完整或版本缺失，草稿已保留。请刷新列表后再保存。请求号 ${res.requestId ?? '未知'}`);
      return;
    }
    setSnapshot(res.data);
    setConflict(false);
    setConflictRequestId(null);
    setKeyError(null);
  }, [onUnauthorized]);

  useEffect(() => {
    const guard = guardRef.current;
    void loadEnvVars();
    return () => guard.abort();
  }, [loadEnvVars]);

  function openForm(item?: PersonalEnvVarItem) {
    setTarget(item ?? null);
    setKeyInput(item?.key ?? '');
    setValueInput('');
    setSecretInput(item?.secret ?? true);
    setKeyError(null);
    setFormOpen(true);
  }

  const handleSaveEnvVar = async (e: FormEvent) => {
    e.preventDefault();
    if (conflict || loading || submitting) return;
    if (!isValidEnvVarsSnapshot(snapshot)) {
      setConflict(true);
      setKeyError('环境变量版本缺失，草稿已保留。请刷新列表后再保存。');
      return;
    }
    if (target && (!editing || (editing.secret && !secretInput))) {
      setKeyError('原变量已删除、重建或改为敏感变量，请核对后重新编辑。草稿已保留。');
      return;
    }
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

    const nextPayload = items.map((item) => {
      if (!editingKey || item.key !== editingKey) return unchangedVariable(item);
      return {
        key: cleanedKey,
        value: valueInput || (item.secret || secretInput ? undefined : item.value),
        secret: secretInput,
      };
    });
    if (!editingKey) nextPayload.push({ key: cleanedKey, value: valueInput, secret: secretInput });

    const expectedKeys = new Set(nextPayload.map((item) => item.key));
    setSubmitting(true);
    setKeyError(null);
    const res = await savePersonalEnvVars(nextPayload, snapshot.version);
    setSubmitting(false);

    if (reportUnauthorized(res, onUnauthorized)) return;
    if (res.ok && !isValidEnvVarsSnapshot(res.data, expectedKeys)) {
      setConflict(true);
      setConflictRequestId(res.requestId);
      setKeyError(
        `保存响应快照不完整，草稿与原列表已保留。请刷新列表核对后再操作。请求号 ${res.requestId ?? '未知'}`,
      );
      return;
    }
    if (!res.ok || !res.data) {
      if (res.httpStatus === 409) {
        setConflict(true);
        setConflictRequestId(res.requestId);
        setKeyError(
          `环境变量已变化，草稿已保留。请刷新列表并核对后再保存。请求号 ${res.requestId ?? '未知'}`,
        );
        return;
      }
      setKeyError(`${res.code} · 保存失败，请检查名称和新值。请求号 ${res.requestId ?? '未知'}`);
      return;
    }
    setSnapshot(res.data);
    closeForm();
    setBanner({
      kind: 'ok',
      text: editingKey
        ? `已更新环境变量「${cleanedKey}」（仅注入后续新启动的会话）。`
        : `已新增环境变量「${cleanedKey}」。`,
    });
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget || !isValidEnvVarsSnapshot(snapshot) || conflict || submitting || loading) {
      return;
    }
    const remaining = items.filter((it) => it.key !== deleteTarget.key).map(unchangedVariable);
    const expectedKeys = new Set(remaining.map((item) => item.key));
    setSubmitting(true);
    const res = await savePersonalEnvVars(remaining, snapshot.version);
    setSubmitting(false);
    if (reportUnauthorized(res, onUnauthorized)) return;
    if (res.ok && !isValidEnvVarsSnapshot(res.data, expectedKeys)) {
      setConflict(true);
      setConflictRequestId(res.requestId);
      setDeleteTarget(null);
      return;
    }
    if (!res.ok || !res.data) {
      if (res.httpStatus === 409) {
        setConflict(true);
        setConflictRequestId(res.requestId);
      } else {
        setBanner({ kind: 'error', text: `${res.code}: ${res.message}（请求号 ${res.requestId ?? '未知'}）` });
      }
      setDeleteTarget(null);
      return;
    }
    const deletedKey = deleteTarget.key;
    setDeleteTarget(null);
    setSnapshot(res.data);
    setBanner({ kind: 'ok', text: `已移除环境变量「${deletedKey}」，新会话生效。` });
  };

  const refresh = <Button disabled={loading} onClick={() => void loadEnvVars()}>刷新变量列表</Button>;
  return (
    <Panel variant="section" data-testid="personal-env-vars-section" className="space-y-4" title="个人环境变量配置"
      description={<>仅显示名称和状态。敏感值加密保存，修改在新会话生效。系统保留前缀包括 <code>{reservedPrefixes.slice(0, 4).join(', ') || 'SEMANTICA_, AUTH_'}</code>，禁止覆盖 PATH 和鉴权变量。</>}
      actions={<Button variant="primary" leadingIcon={<Plus size={16} />} data-testid="btn-open-add-env"
        disabled={loading || !!loadError || conflict} onClick={() => openForm()}>新增变量</Button>}>

      <ActionBanner banner={banner} testId="env-action-banner" icon />

      {conflict && !formOpen ? (
        <div role="alert">
          环境变量已变化，请刷新列表后重试。{conflictRequestId ? ` 请求号 ${conflictRequestId}` : ''}{' '}
          {refresh}
        </div>
      ) : loading ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载环境变量…' }} />
      ) : loadError ? (
        <RequestStateView state={{ ...loadError, onRetry: () => void loadEnvVars() }} />
      ) : items.length === 0 ? (
        <RequestStateView
          state={{
            kind: 'empty',
            title: '暂无个人环境变量',
            description: '点击「新增变量」添加明文参数或加密敏感变量（如第三方只读端点 Token）。',
          }}
        />
      ) : (
        <TableContainer data-testid="env-vars-list" aria-label="个人环境变量">
          <table>
            <thead><tr><th scope="col">变量名</th><th scope="col">存储方式</th><th scope="col">状态</th><th scope="col" className="text-right">操作</th></tr></thead>
            <tbody>{items.map(item => <tr key={item.env_var_id} data-testid={`env-row-${item.key}`}>
              <th scope="row" className="min-w-32 font-mono font-semibold">{item.key}</th>
              <td><StatusBadge tone={item.secret ? 'info' : 'neutral'} icon={item.secret && <Lock size={13} />}>
                {item.secret ? '敏感加密' : '明文'}
              </StatusBadge></td>
              <td><StatusBadge dot tone={item.has_value ? 'green' : 'neutral'}>{item.has_value ? '已设置' : '未设置'}</StatusBadge></td>
              <td><div className="flex justify-end gap-2">
                <PersonalItemActions id={`env-${item.key}`} name={item.key} edit={() => openForm(item)} remove={() => setDeleteTarget(item)} />
              </div></td>
            </tr>)}</tbody>
          </table>
        </TableContainer>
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
          <fieldset disabled={submitting} className="min-w-0 space-y-3.5">
            <TextField
              id="env-key-input" data-testid="input-env-key" label="变量名 (Key)" size="medium" mono
              value={keyInput} onValue={setKeyInput}
              placeholder="例如 CUSTOM_REPORT_TAG"
              error={keyError && <span data-testid="env-key-error">{keyError}</span>}
            />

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

            <TextField
              id="env-value-input" data-testid="input-env-value"
              label={editingKey && secretInput ? '新变量值（留空保持原加密值不变）' : '变量值'} size="medium" mono
              type={secretInput ? 'password' : 'text'} autoComplete="off" value={valueInput}
              onValue={setValueInput}
              placeholder={editingKey && secretInput ? '留空保持原值，或输入新敏感值替换' : '输入变量值'}
            />
          </fieldset>

          {conflict && <div role="alert">{loadError && '刷新失败，请重试。'}{refresh}</div>}
          <FormActions submitId="btn-submit-env-var" onCancel={requestClose} pending={submitting}
            submitDisabled={submitting || loading || conflict} padding="pt-1">
            {submitting ? '保存中…' : '保存变量'}
          </FormActions>
        </form>
      </AccessibleModal>

      {/* Delete Impact Confirmation Modal */}
      <PersonalDeleteDialog kind="env"
        open={deleteTarget !== null}
        title={`确认删除变量「${deleteTarget?.key ?? ''}」？`}
        description="取消将保留原变量值与加密记录；确认删除后新建的问数会话将不再注入此变量。"
        submitting={submitting} cancel={() => setDeleteTarget(null)} confirm={handleConfirmDelete}
      >
        影响说明：删除环境变量 <span className="font-mono font-semibold">{deleteTarget?.key}</span>{' '}
        不影响当前进行中的历史轮次，但新开启的会话与工具沙箱将无法读取该变量。
      </PersonalDeleteDialog>
    </Panel>
  );
}
