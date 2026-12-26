import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { jsonResponse } from '../test/httpFixtures';
import { AssetImpacts } from './AssetImpacts';
import { PublishedRevision } from './EvidenceRelease';
import { MigrationReview } from './MigrationReview';
import { PublishedModels } from './NativeModels';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const ok = (data: unknown) => jsonResponse({ code: 'OK', request_id: 'review', message: '', data });

// #120 and #124. Both fields can invalidate either of two in-flight reads.
it('discards a late catalog after either release field changes', async () => {
  for (const delayed of ['first', 'second']) {
    for (const field of ['发布号', '对比发布号']) {
      let finish!: (response: Response) => void;
      let started!: () => void;
      const waiting = new Promise<void>(resolve => { started = resolve; });
      const late = new Promise<Response>(resolve => { finish = resolve; });
      const catalog = (release_id: string) => ok({
        release_id, commit_sha: 'a'.repeat(40), items: [], evidence_manifest: [],
      });
      vi.stubGlobal('fetch', async (url: string) => {
        const id = new URL(url, location.origin).searchParams.get('release_id')!;
        if (id !== delayed) return catalog(id);
        started();
        return late;
      });
      const view = render(<PublishedModels projectId="proj_dw" />);
      fireEvent.change(screen.getByLabelText('发布号'), { target: { value: 'first' } });
      fireEvent.change(screen.getByLabelText('对比发布号'), { target: { value: 'second' } });
      fireEvent.click(screen.getByText('读取发布'));
      await waiting;
      fireEvent.change(screen.getByLabelText(field), { target: { value: 'next' } });
      await act(async () => { finish(catalog(delayed)); await late; });
      expect(screen.queryByText(/发布 first|发布 second|已发布证据/)).toBeNull();
      expect(screen.getByLabelText(field)).toHaveValue('next');
      view.unmount();
    }
  }
});

it('shows approval evidence for the exact proposal and revision only', async () => {
  const rows = ['a', 'b'].flatMap(proposal_id => [1, 2].map(revision => ({
    proposal_id, revision, entity_ref: 'metric:' + proposal_id + revision,
    definition_sha256: 'a'.repeat(64), source_evidence_sha256: 'b'.repeat(64),
  })));
  vi.stubGlobal('fetch', async () => ok({ release_id: 'r1', evidence_manifest: rows }));
  for (const row of rows) {
    const view = render(<PublishedRevision projectId="dw" proposal={row.proposal_id} revision={row.revision} />);
    fireEvent.click(screen.getByText('核对当前发布与获批修订'));
    const result = await screen.findByText(/metric:/);
    expect(result).toHaveTextContent(row.entity_ref);
    expect(screen.getAllByText(/metric:/)).toHaveLength(1);
    view.unmount();
  }
});

// #126. Manifest verification overrides even a fully recovered result.
it('counts only outstanding causes and hides unverifiable impacts', () => {
  const reasons = ['physical', 'missing_exception', 'business_conflict'];
  for (let mask = 0; mask < 2 ** reasons.length; mask++) {
    const causes = reasons.map((reason, i) => ({
      id: reason, reason, cause_code: reason, trigger_evidence: '提案 ' + i,
      ref: 'metric:air__profit', definition_sha256: 'a'.repeat(64),
      recovery_basis: mask & (1 << i) ? '已核验 ' + i : null,
    }));
    const open = causes.filter(c => c.recovery_basis === null).length;
    const items = [{ ref: 'metric:air__rate', status: open ? 'quarantine' as const : 'recovered' as const, causes }];
    const view = render(<AssetImpacts items={items} verified />);
    const summary = screen.getByRole('button');
    expect(summary).toHaveTextContent(open + ' 项未解除');
    fireEvent.click(summary);
    for (const cause of causes) {
      expect(screen.getByText((cause.recovery_basis ? '已解除' : '未解除') + ' · ' + cause.reason)).toBeVisible();
    }
    view.rerender(<AssetImpacts items={items} verified={false} />);
    expect(screen.getByRole('alert')).toHaveTextContent('影响状态未知');
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByText(/metric:air/)).toBeNull();
    view.unmount();
  }
});

// #125 and #131. The whole page and each run must agree on the review being shown.
it('rejects any mismatched review context before showing a run', async () => {
  for (let mask = 0; mask < 16; mask++) {
    const run = {
      project_id: mask & 1 ? 'elsewhere' : 'dw', proposal_id: mask & 2 ? 'other' : 'p',
      revision: mask & 4 ? 2 : 3, synthesis_run_id: 'run-42', target: '订单',
      phase: 'blocked', blocker: '人工稿存在差异', version: 5, usage: {},
      coverage: { denominator: 2, verified: 1, merged: 0, by_status: { PENDING: 1 } },
    };
    vi.stubGlobal('fetch', async () => ok({
      items: [], page: 1, total: 0, total_pages: 0, version: mask & 8 ? 2 : 3, runs: [run],
    }));
    const access = { projectId: 'dw', onDenied: vi.fn() };
    const view = render(<MigrationReview access={access} proposal="p" revision={3} />);
    fireEvent.click(screen.getByText('核对迁移去向与出处'));
    if (mask) {
      expect(await screen.findByRole('alert')).toHaveTextContent('提案或修订已变化');
      expect(screen.queryByText(/订单|人工稿/)).toBeNull();
    } else {
      expect(await screen.findByText(/先核对人工稿与候选文件的差异/)).toBeVisible();
    }
    view.unmount();
  }
});
