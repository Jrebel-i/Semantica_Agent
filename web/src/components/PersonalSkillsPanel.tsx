import {
  AlertTriangle,
  Eye,
  FileCode2,
  FolderArchive,
  Plus,
  Upload,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { reportUnauthorized, RequestGenerationGuard } from '../lib/apiClient';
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
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { FormActions, FormError, TextareaField, TextField } from './ui/FormControls';
import { useChatSessions } from './ChatSessions';
import { useUnsavedChanges } from './UnsavedChanges';
import { PersonalDeleteDialog, PersonalItemActions } from './PersonalDeleteDialog';
import { AccessibleModal } from './AccessibleModal';
import { ActionBanner, RequestStateView, toErrorState, usePanelFeedback } from './RequestStateView';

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
      ? item.skill_id === previous.id && item.version === previous.version + 1
      : item.version === 1 && !pending.existingIds.has(item.skill_id));
}

function isValidSkillFile(entry: unknown): entry is SkillFileEntryModel {
  if (!entry || typeof entry !== 'object') return false;
  const f = entry as Partial<SkillFileEntryModel>;
  return (
    typeof f.path === 'string' &&
    f.path.trim().length > 0 &&
    typeof f.size_bytes === 'number' &&
    Number.isInteger(f.size_bytes) &&
    f.size_bytes >= 0 &&
    typeof f.is_text === 'boolean' &&
    (f.preview_text === undefined || f.preview_text === null || typeof f.preview_text === 'string')
  );
}

function isValidSkillRow(
  item: unknown,
  expectedId?: string,
  minVersion = 1,
): item is PersonalSkillItem {
  if (!item || typeof item !== 'object') return false;
  const row = item as Partial<PersonalSkillItem>;
  return (
    typeof row.skill_id === 'string' &&
    row.skill_id.trim().length > 0 &&
    (!expectedId || row.skill_id === expectedId) &&
    typeof row.name === 'string' &&
    row.name.trim().length > 0 &&
    typeof row.enabled === 'boolean' &&
    Number.isInteger(row.version) &&
    (row.version as number) >= minVersion &&
    Array.isArray(row.files) &&
    row.files.every(isValidSkillFile)
  );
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

const fileInputClass = 'mt-2 block w-full text-[12px] file:cursor-pointer file:rounded-lg file:border-0 file:bg-[var(--tint)] file:p-2 file:text-[var(--accent)]';

export function PersonalSkillsPanel({ onUnauthorized, onImported }: PersonalSkillsPanelProps) {
  const [skills, setSkills] = useState<PersonalSkillItem[]>([]);
  const { loading, setLoading, loadError, setLoadError, banner, setBanner } = usePanelFeedback();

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
    setNeedsPreview(false);
    setPendingImport(null);
    setPickedFiles([]);
    setUploadPreview(null);
    setUploadOpen(false);
    setConfirmOverwrite(false);
  }
  const guardRef = useRef(new RequestGenerationGuard());
  const toggleRequests = useRef(new Map<string, symbol>());
  const toggleVersionsRef = useRef(new Map<string, number>());
  const knownVersionsRef = useRef(new Map<string, number>());
  const uncertainIdsRef = useRef(new Set<string>());
  const [toggling, setToggling] = useState(new Set<string>());
  const [uncertainToggles, setUncertainToggles] = useState<
    Record<string, { name: string; requestId: string | null; checking: boolean }>
  >({});
  const [needsPreview, setNeedsPreview] = useState(false);

  const recordConfirmedSkill = useCallback(
    (row: unknown, options?: { startedToggleVersion?: number }) => {
      if (isValidSkillRow(row)) {
        const prevVersion = knownVersionsRef.current.get(row.skill_id) ?? 0;
        if (row.version > prevVersion) knownVersionsRef.current.set(row.skill_id, row.version);
        setSkills((prev) => {
          const exists = prev.some((item) => item.skill_id === row.skill_id);
          if (!exists) return [...prev, row];
          const currentToggleVersion = toggleVersionsRef.current.get(row.skill_id) ?? 0;
          const newerToggleApplied =
            options?.startedToggleVersion !== undefined &&
            currentToggleVersion > options.startedToggleVersion;
          return prev.map((item) => {
            if (item.skill_id !== row.skill_id) return item;
            if (item.version > row.version) return item;
            if (item.version === row.version && newerToggleApplied) {
              return { ...row, enabled: item.enabled };
            }
            return row;
          });
        });
        return;
      }
      if (row && typeof row === 'object') {
        const partial = row as Partial<PersonalSkillItem>;
        if (typeof partial.skill_id === 'string' && Number.isInteger(partial.version)) {
          const prevVersion = knownVersionsRef.current.get(partial.skill_id) ?? 0;
          if ((partial.version as number) > prevVersion) {
            knownVersionsRef.current.set(partial.skill_id, partial.version as number);
          }
        }
      }
    },
    [],
  );

  const loadSkills = useCallback(
    async (options?: { preserveListOnError?: boolean; silentLoading?: boolean }) => {
      const preserveListOnError = options?.preserveListOnError ?? false;
      const silentLoading = options?.silentLoading ?? preserveListOnError;
      const { generation, signal } = guardRef.current.next();
      const startedToggleVersions = new Map(toggleVersionsRef.current);
      if (!silentLoading) {
        setLoading(true);
        setLoadError(null);
      }
      const res = await fetchPersonalSkills(signal);
      if (!guardRef.current.isCurrent(generation)) {
        return;
      }
      // Always end any active loading indicator when the current generation settles (even on abort).
      setLoading(false);
      if (res.aborted) {
        if (!preserveListOnError) {
          setLoadError({
            ...toErrorState(res),
            code: res.code || 'SKILL_LOAD_ABORTED',
            message: res.message || '加载个人技能列表已中断，请重试。',
          });
        }
        setUncertainToggles((prev) => {
          const entries = Object.entries(prev);
          if (!entries.some(([, item]) => item.checking)) return prev;
          return Object.fromEntries(entries.map(([id, item]) => [id, { ...item, checking: false }]));
        });
        return;
      }
      if (reportUnauthorized(res, onUnauthorized)) return;
      const seenSkillIds = new Set<string>();
      const itemsValid =
        res.ok &&
        !!res.data &&
        Array.isArray(res.data.items) &&
        typeof res.data.total === 'number' &&
        Number.isInteger(res.data.total) &&
        res.data.total === res.data.items.length &&
        res.data.items.every((item) => {
          const id =
            item && typeof item === 'object' && typeof item.skill_id === 'string'
              ? item.skill_id
              : '';
          if (!id || seenSkillIds.has(id)) return false;
          seenSkillIds.add(id);
          return isValidSkillRow(item, undefined, knownVersionsRef.current.get(id) ?? 1);
        });
      if (!itemsValid || !res.data) {
        if (!preserveListOnError) {
          setLoadError({
            ...toErrorState(res),
            code: res.code || 'SKILL_LOAD_FAILED',
            message: res.message || '无法加载个人技能列表',
          });
        }
        setUncertainToggles((prev) => {
          const entries = Object.entries(prev);
          if (!entries.some(([, item]) => item.checking)) return prev;
          return Object.fromEntries(entries.map(([id, item]) => [id, { ...item, checking: false }]));
        });
        return;
      }
      const incoming = res.data.items;
      const incomingIds = new Set(incoming.map((item) => item.skill_id));
      for (const item of incoming) {
        const prevVersion = knownVersionsRef.current.get(item.skill_id) ?? 0;
        if (item.version > prevVersion) knownVersionsRef.current.set(item.skill_id, item.version);
      }
      const reconciledIds = new Set<string>();
      for (const id of Array.from(uncertainIdsRef.current)) {
        if (!toggleRequests.current.has(id) && incomingIds.has(id)) {
          uncertainIdsRef.current.delete(id);
          reconciledIds.add(id);
        }
      }
      const preBumpToggleVersions = new Map(toggleVersionsRef.current);
      for (const id of reconciledIds) {
        toggleVersionsRef.current.set(id, (toggleVersionsRef.current.get(id) ?? 0) + 1);
      }
      setLoadError(null);
      setSkills((prev) => {
        const prevById = new Map(prev.map((item) => [item.skill_id, item]));
        const merged = incoming.map((item) => {
          const currentToggleVersion = preBumpToggleVersions.get(item.skill_id) ?? 0;
          const startedToggleVersion = startedToggleVersions.get(item.skill_id) ?? 0;
          if (currentToggleVersion > startedToggleVersion) {
            const local = prevById.get(item.skill_id);
            if (local && local.version >= item.version) {
              return local;
            }
          }
          return item;
        });
        // Preserve any locally known row whose toggle is in-flight, unconfirmed, or settled
        // newer than this GET when absent from a stale list response.
        const protectedIds = new Set<string>([
          ...uncertainIdsRef.current,
          ...toggleRequests.current.keys(),
        ]);
        for (const [id, currentToggleVersion] of preBumpToggleVersions.entries()) {
          if (currentToggleVersion > (startedToggleVersions.get(id) ?? 0)) {
            protectedIds.add(id);
          }
        }
        for (const id of protectedIds) {
          if (!incomingIds.has(id)) {
            const local = prevById.get(id);
            if (local) merged.push(local);
          }
        }
        return merged;
      });
      setUncertainToggles((prev) => {
        const next: Record<string, { name: string; requestId: string | null; checking: boolean }> = {};
        let changed = false;
        for (const [id, entry] of Object.entries(prev)) {
          if (uncertainIdsRef.current.has(id)) {
            next[id] = entry.checking ? { ...entry, checking: false } : entry;
            if (entry.checking) changed = true;
          } else {
            changed = true;
          }
        }
        return changed ? next : prev;
      });
      return incoming;
    },
    [onUnauthorized],
  );

  useEffect(() => {
    const guard = guardRef.current;
    void loadSkills();
    return () => guard.abort();
  }, [loadSkills]);

  useEffect(() => {
    const requests = toggleRequests.current;
    const uncertain = uncertainIdsRef.current;
    return () => {
      requests.clear();
      uncertain.clear();
    };
  }, []);

  const reconcileToggle = useCallback(
    async (id: string, name: string, requestId: string | null) => {
      setUncertainToggles((prev) => ({
        ...prev,
        [id]: { name, requestId, checking: true },
      }));
      const items = await loadSkills({ preserveListOnError: true });
      const currentSkill = items?.find((item) => item.skill_id === id);
      if (!currentSkill || uncertainIdsRef.current.has(id)) {
        if (uncertainIdsRef.current.has(id)) {
          setUncertainToggles((prev) =>
            prev[id] ? { ...prev, [id]: { ...prev[id], checking: false } } : prev,
          );
        }
        return;
      }
      setBanner({
        kind: 'ok',
        text: `技能「${currentSkill.name}」状态已回读确认：当前${currentSkill.enabled ? '已启用' : '已停用'}。`,
      });
    },
    [loadSkills, setBanner],
  );

  const handleToggleEnabled = async (skill: PersonalSkillItem) => {
    const id = skill.skill_id;
    const requests = toggleRequests.current;
    if (requests.has(id) || uncertainIdsRef.current.has(id)) return;
    const generation = Symbol(id);
    requests.set(id, generation);
    setToggling(new Set(requests.keys()));
    const res = await updatePersonalSkill(id, { enabled: !skill.enabled });
    if (requests.get(id) !== generation) return;
    if (reportUnauthorized(res, onUnauthorized)) {
      requests.delete(id);
      setToggling(new Set(requests.keys()));
      return;
    }
    const definiteClientError =
      !res.ok && res.httpStatus >= 400 && res.httpStatus < 500 && res.httpStatus !== 408;
    if (definiteClientError) {
      requests.delete(id);
      setToggling(new Set(requests.keys()));
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}（请求号 ${res.requestId ?? '未知'}）`,
      });
      return;
    }
    const minVersion = Math.max(skill.version, knownVersionsRef.current.get(id) ?? 1);
    if (!res.ok || !isValidSkillRow(res.data, id, minVersion)) {
      uncertainIdsRef.current.add(id);
      requests.delete(id);
      setToggling(new Set(requests.keys()));
      setBanner(null);
      await reconcileToggle(id, skill.name, res.requestId);
      return;
    }
    requests.delete(id);
    setToggling(new Set(requests.keys()));
    toggleVersionsRef.current.set(id, (toggleVersionsRef.current.get(id) ?? 0) + 1);
    const updated = res.data;
    recordConfirmedSkill(updated);
    setBanner({
      kind: 'ok',
      text: `技能「${updated.name}」已${updated.enabled ? '启用' : '停用'}（仅对新发起的会话轮次生效）。`,
    });
  };

  const saveSkill = async (e: FormEvent, target: PersonalSkillItem | 'create' | null) => {
    e.preventDefault();
    if (target === null || submitting) return;
    const creating = target === 'create';
    const setError = creating ? setCreateError : setEditError;
    const startedToggleVersion = !creating
      ? (toggleVersionsRef.current.get(target.skill_id) ?? 0)
      : undefined;
    setSubmitting(true);
    setError(null);
    const res = !creating
      ? await updatePersonalSkill(target.skill_id, { description: editDesc, content: editContent })
      : await createPersonalSkill({
          name: createName,
          description: createDesc,
          content: createContent,
          enabled: true,
        });
    setSubmitting(false);
    if (reportUnauthorized(res, onUnauthorized)) return;
    if (!res.ok || !res.data) {
      setError(`${res.code}: ${res.message}（请求号 ${res.requestId ?? '未知'}）`);
      return;
    }
    const saved = res.data;
    recordConfirmedSkill(saved, { startedToggleVersion });
    if (!creating) {
      setEditTarget(null);
      setBanner({ kind: 'ok', text: `已更新技能「${saved.name}」至 v${saved.version}。` });
    } else {
      setCreateOpen(false);
      setCreateName('');
      setCreateDesc('');
      setBanner({ kind: 'ok', text: `已新建个人技能「${saved.name}」（v${saved.version}）。` });
    }
    await loadSkills({ preserveListOnError: true, silentLoading: false });
  };

  const handleFilesSelected = async (files: File[], mode: 'single' | 'directory' | 'zip') => {
    setNeedsPreview(false);
    setPickedFiles(files);
    setUploadError(null);
    setConflictActive(false);
    setUploadPreview(null);
    if (!files.length) return;
    if (mode === 'single' && (files.length !== 1 || files[0].name !== 'SKILL.md')) return setUploadError('请选择一个名为 SKILL.md 的文件。');
    if (mode === 'zip' && (files.length !== 1 || !/\.zip$/i.test(files[0].name))) return setUploadError('请选择一个 ZIP 压缩包。');
    if (mode === 'directory' && files.some(file => !file.webkitRelativePath)) return setUploadError('无法读取目录相对路径，请改用 ZIP。');
    await previewFiles(files);
  };

  async function previewFiles(files: File[]) {
    setSubmitting(true);
    setUploadError(null);
    const res = await uploadPersonalSkillPackage({
      files,
      previewOnly: true,
    });
    setSubmitting(false);
    if (reportUnauthorized(res, onUnauthorized)) return;
    if (!res.ok || !res.data?.preview) {
      setUploadError(`无法预览，请检查文件格式和大小。请求号 ${res.requestId ?? '未知'}`);
      return;
    }
    setNeedsPreview(false);
    setUploadPreview(res.data.preview);
    setUploadPreviewPath('SKILL.md');
    setRenameInput(res.data.preview.suggested_rename);
    setConflictActive(res.data.preview.conflict);
  }

  function finishImport(
    skill: PersonalSkillItem,
    options?: { startedToggleVersion?: number; skipRecord?: boolean },
  ) {
    if (!options?.skipRecord) {
      recordConfirmedSkill(skill, { startedToggleVersion: options?.startedToggleVersion });
    }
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
    if (saved) finishImport(saved, { skipRecord: true });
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
    const startedToggleVersion = pending.previous?.id
      ? (toggleVersionsRef.current.get(pending.previous.id) ?? 0)
      : undefined;
    setSubmitting(true);
    setUploadError(null);
    const res = await uploadPersonalSkillPackage({
      files: pickedFiles,
      conflictStrategy: strategy,
      expectedSkillId: pending.previous?.id,
      expectedVersion: pending.previous?.version,
      customName: strategy === 'rename' ? pending.name : undefined,
      previewOnly: false,
      enabled: true,
    });
    setSubmitting(false);
    if (reportUnauthorized(res, onUnauthorized)) return;
    if (res.aborted) return;
    if (res.ok && res.data?.mode === 'saved' && res.data.skill && matchesImport(res.data.skill, pending)) {
      finishImport(res.data.skill, { startedToggleVersion });
      if (!onImported) await loadSkills({ preserveListOnError: true, silentLoading: false });
      return;
    }
    if (res.httpStatus === 409 && strategy === 'overwrite') {
      setUploadPreview(null);
      setConflictActive(false);
      setNeedsPreview(true);
      setUploadError(
        `技能版本已变化，未覆盖原技能。请重新预览后再确认。请求号 ${res.requestId ?? '未知'}`,
      );
      return;
    }
    if (res.httpStatus >= 400 && res.httpStatus < 500 && res.httpStatus !== 408) {
      if (res.code === 'SKILL_NAME_CONFLICT') {
        setConflictActive(true);
      }
      setUploadError(
        res.code === 'SKILL_NAME_CONFLICT'
          ? `名称已被占用，请换一个名称或重新预览。请求号 ${res.requestId ?? '未知'}`
          : `导入失败，旧版未变。请求号 ${res.requestId ?? '未知'}`,
      );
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
    if (reportUnauthorized(res, onUnauthorized)) return;
    const receipt = res.data as { skill_id?: string; deleted?: boolean } | null;
    const validDelete =
      res.ok &&
      (!receipt ||
        ((receipt.skill_id === undefined || receipt.skill_id === deleteTarget.skill_id) &&
          receipt.deleted !== false));
    if (!validDelete) {
      setBanner({
        kind: 'error',
        text: `${res.code || 'DELETE_FAILED'}: ${res.message || '删除结果未确认'}`,
      });
      setDeleteTarget(null);
      return;
    }
    const deletedId = deleteTarget.skill_id;
    const deletedName = deleteTarget.name;
    toggleRequests.current.delete(deletedId);
    toggleVersionsRef.current.delete(deletedId);
    knownVersionsRef.current.delete(deletedId);
    uncertainIdsRef.current.delete(deletedId);
    setToggling(new Set(toggleRequests.current.keys()));
    setUncertainToggles((prev) => {
      if (!(deletedId in prev)) return prev;
      const next = { ...prev };
      delete next[deletedId];
      return next;
    });
    setSkills((prev) => prev.filter((item) => item.skill_id !== deletedId));
    setDeleteTarget(null);
    setBanner({ kind: 'ok', text: `已删除个人技能「${deletedName}」。` });
    await loadSkills({ preserveListOnError: true, silentLoading: false });
  };

  function renderSkillEditor(kind: 'create' | 'edit') {
    const creating = kind === 'create';
    const id = `skill-${kind}`;
    const cancel = creating ? cancelCreate : cancelEdit;
    const setContent = creating ? setCreateContent : setEditContent;
    const description = (
      <TextField
        id={`${id}-desc`} data-testid={`input-${id}-desc`} label="简介说明" size="medium"
        value={creating ? createDesc : editDesc} onValue={creating ? setCreateDesc : setEditDesc}
        placeholder={creating ? '简要说明适用场景' : undefined}
      />
    );
    return (
      <AccessibleModal
        open={creating ? createOpen : editTarget !== null}
        maxWidthClass="max-w-2xl"
        title={creating ? '新建个人 Skill' : `编辑技能 · ${editTarget?.name ?? ''}`}
        description={creating
          ? '仅需填写技能名称与 SKILL.md 正文，重名时将拦截并保留已有技能。'
          : '修改简介或 SKILL.md 内容，保存后递增版本号；未修改的附件文件自动保留。'}
        onClose={cancel}
      >
        <form data-testid={`${id}-modal`} onSubmit={e => void saveSkill(e, creating ? 'create' : editTarget)}
          className="space-y-3">
          <FormError message={creating ? createError : editError} testId={creating ? 'skill-create-error' : undefined} strong />
          <fieldset disabled={submitting} className="min-w-0 space-y-3">
            {creating ? (
              <div className="grid gap-3 sm:grid-cols-2">
                <TextField
                  id="skill-create-name" data-testid="input-skill-create-name" label="技能名称" size="medium" mono
                  required value={createName} onValue={setCreateName}
                  placeholder="例如 airline-refund-helper"
                />
                {description}
              </div>
            ) : description}
            <TextareaField id={`${id}-content`} data-testid={`textarea-${id}-content`} label="SKILL.md 正文"
              mono roomy rows={creating ? 8 : 9} required value={creating ? createContent : editContent} onValue={setContent} />
          </fieldset>
          <FormActions submitId={`btn-submit-${kind}-skill`} onCancel={cancel} pending={submitting}>
            {creating ? (submitting ? '创建中…' : '创建技能') : (submitting ? '保存中…' : '保存修改')}
          </FormActions>
        </form>
      </AccessibleModal>
    );
  }

  const activePreviewFile: SkillFileEntryModel | null = previewSkill
    ? (previewSkill.files.find((f) => f.path === selectedPreviewPath) ?? previewSkill.files[0] ?? null)
    : null;

  const activeUploadPreviewFile: SkillFileEntryModel | null = uploadPreview
    ? (uploadPreview.files.find((f) => f.path === uploadPreviewPath) ??
      uploadPreview.files[0] ??
      null)
    : null;

  return (
    <Panel variant="section" data-testid="personal-skills-section" className="space-y-4" title="个人技能"
      description="只有你可以查看和选用。启停和版本变更从下一轮问数开始生效。"
      actions={<>
          <Button leadingIcon={<Plus size={16} />}
            data-testid="btn-open-create-skill"
            onClick={() => {
              setCreateName('');
              setCreateDesc('');
              setCreateContent(DEFAULT_SKILL_MD);
              setCreateError(null);
              setCreateOpen(true);
            }}
          >新建技能</Button>
          <Button variant="primary" leadingIcon={<Upload size={16} />}
            data-testid="btn-open-upload-skill"
            onClick={() => {
              setPickedFiles([]);
              setUploadPreview(null);
              setUploadError(null);
              setConflictActive(false);
              setUploadOpen(true);
            }}
          >导入 SKILL.md、目录或 ZIP</Button>
      </>}>

      <ActionBanner banner={banner} testId="skills-action-banner" icon />

      {Object.entries(uncertainToggles).map(([id, entry]) => (
        <Notice
          key={id}
          tone="warning"
          role="alert"
          data-testid={`skill-toggle-uncertain-${entry.name}`}
          className="flex flex-wrap items-center justify-between gap-2"
        >
          <span>
            {entry.checking
              ? `技能「${entry.name}」启停结果未知，正在回读服务端最新状态…`
              : `技能「${entry.name}」启停状态未知，回读核实失败，请重试刷新后再操作。请求号 ${entry.requestId ?? '未知'}`}
          </span>
          {!entry.checking && (
            <Button
              size="sm"
              onClick={() => void reconcileToggle(id, entry.name, entry.requestId)}
            >
              重试刷新状态
            </Button>
          )}
        </Notice>
      ))}

      {loading ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载个人技能列表…' }} />
      ) : loadError ? (
        <RequestStateView state={{ ...loadError, onRetry: () => void loadSkills() }} />
      ) : skills.length === 0 ? (
        <RequestStateView
          state={{
            kind: 'empty',
            title: '暂无个人 Skill',
            description: '在线编写 SKILL.md，或导入单文件、目录或 ZIP。',
          }}
        />
      ) : (
        <Panel padded={false} data-testid="skills-list" className="divide-y divide-[var(--line)]">
          {skills.map((skill) => {
            const pinned = draft.skills?.find(item => item.skill_id === skill.skill_id);
            const selected = pinned?.version === skill.version;
            return (
            <div
              key={skill.skill_id}
              data-testid={`skill-card-${skill.name}`}
              className="flex flex-wrap items-center justify-between gap-3 p-4"
            >
              <div className="min-w-0 flex-auto basis-60 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-[14px] font-semibold">{skill.name}</span>
                  <StatusBadge tone={skill.enabled ? 'green' : 'neutral'} dot>{skill.enabled ? '已启用' : '已停用'}</StatusBadge>
                  <span className="text-[12px] text-[var(--muted)]">v{skill.version} · {skill.source_type} · {skill.file_count} 文件</span>
                </div>
                <p className="text-[13px] text-[var(--muted)]">{skill.description}</p>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {writable && skill.enabled && current?.lifecycle !== 'archived' && <Button size="sm" aria-pressed={selected}
                  disabled={!pinned && (draft.skills?.length ?? 0) >= 5}
                  className="aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]"
                  onClick={() => {
                    const other = (draft.skills ?? []).filter(item => item.skill_id !== skill.skill_id);
                    setDraft({...draft, skills: selected ? other : [...other, {skill_id: skill.skill_id, version: skill.version}]});
                  }}>
                  {selected ? `本轮已选 v${skill.version}` : pinned ? `从 v${pinned.version} 切换至 v${skill.version}` : `本轮选用 v${skill.version}`}
                </Button>}
                <Button size="sm" variant="ghost"
                  disabled={toggling.has(skill.skill_id) || Boolean(uncertainToggles[skill.skill_id])}
                  aria-pressed={skill.enabled}
                  data-testid={`toggle-skill-${skill.name}`}
                  onClick={() => void handleToggleEnabled(skill)}
                >
                  {skill.enabled ? '停用' : '启用'}
                </Button>
                <Button size="sm" leadingIcon={<Eye size={15} />}
                  data-testid={`btn-preview-skill-${skill.name}`}
                  onClick={() => {
                    setPreviewSkill(skill);
                    setSelectedPreviewPath('SKILL.md');
                  }}
                >预览目录</Button>

                <PersonalItemActions name={skill.name}
                  id={`skill-${skill.name}`}
                  edit={() => {
                    setEditTarget(skill);
                    setEditDesc(skill.description);
                    setEditContent(skill.skill_md_content);
                    setEditError(null);
                  }}
                  remove={() => setDeleteTarget(skill)}
                />
              </div>
            </div>
          );})}
        </Panel>
      )}

      {renderSkillEditor('create')}
      {renderSkillEditor('edit')}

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
            <div className="max-h-72 min-w-0 space-y-1 overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--rail)] p-2.5 sm:col-span-5">
              {previewSkill.files.map((f) => (
                <Button variant="ghost" size="sm" key={f.path} title={f.path} aria-pressed={activePreviewFile?.path === f.path}
                  data-testid={`preview-file-${f.path}`}
                  onClick={() => setSelectedPreviewPath(f.path)}
                  className={`flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left font-mono text-[12px] ${
                    activePreviewFile?.path === f.path
                      ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                      : 'hover:bg-[var(--hover)]'
                  }`}
                >
                  <span className="truncate">{f.path}</span>
                  <span className="shrink-0 text-[12px] text-[var(--muted)]">
                    {f.size_bytes}B
                  </span>
                </Button>
              ))}
            </div>
            <div className="min-w-0 sm:col-span-7">
              <pre tabIndex={0}
                data-testid="skill-preview-content"
                className="max-h-72 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]"
              >
                {activePreviewFile?.is_text
                  ? (activePreviewFile.preview_text ?? '')
                  : '[二进制或非 UTF-8 文件内容不可预览]'}
              </pre>
            </div>
            <div className="flex justify-end sm:col-span-12">
              <Button onClick={() => setPreviewSkill(null)}>关闭</Button>
            </div>
          </div>
        )}
      </AccessibleModal>

      {/* Upload File / Directory / ZIP Modal with Preview & Conflict Resolution */}
      <AccessibleModal
        open={uploadOpen}
        maxWidthClass="max-w-3xl"
        title="导入个人技能"
        description="任选一种来源。系统会先检查文件路径和大小，确认导入后才保存。"
        onClose={cancelUpload}
      >
        <div data-testid="skill-upload-modal" className="space-y-3.5">
          <fieldset disabled={submitting || !!pendingImport}
            className="grid min-w-0 gap-3 text-sm sm:grid-cols-3 [&>label]:rounded-xl [&>label]:border [&>label]:border-[var(--line)] [&>label]:p-3">
            <legend className="mb-2 font-semibold">1 · 选择文件、目录或 ZIP</legend>
            <label className="min-w-0">单个 SKILL.md
              <input type="file" accept=".md" className={fileInputClass} onChange={e => void handleFilesSelected(Array.from(e.target.files ?? []), 'single')} />
            </label>
            {directorySupported ? <label className="min-w-0">技能目录
              <input type="file" multiple {...{webkitdirectory: ''}} className={fileInputClass}
                onChange={e => void handleFilesSelected(Array.from(e.target.files ?? []), 'directory')} />
            </label> : <p>浏览器不支持目录上传，请将目录压缩为 ZIP 后导入。</p>}
            <label className="min-w-0">ZIP 压缩包
              <input type="file" accept=".zip" data-testid="input-skill-upload-files" className={fileInputClass}
                onChange={e => void handleFilesSelected(Array.from(e.target.files ?? []), 'zip')} />
            </label>
          </fieldset>

          {submitting && !uploadPreview && <Notice>正在检查技能包…</Notice>}
          {pendingImport && <Notice tone="warning" className="space-y-2">
            <p>「{pendingImport.name}」导入结果未确认，可能已写入。请核对技能列表，避免重复提交。</p>
            <Button size="sm" loading={submitting} onClick={() => void reconcileImport(pendingImport)}>
              {submitting ? '正在核对…' : '重新核对技能列表'}
            </Button>
          </Notice>}
          <FormError message={uploadError} testId="skill-upload-error" strong />
          {needsPreview && <Button disabled={submitting} onClick={() => void previewFiles(pickedFiles)}>重新预览</Button>}

          {uploadPreview && (
            <Panel variant="subtle" title="2 · 检查技能名称和文件" data-testid="skill-upload-preview" className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
                <span className="inline-flex items-center gap-1.5 font-mono font-semibold">
                  <FolderArchive className="h-4 w-4 text-[var(--accent)]" />
                  <span>
                    {uploadPreview.name} ({uploadPreview.source_type} · {uploadPreview.files.length}{' '}
                    文件 · {uploadPreview.total_size_bytes} bytes)
                  </span>
                </span>
                <span className="font-mono text-[12px] text-[var(--muted)]">
                  sha256: {uploadPreview.content_sha256.slice(0, 12)}
                </span>
              </div>

              <div className="grid gap-2 sm:grid-cols-12">
                <div className="max-h-44 space-y-1 overflow-y-auto rounded-lg bg-[var(--paper)] p-2 sm:col-span-5">
                  {uploadPreview.files.map((f) => (
                    <Button variant="ghost" size="sm" key={f.path}
                      onClick={() => setUploadPreviewPath(f.path)}
                      aria-pressed={activeUploadPreviewFile?.path === f.path} title={f.path}
                      className={`flex w-full items-center justify-start gap-1.5 rounded px-2 py-1 text-left font-mono text-[13px] ${
                        activeUploadPreviewFile?.path === f.path
                          ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                          : 'hover:bg-[var(--hover)]'
                      }`}
                    >
                      <FileCode2 className="h-3 w-3 shrink-0" />
                      <span className="truncate">{f.path}</span>
                    </Button>
                  ))}
                </div>
                <pre tabIndex={0} className="max-h-52 overflow-auto rounded-lg bg-[var(--paper)] p-3 font-mono text-[13px] sm:col-span-7">
                  {activeUploadPreviewFile?.is_text
                    ? (activeUploadPreviewFile.preview_text ?? '')
                    : '[非文本文件]'}
                </pre>
              </div>
            </Panel>
          )}
          {uploadPreview && !pendingImport && <h3 className="text-sm font-semibold">3 · {conflictActive ? '处理重名并确认导入' : '确认导入并启用'}</h3>}
          {conflictActive && uploadPreview && (
            <Notice tone="warning" icon={false} data-testid="skill-conflict-box" role="alert">
              <div className="mb-3 flex items-start gap-2 font-semibold">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <span>
                  检测到同名技能「{uploadPreview.name}」（当前线上为 v
                  {uploadPreview.existing_version ?? '未知'}）。覆盖会创建新版，历史轮次不变。改名可保留两个技能。
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <TextField id="skill-rename" label="改名后的技能名称" size="medium" mono data-testid="input-skill-rename"
                  disabled={submitting || !!pendingImport} value={renameInput} onValue={setRenameInput} />
                <Button variant="primary"
                  data-testid="btn-conflict-rename"
                  disabled={submitting || !!pendingImport || !renameInput.trim() || renameInput.trim() === uploadPreview.name}
                  onClick={() => void submitUpload('rename')}
                >改名导入（保留旧版）</Button>
                <Button variant="danger"
                  data-testid="btn-conflict-overwrite"
                  disabled={submitting || !!pendingImport}
                  onClick={() => setConfirmOverwrite(true)}
                >确认覆盖原技能</Button>
              </div>
            </Notice>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <Button disabled={submitting} data-testid="btn-cancel-upload-skill" onClick={cancelUpload}>取消</Button>
            {!conflictActive && (
              <Button variant="primary" loading={submitting && !!uploadPreview}
                disabled={submitting || !!pendingImport || !uploadPreview}
                data-testid="btn-submit-upload-skill"
                onClick={() => void submitUpload('error')}
              >{submitting && uploadPreview ? '导入中…' : '确认导入'}</Button>
            )}
          </div>
        </div>
      </AccessibleModal>

      <AccessibleModal tone="danger" open={confirmOverwrite} title={`覆盖技能「${uploadPreview?.name}」？`}
        description="此操作将替换整个技能目录并启用新版。已挂载的历史轮次保持原版本。" onClose={() => setConfirmOverwrite(false)}>
        <div className="flex justify-end gap-3 text-sm">
          <Button data-initial-focus onClick={() => setConfirmOverwrite(false)}>取消</Button>
          <Button variant="danger" onClick={() => void submitUpload('overwrite')}>确认覆盖</Button>
        </div>
      </AccessibleModal>

      {/* Delete Impact Confirmation Modal */}
      <PersonalDeleteDialog kind="skill"
        open={deleteTarget !== null}
        title={`确认删除技能「${deleteTarget?.name ?? ''}」？`}
        description="取消将完整保留技能包；确认删除后新会话将无法再挂载此技能。"
        submitting={submitting} cancel={() => setDeleteTarget(null)} confirm={handleConfirmDelete}
      >
        影响说明：已启动的历史会话按轮次固定当时版本，新会话与下次构建将不再加载「
        <span className="font-mono font-semibold">{deleteTarget?.name}</span>」。
      </PersonalDeleteDialog>
    </Panel>
  );
}
