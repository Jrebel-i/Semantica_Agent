import { ScenarioPanel, ScenarioReverse } from './ScenarioPanel';
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Code2,
  Database,
  FileCode2,
  FolderTree,
  GitBranch,
  History,
  Link2,
  Plus,
  Search,
  ShieldCheck,
  Sparkles,
  UploadCloud,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { useSearchParams } from 'react-router-dom';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';
import {
  createZoneCDraft,
  fetchZoneCEntities,
  fetchZoneCFiles,
  importZoneCLegacy,
  validateZoneCDraft,
  type ImportLegacyData,
  type ValidateZoneCData,
  type ValidationIssueModel,
  type ZoneCDraftSummary,
  type ZoneCEntitiesData,
  type ZoneCEntityDetail,
  type ZoneCFilesData,
  type ZoneCFolderNode,
} from '../lib/semanticsApi';
import { SemanticFields } from './SemanticFields';
import { MappingLedgerPanel, mappingStatuses } from './MappingLedgerPanel';
import { ZoneCOssieExport } from './ZoneCOssieExport';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

type ZoneCTab = 'scenarios' | 'rules' | 'segments' | 'concepts' | 'metrics' | 'mapping' | 'contracts';
type EditorMode = 'form' | 'yaml';

interface ZoneCSemanticsPanelProps {
  project: ProjectItem;
  initialSubView?: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

interface EditorFormState {
  layer: 'ontology' | 'semantic' | 'mapping';
  template_version: number;
  baseDoc: Record<string, unknown>;
  // Ontology fields (targeting item index 0 or matched entity_ref)
  targetIndex: number;
  ref: string;
  display_name: string;
  description: string;
  origin: 'manual' | 'migration' | 'override' | 'distillation';
  concept_type: 'EntityType' | 'ValueType';
  extends_type: string;
  identify_by_csv: string;
  synonyms_csv: string;
  instructions: string;
  boundary_notes_lines: string;
  evidence_refs_csv: string;
  // Semantic metric fields
  scope: 'dataset' | 'derived';
  dataset: string;
  depends_on_csv: string;
  sql: string;
  required_filters_lines: string;
  supported_dims_csv: string;
  unsupported_dims_csv: string;
  variants_text: string;
  dialects_text: string;
}

const DEFAULT_ONTOLOGY_YAML = `layer: ontology
template_version: 3
concepts:
  - ref: concept:core__sample_code
    concept_type: ValueType
    display_name: 示例业务编码
    description: 业务对象唯一标识值类型。
    extends: String
    origin: manual
    evidence_refs:
      - example:core/spec#s1
`;

const DEFAULT_LEGACY_CONCEPTS = `concepts:
  - ref: concept:air__legacy_ticket
    concept_type: EntityType
    display_name: 旧版客票实体
    description: 旧双模板导出的客票实体，缺省标识关系供核对。
    synonyms: [客票, 机票]
    evidence_refs: ['doc:air/ticket#s1']
    approved: true
    maps_to_b_zone:
      table_ref: hive.air_dw.dwd_air_order_issue_di
      column: ticket_no
      natural_language_condition: 仅统计已出票且未作废记录
`;

const DEFAULT_LEGACY_METRICS = `metrics:
  - ref: metric:air__legacy_issue_cnt
    display_name: 旧版出票张数
    description: 旧模板导入指标，保留变体与方言差异并剥离旧审批状态。
    base_table_refs: ['hive.air_dw.dwd_air_order_issue_di']
    sql: COUNT(ticket_no)
    required_filters: ['day_num BETWEEN :start_day AND :end_day']
    metric_variants:
      - {name: 全部出票, sql: COUNT(ticket_no)}
    dialect_expressions:
      Doris: COUNT(DISTINCT ticket_no)
    verified: true
`;

function parseCsvList(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[,，\n]/)
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  );
}

function parseLinesList(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  );
}

function encodeVariantsText(variants: unknown): string {
  if (!Array.isArray(variants) || variants.length === 0) {
    return '';
  }
  return variants
    .filter((v): v is { name?: string; sql?: string } => Boolean(v && typeof v === 'object'))
    .map((v) => `${String(v.name ?? '').trim()} :: ${String(v.sql ?? '').trim()}`)
    .join('\n');
}

function decodeVariantsText(raw: string): Array<{ name: string; sql: string }> {
  return raw
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const idx = line.indexOf('::');
      if (idx === -1) {
        return { name: line, sql: line };
      }
      return {
        name: line.slice(0, idx).trim(),
        sql: line.slice(idx + 2).trim(),
      };
    })
    .filter((v) => v.name && v.sql);
}

function encodeDialectsText(dialects: unknown): string {
  if (!Array.isArray(dialects) || dialects.length === 0) {
    return '';
  }
  return dialects
    .filter(
      (d): d is { dialect?: string; expression?: string } => Boolean(d && typeof d === 'object'),
    )
    .map((d) => `${String(d.dialect ?? 'Doris').trim()} :: ${String(d.expression ?? '').trim()}`)
    .join('\n');
}

function decodeDialectsText(raw: string): Array<{ dialect: string; expression: string }> {
  return raw
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const idx = line.indexOf('::');
      if (idx === -1) {
        return { dialect: 'Doris', expression: line };
      }
      return {
        dialect: line.slice(0, idx).trim(),
        expression: line.slice(idx + 2).trim(),
      };
    })
    .filter((d) => d.dialect && d.expression);
}

function buildFormStateFromDoc(
  doc: Record<string, unknown>,
  preferredRef?: string | null,
): EditorFormState {
  const layer =
    doc.layer === 'ontology' || doc.layer === 'semantic' || doc.layer === 'mapping'
      ? doc.layer
      : 'ontology';
  const tplVer =
    typeof doc.template_version === 'number'
      ? doc.template_version
      : layer === 'ontology'
        ? 3
        : layer === 'semantic'
          ? 2
          : 1;

  if (layer === 'ontology') {
    const concepts = Array.isArray(doc.concepts)
      ? (doc.concepts as Array<Record<string, unknown>>)
      : [];
    const idx = Math.max(
      0,
      preferredRef ? concepts.findIndex((c) => c.ref === preferredRef) : 0,
    );
    const item = concepts[idx] ?? {};
    const aiCtx =
      item.ai_context && typeof item.ai_context === 'object'
        ? (item.ai_context as Record<string, unknown>)
        : {};
    return {
      layer,
      template_version: tplVer,
      baseDoc: doc,
      targetIndex: idx,
      ref: String(item.ref ?? 'concept:core__new_item'),
      display_name: String(item.display_name ?? ''),
      description: String(item.description ?? ''),
      origin: (item.origin as EditorFormState['origin']) ?? 'manual',
      concept_type: item.concept_type === 'EntityType' ? 'EntityType' : 'ValueType',
      extends_type: String(item.extends ?? 'String'),
      identify_by_csv: Array.isArray(item.identify_by) ? item.identify_by.join(', ') : '',
      synonyms_csv: Array.isArray(aiCtx.synonyms) ? aiCtx.synonyms.join(', ') : '',
      instructions: String(aiCtx.instructions ?? ''),
      boundary_notes_lines: Array.isArray(item.boundary_notes)
        ? item.boundary_notes.join('\n')
        : '',
      evidence_refs_csv: Array.isArray(item.evidence_refs) ? item.evidence_refs.join(', ') : '',
      scope: 'dataset',
      dataset: '',
      depends_on_csv: '',
      sql: '',
      required_filters_lines: '',
      supported_dims_csv: '',
      unsupported_dims_csv: '',
      variants_text: '',
      dialects_text: '',
    };
  }

  if (layer === 'semantic') {
    const metrics = Array.isArray(doc.metrics)
      ? (doc.metrics as Array<Record<string, unknown>>)
      : [];
    const idx = Math.max(
      0,
      preferredRef ? metrics.findIndex((m) => m.ref === preferredRef) : 0,
    );
    const item = metrics[idx] ?? {};
    const expr =
      item.expression && typeof item.expression === 'object'
        ? (item.expression as Record<string, unknown>)
        : {};
    return {
      layer,
      template_version: tplVer,
      baseDoc: doc,
      targetIndex: idx,
      ref: String(item.ref ?? 'metric:core__new_metric'),
      display_name: String(item.display_name ?? ''),
      description: String(item.description ?? ''),
      origin: (item.origin as EditorFormState['origin']) ?? 'manual',
      concept_type: 'ValueType',
      extends_type: 'String',
      identify_by_csv: '',
      synonyms_csv: '',
      instructions: '',
      boundary_notes_lines: '',
      evidence_refs_csv: Array.isArray(item.evidence_refs) ? item.evidence_refs.join(', ') : '',
      scope: item.scope === 'derived' ? 'derived' : 'dataset',
      dataset: String(item.dataset ?? ''),
      depends_on_csv: Array.isArray(item.depends_on_metrics)
        ? item.depends_on_metrics.join(', ')
        : '',
      sql: String(expr.sql ?? ''),
      required_filters_lines: Array.isArray(item.required_filters)
        ? item.required_filters.join('\n')
        : '',
      supported_dims_csv: Array.isArray(item.supported_dimensions)
        ? item.supported_dimensions.join(', ')
        : '',
      unsupported_dims_csv: Array.isArray(item.unsupported_dimensions)
        ? item.unsupported_dimensions.join(', ')
        : '',
      variants_text: encodeVariantsText(item.metric_variants),
      dialects_text: encodeDialectsText(expr.nonportable_dialects),
    };
  }

  return {
    layer: 'mapping',
    template_version: tplVer,
    baseDoc: doc,
    targetIndex: 0,
    ref: String(doc.ref ?? ''),
    display_name: '',
    description: '',
    origin: 'manual',
    concept_type: 'ValueType',
    extends_type: 'String',
    identify_by_csv: '',
    synonyms_csv: '',
    instructions: '',
    boundary_notes_lines: '',
    evidence_refs_csv: '',
    scope: 'dataset',
    dataset: '',
    depends_on_csv: '',
    sql: '',
    required_filters_lines: '',
    supported_dims_csv: '',
    unsupported_dims_csv: '',
    variants_text: '',
    dialects_text: '',
  };
}

function buildDocFromFormState(form: EditorFormState): Record<string, unknown> {
  // Rebuild only edited fields. CSV and line controls cannot encode every quoted
  // synonym, multiline predicate, dialect expression or variant losslessly.
  const doc = structuredClone(form.baseDoc);
  if (form.layer === 'mapping') return doc;
  const group = form.layer === 'ontology' ? 'concepts' : 'metrics';
  if (!Array.isArray(doc[group])) return doc;
  const entry = doc[group][form.targetIndex] as Record<string, unknown>;
  if (!entry) return doc;
  const before = buildFormStateFromDoc(form.baseDoc, String(entry.ref));
  const list = (key: string, values: unknown[]) => {
    if (values.length) entry[key] = values;
    else delete entry[key];
  };
  for (const key of ['ref', 'display_name', 'description'] as const) {
    if (form[key] !== before[key]) entry[key] = form[key].trim();
  }
  if (before.evidence_refs_csv !== form.evidence_refs_csv) {
    list('evidence_refs', parseCsvList(form.evidence_refs_csv));
  }
  if (form.layer === 'ontology') {
    if (form.boundary_notes_lines !== before.boundary_notes_lines) {
      list('boundary_notes', parseLinesList(form.boundary_notes_lines));
    }
    if (form.synonyms_csv !== before.synonyms_csv) {
      const context = { ...(entry.ai_context as Record<string, unknown> ?? {}) };
      const synonyms = parseCsvList(form.synonyms_csv);
      if (synonyms.length) context.synonyms = synonyms;
      else delete context.synonyms;
      if (Object.keys(context).length) entry.ai_context = context;
      else delete entry.ai_context;
    }
    return doc;
  }
  const expression = entry.expression as Record<string, unknown>;
  if (before.sql !== form.sql) expression.sql = form.sql;
  if (before.dialects_text !== form.dialects_text) {
    const dialects = decodeDialectsText(form.dialects_text);
    if (dialects.length) expression.nonportable_dialects = dialects;
    else delete expression.nonportable_dialects;
  }
  if (before.variants_text !== form.variants_text) {
    list('metric_variants', decodeVariantsText(form.variants_text));
  }
  if (before.required_filters_lines !== form.required_filters_lines) {
    list('required_filters', parseLinesList(form.required_filters_lines));
  }
  if (before.supported_dims_csv !== form.supported_dims_csv) {
    const dimensions = parseCsvList(form.supported_dims_csv);
    list('supported_dimensions', dimensions);
    const roles = Object.entries(entry.dimension_roles ?? {}).filter(([ref]) => dimensions.includes(ref));
    if (roles.length) entry.dimension_roles = Object.fromEntries(roles);
    else delete entry.dimension_roles;
  }
  return doc;
}

export function ZoneCSemanticsPanel(props: ZoneCSemanticsPanelProps) {
  return <ProjectSemantics key={JSON.stringify([props.project.project_id, props.initialSubView])} {...props} />;
}

function ProjectSemantics({
  project,
  initialSubView,
  onUnauthorized,
}: ZoneCSemanticsPanelProps) {
  const projectId = project.project_id;
  const isKnowledgeOnly = project.type === 'knowledge_only';
  const isArchived = project.status === 'archived';
  const [searchParams, setSearchParams] = useSearchParams();

  const initialTab = useMemo<ZoneCTab>(() => {
    const qp = searchParams.get('tab');
    if (!isKnowledgeOnly && searchParams.has('commit_sha') && searchParams.has('entity_ref')) return 'mapping';
    if (qp === 'scenarios') return qp;
    if (qp === 'rules' || (qp === 'segments' && !isKnowledgeOnly) || qp === 'concepts' || qp === 'metrics' || qp === 'contracts') {
      return qp;
    }
    if (qp === 'mapping' && !isKnowledgeOnly) {
      return 'mapping';
    }
    if (initialSubView === 'mapping' && !isKnowledgeOnly) {
      return 'mapping';
    }
    return 'concepts';
  }, [initialSubView, isKnowledgeOnly, searchParams]);

  const [activeTab, setActiveTab] = useState<ZoneCTab>(initialTab);
  const [searchInput, setSearchInput] = useState('');
  const [bindingFilter, setBindingFilter] = useState<string>('');
  const [page, setPage] = useState<number>(() => {
    const p = Number(searchParams.get('page') ?? '1');
    return Number.isFinite(p) && p >= 1 ? Math.floor(p) : 1;
  });
  const [selectedEntityRef, setSelectedEntityRef] = useState<string | null>(() =>
    searchParams.get('entity_ref'),
  );
  const [selectedFolder, setSelectedFolder] = useState<string>('');
  const [selectedFilePath, setSelectedFilePath] = useState<string | null>(() =>
    searchParams.get('path'),
  );
  const [mobileDetailOpen, setMobileDetailOpen] = useState(() => !!selectedEntityRef);

  const [entitiesData, setEntitiesData] = useState<ZoneCEntitiesData | null>(null);
  const [entitiesLoading, setEntitiesLoading] = useState(false);
  const [entitiesError, setEntitiesError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);

  const [filesData, setFilesData] = useState<ZoneCFilesData | null>(null);
  const [filesLoading, setFilesLoading] = useState(false);

  // Draft Editor State
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorMode, setEditorMode] = useState<EditorMode>('yaml');
  const [draftFilePath, setDraftFilePath] = useState('ontology/core.yaml');
  const [draftCommitMessage, setDraftCommitMessage] = useState('');
  const [draftYamlText, setDraftYamlText] = useState(DEFAULT_ONTOLOGY_YAML);
  const [draftBaseCommit, setDraftBaseCommit] = useState<string | null>(null);
  const [editorForm, setEditorForm] = useState<EditorFormState>(() =>
    buildFormStateFromDoc({ layer: 'ontology', template_version: 3, concepts: [] }),
  );
  const scenarioYaml = editorMode === 'yaml' && draftFilePath.trim().startsWith('scenarios/');
  const [validationState, setValidationState] = useState<
    Pick<ValidateZoneCData, 'valid' | 'issues' | 'document_versions'> | null
  >(null);
  const [editorSubmitting, setEditorSubmitting] = useState(false);
  const [savedDraftBanner, setSavedDraftBanner] = useState<ZoneCDraftSummary | null>(null);

  // Legacy Import Modal State
  const [legacyOpen, setLegacyOpen] = useState(false);
  const [legacyDomain, setLegacyDomain] = useState('air');
  const [legacyConceptsText, setLegacyConceptsText] = useState('');
  const [legacyMetricsText, setLegacyMetricsText] = useState('');
  const [legacySubmitting, setLegacySubmitting] = useState(false);
  const [legacyError, setLegacyError] = useState<string | null>(null);
  const [legacyResult, setLegacyResult] = useState<ImportLegacyData | null>(null);

  const entitiesGuardRef = useRef(new RequestGenerationGuard());
  const filesGuardRef = useRef(new RequestGenerationGuard());
  const listScrollRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);

  // Project and route changes remount this view. Browser history can also replace just the query.
  useEffect(() => {
    const ref = searchParams.get('entity_ref');
    const tab = !searchParams.has('tab') && initialTab !== 'mapping' && ref?.startsWith('metric:')
      ? 'metrics' : initialTab;
    setActiveTab(tab);
    setSelectedEntityRef(tab === 'mapping' ? null : ref);
  }, [searchParams, initialTab]);

  const syncQuery = useCallback(
    (updates: Record<string, string | null>) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          for (const [k, v] of Object.entries(updates)) {
            if (!v) {
              next.delete(k);
            } else {
              next.set(k, v);
            }
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const loadEntities = useCallback(async () => {
    const { generation, signal } = entitiesGuardRef.current.next();
    setEntitiesLoading(true);
    setEntitiesError(null);

    const entityKind =
      activeTab === 'rules' ? 'rule' : activeTab === 'segments' ? 'segment' : activeTab === 'concepts' ? 'concept' : activeTab === 'metrics' ? 'metric' : undefined;
    const res = await fetchZoneCEntities(
      projectId,
      {
        entityKind,
        bindingStatus: !isKnowledgeOnly && bindingFilter ? bindingFilter : undefined,
        search: searchInput || undefined,
        entityRef: selectedEntityRef ?? undefined,
        page,
        pageSize: 6,
      },
      signal,
    );

    if (!entitiesGuardRef.current.isCurrent(generation)) {
      return;
    }
    setEntitiesLoading(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data || !res.data.items || !Array.isArray(res.data.items.items)) {
      setEntitiesData(null);
      setEntitiesError({
        code: res.code || 'SEMANTIC_LOAD_FAILED',
        message: res.kind === 'forbidden' ? '无权访问语义目录' : res.message || '无法加载 C 区语义目录',
        requestId: res.requestId,
        isForbidden: res.kind === 'forbidden',
      });
      return;
    }
    setEntitiesData(res.data);
  }, [
    activeTab,
    bindingFilter,
    isKnowledgeOnly,
    onUnauthorized,
    page,
    projectId,
    searchInput,
    selectedEntityRef,
  ]);

  const loadFiles = useCallback(async () => {
    const { generation, signal } = filesGuardRef.current.next();
    setFilesLoading(true);
    const res = await fetchZoneCFiles(
      projectId,
      {
        folder: selectedFolder || undefined,
        path: selectedFilePath ?? undefined,
        page,
        pageSize: 8,
      },
      signal,
    );
    if (!filesGuardRef.current.isCurrent(generation)) {
      return;
    }
    setFilesLoading(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data && Array.isArray(res.data.folders)) {
      setFilesData(res.data);
    } else if (res.kind === 'forbidden') {
      setFilesData(null);
    }
  }, [onUnauthorized, page, projectId, selectedFilePath, selectedFolder]);

  useEffect(() => {
    const guard = entitiesGuardRef.current;
    if (activeTab !== 'contracts' && activeTab !== 'mapping' && activeTab !== 'scenarios') void loadEntities();
    return () => guard.abort();
  }, [activeTab, loadEntities]);

  useEffect(() => {
    const guard = filesGuardRef.current;
    if (activeTab === 'contracts' || activeTab === 'scenarios') void loadFiles();
    return () => guard.abort();
  }, [activeTab, loadFiles]);

  const handleSelectEntity = (ref: string) => {
    if (listScrollRef.current) {
      savedScrollTopRef.current = listScrollRef.current.scrollTop;
    }
    const targetTab: ZoneCTab = ref.startsWith('rule:') ? 'rules' : ref.startsWith('segment:') ? 'segments' : ref.startsWith('metric:')
      ? 'metrics'
      : ref.startsWith('concept:')
        ? 'concepts'
        : activeTab;
    setActiveTab(targetTab);
    setSelectedEntityRef(ref);
    setMobileDetailOpen(true);
    syncQuery({ tab: targetTab, entity_ref: ref });
  };

  const handleMobileBack = () => {
    setMobileDetailOpen(false);
    requestAnimationFrame(() => {
      if (listScrollRef.current) {
        listScrollRef.current.scrollTop = savedScrollTopRef.current;
      }
    });
  };

  const openEditorFromEntity = (detail: ZoneCEntityDetail | null) => {
    if (!detail) {
      setDraftFilePath('ontology/core.yaml');
      setDraftYamlText(DEFAULT_ONTOLOGY_YAML);
      setDraftBaseCommit(null);
      setEditorForm(
        buildFormStateFromDoc({
          layer: 'ontology',
          template_version: 3,
          concepts: [
            {
              ref: 'concept:core__sample_code',
              concept_type: 'ValueType',
              display_name: '示例业务编码',
              description: '业务对象唯一标识值类型。',
              extends: 'String',
              origin: 'manual',
            },
          ],
        }),
      );
      setEditorMode('yaml');
    } else {
      setDraftFilePath(detail.file_path);
      setDraftYamlText(detail.source_file_yaml || detail.yaml_content);
      setDraftBaseCommit(detail.commit_sha);
      setEditorSubmitting(true);
      setEditorMode('yaml');
      void validateZoneCDraft(projectId, {
        filePath: detail.file_path,
        yamlContent: detail.source_file_yaml || detail.yaml_content,
      }).then((res) => {
        setEditorSubmitting(false);
        if (res.ok && res.data?.valid && res.data.structured_doc) {
          setEditorMode('form');
          setEditorForm(
            buildFormStateFromDoc(
              res.data.structured_doc as Record<string, unknown>,
              detail.entity_ref,
            ),
          );
        }
      });
    }
    setValidationState(null);
    setSavedDraftBanner(null);
    setDraftCommitMessage('');
    setEditorOpen(true);
  };

  const handleSwitchEditorMode = async (nextMode: EditorMode) => {
    if (nextMode === editorMode) {
      return;
    }
    setEditorSubmitting(true);
    if (editorMode === 'form' && nextMode === 'yaml') {
      const candidateDoc = buildDocFromFormState(editorForm);
      const res = await validateZoneCDraft(projectId, {
        filePath: draftFilePath,
        structuredDoc: candidateDoc,
      });
      setEditorSubmitting(false);
      if (res.ok && res.data) {
        setValidationState(res.data);
        if (res.data.normalized_yaml) {
          setDraftYamlText(res.data.normalized_yaml);
        }
      }
      if (res.ok && res.data?.normalized_yaml) setEditorMode('yaml');
      else if (!res.ok) setValidationState({ valid: false, issues: [{ path: '$', code: res.code, message: res.message }] });
      return;
    }

    // YAML -> Form: parse + validate strictly; if invalid, keep YAML draft untouched!
    const res = await validateZoneCDraft(projectId, {
      filePath: draftFilePath,
      yamlContent: draftYamlText,
    });
    setEditorSubmitting(false);
    if (!res.ok || !res.data) {
      setValidationState({
        valid: false,
        issues: [{ path: '$', code: res.code, message: res.message }],
      });
      return;
    }
    setValidationState(res.data);
    if (!res.data.valid || !res.data.structured_doc) {
      // Keep user in YAML mode with unsaved draft preserved so issues can be fixed inline
      return;
    }
    setEditorForm(
      buildFormStateFromDoc(
        res.data.structured_doc as Record<string, unknown>,
        selectedEntityRef,
      ),
    );
    setEditorMode('form');
  };

  const handleValidateDraft = async () => {
    setEditorSubmitting(true);
    const payload =
      editorMode === 'yaml'
        ? { filePath: draftFilePath, yamlContent: draftYamlText }
        : { filePath: draftFilePath, structuredDoc: buildDocFromFormState(editorForm) };
    const res = await validateZoneCDraft(projectId, payload);
    setEditorSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setValidationState({
        valid: false,
        issues: [{ path: 'file_path', code: res.code, message: res.message }],
      });
      return;
    }
    setValidationState(res.data);
    if (res.data.valid && res.data.normalized_yaml && editorMode === 'form') {
      setDraftYamlText(res.data.normalized_yaml);
    }
  };

  const handleSaveDraft = async (e: FormEvent) => {
    e.preventDefault();
    if (scenarioYaml) return;
    setEditorSubmitting(true);
    const payload =
      editorMode === 'yaml'
        ? {
            filePath: draftFilePath,
            operation: 'update' as const,
            baseCommit: draftBaseCommit,
            yamlContent: draftYamlText,
            commitMessage: draftCommitMessage || null,
          }
        : {
            filePath: draftFilePath,
            operation: 'update' as const,
            baseCommit: draftBaseCommit,
            structuredDoc: buildDocFromFormState(editorForm),
            commitMessage: draftCommitMessage || null,
          };
    const res = await createZoneCDraft(projectId, payload);
    setEditorSubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      const serverIssues = (
        res.data as unknown as { issues?: ValidationIssueModel[] } | null
      )?.issues ?? [{ path: '$', code: res.code, message: res.message }];
      setValidationState({ valid: false, issues: serverIssues });
      return;
    }
    setValidationState({ valid: true, issues: [] });
    setSavedDraftBanner(res.data);
    await loadFiles();
  };

  const handleLegacyImportSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setLegacySubmitting(true);
    setLegacyError(null);
    const res = await importZoneCLegacy(projectId, {
      domain: legacyDomain,
      legacyConceptsYaml: legacyConceptsText || null,
      legacyMetricsYaml: legacyMetricsText || null,
    });
    setLegacySubmitting(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setLegacyError(`${res.code}: ${res.message}`);
      return;
    }
    setLegacyResult(res.data);
    await loadFiles();
  };

  const renderFolderNodes = (nodes: ZoneCFolderNode[], depth = 0) =>
    nodes.map((node) => (
      <div key={node.path} style={{ paddingLeft: `${depth * 12}px` }} className="space-y-0.5">
        <button
          type="button"
          data-testid={`zone-c-folder-${node.path}`}
          onClick={() => {
            setSelectedFolder(node.path === selectedFolder ? '' : node.path);
            setPage(1);
          }}
          className={`flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-[13px] ${
            selectedFolder === node.path
              ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
              : 'hover:bg-[var(--hover)]'
          }`}
        >
          <span className="truncate font-mono">{node.name}/</span>
          <span className="font-mono text-[11px] text-[var(--muted)]">{node.file_count}</span>
        </button>
        {(node.children ?? []).length > 0 && renderFolderNodes(node.children ?? [], depth + 1)}
      </div>
    ));

  const entities = entitiesData?.items.items ?? [];
  const totalPages = entitiesData?.items.total_pages ?? 1;
  const selectedEntity = entitiesData?.selected_entity?.entity_ref === selectedEntityRef
    ? entitiesData.selected_entity : null;
  const commitSha = searchParams.get('commit_sha');
  const batchId = searchParams.get('batch_id');
  const mappingRef = searchParams.get('entity_ref');
  const draftsList = filesData?.drafts ?? [];
  const openDependency = (ref: string) => {
    if (isKnowledgeOnly || !selectedEntity?.tree_commit_sha) return handleSelectEntity(ref);
    syncQuery({
      tab: 'mapping', entity_ref: ref, commit_sha: selectedEntity.tree_commit_sha,
      batch_id: selectedEntity.batch_id ?? null,
    });
  };

  return (
    <div data-testid="zone-c-semantics-panel" className="space-y-4">
      {/* Header Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        <div className="min-w-0">
          <h2 className="text-[16px] font-semibold">
            C 区语义目录、映射台账与草稿校验 · {project.name}（
            <span className="font-mono">{project.project_id}</span>）
          </h2>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">
            {isKnowledgeOnly
              ? '纯知识项目模式（L03）：支持本体 v3 与指标 v2 定义浏览与草稿校验，不绑定数仓物理表或 SQL 执行入口。'
              : '严格校验 ontology v3 / mapping v1 / semantic v2，草稿仅入待审清单，人工批准后方可产生 Git 提交。'}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {!isKnowledgeOnly && (
            <ZoneCOssieExport key={project.status} projectId={projectId} disabled={isArchived} onUnauthorized={onUnauthorized} />
          )}
          {activeTab !== 'mapping' && activeTab !== 'scenarios' && (
            <>
              <button
                type="button"
                disabled={isArchived}
                data-testid="btn-open-legacy-import"
                onClick={() => {
                  setLegacyError(null);
                  setLegacyOpen(true);
                }}
                className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
              >
                <UploadCloud className="h-3.5 w-3.5" />
                <span>旧双模板导入</span>
              </button>

              <button
                type="button"
                disabled={isArchived}
                data-testid="btn-open-zone-c-editor"
                onClick={() => openEditorFromEntity(selectedEntity)}
                className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>{selectedEntity ? '编辑实体草稿' : '新建语义草稿'}</span>
              </button>
            </>
          )}
        </div>
      </div>

      {/* 4 Views matching Prototype #6 */}
      <div
        role="tablist"
        aria-label="C 区资产视图"
        className="flex flex-wrap gap-2 border-b border-[var(--line)] pb-2.5"
      >
        {(
          [
            { id: 'concepts', label: '概念 (Ontology v3)' },
            { id: 'rules', label: '业务规则' },
            ...(!isKnowledgeOnly ? [{ id: 'segments' as const, label: '筛选切片' }] : []),
            { id: 'metrics', label: '指标 (Semantic v2)' },
            ...(!isKnowledgeOnly
              ? [{ id: 'mapping' as const, label: '映射台账 (Mapping v1)' }]
              : []),
            { id: 'scenarios', label: '业务场景' },
            { id: 'contracts', label: '契约与目录树' },
          ] as Array<{ id: ZoneCTab; label: string }>
        ).map((tab) => {
          const active = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={active}
              data-testid={`tab-zone-c-${tab.id}`}
              onClick={() => {
                setActiveTab(tab.id);
                setPage(1);
                setSelectedEntityRef(null);
                setMobileDetailOpen(false);
                syncQuery({ tab: tab.id, page: '1', a_snapshot_ref: null, entity_ref: null, commit_sha: null, batch_id: null });
              }}
              className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                active
                  ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
              }`}
            >
              {tab.label}
            </button>
          );
        })}
      </div>

      {activeTab === 'scenarios' && (
        <ScenarioPanel drafts={draftsList} archived={isArchived} onSaved={loadFiles}
          onMetric={handleSelectEntity} projectId={projectId} warehouse={!isKnowledgeOnly} onUnauthorized={onUnauthorized}
          commit={commitSha ?? undefined} snapshot={searchParams.get('a_snapshot_ref') ?? undefined} />
      )}

      {/* Mapping Workbench View (Warehouse only) */}
      {activeTab === 'mapping' && !isKnowledgeOnly && (
        <MappingLedgerPanel
          key={JSON.stringify([projectId, commitSha, batchId, mappingRef])}
          projectId={projectId}
          commitSha={commitSha}
          batchId={batchId}
          entityRef={mappingRef}
          archived={isArchived}
          onSaved={loadFiles}
          onUnauthorized={onUnauthorized}
        />
      )}

      {/* Contracts & Directory Tree View */}
      {activeTab === 'contracts' && (
        <div
          data-testid="zone-c-contracts-view"
          className="grid gap-4 lg:grid-cols-12"
        >
          <div className="space-y-3 lg:col-span-5">
            <div
              data-testid="zone-c-folder-tree"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4"
            >
              <div className="mb-2 flex items-center gap-2 text-[13px] font-semibold">
                <FolderTree className="h-4 w-4 text-[var(--accent)]" />
                <span>c_zone/ 目录树</span>
              </div>
              {filesLoading && !filesData ? (
                <RequestStateView state={{ kind: 'loading', label: '正在加载目录树…' }} />
              ) : filesData && filesData.folders.length > 0 ? (
                <div className="space-y-1">{renderFolderNodes(filesData.folders)}</div>
              ) : (
                <div data-testid="zone-c-empty-tree" className="text-[12px] text-[var(--muted)]">
                  当前项目 C 区目录为空（支持空树浏览），可通过「新建语义草稿」或「旧双模板导入」起草资产。
                </div>
              )}
            </div>

            <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
              <div className="mb-2 flex items-center justify-between text-[13px] font-semibold">
                <span>已提交文件（{filesData?.items.total ?? 0}）</span>
                {filesData?.current_head && (
                  <span className="font-mono text-[11px] text-[var(--muted)]">
                    HEAD: {filesData.current_head}
                  </span>
                )}
              </div>
              {filesData && filesData.items.items.length > 0 ? (
                <div className="space-y-1.5">
                  {filesData.items.items.map((f) => (
                    <button
                      key={f.file_id}
                      type="button"
                      data-testid={`zone-c-file-${f.file_path}`}
                      onClick={() => {
                        setSelectedFilePath(f.file_path);
                        syncQuery({ tab: 'contracts', path: f.file_path });
                      }}
                      className={`flex w-full items-center justify-between rounded-lg border px-2.5 py-2 text-left text-[12px] ${
                        selectedFilePath === f.file_path
                          ? 'border-[var(--accent)] bg-[var(--tint)]'
                          : 'border-[var(--line)] bg-[var(--paper)] hover:bg-[var(--hover)]'
                      }`}
                    >
                      <span className="truncate font-mono">{f.file_path}</span>
                      <span className="shrink-0 font-mono text-[11px] text-[var(--muted)]">
                        {f.layer} v{f.template_version}
                      </span>
                    </button>
                  ))}
                </div>
              ) : (
                <p className="text-[12px] text-[var(--muted)]">尚无已提交文件。</p>
              )}
            </div>
          </div>

          <div className="space-y-3 lg:col-span-7">
            <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
              <div className="mb-2 flex items-center gap-2 text-[14px] font-semibold">
                <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
                <span>三层闭合契约（assets.schema.yaml）与待审草稿（{draftsList.length}）</span>
              </div>
              <ul className="list-disc space-y-1 pl-5 text-[12px] text-[var(--muted)]">
                <li>
                  <span className="font-mono font-semibold text-[var(--ink)]">ontology v3</span>：仅维护
                  EntityType / ValueType 概念与关系，严禁内嵌物理表列或 SQL 聚合公式。
                </li>
                {!isKnowledgeOnly && <li>
                  <span className="font-mono font-semibold text-[var(--ink)]">mapping v1</span>：独立维护逻辑数据集、B1
                  绑定与定向关联，不接受作者自报已验证。
                </li>}
                <li>
                  <span className="font-mono font-semibold text-[var(--ink)]">semantic v2</span>：原子指标仅引用逻辑字段，派生指标仅通过{' '}
                  <span className="font-mono">AGG(dataset.metric)</span> 引用原子指标且依赖集/维度交集一致。
                </li>
              </ul>

              {draftsList.length > 0 && (
                <div data-testid="zone-c-drafts-list" className="mt-3 space-y-2 border-t border-[var(--line)] pt-3">
                  {draftsList.map((d) => (
                    <div
                      key={d.draft_id}
                      data-testid={`zone-c-draft-${d.proposal_id}`}
                      className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-[12px]"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-mono font-semibold">
                          {d.proposal_id} · {d.file_path}
                        </span>
                        <span className="rounded bg-[var(--tint2)] px-2 py-0.5 font-mono text-[11px]">
                          {d.status} · {d.source} · 无 Git 提交
                        </span>
                      </div>
                      {(d.review_items ?? []).length > 0 && (
                        <div className="mt-1.5 text-amber-800 dark:text-amber-200">
                          待核对项：
                          {(d.review_items ?? [])
                            .map((r) => `${r.target_ref}(${r.category})`)
                            .join('；')}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}

              {filesData?.selected_file && (
                <pre className="mt-3 max-h-72 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]">
                  {filesData.selected_file.yaml_content}
                </pre>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Concepts & Metrics Catalog Split View */}
      {(activeTab !== 'contracts' && activeTab !== 'mapping' && activeTab !== 'scenarios') && (
        <div className="grid gap-4 lg:grid-cols-12">
          {/* Left Index Pane */}
          <div
            data-testid="zone-c-index-pane"
            className={`space-y-3 lg:col-span-5 ${mobileDetailOpen ? 'hidden lg:block' : 'block'}`}
          >
            <div className="space-y-2.5 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
              <div className="relative">
                <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[var(--muted)]" />
                <input
                  type="search"
                  aria-label="搜索概念或指标"
                  data-testid="zone-c-search-input"
                  value={searchInput}
                  onChange={(e) => {
                    setSearchInput(e.target.value);
                    setPage(1);
                  }}
                  placeholder="搜索 ref、名称、描述或文件路径…"
                  className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] py-1.5 pl-9 pr-3 text-[13px]"
                />
              </div>

              {!isKnowledgeOnly && (
                <div className="flex flex-wrap gap-1.5">
                  {[
                    { id: '', label: '全部绑定状态' },
                    { id: 'bound', label: '已绑定' },
                    { id: 'unbound', label: '未绑定' },
                    { id: 'dangling', label: '悬空' },
                    { id: 'incompatible', label: '不兼容' },
                    { id: 'unverified', label: '待核验' },
                  ].map((opt) => (
                    <button
                      key={opt.id || 'all'}
                      type="button"
                      onClick={() => {
                        setBindingFilter(opt.id);
                        setPage(1);
                      }}
                      className={`rounded-md px-2 py-1 text-[11px] font-medium ${
                        bindingFilter === opt.id
                          ? 'bg-[var(--tint)] text-[var(--accent)]'
                          : 'bg-[var(--rail)] text-[var(--muted)]'
                      }`}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              )}
            </div>

            <div
              ref={listScrollRef}
              data-testid="zone-c-entity-list"
              className="max-h-[420px] space-y-2 overflow-y-auto rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-3"
            >
              {entitiesLoading && !entitiesData ? (
                <RequestStateView state={{ kind: 'loading', label: '正在加载语义目录…' }} />
              ) : entitiesError ? (
                <RequestStateView
                  state={{
                    kind: entitiesError.isForbidden ? 'forbidden' : 'error',
                    code: entitiesError.code,
                    message: entitiesError.message,
                    requestId: entitiesError.requestId,
                    onRetry: () => void loadEntities(),
                  }}
                />
              ) : entities.length === 0 ? (
                <RequestStateView
                  state={{
                    kind: 'empty',
                    title: '当前目录下暂无语义实体',
                    description: '目录为空或筛选无匹配结果，可通过「新建语义草稿」或「旧双模板导入」添加。',
                  }}
                />
              ) : (
                <div className="divide-y divide-[var(--line)]">
                  {entities.map((ent) => {
                    const active = selectedEntityRef === ent.entity_ref;
                    return (
                      <button
                        key={ent.entity_id}
                        type="button"
                        data-testid={`entity-row-${ent.entity_ref}`}
                        onClick={() => handleSelectEntity(ent.entity_ref)}
                        className={`block w-full rounded-xl px-2.5 py-2.5 text-left transition-colors ${
                          active ? 'bg-[var(--tint)]' : 'hover:bg-[var(--hover)]'
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-[13px] font-semibold">
                            {ent.display_name}
                          </span>
                          <span className="shrink-0 rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--muted)]">
                            {ent.sub_type || ent.entity_kind} · {ent.origin}
                            {!isKnowledgeOnly && mappingStatuses[ent.binding_status] && ' · ' + mappingStatuses[ent.binding_status]}
                          </span>
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--muted)]">
                          {ent.entity_ref} · {ent.file_path}
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}

              {totalPages > 1 && (
                <div className="flex items-center justify-between border-t border-[var(--line)] pt-2 text-[12px]">
                  <button
                    type="button"
                    disabled={page <= 1}
                    data-testid="btn-zone-c-prev"
                    onClick={() => {
                      const next = Math.max(1, page - 1);
                      setPage(next);
                      syncQuery({ page: String(next) });
                    }}
                    className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] px-2 py-1 disabled:opacity-40"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                    <span>上一页</span>
                  </button>
                  <span data-testid="zone-c-page-indicator" className="font-mono">
                    {page} / {totalPages}
                  </span>
                  <button
                    type="button"
                    disabled={page >= totalPages}
                    data-testid="btn-zone-c-next"
                    onClick={() => {
                      const next = page + 1;
                      setPage(next);
                      syncQuery({ page: String(next) });
                    }}
                    className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] px-2 py-1 disabled:opacity-40"
                  >
                    <span>下一页</span>
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              )}
            </div>
          </div>

          {/* Right Entity Detail Pane */}
          <div
            data-testid="zone-c-detail-pane"
            className={`lg:col-span-7 ${mobileDetailOpen ? 'block' : 'hidden lg:block'}`}
          >
            <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5">
              {mobileDetailOpen && (
                <div className="mb-3 border-b border-[var(--line)] pb-2.5 lg:hidden">
                  <button
                    type="button"
                    data-testid="btn-zone-c-mobile-back"
                    onClick={handleMobileBack}
                    className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px] font-medium"
                  >
                    <ArrowLeft className="h-3.5 w-3.5" />
                    <span>返回目录列表</span>
                  </button>
                </div>
              )}

              {selectedEntity ? (
                <div className="space-y-4">
                  <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--line)] pb-3">
                    <div className="min-w-0">
                      <h3 className="text-[16px] font-semibold">{selectedEntity.display_name}</h3>
                      <p className="mt-1 truncate font-mono text-[12px] text-[var(--muted)]">
                        {selectedEntity.entity_ref} · {selectedEntity.file_path} ·{' '}
                        {selectedEntity.sub_type}
                      </p>
                    </div>
                    <button
                      type="button"
                      disabled={isArchived}
                      data-testid="btn-edit-selected-entity"
                      onClick={() => openEditorFromEntity(selectedEntity)}
                      className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
                    >
                      <FileCode2 className="h-3.5 w-3.5" />
                      <span>在表单 / YAML 中编辑草稿</span>
                    </button>
                  </div>

                  <p className="text-[13px] leading-relaxed">{selectedEntity.description}</p>
                  {selectedEntity.tree_commit_sha && ['concept', 'metric'].includes(selectedEntity.entity_kind) && (
                    <ScenarioReverse key={selectedEntity.entity_ref} projectId={projectId} warehouse={!isKnowledgeOnly}
                      commit={selectedEntity.tree_commit_sha} target={selectedEntity.entity_ref} onUnauthorized={onUnauthorized} />
                  )}

                  {/* Metric SQL / Dependencies / Variants / Filters */}
                  <section className="space-y-1 break-all rounded-xl bg-[var(--rail)] p-3 text-xs">
                    <p>{selectedEntity.structured_payload.deprecated ? '历史定义' : '有效定义'} · {selectedEntity.file_path} · {selectedEntity.commit_sha}</p>
                    {selectedEntity.definition_sha256 && <p>基准摘要 · {selectedEntity.definition_sha256}</p>}
                    {!!selectedEntity.structured_payload.deprecated && <p>已废弃 · {String((selectedEntity.structured_payload.deprecated as Record<string, unknown>).reason)}</p>}
                    {selectedEntity.override_diff && <details>
                      <summary>查看覆盖差异 · {selectedEntity.override_source}</summary>
                      <pre className="overflow-auto">{selectedEntity.override_diff}</pre>
                    </details>}
                    <p>影响范围 · {selectedEntity.impact_refs?.join('、') || '无'}</p>
                  </section>
                  {selectedEntity.entity_kind === 'metric' && (
                    <div className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3 text-[12px]">
                      <div>
                        <div className="font-semibold">主表达式（SQL）</div>
                        <pre
                          data-testid="detail-metric-sql"
                          className="mt-1 whitespace-pre-wrap break-words rounded-lg bg-[var(--paper)] p-2 font-mono"
                        >
                          {String(
                            (
                              selectedEntity.structured_payload.expression as
                                | Record<string, unknown>
                                | undefined
                            )?.sql ?? '',
                          )}
                        </pre>
                      </div>

                      {(selectedEntity.dependency_links ?? []).length > 0 && (
                        <div data-testid="detail-dependency-links">
                          <div className="font-semibold">依赖的原子指标（点击跳转）</div>
                          <div className="mt-1.5 flex flex-wrap gap-2">
                            {(selectedEntity.dependency_links ?? []).map((dep) => (
                              <button
                                key={dep.entity_ref}
                                type="button"
                                data-testid={`dep-link-${dep.entity_ref}`}
                                onClick={() => openDependency(dep.entity_ref)}
                                className="inline-flex items-center gap-1 rounded-lg border border-[var(--accent)]/40 bg-[var(--tint)] px-2.5 py-1 font-mono text-[12px] font-medium text-[var(--accent)] hover:underline"
                              >
                                <GitBranch className="h-3.5 w-3.5" />
                                <span>
                                  {dep.display_name} ({dep.entity_ref})
                                </span>
                              </button>
                            ))}
                          </div>
                        </div>
                      )}

                      {Array.isArray(selectedEntity.structured_payload.required_filters) && (
                        <div>
                          <span className="font-semibold">必选过滤：</span>
                          <span className="font-mono">
                            {(selectedEntity.structured_payload.required_filters as string[]).join(
                              ' AND ',
                            )}
                          </span>
                        </div>
                      )}

                      {Array.isArray(selectedEntity.structured_payload.metric_variants) && (
                        <div>
                          <div className="font-semibold">口径变体：</div>
                          <ul className="mt-1 space-y-1 font-mono">
                            {(
                              selectedEntity.structured_payload.metric_variants as Array<{
                                name: string;
                                sql: string;
                              }>
                            ).map((v) => (
                              <li key={v.name}>
                                {v.name}: {v.sql}
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}
                    </div>
                  )}

                  {/* Concept Bindings (Warehouse) or L03 pure-knowledge hint */}
                  {selectedEntity.entity_kind === 'concept' && (
                    <div className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3 text-[12px]">
                      {isKnowledgeOnly ? (
                        <div data-testid="concept-l03-no-binding-note" className="text-[var(--muted)]">
                          纯知识项目不展示或要求数仓物理绑定（L03）。
                        </div>
                      ) : (selectedEntity.bindings ?? []).length > 0 ? (
                        <div data-testid="concept-bindings-list" className="space-y-1.5">
                          <div className="flex items-center gap-1.5 font-semibold">
                            <Database className="h-3.5 w-3.5 text-[var(--accent)]" />
                            <span>物理概念绑定（{(selectedEntity.bindings ?? []).length}）</span>
                          </div>
                          {(selectedEntity.bindings ?? []).map((b) => (
                            <button
                              onClick={() => openDependency(b.binding_ref)}
                              key={b.binding_ref}
                              data-testid={`concept-binding-${b.dataset}`}
                              className="block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-left font-mono [overflow-wrap:anywhere] hover:underline"
                            >
                              {b.role_alias && <span>角色 {b.role_alias} · </span>}{b.binding_ref}: {b.dataset}.{b.field} → {b.table_ref}.{b.column}
                              {b.filter_predicate ? ` (${b.filter_predicate})` : ''}
                            </button>
                          ))}
                        </div>
                      ) : (
                        <div className="text-[var(--muted)]">尚无物理表列绑定。</div>
                      )}
                    </div>
                  )}

                  {selectedEntity.tree_commit_sha && (
                    <section data-testid="asset-dependencies"
                      className="space-y-2 rounded-xl border border-[var(--line)] p-3 text-[13px] [overflow-wrap:anywhere]">
                      <p className="text-xs text-[var(--muted)]" title={selectedEntity.tree_commit_sha}>
                        C · {selectedEntity.tree_commit_sha.slice(0, 10)}
                        {!isKnowledgeOnly && selectedEntity.batch_id && '　B1 · ' + selectedEntity.batch_id}
                      </p>
                      {!isKnowledgeOnly && !selectedEntity.sql_eligible && (
                        <p>{mappingStatuses[selectedEntity.binding_status]} · 不可用于自动生成 SQL</p>
                      )}
                      {selectedEntity.physical_issues?.map((issue, i) => <p key={i}>{issue}</p>)}
                      <h4 className="font-semibold">来源</h4>
                      <div className="flex flex-wrap gap-2">
                        {(selectedEntity.sources ?? []).map(ref => (
                          <button key={ref} className="text-left text-[var(--accent)] hover:underline"
                            onClick={() => openDependency(ref)}>{ref} →</button>
                        ))}
                        {!selectedEntity.sources?.length && '无'}
                      </div>
                      <h4 className="font-semibold">反向依赖</h4>
                      <div className="flex flex-wrap gap-2">
                        {selectedEntity.reverse_references?.map(dep => (
                          <button key={dep.entity_ref} className="text-left text-[var(--accent)] hover:underline"
                            onClick={() => openDependency(dep.entity_ref)}>{dep.display_name} →</button>
                        ))}
                        {!selectedEntity.reverse_references?.length && '无'}
                      </div>
                      {!isKnowledgeOnly && (
                        <button className="font-medium text-[var(--accent)] hover:underline"
                          onClick={() => openDependency(selectedEntity.entity_ref)}>
                          查看该版本影响范围（{selectedEntity.impact_refs?.length ?? 0}）→
                        </button>
                      )}
                    </section>
                  )}

                  {/* Evidence / Boundary Notes / Canonical YAML */}
                  <div className="space-y-2 text-[12px]">
                    {Array.isArray(selectedEntity.structured_payload.evidence_refs) && (
                      <div>
                        <span className="font-semibold">证据来源：</span>
                        <span className="font-mono">
                          {(selectedEntity.structured_payload.evidence_refs as string[]).join(', ')}
                        </span>
                      </div>
                    )}
                    {Array.isArray(selectedEntity.structured_payload.boundary_notes) && (
                      <div>
                        <span className="font-semibold">业务边界：</span>
                        {(selectedEntity.structured_payload.boundary_notes as string[]).join('；')}
                      </div>
                    )}
                    <div>
                      <div className="mb-1 flex items-center gap-1.5 font-semibold">
                        <Code2 className="h-3.5 w-3.5 text-[var(--accent)]" />
                        <span>规范化 YAML 原文</span>
                      </div>
                      <pre className="max-h-56 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]">
                        {selectedEntity.yaml_content}
                      </pre>
                    </div>
                  </div>
                </div>
              ) : (
                <RequestStateView
                  state={{
                    kind: 'empty',
                    title: '请选择概念或指标查看详情',
                    description:
                      '点击左侧任意条目或使用实体深链 ?entity_ref=...，可查看绑定、依赖跳转及表单/YAML 编辑入口。',
                  }}
                />
              )}
            </div>
          </div>
        </div>
      )}

      {/* Bidirectional Form <-> YAML Draft Editor Modal */}
      <AccessibleModal
        open={editorOpen}
        maxWidthClass="max-w-3xl"
        title="表单与 YAML 双向语义草稿编辑器"
        description="按 assets.schema.yaml 与跨层依赖实时校验；保存后仅生成 pending_review 提案，绝不绕过审批提交 Git。"
        onClose={() => !editorSubmitting && setEditorOpen(false)}
      >
        <form
          data-testid="zone-c-editor-modal"
          onSubmit={(e) => void handleSaveDraft(e)}
          className="space-y-3.5"
        >
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="draft-file-path" className="block text-[12px] font-medium">
                目标路径
              </label>
              <input
                id="draft-file-path"
                data-testid="input-draft-file-path"
                type="text"
                value={draftFilePath}
                readOnly={editorSubmitting}
                onChange={(e) => {
                  setDraftFilePath(e.target.value);
                  setValidationState(null);
                }}
                placeholder="ontology/air.yaml 或 scenarios/air/adp.yaml"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
              />
            </div>

            <div>
              <label htmlFor="draft-commit-msg" className="block text-[12px] font-medium">
                修订说明
              </label>
              <input
                id="draft-commit-msg"
                data-testid="input-draft-commit-msg"
                type="text"
                value={draftCommitMessage}
                onChange={(e) => setDraftCommitMessage(e.target.value)}
                placeholder="例如：更新退票率派生口径与边界说明"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px]"
              />
            </div>
          </div>

          {/* Mode Toggle */}
          <div className="flex flex-wrap items-center justify-between gap-2 border-y border-[var(--line)] py-2">
            <div className="flex gap-1.5">
              <button
                type="button"
                data-testid="btn-mode-form"
                disabled={editorSubmitting || scenarioYaml}
                onClick={() => void handleSwitchEditorMode('form')}
                className={`rounded-lg px-3 py-1 text-[12px] font-medium ${
                  editorMode === 'form'
                    ? 'bg-[var(--primary)] text-white'
                    : 'border border-[var(--line)] bg-[var(--paper)]'
                }`}
              >
                结构化表单
              </button>
              <button
                type="button"
                data-testid="btn-mode-yaml"
                disabled={editorSubmitting}
                onClick={() => void handleSwitchEditorMode('yaml')}
                className={`rounded-lg px-3 py-1 text-[12px] font-medium ${
                  editorMode === 'yaml'
                    ? 'bg-[var(--primary)] text-white'
                    : 'border border-[var(--line)] bg-[var(--paper)]'
                }`}
              >
                YAML 源码
              </button>
            </div>

            <button
              type="button"
              data-testid="btn-validate-draft"
              disabled={editorSubmitting}
              onClick={() => void handleValidateDraft()}
              className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1 text-[12px] font-medium hover:bg-[var(--hover)]"
            >
              <Sparkles className="h-3.5 w-3.5" />
              <span>执行严格校验</span>
            </button>
          </div>

          {scenarioYaml && (
            <p className="text-[12px] text-[var(--muted)]">
              业务场景 v1 目前仅支持 YAML 校验，校验不会保存草稿或触发构建。
            </p>
          )}
          {validationState && (
            <div
              role={validationState.valid ? 'status' : 'alert'}
              data-testid="zone-c-validation-result"
              className={`rounded-xl border px-3 py-2 text-[12px] [overflow-wrap:anywhere] ${
                validationState.valid
                  ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-900 dark:text-emerald-200'
                  : 'border-red-500/35 bg-red-500/10 text-red-900 dark:text-red-200'
              }`}
            >
              {validationState.valid ? (
                <div>
                  <div className="flex items-center gap-1.5 font-medium">
                    <CheckCircle2 className="h-4 w-4 shrink-0" />
                    <span>Schema 与跨层校验通过</span>
                  </div>
                  {Object.entries(validationState.document_versions ?? {}).map(([id, version]) => (
                    <p key={id} className="mt-1 font-mono">文档 {id} · 版本 {version}</p>
                  ))}
                </div>
              ) : (
                <div className="space-y-1">
                  <div className="flex items-center gap-1.5 font-semibold">
                    <AlertTriangle className="h-4 w-4 shrink-0" />
                    <span>校验未通过（已保留当前草稿便于原处修改）：</span>
                  </div>
                  <ul className="list-disc space-y-0.5 pl-5 font-mono text-[11px]">
                    {validationState.issues.map((iss, i) => (
                      <li key={`${iss.path}-${iss.code}-${i}`}>
                        [{iss.code}] {iss.path}: {iss.message}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          {editorMode === 'yaml' ? (
            <div>
              <label htmlFor="draft-yaml-textarea" className="block text-[12px] font-medium">
                YAML 内容（支持多行 | 公式块与完整跨层结构）
              </label>
              <textarea
                id="draft-yaml-textarea"
                data-testid="textarea-draft-yaml"
                rows={12}
                value={draftYamlText}
                readOnly={editorSubmitting}
                onChange={(e) => {
                  setDraftYamlText(e.target.value);
                  setValidationState(null);
                }}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px]"
              />
            </div>
          ) : (
            <fieldset disabled={editorSubmitting} onChange={() => setValidationState(null)} data-testid="zone-c-form-fields" className="max-h-96 space-y-3 overflow-y-auto pr-1 text-[12px]">
              <SemanticFields doc={editorForm.baseDoc} target={editorForm.targetIndex}
                dimensions={parseCsvList(editorForm.supported_dims_csv)}
                update={baseDoc => { setEditorForm(f => ({ ...f, baseDoc })); setValidationState(null); }} />
              {editorForm.layer !== 'mapping' && !(editorForm.layer === 'ontology' && !editorForm.baseDoc.concepts) && <>
              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label htmlFor="form-ref" className="block font-medium">
                    稳定标识 (ref)
                  </label>
                  <input
                    id="form-ref"
                    data-testid="input-form-ref"
                    type="text"
                    value={editorForm.ref}
                    onChange={(e) => setEditorForm((f) => ({ ...f, ref: e.target.value }))}
                    className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="form-display-name" className="block font-medium">
                    显示名称
                  </label>
                  <input
                    id="form-display-name"
                    data-testid="input-form-display-name"
                    type="text"
                    value={editorForm.display_name}
                    onChange={(e) =>
                      setEditorForm((f) => ({ ...f, display_name: e.target.value }))
                    }
                    className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
                  />
                </div>
              </div>

              <div>
                <label htmlFor="form-description" className="block font-medium">
                  业务解释
                </label>
                <textarea
                  id="form-description"
                  rows={2}
                  value={editorForm.description}
                  onChange={(e) => setEditorForm((f) => ({ ...f, description: e.target.value }))}
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2"
                />
              </div>

              {editorForm.layer === 'ontology' && (
                <>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label htmlFor="form-synonyms" className="block font-medium">
                        同义词（逗号分隔）
                      </label>
                      <input
                        id="form-synonyms"
                        type="text"
                        value={editorForm.synonyms_csv}
                        onChange={(e) =>
                          setEditorForm((f) => ({ ...f, synonyms_csv: e.target.value }))
                        }
                        className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
                      />
                    </div>
                    <div>
                      <label htmlFor="form-evidence" className="block font-medium">
                        证据来源 (evidence_refs)
                      </label>
                      <input
                        id="form-evidence"
                        data-testid="input-form-evidence"
                        type="text"
                        value={editorForm.evidence_refs_csv}
                        onChange={(e) =>
                          setEditorForm((f) => ({ ...f, evidence_refs_csv: e.target.value }))
                        }
                        className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="form-boundary-notes" className="block font-medium">
                      适用边界 (boundary_notes，每行一条)
                    </label>
                    <textarea
                      id="form-boundary-notes"
                      data-testid="input-form-boundary-notes"
                      rows={2}
                      value={editorForm.boundary_notes_lines}
                      onChange={(e) =>
                        setEditorForm((f) => ({ ...f, boundary_notes_lines: e.target.value }))
                      }
                      className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2"
                    />
                  </div>
                </>
              )}

              {editorForm.layer === 'semantic' && (
                <>
                  <div>
                    <label htmlFor="form-sql" className="block font-medium">
                      多行指标公式 (expression.sql)
                    </label>
                    <textarea
                      id="form-sql"
                      data-testid="input-form-sql"
                      rows={4}
                      value={editorForm.sql}
                      onChange={(e) => setEditorForm((f) => ({ ...f, sql: e.target.value }))}
                      className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2 font-mono"
                    />
                  </div>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label>允许分组的概念（逗号分隔）
                        <input className="my-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2"
                          value={editorForm.supported_dims_csv}
                          onChange={e => setEditorForm(f => ({ ...f, supported_dims_csv: e.target.value }))} />
                      </label>
                      <label htmlFor="form-required-filters" className="block font-medium">
                        必选过滤条件（每行一条）
                      </label>
                      <textarea
                        id="form-required-filters"
                        data-testid="input-form-required-filters"
                        rows={2}
                        value={editorForm.required_filters_lines}
                        onChange={(e) =>
                          setEditorForm((f) => ({
                            ...f,
                            required_filters_lines: e.target.value,
                          }))
                        }
                        className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2 font-mono"
                      />
                    </div>
                    <div>
                      <label htmlFor="form-dialects" className="block font-medium">
                        方言覆写（格式：Dialect :: SQL）
                      </label>
                      <textarea
                        id="form-dialects"
                        data-testid="input-form-dialects"
                        rows={2}
                        value={editorForm.dialects_text}
                        onChange={(e) =>
                          setEditorForm((f) => ({ ...f, dialects_text: e.target.value }))
                        }
                        className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2 font-mono"
                      />
                    </div>
                  </div>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label htmlFor="form-variants" className="block font-medium">
                        口径变体（格式：变体名 :: SQL）
                      </label>
                      <textarea
                        id="form-variants"
                        data-testid="input-form-variants"
                        rows={2}
                        value={editorForm.variants_text}
                        onChange={(e) =>
                          setEditorForm((f) => ({ ...f, variants_text: e.target.value }))
                        }
                        className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2 font-mono"
                      />
                    </div>
                    <div>
                      <label htmlFor="form-metric-evidence" className="block font-medium">
                        证据来源 (evidence_refs)
                      </label>
                      <input
                        id="form-metric-evidence"
                        data-testid="input-form-evidence"
                        type="text"
                        value={editorForm.evidence_refs_csv}
                        onChange={(e) =>
                          setEditorForm((f) => ({ ...f, evidence_refs_csv: e.target.value }))
                        }
                        className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
                      />
                    </div>
                  </div>
                </>
              )}
              </>}
            </fieldset>
          )}

          {savedDraftBanner && (
            <div
              data-testid="zone-c-saved-draft-banner"
              className="rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-3 text-[12px]"
            >
              <div className="flex items-center gap-1.5 font-semibold">
                <History className="h-4 w-4" />
                <span>
                  草稿已保存为 {savedDraftBanner.status}（提案号 {savedDraftBanner.proposal_id}{' '}
                  rev{savedDraftBanner.revision}）— 未审稿无 Git 提交
                </span>
              </div>
              <pre className="mt-1.5 max-h-32 overflow-auto rounded-lg bg-[var(--paper)] p-2 font-mono text-[11px]">
                {savedDraftBanner.diff_text}
              </pre>
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              disabled={editorSubmitting}
              onClick={() => setEditorOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              关闭
            </button>
            <button
              type="submit"
              disabled={editorSubmitting || scenarioYaml}
              data-testid="btn-save-draft"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white disabled:opacity-60"
            >
              {editorSubmitting ? '保存中…' : '保存待审草稿'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Legacy Dual-Template Import Modal */}
      <AccessibleModal
        open={legacyOpen}
        maxWidthClass="max-w-3xl"
        title="旧双模板导入（仅生成待核对差异稿）"
        description="保留稳定 ref 与证据来源，自动剥离旧审批或验证结论，无法确定的条件或复合键列为待核对项。"
        onClose={() => !legacySubmitting && setLegacyOpen(false)}
      >
        <form
          data-testid="zone-c-legacy-modal"
          onSubmit={(e) => void handleLegacyImportSubmit(e)}
          className="space-y-3"
        >
          {legacyError && (
            <div
              role="alert"
              className="rounded-xl border border-red-500/35 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {legacyError}
            </div>
          )}

          <div className="flex flex-wrap items-end justify-between gap-2">
            <div>
              <label htmlFor="legacy-domain" className="block text-[12px] font-medium">
                业务域前缀
              </label>
              <input
                id="legacy-domain"
                data-testid="input-legacy-domain"
                type="text"
                value={legacyDomain}
                onChange={(e) => setLegacyDomain(e.target.value)}
                className="mt-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
              />
            </div>

            {!isKnowledgeOnly && <button
              type="button"
              data-testid="btn-fill-legacy-sample"
              onClick={() => {
                setLegacyConceptsText(DEFAULT_LEGACY_CONCEPTS);
                setLegacyMetricsText(DEFAULT_LEGACY_METRICS);
              }}
              className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px]"
            >
              <Link2 className="h-3.5 w-3.5" />
              <span>填入示例旧模板</span>
            </button>}
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="legacy-concepts-yaml" className="block text-[12px] font-medium">
                旧版 concepts YAML
              </label>
              <textarea
                id="legacy-concepts-yaml"
                data-testid="textarea-legacy-concepts"
                rows={7}
                value={legacyConceptsText}
                onChange={(e) => setLegacyConceptsText(e.target.value)}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2 font-mono text-[11px]"
              />
            </div>
            <div>
              <label htmlFor="legacy-metrics-yaml" className="block text-[12px] font-medium">
                旧版 metrics YAML
              </label>
              <textarea
                id="legacy-metrics-yaml"
                data-testid="textarea-legacy-metrics"
                rows={7}
                value={legacyMetricsText}
                onChange={(e) => setLegacyMetricsText(e.target.value)}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] p-2 font-mono text-[11px]"
              />
            </div>
          </div>

          {legacyResult && (
            <div
              data-testid="zone-c-legacy-result"
              className="max-h-52 space-y-2 overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3 text-[12px]"
            >
              <div className="font-semibold">
                生成差异稿 {legacyResult.created_drafts.length} 份 · 跳过未变更{' '}
                {legacyResult.skipped_unchanged_paths.length} 份 · 去重跳过{' '}
                {legacyResult.skipped_duplicate_paths.length} 份
              </div>
              {legacyResult.stripped_legacy_states.length > 0 && (
                <div className="text-[var(--muted)]">
                  已剥离旧状态（不继承）：{legacyResult.stripped_legacy_states.join(', ')}
                </div>
              )}
              {legacyResult.review_items.length > 0 && (
                <div data-testid="legacy-review-items" className="space-y-1 text-amber-800 dark:text-amber-200">
                  <div className="font-semibold">待核对清单（{legacyResult.review_items.length}）：</div>
                  {legacyResult.review_items.map((item, i) => (
                    <div key={`${item.target_ref}-${i}`} className="font-mono text-[11px]">
                      [{item.category}] {item.target_ref}: {item.reason}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              disabled={legacySubmitting}
              onClick={() => setLegacyOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              关闭
            </button>
            <button
              type="submit"
              disabled={legacySubmitting}
              data-testid="btn-submit-legacy-import"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white disabled:opacity-60"
            >
              {legacySubmitting ? '转换中…' : '生成差异草稿'}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </div>
  );
}
