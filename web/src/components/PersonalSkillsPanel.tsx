import {
  AlertTriangle,
  CheckCircle2,
  Eye,
  FileCode2,
  FolderArchive,
  Pencil,
  Plus,
  Trash2,
  Upload,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  createPersonalSkill,
  deletePersonalSkill,
  fetchPersonalSkills,
  updatePersonalSkill,
  uploadPersonalSkillPackage,
  type PersonalSkillItem,
  type SkillFileEntryModel,
  type SkillUploadPreviewData,
} from '../lib/workspaceApi';
import { useChatSessions } from './ChatSessions';
import { useUnsavedChanges } from './UnsavedChanges';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

type PendingImport = {
  name: string;
  digest: string;
  existingIds: Set<string>;
  previous?: {id: string; version: number};
};

function matchesImport(item: PersonalSkillItem, pending: PendingImport) {
  const previous = pending.previous;
  return !!item?.skill_id && item.name === pending.name && !!pending.digest &&
    item.content_sha256 === pending.digest && Number.isSafeInteger(item.version) &&
    (previous
      ? item.skill_id === previous.id && item.version > previous.version
      : item.version === 1 && !pending.existingIds.has(item.skill_id));
}

interface PersonalSkillsPanelProps {
  onImported?: (skillId: string) => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const DEFAULT_SKILL_MD = `---
name: my-analysis-skill
description: 自定义问数分析辅助技能。
---

# 技能说明

在生成口径说明前先列出关键业务假设。
`;

export function PersonalSkillsPanel({ onUnauthorized, onImported }: PersonalSkillsPanelProps) {
  const [skills, setSkills] = useState<PersonalSkillItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [banner, setBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  // Create Modal
  const [createOpen, setCreateOpen] = useState(false);
  const [createName, setCreateName] = useState('');
  const [createDesc, setCreateDesc] = useState('');
  const [createContent, setCreateContent] = useState(DEFAULT_SKILL_MD);
  const [createError, setCreateError] = useState<string | null>(null);

  // Edit Modal
  const [editTarget, setEditTarget] = useState<PersonalSkillItem | null>(null);
  const [editDesc, setEditDesc] = useState('');
  const [editContent, setEditContent] = useState('');
  const [editError, setEditError] = useState<string | null>(null);

  // Preview Modal
  const [previewSkill, setPreviewSkill] = useState<PersonalSkillItem | null>(null);
  const [selectedPreviewPath, setSelectedPreviewPath] = useState<string>('SKILL.md');

  // Upload / Archive Modal
  const [uploadOpen, setUploadOpen] = useState(false);
  const [pickedFiles, setPickedFiles] = useState<File[]>([]);
  const [uploadPreview, setUploadPreview] = useState<SkillUploadPreviewData | null>(null);
  const [uploadPreviewPath, setUploadPreviewPath] = useState<string>('SKILL.md');
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [renameInput, setRenameInput] = useState('');
  const [conflictActive, setConflictActive] = useState(false);

  // Delete Confirmation Modal
  const [deleteTarget, setDeleteTarget] = useState<PersonalSkillItem | null>(null);

  const {draft, setDraft, current, writable} = useChatSessions();
  const [pendingImport, setPendingImport] = useState<PendingImport | null>(null);
  const [importedId, setImportedId] = useState<string | null>(null);
  const [confirmOverwrite, setConfirmOverwrite] = useState(false);
  const [directorySupported] = useState(() => 'webkitdirectory' in document.createElement('input'));
  const dirty = (createOpen && (!!createName || !!createDesc || createContent !== DEFAULT_SKILL_MD)) ||
    (!!editTarget && (editDesc !== editTarget.description || editContent !== editTarget.skill_md_content)) ||
    (uploadOpen && pickedFiles.length > 0);
  useUnsavedChanges(dirty);
  const [submitting, setSubmitting] = useState(false);
  const canClose = () => !submitting && (!dirty || window.confirm('放弃未保存的技能更改？'));
  // Wait for the dirty form to unregister before navigating back to the composer.
  useEffect(() => {
    if (importedId && onImported) onImported(importedId);
  }, [importedId, onImported]);
  const cancelCreate = () => { if (canClose()) setCreateOpen(false); };
  const cancelEdit = () => { if (canClose()) setEditTarget(null); };
  const cancelUpload = () => { if (canClose()) closeUpload(); };
  function closeUpload() {
    setPendingImport(null);
    setPickedFiles([]);
    setUploadPreview(null);
    setUploadOpen(false);
    setConfirmOverwrite(false);
  }
  const guardRef = useRef(new RequestGenerationGuard());

  const loadSkills = useCallback(async () => {
    const { generation, signal } = guardRef.current.next();
    setLoading(true);
    setLoadError(null);
    const res = await fetchPersonalSkills(signal);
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
        code: res.code || 'SKILL_LOAD_FAILED',
        message: res.message || '无法加载个人技能列表',
        requestId: res.requestId,
        isForbidden: res.kind === 'forbidden',
      });
      return;
    }
    setSkills(res.data.items);
    return res.data.items;
  }, [onUnauthorized]);

  useEffect(() => {
    const guard = guardRef.current;
    void loadSkills();
    return () => guard.abort();
  }, [loadSkills]);

  const handleToggleEnabled = async (skill: PersonalSkillItem) => {
    const res = await updatePersonalSkill(skill.skill_id, { enabled: !skill.enabled });
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({ kind: 'error', text: `${res.code}: ${res.message}` });
      return;
    }
    setSkills((prev) => prev.map((s) => (s.skill_id === skill.skill_id ? res.data! : s)));
    setBanner({
      kind: 'ok',
      text: `技能「${res.data.name}」已${res.data.enabled ? '启用' : '停用'}（仅对新发起的会话轮次生效）。`,
    });
  };

  const handleCreateSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setCreateError(null);
    const res = await createPersonalSkill({
      name: createName,
      description: createDesc,
      content: createContent,
      enabled: true,
    });
    setSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setCreateError(`${res.code}: ${res.message}`);
      return;
    }
    setCreateOpen(false);
    setCreateName('');
    setCreateDesc('');
    setBanner({ kind: 'ok', text: `已新建个人技能「${res.data.name}」（v${res.data.version}）。` });
    await loadSkills();
  };

  const handleEditSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!editTarget) {
      return;
    }
    setSubmitting(true);
    setEditError(null);
    const res = await updatePersonalSkill(editTarget.skill_id, {
      description: editDesc,
      content: editContent,
    });
    setSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setEditError(`${res.code}: ${res.message}`);
      return;
    }
    setEditTarget(null);
    setBanner({
      kind: 'ok',
      text: `已更新技能「${res.data.name}」至 v${res.data.version}。`,
    });
    await loadSkills();
  };

  const handleFilesSelected = async (files: File[], mode: 'single' | 'directory' | 'zip') => {
    setPickedFiles(files);
    setUploadError(null);
    setConflictActive(false);
    setUploadPreview(null);
    if (!files.length) return;
    if (mode === 'single' && (files.length !== 1 || files[0].name !== 'SKILL.md')) return setUploadError('请选择一个名为 SKILL.md 的文件。');
    if (mode === 'zip' && (files.length !== 1 || !/\.zip$/i.test(files[0].name))) return setUploadError('请选择一个 ZIP 压缩包。');
    if (mode === 'directory' && files.some(file => !file.webkitRelativePath)) return setUploadError('无法读取目录相对路径，请改用 ZIP。');
    setSubmitting(true);
    const res = await uploadPersonalSkillPackage({
      files,
      previewOnly: true,
    });
    setSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data?.preview) {
      setUploadError(`无法预览，请检查文件格式和大小。请求号 ${res.requestId ?? '未知'}`);
      return;
    }
    setUploadPreview(res.data.preview);
    setUploadPreviewPath('SKILL.md');
    setRenameInput(res.data.preview.suggested_rename);
    setConflictActive(res.data.preview.conflict);
  };

  function finishImport(skill: PersonalSkillItem) {
    closeUpload();
    setConflictActive(false);
    setBanner({ kind:'ok', text:`技能包「${skill.name}」（v${skill.version}，共 ${skill.file_count} 个文件）已导入。` });
    if (onImported) setImportedId(skill.skill_id);
  }

  async function reconcileImport(pending: PendingImport) {
    setSubmitting(true);
    const items = await loadSkills();
    setSubmitting(false);
    const saved = items?.find(item => matchesImport(item, pending));
    if (saved) finishImport(saved);
  }

  const submitUpload = async (strategy: 'error' | 'overwrite' | 'rename') => {
    if (pendingImport || submitting || !uploadPreview || (strategy === 'overwrite' && !confirmOverwrite)) return;
    const pending: PendingImport = {
      name: strategy === 'rename' ? renameInput.trim() : uploadPreview.name,
      digest: uploadPreview.content_sha256,
      existingIds: new Set(skills.map(item => item.skill_id)),
    };
    if (strategy === 'overwrite') {
      if (!uploadPreview.existing_skill_id || !uploadPreview.existing_version) {
        setConfirmOverwrite(false);
        setUploadError('原技能版本未知，请重新选择文件并预览。');
        return;
      }
      pending.previous = {id: uploadPreview.existing_skill_id, version: uploadPreview.existing_version};
    }
    setConfirmOverwrite(false);
    if (pickedFiles.length === 0) {
      setUploadError('请先选择 SKILL.md、文件夹或 .zip 压缩包。');
      return;
    }
    setSubmitting(true);
    setUploadError(null);
    const res = await uploadPersonalSkillPackage({
      files: pickedFiles,
      conflictStrategy: strategy,
      customName: strategy === 'rename' ? pending.name : undefined,
      previewOnly: false,
      enabled: true,
    });
    setSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.aborted) return;
    if (res.ok && res.data?.mode === 'saved' && res.data.skill && matchesImport(res.data.skill, pending)) {
      finishImport(res.data.skill);
      if (!onImported) await loadSkills();
      return;
    }
    if (res.httpStatus >= 400 && res.httpStatus < 500 && res.httpStatus !== 408) {
      if (res.code === 'SKILL_NAME_CONFLICT') {
        setConflictActive(true);
      }
      setUploadError(res.code === 'SKILL_NAME_CONFLICT' ? '名称已被占用，请换一个名称或重新预览。' : `导入失败，旧版未变。请求号 ${res.requestId ?? '未知'}`);
      return;
    }
    setPendingImport(pending);
    await reconcileImport(pending);
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) {
      return;
    }
    setSubmitting(true);
    const res = await deletePersonalSkill(deleteTarget.skill_id);
    setSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok) {
      setBanner({ kind: 'error', text: `${res.code}: ${res.message}` });
      setDeleteTarget(null);
      return;
    }
    const deletedName = deleteTarget.name;
    setDeleteTarget(null);
    setBanner({ kind: 'ok', text: `已删除个人技能「${deletedName}」。` });
    await loadSkills();
  };

  const activePreviewFile: SkillFileEntryModel | null = previewSkill
    ? (previewSkill.files.find((f) => f.path === selectedPreviewPath) ?? previewSkill.files[0] ?? null)
    : null;

  const activeUploadPreviewFile: SkillFileEntryModel | null = uploadPreview
    ? (uploadPreview.files.find((f) => f.path === uploadPreviewPath) ??
      uploadPreview.files[0] ??
      null)
    : null;

  return (
    <section data-testid="personal-skills-section" className="space-y-4">
      {/* Header Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        <div>
          <h2 className="text-[17px] font-semibold">个人 Skill 技能包管理</h2>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">
            个人技能按登录账号严格隔离，仅当前用户可见与挂载；启停状态在下次问数或新建会话轮次时固定生效。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="btn-open-create-skill"
            onClick={() => {
              setCreateName('');
              setCreateDesc('');
              setCreateContent(DEFAULT_SKILL_MD);
              setCreateError(null);
              setCreateOpen(true);
            }}
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建技能</span>
          </button>

          <button
            type="button"
            data-testid="btn-open-upload-skill"
            onClick={() => {
              setPickedFiles([]);
              setUploadPreview(null);
              setUploadError(null);
              setConflictActive(false);
              setUploadOpen(true);
            }}
            className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
          >
            <Upload className="h-3.5 w-3.5" />
            <span>导入 SKILL.md、目录或 ZIP</span>
          </button>
        </div>
      </div>

      {banner && (
        <div
          data-testid="skills-action-banner"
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
        <RequestStateView state={{ kind: 'loading', label: '正在加载个人技能列表…' }} />
      ) : loadError ? (
        <RequestStateView
          state={{
            kind: loadError.isForbidden ? 'forbidden' : 'error',
            code: loadError.code,
            message: loadError.message,
            requestId: loadError.requestId,
            onRetry: () => void loadSkills(),
          }}
        />
      ) : skills.length === 0 ? (
        <RequestStateView
          state={{
            kind: 'empty',
            title: '暂无个人 Skill',
            description: '在线编写 SKILL.md，或导入单文件、目录或 ZIP。',
          }}
        />
      ) : (
        <div data-testid="skills-list" className="space-y-3">
          {skills.map((skill) => {
            const pinned = draft.skills?.find(item => item.skill_id === skill.skill_id);
            const selected = pinned?.version === skill.version;
            return (
            <div
              key={skill.skill_id}
              data-testid={`skill-card-${skill.name}`}
              className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4"
            >
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-[14px] font-semibold">{skill.name}</span>
                  <span className="rounded bg-[var(--rail)] px-2 py-0.5 font-mono text-[11px] text-[var(--muted)]">
                    v{skill.version} · {skill.source_type} · {skill.file_count} 文件
                  </span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                      skill.enabled
                        ? 'bg-[var(--tint)] text-[var(--accent)]'
                        : 'bg-[var(--rail)] text-[var(--muted)]'
                    }`}
                  >
                    {skill.enabled ? '已启用' : '已停用'}
                  </span>
                </div>
                <p className="text-[13px] text-[var(--muted)]">{skill.description}</p>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {writable && skill.enabled && current?.lifecycle !== 'archived' && <button type="button" aria-pressed={selected}
                  disabled={!pinned && (draft.skills?.length ?? 0) >= 5}
                  className="rounded-lg border border-[var(--line)] px-3 py-1.5 text-xs aria-pressed:bg-[var(--tint)] disabled:opacity-50"
                  onClick={() => {
                    const other = (draft.skills ?? []).filter(item => item.skill_id !== skill.skill_id);
                    setDraft({...draft, skills: selected ? other : [...other, {skill_id: skill.skill_id, version: skill.version}]});
                  }}>
                  {selected ? `本轮已选 v${skill.version}` : pinned ? `从 v${pinned.version} 切换至 v${skill.version}` : `本轮选用 v${skill.version}`}
                </button>}
                <button
                  type="button"
                  aria-pressed={skill.enabled}
                  data-testid={`toggle-skill-${skill.name}`}
                  onClick={() => void handleToggleEnabled(skill)}
                  className={`rounded-[9px] border px-3 py-1.5 text-[12px] font-medium ${
                    skill.enabled
                      ? 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--accent)]'
                      : 'border-[var(--line)] bg-[var(--paper)] text-[var(--ink)]'
                  }`}
                >
                  {skill.enabled ? '停用' : '启用'}
                </button>

                <button
                  type="button"
                  data-testid={`btn-preview-skill-${skill.name}`}
                  onClick={() => {
                    setPreviewSkill(skill);
                    setSelectedPreviewPath('SKILL.md');
                  }}
                  className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
                >
                  <Eye className="h-3.5 w-3.5" />
                  <span>预览目录</span>
                </button>

                <button
                  type="button"
                  data-testid={`btn-edit-skill-${skill.name}`}
                  onClick={() => {
                    setEditTarget(skill);
                    setEditDesc(skill.description);
                    setEditContent(skill.skill_md_content);
                    setEditError(null);
                  }}
                  className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
                >
                  <Pencil className="h-3.5 w-3.5" />
                  <span>编辑</span>
                </button>

                <button
                  type="button"
                  data-testid={`btn-delete-skill-${skill.name}`}
                  onClick={() => setDeleteTarget(skill)}
                  className="inline-flex items-center gap-1 rounded-[9px] border border-red-500/30 px-2.5 py-1.5 text-[12px] text-red-700 hover:bg-red-500/10 dark:text-red-300"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  <span>删除</span>
                </button>
              </div>
            </div>
          );})}
        </div>
      )}

      {/* Create Skill Modal */}
      <AccessibleModal
        open={createOpen}
        maxWidthClass="max-w-2xl"
        title="新建个人 Skill"
        description="仅需填写技能名称与 SKILL.md 正文，重名时将拦截并保留已有技能。"
        onClose={cancelCreate}
      >
        <form
          data-testid="skill-create-modal"
          onSubmit={(e) => void handleCreateSubmit(e)}
          className="space-y-3"
        >
          {createError && (
            <div
              role="alert"
              data-testid="skill-create-error"
              className="rounded-xl border border-red-500/35 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {createError}
            </div>
          )}

          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="skill-create-name" className="block text-[12px] font-medium">
                技能名称
              </label>
              <input
                id="skill-create-name"
                data-testid="input-skill-create-name"
                type="text"
                required
                value={createName}
                onChange={(e) => setCreateName(e.target.value)}
                placeholder="例如 airline-refund-helper"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[13px]"
              />
            </div>

            <div>
              <label htmlFor="skill-create-desc" className="block text-[12px] font-medium">
                简介说明
              </label>
              <input
                id="skill-create-desc"
                data-testid="input-skill-create-desc"
                type="text"
                value={createDesc}
                onChange={(e) => setCreateDesc(e.target.value)}
                placeholder="简要说明适用场景"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
              />
            </div>
          </div>

          <div>
            <label htmlFor="skill-create-content" className="block text-[12px] font-medium">
              SKILL.md 正文
            </label>
            <textarea
              id="skill-create-content"
              data-testid="textarea-skill-create-content"
              rows={8}
              required
              value={createContent}
              onChange={(e) => setCreateContent(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]"
            />
          </div>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              disabled={submitting}
              onClick={cancelCreate}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={submitting}
              data-testid="btn-submit-create-skill"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white"
            >
              {submitting ? '创建中…' : '创建技能'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Edit Skill Modal */}
      <AccessibleModal
        open={editTarget !== null}
        maxWidthClass="max-w-2xl"
        title={`编辑技能 · ${editTarget?.name ?? ''}`}
        description="修改简介或 SKILL.md 内容，保存后递增版本号；未修改的附件文件自动保留。"
        onClose={cancelEdit}
      >
        <form
          data-testid="skill-edit-modal"
          onSubmit={(e) => void handleEditSubmit(e)}
          className="space-y-3"
        >
          {editError && (
            <div
              role="alert"
              className="rounded-xl border border-red-500/35 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {editError}
            </div>
          )}

          <div>
            <label htmlFor="skill-edit-desc" className="block text-[12px] font-medium">
              简介说明
            </label>
            <input
              id="skill-edit-desc"
              data-testid="input-skill-edit-desc"
              type="text"
              value={editDesc}
              onChange={(e) => setEditDesc(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
            />
          </div>

          <div>
            <label htmlFor="skill-edit-content" className="block text-[12px] font-medium">
              SKILL.md 正文
            </label>
            <textarea
              id="skill-edit-content"
              data-testid="textarea-skill-edit-content"
              rows={9}
              required
              value={editContent}
              onChange={(e) => setEditContent(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]"
            />
          </div>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              disabled={submitting}
              onClick={cancelEdit}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={submitting}
              data-testid="btn-submit-edit-skill"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white"
            >
              {submitting ? '保存中…' : '保存修改'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Preview Directory & Files Modal */}
      <AccessibleModal
        open={previewSkill !== null}
        maxWidthClass="max-w-3xl"
        title={`技能目录预览 · ${previewSkill?.name ?? ''}`}
        description="只读预览文件树与文本正文；二进制资产仅展示摘要而不执行。"
        onClose={() => setPreviewSkill(null)}
      >
        {previewSkill && (
          <div data-testid="skill-preview-modal" className="grid gap-3 sm:grid-cols-12">
            <div className="space-y-1 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-2.5 sm:col-span-5">
              {previewSkill.files.map((f) => (
                <button
                  key={f.path}
                  type="button"
                  data-testid={`preview-file-${f.path}`}
                  onClick={() => setSelectedPreviewPath(f.path)}
                  className={`flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left font-mono text-[12px] ${
                    activePreviewFile?.path === f.path
                      ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                      : 'hover:bg-[var(--hover)]'
                  }`}
                >
                  <span className="truncate">{f.path}</span>
                  <span className="shrink-0 text-[10px] text-[var(--muted)]">
                    {f.size_bytes}B
                  </span>
                </button>
              ))}
            </div>
            <div className="sm:col-span-7">
              <pre
                data-testid="skill-preview-content"
                className="max-h-72 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]"
              >
                {activePreviewFile?.is_text
                  ? (activePreviewFile.preview_text ?? '')
                  : '[二进制或非 UTF-8 文件内容不可预览]'}
              </pre>
            </div>
            <div className="flex justify-end sm:col-span-12">
              <button
                type="button"
                onClick={() => setPreviewSkill(null)}
                className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
              >
                关闭
              </button>
            </div>
          </div>
        )}
      </AccessibleModal>

      {/* Upload File / Directory / ZIP Modal with Preview & Conflict Resolution */}
      <AccessibleModal
        open={uploadOpen}
        maxWidthClass="max-w-3xl"
        title="上传 Skill 文件、目录或 ZIP 压缩包"
        description="上传前先解析预览目录树与安全校验；异常路径、符号链接、超限体积或失败的覆盖操作均不会影响旧版。"
        onClose={cancelUpload}
      >
        <div data-testid="skill-upload-modal" className="space-y-3.5">
          <fieldset disabled={submitting || !!pendingImport} className="grid min-w-0 gap-3 text-sm sm:grid-cols-3">
            <label className="min-w-0">单个 SKILL.md
              <input type="file" accept=".md" className="block w-full" onChange={e => void handleFilesSelected(Array.from(e.target.files ?? []), 'single')} />
            </label>
            {directorySupported ? <label className="min-w-0">技能目录
              <input type="file" multiple {...{webkitdirectory: ''}} className="block w-full"
                onChange={e => void handleFilesSelected(Array.from(e.target.files ?? []), 'directory')} />
            </label> : <p>浏览器不支持目录上传，请将目录压缩为 ZIP 后导入。</p>}
            <label className="min-w-0">ZIP 压缩包
              <input type="file" accept=".zip" data-testid="input-skill-upload-files" className="block w-full"
                onChange={e => void handleFilesSelected(Array.from(e.target.files ?? []), 'zip')} />
            </label>
          </fieldset>

          {pendingImport && <div role="status" className="space-y-2 rounded-lg bg-[var(--tint)] p-3 text-sm">
            <p>「{pendingImport.name}」导入结果未确认，可能已写入。请核对技能列表，避免重复提交。</p>
            <button type="button" disabled={submitting} className="underline" onClick={() => void reconcileImport(pendingImport)}>
              {submitting ? '正在核对…' : '重新核对技能列表'}
            </button>
          </div>}
          {uploadError && (
            <div
              role="alert"
              data-testid="skill-upload-error"
              className="rounded-xl border border-red-500/35 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {uploadError}
            </div>
          )}

          {uploadPreview && (
            <div
              data-testid="skill-upload-preview"
              className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
                <span className="inline-flex items-center gap-1.5 font-mono font-semibold">
                  <FolderArchive className="h-4 w-4 text-[var(--accent)]" />
                  <span>
                    {uploadPreview.name} ({uploadPreview.source_type} · {uploadPreview.files.length}{' '}
                    文件 · {uploadPreview.total_size_bytes} bytes)
                  </span>
                </span>
                <span className="font-mono text-[11px] text-[var(--muted)]">
                  sha256: {uploadPreview.content_sha256.slice(0, 12)}
                </span>
              </div>

              <div className="grid gap-2 sm:grid-cols-12">
                <div className="max-h-44 space-y-1 overflow-y-auto rounded-lg bg-[var(--paper)] p-2 sm:col-span-5">
                  {uploadPreview.files.map((f) => (
                    <button
                      key={f.path}
                      type="button"
                      onClick={() => setUploadPreviewPath(f.path)}
                      className={`flex w-full items-center gap-1.5 rounded px-2 py-1 text-left font-mono text-[11px] ${
                        activeUploadPreviewFile?.path === f.path
                          ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                          : 'hover:bg-[var(--hover)]'
                      }`}
                    >
                      <FileCode2 className="h-3 w-3 shrink-0" />
                      <span className="truncate">{f.path}</span>
                    </button>
                  ))}
                </div>
                <pre className="max-h-44 overflow-auto rounded-lg bg-[var(--paper)] p-2.5 font-mono text-[11px] sm:col-span-7">
                  {activeUploadPreviewFile?.is_text
                    ? (activeUploadPreviewFile.preview_text ?? '')
                    : '[非文本文件]'}
                </pre>
              </div>
            </div>
          )}

          {conflictActive && uploadPreview && (
            <div
              data-testid="skill-conflict-box"
              role="alert"
              className="space-y-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-[12px]"
            >
              <div className="flex items-start gap-2 font-semibold text-amber-950 dark:text-amber-200">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <span>
                  检测到同名技能「{uploadPreview.name}」（当前线上为 v
                  {uploadPreview.existing_version ?? '未知'}）。覆盖会创建新版，历史轮次不变。改名可保留两个技能。
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  type="text"
                  aria-label="改名后的技能名称"
                  data-testid="input-skill-rename"
                  disabled={submitting || !!pendingImport}
                  value={renameInput}
                  onChange={(e) => setRenameInput(e.target.value)}
                  className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1 font-mono text-[12px]"
                />
                <button
                  type="button"
                  data-testid="btn-conflict-rename"
                  disabled={submitting || !!pendingImport || !renameInput.trim() || renameInput.trim() === uploadPreview.name}
                  onClick={() => void submitUpload('rename')}
                  className="rounded-[9px] bg-[var(--primary)] px-3 py-1 text-[12px] font-medium text-white"
                >
                  改名导入（保留旧版）
                </button>
                <button
                  type="button"
                  data-testid="btn-conflict-overwrite"
                  disabled={submitting || !!pendingImport}
                  onClick={() => setConfirmOverwrite(true)}
                  className="rounded-[9px] border border-red-500/40 bg-red-600 px-3 py-1 text-[12px] font-medium text-white"
                >
                  确认覆盖原技能
                </button>
              </div>
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              disabled={submitting}
              data-testid="btn-cancel-upload-skill"
              onClick={cancelUpload}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              取消
            </button>
            {!conflictActive && (
              <button
                type="button"
                disabled={submitting || !!pendingImport || !uploadPreview}
                data-testid="btn-submit-upload-skill"
                onClick={() => void submitUpload('error')}
                className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white disabled:opacity-50"
              >
                {submitting ? '导入中…' : '确认导入'}
              </button>
            )}
          </div>
        </div>
      </AccessibleModal>

      <AccessibleModal open={confirmOverwrite} title={`覆盖技能「${uploadPreview?.name}」？`}
        description="此操作将替换整个技能目录并启用新版。已挂载的历史轮次保持原版本。" onClose={() => setConfirmOverwrite(false)}>
        <div className="flex justify-end gap-3 text-sm">
          <button data-initial-focus onClick={() => setConfirmOverwrite(false)}>取消</button>
          <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white" onClick={() => void submitUpload('overwrite')}>确认覆盖</button>
        </div>
      </AccessibleModal>

      {/* Delete Impact Confirmation Modal */}
      <AccessibleModal
        open={deleteTarget !== null}
        title={`确认删除技能「${deleteTarget?.name ?? ''}」？`}
        description="取消将完整保留技能包；确认删除后新会话将无法再挂载此技能。"
        onClose={() => !submitting && setDeleteTarget(null)}
      >
        <div data-testid="skill-delete-confirm-modal" className="space-y-4 text-[13px]">
          <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3">
            影响说明：已启动的历史会话按轮次固定当时版本，新会话与下次构建将不再加载「
            <span className="font-mono font-semibold">{deleteTarget?.name}</span>」。
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              data-testid="btn-cancel-delete-skill"
              disabled={submitting}
              onClick={() => setDeleteTarget(null)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5"
            >
              取消保留
            </button>
            <button
              type="button"
              data-testid="btn-confirm-delete-skill"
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
