import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { DistillationProposalDetail, ProposalFileSnapshot } from '../lib/distillationApi';
import { SignedProposalCheck } from './SignedProposalCheck';
import { resolveApproveAction } from '../lib/reviewPresentation';
import { InlineFinalCheck, type InlineFinalCheckProps, type InlinePreviewState } from './InlineFinalCheck';

it('没有仅证据发布权限时，即使单条核对被挂载也不请求预览', () => {
  const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null, { status: 403 }));
  try {
    const resolution = resolveApproveAction({ canAlign: true, canReadBuilds: false, evidenceOnly: true });
    render(<SignedProposalCheck detail={makeDetail({evidence_only:true})} resolution={resolution} evidenceOnly
      disclosed={false} comment="" batchOnly={false} submitting={false} close={vi.fn()} confirm={vi.fn()} onFailure={vi.fn()}/>);
    expect(screen.getByTestId('btn-inline-confirm-approve')).toBeDisabled();
    expect(fetch).not.toHaveBeenCalled();
  } finally {
    fetch.mockRestore();
  }
});

const baseFiles: ProposalFileSnapshot[] = [
  { file_path: 'ontology/air.ontology.yaml', layer: 'ontology', operation: 'update', yaml_content: 'display_name: 净售票额', diff_text: '- display_name: 旧净售票额\n+ display_name: 净售票额', content_sha256: '1'.repeat(64), base_commit: 'abc123', structured_doc: {}, template_version: 1 },
  { file_path: 'mappings/air_order.mapping.yaml', layer: 'mapping', operation: 'create', yaml_content: 'binding: sales.net_ticket_amt', diff_text: '+ binding: sales.net_ticket_amt', content_sha256: '2'.repeat(64), base_commit: null, structured_doc: {}, template_version: 1 },
  { file_path: 'semantic_models/air_order.semantic_model.yaml', layer: 'semantic', operation: 'delete', yaml_content: '', diff_text: '- metric: air__net_sales_amt', content_sha256: '3'.repeat(64), base_commit: 'abc123', structured_doc: {}, template_version: 1 },
];

function makeDetail(overrides: Partial<DistillationProposalDetail> = {}): DistillationProposalDetail {
  const files = overrides.files ?? baseFiles;
  return {
    proposal_id: 'prop_demo_01',
    project_id: 'proj_air',
    source: 'correction',
    status: 'pending_review',
    current_revision: 2,
    title: '净售票额',
    summary: '调整退款扣减口径',
    linked_draft_id: null,
    manifest_version: 'v1',
    manifest_sha256: 'a'.repeat(64),
    base_c_commit: 'abc123',
    a_snapshot_ref: 'a_snap_1',
    b_snapshot_ref: 'b_snap_1',
    config_version: 1,
    evidence_sha256: 'b'.repeat(64),
    base_commits: {},
    file_count: files.length,
    file_paths: files.map(f => f.file_path),
    affected_metrics: [],
    unresolved_ambiguities_count: 0,
    blocking_count: 0,
    open_conflicts_count: 0,
    unresolved_pending_count: 0,
    created_by_user_id: 'usr_1',
    created_by_username: 'zhangsan',
    approved_revision: null,
    approved_by_username: null,
    approved_at: null,
    rejected_revision: null,
    rejected_by_username: null,
    rejected_reason: null,
    rejected_at: null,
    commit_status: null,
    committed_sha: null,
    committed_revision: null,
    committed_at: null,
    commit_job_id: null,
    build_job_id: null,
    commit_error_code: null,
    commit_error_message: null,
    commit_conflict_details: null,
    created_at: '2026-12-27T08:00:00Z',
    updated_at: '2026-12-27T09:00:00Z',
    semantic_diff_status: 'ready',
    semantic_diffs: [],
    semantic_diff_facts: {},
    revision_sources: [],
    synthesis_blocked: false,
    alignment_generated: false,
    join_reports: {},
    delivery: null,
    evidence_refs: [],
    evidence_items: [],
    pending_items: [],
    conflicts: [],
    impact_summary: {},
    decision_rationale: '',
    field_pairs: [],
    ambiguous_candidates: [],
    clarifications: {},
    files,
    revisions: [],
    decisions: [],
    ...overrides,
  };
}

const detail = makeDetail();
const keys = baseFiles.map(file => JSON.stringify([file.file_path, file.content_sha256]));
const readyPreview = (revision = 2, deliveryMode: InlineFinalCheckProps['selectedMode'] = 'approve_publish'): InlinePreviewState => ({
  status: 'ready', blockers: [], revision, deliveryMode,
});
const confirmBtn = () => screen.getByTestId('btn-inline-confirm-approve');
const triggerShortcut = (target: Element | Document = screen.getByTestId('inline-final-check'), extra: KeyboardEventInit = {}) =>
  fireEvent.keyDown(target, { key: 'Enter', ctrlKey: true, ...extra });

function setup(overrides: Partial<InlineFinalCheckProps> = {}) {
  const props: InlineFinalCheckProps = {
    detail,
    primaryMode: 'approve_publish',
    primaryLabel: '批准并发布',
    selectedMode: 'approve_publish',
    preview: readyPreview(),
    checkedFileKeys: new Set(keys),
    onToggleFile: vi.fn(),
    onConfirm: vi.fn(),
    onCancel: vi.fn(),
    onRetryPreview: vi.fn(),
    ...overrides,
  };
  const view = render(<InlineFinalCheck {...props} />);
  return {
    props,
    view,
    update: (changes: Partial<InlineFinalCheckProps>) => view.rerender(<InlineFinalCheck {...props} {...changes} />),
  };
}

describe('InlineFinalCheck', () => {
  it('原位展示所有完整正文与删除差异，切换视图只影响单个文件且不产生 article 地标冲突', () => {
    setup();
    expect(screen.getByRole('region', { name: '核对最终变更' })).toHaveAttribute('data-testid', 'inline-final-check');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('article')).toBeNull();
    expect(screen.getByText('核对最终变更 · 净售票额（第 2 版）')).toBeVisible();
    expect(screen.getByText('✓ 基准与摘要校验通过')).toBeVisible();
    expect(screen.queryByText(/批量预览|可合并提交组|独立证据修订/)).toBeNull();
    for (const file of baseFiles.slice(0, 2)) expect(screen.getByText(file.yaml_content)).toBeVisible();
    expect(screen.getByText('metric: air__net_sales_amt')).toBeVisible();
    fireEvent.click(screen.getAllByText('变更差异')[0]);
    expect(screen.getByText('display_name: 旧净售票额')).toBeVisible();
    expect(screen.getByText(baseFiles[1].yaml_content)).toBeVisible();
    fireEvent.click(screen.getAllByText('完整正文')[0]);
    expect(screen.queryByText('display_name: 旧净售票额')).toBeNull();
    expect(screen.getByText(baseFiles[0].yaml_content)).toBeVisible();
    expect(screen.getByText(baseFiles[0].content_sha256)).not.toBeVisible();
    fireEvent.click(screen.getAllByText(/内容指纹/)[0]);
    expect(screen.getByText(baseFiles[0].content_sha256)).toBeVisible();
  });

  it('定位下一未核对文件只移动焦点，连续定位也不确认文件', () => {
    const { props } = setup({ checkedFileKeys: new Set([keys[0]]) });
    const locate = screen.getByRole('button', { name: '定位下一未核对' });
    fireEvent.click(locate);
    fireEvent.click(locate);
    expect(screen.getAllByRole('checkbox')[1]).toHaveFocus();
    expect(props.onToggleFile).not.toHaveBeenCalled();
    expect(confirmBtn()).toBeDisabled();
  });

  it('逐文件按路径和指纹核对，全部完成才允许批准或加入批量审校（含单文件提案）', () => {
    const { props, update } = setup({ checkedFileKeys: new Set(), allowBatch: true, onAddToBatch: vi.fn() });
    const batch = screen.getByRole('button', { name: '加入批量审校' });
    for (const [i, file] of baseFiles.entries()) {
      expect(confirmBtn()).toBeDisabled();
      expect(batch).toBeDisabled();
      fireEvent.click(screen.getByLabelText(`已核对 ${file.file_path}`));
      expect(props.onToggleFile).toHaveBeenLastCalledWith(keys[i], true);
      update({ checkedFileKeys: new Set(keys.slice(0, i + 1)) });
      expect(screen.getByText(`已核对 ${i + 1} / 3 个文件`)).toBeVisible();
    }
    expect(confirmBtn()).toHaveAttribute('data-review-confirm');
    fireEvent.click(confirmBtn());
    fireEvent.click(batch);
    expect(props.onConfirm).toHaveBeenCalledTimes(1);
    expect(props.onAddToBatch).toHaveBeenCalledTimes(1);

    update({ checkedFileKeys: new Set([...keys, '旧版本']) });
    expect(confirmBtn()).toBeDisabled();
    expect(batch).toBeDisabled();

    update({ detail: makeDetail({ files: [baseFiles[0]] }), checkedFileKeys: new Set([keys[0]]) });
    expect(confirmBtn()).toBeEnabled();
    expect(batch).toBeEnabled();
  });

  it.each([
    [{ ...baseFiles[0], content_sha256: '' }, '缺少内容指纹'],
    [{ ...baseFiles[0], content_sha256: '   ' }, '缺少内容指纹'],
    [{ ...baseFiles[1], yaml_content: '' }, '缺少完整'],
    [{ ...baseFiles[1], yaml_content: ' \n\t ' }, '缺少完整'],
    [{ ...baseFiles[2], diff_text: '' }, '缺少删除差异'],
    [{ ...baseFiles[2], diff_text: '   ' }, '缺少删除差异'],
  ] as const)('缺失或纯空白必要数据时禁用复选框并阻断批准 %s', (file, warning) => {
    setup({
      detail: makeDetail({ files: [file] }),
      checkedFileKeys: new Set([JSON.stringify([file.file_path, file.content_sha256])]),
    });
    expect(screen.getByRole('alert')).toHaveTextContent(warning);
    expect(screen.getByRole('checkbox')).toBeDisabled();
    expect(confirmBtn()).toBeDisabled();
  });

  it('拒绝空文件列表与重复路径（含同指纹与不同指纹），并给出明确冲突提示', () => {
    const { update } = setup({ detail: makeDetail({ files: [] }), checkedFileKeys: new Set() });
    expect(confirmBtn()).toBeDisabled();

    const samePathSameSha = { ...baseFiles[0] };
    update({
      detail: makeDetail({ files: [baseFiles[0], samePathSameSha] }),
      checkedFileKeys: new Set([keys[0]]),
    });
    expect(screen.getAllByText(/存在重复文件路径/).length).toBeGreaterThanOrEqual(2);
    for (const cb of screen.getAllByRole('checkbox')) expect(cb).toBeDisabled();
    expect(confirmBtn()).toBeDisabled();

    const samePathDiffSha = { ...baseFiles[0], content_sha256: '9'.repeat(64) };
    update({
      detail: makeDetail({ files: [baseFiles[0], samePathDiffSha] }),
      checkedFileKeys: new Set([keys[0], JSON.stringify([samePathDiffSha.file_path, samePathDiffSha.content_sha256])]),
    });
    expect(screen.getAllByText(/存在重复文件路径/).length).toBeGreaterThanOrEqual(2);
    expect(confirmBtn()).toBeDisabled();
  });

  it.each<[InlinePreviewState, string, string?]>([
    [{ status: 'idle', blockers: [] }, '等待校验'],
    [{ status: 'loading', blockers: [] }, '正在校验基准与摘要…'],
    [{ status: 'blocked', blockers: [{ kind: 'conflict', message: '基准已变化' }] }, '基准已变化'],
    [{ status: 'ready', blockers: [{ kind: 'disclosure', message: '专题披露未确认' }], revision: 2, deliveryMode: 'approve_publish' }, '专题披露未确认'],
    [{ status: 'expired', blockers: [] }, '校验预览已过期（超过有效期），请重新校验后再批准', '重新校验'],
    [{ status: 'error', blockers: [], errorMessage: '网络异常', requestId: 'req-42' }, '网络异常', '重试校验'],
  ])('校验未通过或存在阻塞项时禁止确认并提示原因 %s', (preview, message, retry) => {
    const { props } = setup({ preview });
    expect(confirmBtn()).toBeDisabled();
    triggerShortcut();
    expect(props.onConfirm).not.toHaveBeenCalled();
    expect(screen.getByText(message)).toBeVisible();
    expect(screen.queryByText(/批量预览|可合并提交组|独立证据修订/)).toBeNull();
    if (preview.requestId) expect(screen.getByText(/req-42/)).toBeVisible();
    if (retry) {
      fireEvent.click(screen.getByRole('button', { name: retry }));
      expect(props.onRetryPreview).toHaveBeenCalledTimes(1);
    }
  });

  it('R2-B1：未绑定 revision 或 deliveryMode 的 ready 预览、以及切版/切换模式后的旧预览必须阻止批准', () => {
    const { props, update } = setup({ preview: { status: 'ready', blockers: [] } });
    expect(confirmBtn()).toBeDisabled();
    triggerShortcut();
    expect(props.onConfirm).not.toHaveBeenCalled();
    expect(screen.getByText(/校验结果与当前修订或交付方式不匹配/)).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '重新校验' }));
    expect(props.onRetryPreview).toHaveBeenCalledTimes(1);

    update({ preview: { status: 'ready', blockers: [], revision: 2 } });
    expect(confirmBtn()).toBeDisabled();

    update({ preview: { status: 'ready', blockers: [], deliveryMode: 'approve_publish' } });
    expect(confirmBtn()).toBeDisabled();

    update({ preview: readyPreview(1, 'approve_publish') });
    expect(confirmBtn()).toBeDisabled();

    update({ preview: readyPreview(2, 'approve_commit') });
    expect(confirmBtn()).toBeDisabled();

    update({ preview: readyPreview(2, 'approve_publish') });
    expect(confirmBtn()).toBeEnabled();
  });

  it('B1/N1：普通修订误传 evidenceOnly=true 拒绝跳过核对；真实仅证据修订仅允许 approve_publish 并支持原位切回', () => {
    const onChangeMode = vi.fn();
    const { props, update } = setup({
      detail: makeDetail({ impact_summary: {}, commit_status: null }),
      evidenceOnly: true,
      checkedFileKeys: new Set(),
      onChangeMode,
    });
    expect(screen.getByText(/修订类型与仅证据标记不一致/)).toBeVisible();
    expect(screen.getAllByRole('checkbox')).toHaveLength(3);
    expect(confirmBtn()).toBeDisabled();
    triggerShortcut();
    expect(props.onConfirm).not.toHaveBeenCalled();

    const evidenceDetail = makeDetail({ impact_summary: { evidence_only: true }, commit_status: 'evidence_only' });
    update({
      detail: evidenceDetail,
      evidenceOnly: true,
      checkedFileKeys: new Set(),
      allowedModes: [
        { mode: 'approve_publish', label: '批准并发布' },
        { mode: 'approve_handoff', label: '批准并移交' },
      ],
      selectedMode: 'approve_handoff',
      onChangeMode,
    });
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.getByText(/仅证据修订只支持「批准并发布」/)).toBeVisible();
    expect(confirmBtn()).toBeDisabled();
    // Can recover in-place by selecting approve_publish
    fireEvent.change(screen.getByRole('combobox', { name: '切换交付方式' }), { target: { value: 'approve_publish' } });
    expect(onChangeMode).toHaveBeenCalledWith('approve_publish');

    update({
      detail: evidenceDetail,
      evidenceOnly: true,
      checkedFileKeys: new Set(),
      allowedModes: [
        { mode: 'approve_publish', label: '批准并发布' },
        { mode: 'approve_handoff', label: '批准并移交' },
      ],
      selectedMode: 'approve_publish',
      preview: readyPreview(2, 'approve_publish'),
    });
    expect(confirmBtn()).toBeEnabled();
    fireEvent.click(confirmBtn());
    expect(props.onConfirm).toHaveBeenCalledOnce();
  });

  it('只提供获准的交付方式，跟随选择更新确认文案并可返回修改', () => {
    const allowedModes = [
      { mode: 'approve_publish', label: '批准并发布' },
      { mode: 'approve_handoff', label: '批准并移交' },
    ] satisfies InlineFinalCheckProps['allowedModes'];
    const { props, update } = setup({ allowedModes, onChangeMode: vi.fn() });
    expect(screen.queryByText('批准并提交')).toBeNull();
    expect(screen.queryByText('加入批量审校')).toBeNull();
    fireEvent.change(screen.getByRole('combobox', { name: '切换交付方式' }), { target: { value: 'approve_handoff' } });
    expect(props.onChangeMode).toHaveBeenCalledWith('approve_handoff');
    update({ selectedMode: 'approve_handoff', preview: readyPreview(2, 'approve_handoff') });
    expect(confirmBtn()).toHaveAccessibleName('确认批准并移交');
    update({ allowedModes: allowedModes.slice(1), selectedMode: 'approve_publish' });
    expect(confirmBtn()).toBeDisabled();
    fireEvent.click(screen.getByText('返回继续修改'));
    expect(props.onCancel).toHaveBeenCalledOnce();
  });

  it('同路径同指纹进入下一修订时重新展示完整正文并禁用旧预览批准', () => {
    const { update } = setup();
    fireEvent.click(screen.getAllByText('变更差异')[0]);
    update({ detail: makeDetail({ current_revision: 3 }) });
    expect(screen.getAllByText('完整正文')[0]).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText(baseFiles[0].yaml_content)).toBeVisible();
    expect(confirmBtn()).toBeDisabled();
  });

  it('多面板、disabled、submitting 以及区域外/输入控件/隐藏/弹窗遮挡下 Ctrl+Enter 均不误触发', () => {
    const onConfirmA = vi.fn();
    const onConfirmB = vi.fn();
    const { rerender } = render(
      <div>
        <button type="button" data-testid="outside-btn">页面其他按钮</button>
        <div data-testid="host">
          <InlineFinalCheck
            detail={detail}
            primaryMode="approve_publish"
            primaryLabel="批准并发布"
            selectedMode="approve_publish"
            preview={readyPreview()}
            checkedFileKeys={new Set(keys)}
            onToggleFile={vi.fn()}
            onConfirm={onConfirmA}
            onCancel={vi.fn()}
            onRetryPreview={vi.fn()}
          />
          <InlineFinalCheck
            detail={detail}
            primaryMode="approve_publish"
            primaryLabel="批准并发布"
            selectedMode="approve_publish"
            preview={readyPreview()}
            checkedFileKeys={new Set(keys)}
            onToggleFile={vi.fn()}
            onConfirm={onConfirmB}
            onCancel={vi.fn()}
            onRetryPreview={vi.fn()}
          />
        </div>
      </div>,
    );

    const panels = screen.getAllByTestId('inline-final-check');
    const outsideBtn = screen.getByTestId('outside-btn');
    outsideBtn.focus();
    fireEvent.keyDown(outsideBtn, { key: 'Enter', ctrlKey: true });
    fireEvent.keyDown(document, { key: 'Enter', ctrlKey: true });
    expect(onConfirmA).not.toHaveBeenCalled();
    expect(onConfirmB).not.toHaveBeenCalled();

    // Trigger inside panel B ONLY calls B
    fireEvent.keyDown(panels[1], { key: 'Enter', ctrlKey: true });
    expect(onConfirmA).not.toHaveBeenCalled();
    expect(onConfirmB).toHaveBeenCalledOnce();

    // Test repeat, composing, keyCode 229, checkbox, hidden/display/inert/aria-hidden, alertdialog, disabled, submitting
    const onConfirm = vi.fn();
    rerender(
      <div data-testid="host">
        <InlineFinalCheck
          detail={detail}
          primaryMode="approve_publish"
          primaryLabel="批准并发布"
          selectedMode="approve_publish"
          preview={readyPreview()}
          checkedFileKeys={new Set(keys)}
          onToggleFile={vi.fn()}
          onConfirm={onConfirm}
          onCancel={vi.fn()}
          onRetryPreview={vi.fn()}
          allowedModes={[
            { mode: 'approve_publish', label: '批准并发布' },
            { mode: 'approve_commit', label: '批准并提交' },
          ]}
          onChangeMode={vi.fn()}
        />
      </div>,
    );

    const panel = screen.getByTestId('inline-final-check');
    fireEvent.keyDown(screen.getAllByRole('checkbox')[0], { key: 'Enter', ctrlKey: true });
    fireEvent.keyDown(screen.getByRole('combobox', { name: '切换交付方式' }), { key: 'Enter', ctrlKey: true });
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true, repeat: true });
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true, isComposing: true });
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true, keyCode: 229 });

    const host = screen.getByTestId('host');
    host.hidden = true;
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true });
    host.hidden = false;
    host.style.display = 'none';
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true });
    host.style.display = '';
    host.setAttribute('inert', '');
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true });
    host.removeAttribute('inert');
    host.setAttribute('aria-hidden', 'true');
    fireEvent.keyDown(panel, { key: 'Enter', ctrlKey: true });
    host.removeAttribute('aria-hidden');
    expect(onConfirm).not.toHaveBeenCalled();

    // Disabled / submitting / alertdialog occlusion
    for (const extra of [{ disabled: true }, { submitting: true }]) {
      rerender(
        <InlineFinalCheck
          detail={detail}
          primaryMode="approve_publish"
          primaryLabel="批准并发布"
          selectedMode="approve_publish"
          preview={readyPreview()}
          checkedFileKeys={new Set(keys)}
          onToggleFile={vi.fn()}
          onConfirm={onConfirm}
          onCancel={vi.fn()}
          onRetryPreview={vi.fn()}
          {...extra}
        />,
      );
      fireEvent.keyDown(screen.getByTestId('inline-final-check'), { key: 'Enter', ctrlKey: true });
    }
    rerender(
      <div>
        <div role="alertdialog">其他确认弹窗</div>
        <InlineFinalCheck
          detail={detail}
          primaryMode="approve_publish"
          primaryLabel="批准并发布"
          selectedMode="approve_publish"
          preview={readyPreview()}
          checkedFileKeys={new Set(keys)}
          onToggleFile={vi.fn()}
          onConfirm={onConfirm}
          onCancel={vi.fn()}
          onRetryPreview={vi.fn()}
        />
      </div>,
    );
    fireEvent.keyDown(screen.getByTestId('inline-final-check'), { key: 'Enter', ctrlKey: true });
    expect(onConfirm).not.toHaveBeenCalled();
  });
});
