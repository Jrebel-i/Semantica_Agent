import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { PersonalEnvVarsPanel } from './PersonalEnvVarsPanel';
import { PersonalSkillsPanel } from './PersonalSkillsPanel';

vi.mock('./ChatSessions', () => ({ useChatSessions: () => ({ draft: {} }) }));

afterEach(() => vi.unstubAllGlobals());

function reply(data: unknown, status = 200, code = 'OK') {
  return Response.json({ code, message: code, request_id: 'workspace', data }, { status });
}

it('aborts the in-flight environment read immediately on unmount', () => {
  const request = vi.fn<typeof fetch>(() => new Promise(() => {}));
  vi.stubGlobal('fetch', request);
  const panel = render(<PersonalEnvVarsPanel />);
  const signal = request.mock.calls[0][1]?.signal;
  expect(signal?.aborted).toBe(false);
  panel.unmount();
  expect(signal?.aborted).toBe(true);
});

it('keeps the draft through a 409 and refresh, then saves against the refreshed set', async () => {
  const user = userEvent.setup();
  const other = { key: 'OTHER', value: 'two', secret: false };
  const mineSaved = { env_var_id: 'm', key: 'MINE', value: null, secret: true, has_value: true };
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(reply({ version: 'v1', total: 0, items: [] }))
    .mockResolvedValueOnce(reply(null, 409, 'ENV_VARS_VERSION_CONFLICT'))
    .mockResolvedValueOnce(reply({ version: 'v2', total: 1, items: [{ ...other, env_var_id: 'y' }] }))
    .mockResolvedValueOnce(reply({ version: 'v3', total: 2, items: [{ ...other, env_var_id: 'y' }, mineSaved] }))
    .mockResolvedValueOnce(reply(null, 409, 'ENV_VARS_VERSION_CONFLICT'));
  vi.stubGlobal('fetch', request);
  render(<PersonalEnvVarsPanel />);
  const add = screen.getByTestId('btn-open-add-env');
  await waitFor(() => expect(add).toBeEnabled());
  await user.click(add);
  await user.type(screen.getByTestId('input-env-key'), 'MINE');
  await user.type(screen.getByTestId('input-env-value'), 'draft');
  await user.click(screen.getByTestId('btn-submit-env-var'));
  const conflictError = await screen.findByTestId('env-key-error');
  expect(conflictError).toHaveTextContent('环境变量已变化');
  expect(conflictError).toHaveTextContent('workspace');
  expect(JSON.parse(String(request.mock.calls[1][1]?.body)).expected_version).toBe('v1');
  await user.click(screen.getByRole('button', { name: /刷新/ }));
  await screen.findByTestId('env-row-OTHER');
  expect(screen.getByTestId('input-env-key')).toHaveValue('MINE');
  expect(screen.getByTestId('input-env-value')).toHaveValue('draft');
  await user.click(screen.getByTestId('btn-submit-env-var'));
  expect(JSON.parse(String(request.mock.calls[3][1]?.body))).toEqual({
    expected_version: 'v2', env_vars: [other, { key: 'MINE', value: 'draft', secret: true }],
  });
  await user.click(screen.getByTestId('btn-delete-env-OTHER'));
  await user.click(screen.getByTestId('btn-confirm-delete-env'));
  expect(JSON.parse(String(request.mock.calls[4][1]?.body))).toEqual({
    expected_version: 'v3', env_vars: [{ key: 'MINE', secret: true }],
  });
  const conflictAlert = await screen.findByRole('alert');
  expect(conflictAlert).toHaveTextContent('workspace');
  expect(screen.getByRole('button', { name: /刷新/ })).toBeEnabled();
});

it('refuses unversioned or total-missing env-vars responses and recovers from refresh AbortError after 409', async () => {
  const user = userEvent.setup();
  const other = { env_var_id: 'y', key: 'OTHER', value: 'two', secret: false };
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(reply({ items: [], total: 0 }))
    .mockResolvedValueOnce(reply({ version: 'v1', items: [] }))
    .mockResolvedValueOnce(reply({ version: 'v1', total: 1, items: [other] }))
    .mockResolvedValueOnce(reply(null, 409, 'ENV_VARS_VERSION_CONFLICT'))
    .mockRejectedValueOnce(new DOMException('aborted', 'AbortError'))
    .mockResolvedValueOnce(reply({ version: 'v2', total: 1, items: [other] }));
  vi.stubGlobal('fetch', request);
  render(<PersonalEnvVarsPanel />);
  expect(await screen.findByRole('alert')).toHaveTextContent('workspace');
  expect(screen.getByTestId('btn-open-add-env')).toBeDisabled();
  // Second GET omits total -> must remain blocked!
  await user.click(screen.getByRole('button', { name: /刷新/ }));
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(screen.getByTestId('btn-open-add-env')).toBeDisabled();
  // Third GET valid -> opens add modal, hits 409, then refresh throws AbortError -> must NOT stay stuck loading!
  await user.click(screen.getByRole('button', { name: /刷新/ }));
  await waitFor(() => expect(screen.getByTestId('btn-open-add-env')).toBeEnabled());
  await user.click(screen.getByTestId('btn-open-add-env'));
  await user.type(screen.getByTestId('input-env-key'), 'MINE');
  await user.type(screen.getByTestId('input-env-value'), 'draft');
  await user.click(screen.getByTestId('btn-submit-env-var'));
  await screen.findByTestId('env-key-error');
  await user.click(screen.getByRole('button', { name: /刷新/ }));
  await waitFor(() => expect(screen.getByRole('button', { name: /刷新/ })).toBeEnabled());
  expect(screen.getByTestId('input-env-key')).toHaveValue('MINE');
  expect(screen.getByTestId('btn-submit-env-var')).toBeDisabled();
  // Clicking refresh again recovers and re-enables save!
  await user.click(screen.getByRole('button', { name: /刷新/ }));
  await waitFor(() => expect(screen.getByTestId('btn-submit-env-var')).toBeEnabled());
});

const skill = {
  skill_id: 's1',
  version: 1,
  name: 'helper',
  description: 'helper desc',
  skill_md_content: '# helper',
  enabled: true,
  files: [{ path: 'SKILL.md', size_bytes: 8, is_text: true, preview_text: '# helper' }],
  content_sha256: 'digest',
};

it.each([409, 200])('checks the preview identity and rejects conflicting or skipped versions (%i)', async status => {
  const user = userEvent.setup();
  const preview = { ...skill, conflict: true, existing_skill_id: 's1', existing_version: 1, suggested_rename: 'helper-v2' };
  const newer = { ...skill, version: 3 };
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(reply({ items: [skill], total: 1 }))
    .mockResolvedValueOnce(reply({ mode: 'preview', preview }))
    .mockResolvedValueOnce(status === 409 ? reply(null, 409, 'SKILL_VERSION_CONFLICT') : reply({ mode: 'saved', skill: newer }))
    .mockResolvedValueOnce(status === 409
      ? reply({ mode: 'preview', preview: { ...preview, existing_version: 2 } })
      : reply({ items: [newer], total: 1 }));
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  await screen.findByTestId('skill-card-helper');
  await user.click(screen.getByTestId('btn-open-upload-skill'));
  await user.upload(screen.getByLabelText('单个 SKILL.md'), new File(['# helper'], 'SKILL.md'));
  await user.click(await screen.findByTestId('btn-conflict-overwrite'));
  await user.click(screen.getByRole('button', { name: '确认覆盖' }));
  if (status === 409) {
    const uploadError = await screen.findByTestId('skill-upload-error');
    expect(uploadError).toHaveTextContent(/版本已变化.*重新预览/);
    expect(uploadError).toHaveTextContent('workspace');
    expect(screen.queryByTestId('btn-conflict-overwrite')).toBeNull();
    await user.click(screen.getByRole('button', { name: '重新预览' }));
    expect((request.mock.calls[3][1]?.body as FormData).get('preview_only')).toBe('true');
    expect(await screen.findByTestId('btn-conflict-overwrite')).toBeEnabled();
  } else {
    expect(await screen.findByRole('button', { name: '重新核对技能列表' })).toBeVisible();
  }
  const body = request.mock.calls[2][1]?.body as FormData;
  expect(body.get('expected_skill_id')).toBe('s1');
  expect(body.get('expected_version')).toBe('1');
});

it('locks only the toggled row until the server returns its enabled state', async () => {
  let resolve!: (response: Response) => void;
  const pending = new Promise<Response>(done => { resolve = done; });
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(reply({ items: [skill, { ...skill, skill_id: 's2', name: 'other' }], total: 2 }))
    .mockReturnValue(pending);
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  const button = await screen.findByTestId('toggle-skill-helper');
  fireEvent.click(button);
  fireEvent.click(button);
  expect(request).toHaveBeenCalledTimes(2);
  expect(button).toBeDisabled();
  expect(screen.getByTestId('toggle-skill-other')).toBeEnabled();
  expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({ enabled: false });
  resolve(reply({ ...skill, enabled: false }));
  await waitFor(() => expect(button).toHaveAttribute('aria-pressed', 'false'));
  expect(button).toBeEnabled();
});

it.each([true, false])(
  'preserves a newer toggle PATCH when an older list GET resolves afterwards (includeTarget=%s)',
  async (includeTarget) => {
    const user = userEvent.setup();
    const second = { ...skill, skill_id: 's2', name: 'other', description: 'old', skill_md_content: '# old' };
    let resolveToggle!: (response: Response) => void;
    let resolveStaleList!: (response: Response) => void;
    const togglePending = new Promise<Response>(done => { resolveToggle = done; });
    const staleListPending = new Promise<Response>(done => { resolveStaleList = done; });
    let getCount = 0;
    const request = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
        getCount += 1;
        return getCount === 1
          ? Promise.resolve(reply({ items: [skill, second], total: 2 }))
          : staleListPending;
      }
      if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') return togglePending;
      if (url.endsWith('/api/v1/me/skills/s2') && method === 'PATCH') {
        return Promise.resolve(reply({ ...second, version: 2, description: 'edited' }));
      }
      return Promise.resolve(reply({}));
    });
    vi.stubGlobal('fetch', request);
    render(<PersonalSkillsPanel />);
    const toggleA = await screen.findByTestId('toggle-skill-helper');
    fireEvent.click(toggleA);
    // Edit skill B to trigger a list GET before skill A's toggle PATCH settles
    await user.click(screen.getByTestId('btn-edit-skill-other'));
    await user.click(screen.getByTestId('btn-submit-edit-skill'));
    // Skill A PATCH resolves first with enabled=false, then stale list GET resolves (with or without A)
    resolveToggle(reply({ ...skill, enabled: false }));
    await waitFor(() => expect(screen.getByTestId('skills-action-banner')).toHaveTextContent('已停用'));
    const staleItems = includeTarget
      ? [skill, { ...second, version: 2, description: 'edited' }]
      : [{ ...second, version: 2, description: 'edited' }];
    resolveStaleList(reply({ items: staleItems, total: staleItems.length }));
    await waitFor(() => expect(screen.getByTestId('skill-card-other')).toHaveTextContent('v2'));
    expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false');
  },
);

it.each([
  ['edit', false],
  ['overwrite', false],
  ['edit', true],
  ['overwrite', true],
] as const)(
  'preserves newer same-version toggle state when a late %s v2 receipt arrives afterwards (viaReadback=%s)',
  async (kind, viaReadback) => {
    const user = userEvent.setup();
    const v2Enabled = { ...skill, version: 2, enabled: true, content_sha256: 'digest-v2' };
    const v2Disabled = { ...v2Enabled, enabled: false };
    const preview = { ...skill, content_sha256: 'digest-v2', conflict: true, existing_skill_id: 's1', existing_version: 1, suggested_rename: 'helper-v2' };
    let getCount = 0;
    let resolveWrite!: (response: Response) => void;
    let resolveToggle!: (response: Response) => void;
    const writePending = new Promise<Response>(done => { resolveWrite = done; });
    const togglePending = new Promise<Response>(done => { resolveToggle = done; });
    const request = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
        getCount += 1;
        if (getCount === 1) return Promise.resolve(reply({ items: [skill], total: 1 }));
        if (viaReadback && getCount === 2) return Promise.resolve(reply({ items: [v2Disabled], total: 1 }));
        return Promise.reject(new DOMException('aborted', 'AbortError'));
      }
      if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') {
        const body = JSON.parse(String(init?.body ?? '{}'));
        if ('content' in body) return writePending;
        return togglePending;
      }
      if (url.endsWith('/api/v1/me/skills/upload') && method === 'POST') {
        const form = init?.body as FormData;
        if (form.get('preview_only') === 'true') return Promise.resolve(reply({ mode: 'preview', preview }));
        return writePending;
      }
      return Promise.resolve(reply({}));
    });
    vi.stubGlobal('fetch', request);
    render(<PersonalSkillsPanel />);
    const toggleA = await screen.findByTestId('toggle-skill-helper');
    // 1. Start disable toggle PATCH (in-flight), 2. Start edit or overwrite (in-flight)
    fireEvent.click(toggleA);
    if (kind === 'edit') {
      await user.click(screen.getByTestId('btn-edit-skill-helper'));
      await user.click(screen.getByTestId('btn-submit-edit-skill'));
    } else {
      await user.click(screen.getByTestId('btn-open-upload-skill'));
      await user.upload(screen.getByLabelText('单个 SKILL.md'), new File(['# helper v2'], 'SKILL.md'));
      await user.click(await screen.findByTestId('btn-conflict-overwrite'));
      await user.click(screen.getByRole('button', { name: '确认覆盖' }));
    }
    // 3. Toggle confirms v2 enabled=false (either directly or via 503 -> readback GET #2)
    resolveToggle(viaReadback ? reply(null, 503, 'UNAVAILABLE') : reply(v2Disabled));
    await waitFor(() => expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false'));
    // 4. Late edit/overwrite receipt arrives with v2 enabled=true, followed by aborted refresh GET
    resolveWrite(kind === 'edit' ? reply(v2Enabled) : reply({ mode: 'saved', skill: v2Enabled }));
    await waitFor(() => expect(getCount).toBe(viaReadback ? 3 : 2));
    expect(screen.getByTestId('skill-card-helper')).toHaveTextContent('v2');
    expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false');
  },
);

it('does not overwrite a newer toggle PATCH when an uncertain overwrite reconcile GET resolves afterwards', async () => {
  const user = userEvent.setup();
  const v2Enabled = { ...skill, version: 2, enabled: true, content_sha256: 'digest-v2' };
  const v2Disabled = { ...v2Enabled, enabled: false };
  const preview = { ...skill, content_sha256: 'digest-v2', conflict: true, existing_skill_id: 's1', existing_version: 1, suggested_rename: 'helper-v2' };
  let getCount = 0;
  let resolveToggle!: (response: Response) => void;
  let resolveReconcileGet!: (response: Response) => void;
  const togglePending = new Promise<Response>(done => { resolveToggle = done; });
  const reconcileGetPending = new Promise<Response>(done => { resolveReconcileGet = done; });
  const request = vi.fn<typeof fetch>((input, init) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(reply({ items: [skill], total: 1 }));
      return reconcileGetPending;
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') return togglePending;
    if (url.endsWith('/api/v1/me/skills/upload') && method === 'POST') {
      const form = init?.body as FormData;
      if (form.get('preview_only') === 'true') return Promise.resolve(reply({ mode: 'preview', preview }));
      return Promise.resolve(reply(null, 503, 'UNAVAILABLE'));
    }
    return Promise.resolve(reply({}));
  });
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  const toggleA = await screen.findByTestId('toggle-skill-helper');
  // 1. Start disable toggle PATCH, 2. Overwrite returns 503 -> triggers reconcile GET #2 (delayed)
  fireEvent.click(toggleA);
  await user.click(screen.getByTestId('btn-open-upload-skill'));
  await user.upload(screen.getByLabelText('单个 SKILL.md'), new File(['# helper v2'], 'SKILL.md'));
  await user.click(await screen.findByTestId('btn-conflict-overwrite'));
  await user.click(screen.getByRole('button', { name: '确认覆盖' }));
  await waitFor(() => expect(getCount).toBe(2));
  // 3. Toggle PATCH resolves first with v2 enabled=false
  resolveToggle(reply(v2Disabled));
  await waitFor(() => expect(screen.getByTestId('skills-action-banner')).toHaveTextContent('已停用'));
  // 4. Delayed reconcile GET resolves matching overwrite (v2 enabled=true) -> finishImport must NOT flip back!
  resolveReconcileGet(reply({ items: [v2Enabled], total: 1 }));
  await waitFor(() => expect(screen.queryByTestId('skill-upload-modal')).toBeNull());
  expect(screen.getByTestId('skill-card-helper')).toHaveTextContent('v2');
  expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false');
});

it('reconciles uncertain toggle failures via readback and offers retry when readback fails', async () => {
  const user = userEvent.setup();
  let getCount = 0;
  const request = vi.fn<typeof fetch>((input, init) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(reply({ items: [skill], total: 1 }));
      if (getCount === 2) return Promise.reject(new TypeError('offline during readback'));
      return Promise.resolve(reply({ items: [{ ...skill, enabled: false }], total: 1 }));
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') {
      return Promise.reject(new TypeError('network drop after server commit'));
    }
    return Promise.resolve(reply({}));
  });
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  const button = await screen.findByTestId('toggle-skill-helper');
  fireEvent.click(button);
  const alert = await screen.findByTestId('skill-toggle-uncertain-helper');
  expect(alert).toHaveTextContent(/状态未知/);
  expect(button).toBeDisabled();
  // Clicking disabled / uncertain toggle must not re-fire PATCH
  fireEvent.click(button);
  expect(request.mock.calls.filter(([, i]) => (i?.method ?? 'GET').toUpperCase() === 'PATCH')).toHaveLength(1);
  // Retry readback resolves authoritative server state and unlocks row
  await user.click(screen.getByRole('button', { name: '重试刷新状态' }));
  await waitFor(() => expect(button).toHaveAttribute('aria-pressed', 'false'));
  expect(button).toBeEnabled();
  expect(screen.queryByTestId('skill-toggle-uncertain-helper')).toBeNull();
});

it('ends loading when readback supersedes an in-flight refresh and rejects malformed toggle/readback receipts', async () => {
  const user = userEvent.setup();
  const second = { ...skill, skill_id: 's2', name: 'other', description: 'old', skill_md_content: '# old' };
  let getCount = 0;
  let resolveToggle!: (response: Response) => void;
  let resolveStaleGet!: (response: Response) => void;
  const togglePending = new Promise<Response>(done => { resolveToggle = done; });
  const staleGet = new Promise<Response>(done => { resolveStaleGet = done; });
  const request = vi.fn<typeof fetch>((input, init) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(reply({ items: [skill, second], total: 2 }));
      if (getCount === 2) return staleGet;
      if (getCount === 3) return Promise.resolve(reply({ items: [{ skill_id: 's1', name: 'helper', version: 1 }], total: 1 }));
      return Promise.resolve(reply({ items: [{ ...skill, enabled: false }, { ...second, version: 2 }], total: 2 }));
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') {
      return togglePending;
    }
    if (url.endsWith('/api/v1/me/skills/s2') && method === 'PATCH') {
      return Promise.resolve(reply({ ...second, version: 2 }));
    }
    return Promise.resolve(reply({}));
  });
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  const toggleA = await screen.findByTestId('toggle-skill-helper');
  // 1. Start toggle A (in-flight), 2. Edit skill B -> triggers staleGet (loading=true).
  fireEvent.click(toggleA);
  await user.click(screen.getByTestId('btn-edit-skill-other'));
  await user.click(screen.getByTestId('btn-submit-edit-skill'));
  await screen.findByTestId('state-loading');
  // 3. Toggle A settles with malformed receipt -> triggers readback #3 which clears loading=false
  //    but returns malformed row without `enabled`, keeping row locked with retry button.
  resolveToggle(reply({ enabled: false }));
  const alert = await screen.findByTestId('skill-toggle-uncertain-helper');
  expect(alert).toHaveTextContent(/状态未知/);
  expect(screen.queryByTestId('state-loading')).toBeNull();
  expect(screen.getByTestId('toggle-skill-helper')).toBeDisabled();
  resolveStaleGet(reply({ items: [skill, second], total: 2 }));
  // Retry readback #4 returns valid items -> reconciles & unlocks.
  await user.click(screen.getByRole('button', { name: '重试刷新状态' }));
  await waitFor(() => expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false'));
  expect(screen.getByTestId('toggle-skill-helper')).toBeEnabled();
});

it('clears loading on current-generation AbortError and rejects regressed, missing-total, missing-target, and corrupt-file readbacks', async () => {
  const user = userEvent.setup();
  const v2Skill = { ...skill, version: 2 };
  const second = { ...skill, skill_id: 's2', name: 'other', description: 'old', skill_md_content: '# old' };
  let getCount = 0;
  let resolveToggle!: (response: Response) => void;
  let resolveStaleGet!: (response: Response) => void;
  const togglePending = new Promise<Response>(done => { resolveToggle = done; });
  const staleGet = new Promise<Response>(done => { resolveStaleGet = done; });
  const request = vi.fn<typeof fetch>((input, init) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(reply({ items: [v2Skill, second], total: 2 }));
      if (getCount === 2) return staleGet;
      // #3: AbortError while superseding staleGet -> MUST clear loading=false!
      if (getCount === 3) return Promise.reject(new DOMException('aborted', 'AbortError'));
      // #4: Regressed v1 readback for known v2 skill -> MUST stay locked!
      if (getCount === 4) return Promise.resolve(reply({ items: [{ ...skill, version: 1, enabled: false }, second], total: 2 }));
      // #5: Readback missing uncertain skill A (total: 1, items: [second]) -> MUST keep A visible & locked!
      if (getCount === 5) return Promise.resolve(reply({ items: [second], total: 1 }));
      // #6: Readback missing total -> MUST stay locked!
      if (getCount === 6) return Promise.resolve(reply({ items: [{ ...v2Skill, enabled: false }, second] }));
      // #7: Readback with corrupt files:[null] -> MUST stay locked!
      if (getCount === 7) return Promise.resolve(reply({ items: [{ ...v2Skill, enabled: false, files: [null] }, second], total: 2 }));
      return Promise.resolve(reply({ items: [{ ...v2Skill, enabled: false }, { ...second, version: 2 }], total: 2 }));
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') return togglePending;
    if (url.endsWith('/api/v1/me/skills/s2') && method === 'PATCH') {
      return Promise.resolve(reply({ ...second, version: 2 }));
    }
    return Promise.resolve(reply({}));
  });
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  const toggleA = await screen.findByTestId('toggle-skill-helper');
  fireEvent.click(toggleA);
  await user.click(screen.getByTestId('btn-edit-skill-other'));
  await user.click(screen.getByTestId('btn-submit-edit-skill'));
  await screen.findByTestId('state-loading');
  // Pure stale-version receipt (with valid files!) -> triggers readback #3 (AbortError)
  resolveToggle(reply({ ...skill, version: 1, enabled: false }));
  const alert = await screen.findByTestId('skill-toggle-uncertain-helper');
  expect(alert).toBeVisible();
  expect(screen.queryByTestId('state-loading')).toBeNull();
  expect(screen.getByTestId('toggle-skill-helper')).toBeDisabled();
  resolveStaleGet(reply({ items: [v2Skill, second], total: 2 }));
  // Retry #4 (regressed v1), #5 (missing A), #6 (missing total), #7 (files:[null]) -> ALL keep A locked!
  for (const expectedGet of [4, 5, 6, 7]) {
    await user.click(screen.getByRole('button', { name: '重试刷新状态' }));
    await waitFor(() => expect(getCount).toBe(expectedGet));
    expect(screen.getByTestId('skill-toggle-uncertain-helper')).toBeVisible();
    expect(screen.getByTestId('toggle-skill-helper')).toBeDisabled();
    expect(screen.queryByTestId('skills-action-banner')).toBeNull();
  }
  // Retry #8 -> valid full list resolves & unlocks!
  await user.click(screen.getByRole('button', { name: '重试刷新状态' }));
  await waitFor(() => expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false'));
  expect(screen.getByTestId('toggle-skill-helper')).toBeEnabled();
});

it('rejects a stale v1 toggle PATCH when an intervening GET advances the skill to v2 and rejects corrupt files:[null] or fractional size_bytes PATCH', async () => {
  const user = userEvent.setup();
  const second = { ...skill, skill_id: 's2', name: 'other', description: 'old', skill_md_content: '# old' };
  const v2Skill = { ...skill, version: 2, enabled: true };
  let getCount = 0;
  let patchCount = 0;
  let resolveToggle!: (response: Response) => void;
  const togglePending = new Promise<Response>(done => { resolveToggle = done; });
  const request = vi.fn<typeof fetch>((input, init) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(reply({ items: [skill, second], total: 2 }));
      if (getCount === 4) {
        // Fractional size_bytes must be rejected as malformed!
        return Promise.resolve(reply({
          items: [{ ...v2Skill, enabled: false, files: [{ path: 'SKILL.md', size_bytes: 0.5, is_text: true }] }, { ...second, version: 2 }],
          total: 2,
        }));
      }
      if (getCount >= 5) return Promise.resolve(reply({ items: [{ ...v2Skill, enabled: false }, { ...second, version: 2 }], total: 2 }));
      return Promise.resolve(reply({ items: [v2Skill, { ...second, version: 2 }], total: 2 }));
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') {
      patchCount += 1;
      if (patchCount === 1) return togglePending;
      return Promise.resolve(reply({ ...v2Skill, enabled: false, files: [null] }));
    }
    if (url.endsWith('/api/v1/me/skills/s2') && method === 'PATCH') {
      return Promise.resolve(reply({ ...second, version: 2 }));
    }
    return Promise.resolve(reply({}));
  });
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  const toggleA = await screen.findByTestId('toggle-skill-helper');
  // Start toggle on v1, then edit skill B -> GET #2 advances A to v2 (enabled: true).
  fireEvent.click(toggleA);
  await user.click(screen.getByTestId('btn-edit-skill-other'));
  await user.click(screen.getByTestId('btn-submit-edit-skill'));
  await waitFor(() => expect(screen.getByTestId('skill-card-helper')).toHaveTextContent('v2'));
  // Now stale v1 PATCH settles with enabled=false -> must NOT announce "已停用" while v2 is enabled!
  resolveToggle(reply({ ...skill, version: 1, enabled: false }));
  await waitFor(() => expect(getCount).toBe(3));
  expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByTestId('skills-action-banner')).toHaveTextContent('当前已启用');
  // Second toggle returns files:[null] PATCH -> must clear stale success banner, enter uncertain readback,
  // reject fractional size_bytes readback #4, then reconcile on valid readback #5!
  fireEvent.click(screen.getByTestId('toggle-skill-helper'));
  await waitFor(() => expect(getCount).toBe(4));
  expect(screen.getByTestId('skill-toggle-uncertain-helper')).toBeVisible();
  expect(screen.queryByTestId('skills-action-banner')).toBeNull();
  await user.click(screen.getByRole('button', { name: '重试刷新状态' }));
  await waitFor(() => expect(screen.getByTestId('toggle-skill-helper')).toHaveAttribute('aria-pressed', 'false'));
});

it('maintains cross-operation consistency across edit/overwrite version bump, delete of uncertain skill, and missing-row GET during in-flight PATCH', async () => {
  const user = userEvent.setup();
  const second = { ...skill, skill_id: 's2', name: 'other', description: 'old', skill_md_content: '# old' };
  const v2Skill = { ...skill, version: 2, description: 'edited', skill_md_content: '# v2', enabled: true };
  let getCount = 0;
  let resolveToggleA!: (response: Response) => void;
  const toggleAPending = new Promise<Response>(done => { resolveToggleA = done; });
  const request = vi.fn<typeof fetch>((input, init) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(reply({ items: [skill, second], total: 2 }));
      // #2 (post-edit GET): stale v1 for helper -> MUST be rejected so v2 remains!
      if (getCount === 2) return Promise.resolve(reply({ items: [skill, second], total: 2 }));
      // #3 (triggered by editing B while A toggle PATCH is in flight): omits A -> MUST keep A visible!
      if (getCount === 3) return Promise.resolve(reply({ items: [{ ...second, version: 2 }], total: 1 }));
      // #4 (readback after A PATCH fails): still omits A -> A row + uncertain alert remain!
      if (getCount === 4) return Promise.resolve(reply({ items: [{ ...second, version: 2 }], total: 1 }));
      // #5 (post-delete GET): empty after deleting A -> A MUST NOT reappear!
      return Promise.resolve(reply({ items: [{ ...second, version: 2 }], total: 1 }));
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'PATCH') {
      const body = JSON.parse(String(init?.body ?? '{}'));
      if ('content' in body) return Promise.resolve(reply(v2Skill));
      return toggleAPending;
    }
    if (url.endsWith('/api/v1/me/skills/s2') && method === 'PATCH') {
      return Promise.resolve(reply({ ...second, version: 2 }));
    }
    if (url.endsWith('/api/v1/me/skills/s1') && method === 'DELETE') {
      return Promise.resolve(reply({ skill_id: 's1' }));
    }
    return Promise.resolve(reply({}));
  });
  vi.stubGlobal('fetch', request);
  render(<PersonalSkillsPanel />);
  await screen.findByTestId('skill-card-helper');
  // 1. Edit A -> returns v2, post-edit GET #2 returns stale v1 -> UI MUST stay at v2!
  await user.click(screen.getByTestId('btn-edit-skill-helper'));
  await user.click(screen.getByTestId('btn-submit-edit-skill'));
  await waitFor(() => expect(getCount).toBe(2));
  expect(screen.getByTestId('skill-card-helper')).toHaveTextContent('v2');
  // 2. Start toggle A (in-flight), edit B -> GET #3 omits A -> A MUST stay rendered!
  fireEvent.click(screen.getByTestId('toggle-skill-helper'));
  await user.click(screen.getByTestId('btn-edit-skill-other'));
  await user.click(screen.getByTestId('btn-submit-edit-skill'));
  await waitFor(() => expect(getCount).toBe(3));
  expect(screen.getByTestId('skill-card-helper')).toBeVisible();
  // 3. A's toggle PATCH fails -> readback #4 still omits A -> A row + uncertain alert both visible!
  resolveToggleA(reply(null, 503, 'UNAVAILABLE'));
  await waitFor(() => expect(getCount).toBe(4));
  expect(screen.getByTestId('skill-card-helper')).toBeVisible();
  expect(screen.getByTestId('skill-toggle-uncertain-helper')).toBeVisible();
  // 4. Delete uncertain A -> A, its uncertain alert, and lock MUST disappear cleanly!
  await user.click(screen.getByTestId('btn-delete-skill-helper'));
  await user.click(screen.getByTestId('btn-confirm-delete-skill'));
  await waitFor(() => expect(getCount).toBe(5));
  expect(screen.queryByTestId('skill-card-helper')).toBeNull();
  expect(screen.queryByTestId('skill-toggle-uncertain-helper')).toBeNull();
});

it.each([
  ['missing items', { version: 'v2', total: 2 }],
  ['missing total', { version: 'v2', items: [{ env_var_id: 'y', key: 'OTHER', value: 'two', secret: false }, { env_var_id: 'f', key: 'FIRST', value: null, secret: true }] }],
  ['null data', null],
  ['total mismatch empty items', { version: 'v2', total: 2, items: [] }],
  ['dropped OTHER key', { version: 'v2', total: 1, items: [{ env_var_id: 'f', key: 'FIRST', value: null, secret: true }] }],
  ['case-changed key', { version: 'v2', total: 2, items: [{ env_var_id: 'y', key: 'other', value: 'two', secret: false }, { env_var_id: 'f', key: 'FIRST', value: null, secret: true }] }],
  ['missing plaintext value', { version: 'v2', total: 2, items: [{ env_var_id: 'y', key: 'OTHER', secret: false }, { env_var_id: 'f', key: 'FIRST', value: null, secret: true }] }],
])('keeps draft and disables submit when env-vars PUT returns malformed snapshot (%s)', async (_label, badData) => {
  const user = userEvent.setup();
  const other = { env_var_id: 'y', key: 'OTHER', value: 'two', secret: false };
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(reply({ version: 'v1', total: 1, items: [other] }))
    .mockResolvedValueOnce(reply(badData))
    .mockResolvedValueOnce(reply({ version: 'v2', total: 1, items: [other] }));
  vi.stubGlobal('fetch', request);
  render(<PersonalEnvVarsPanel />);
  await screen.findByTestId('env-row-OTHER');
  await user.click(screen.getByTestId('btn-open-add-env'));
  await user.type(screen.getByTestId('input-env-key'), 'FIRST');
  await user.type(screen.getByTestId('input-env-value'), 'v');
  await user.click(screen.getByTestId('btn-submit-env-var'));
  expect(await screen.findByTestId('env-key-error')).toHaveTextContent(/快照不完整/);
  expect(screen.getByTestId('btn-submit-env-var')).toBeDisabled();
  expect(screen.getByTestId('input-env-key')).toHaveValue('FIRST');
  expect(screen.getByRole('button', { name: /刷新/ })).toBeEnabled();
  await user.click(screen.getByRole('button', { name: /刷新/ }));
  await waitFor(() => expect(screen.getByTestId('btn-submit-env-var')).toBeEnabled());
});

it.each([
  ['missing total', { version: 'v2', items: [{ env_var_id: 'k', key: 'KEEP', value: 'ok', secret: false }] }],
  ['case-changed remaining key', { version: 'v2', total: 1, items: [{ env_var_id: 'k', key: 'keep', value: 'ok', secret: false }] }],
])('blocks further writes when delete PUT returns malformed snapshot (%s)', async (_label, badDelete) => {
  const user = userEvent.setup();
  const keep = { env_var_id: 'k', key: 'KEEP', value: 'ok', secret: false };
  const drop = { env_var_id: 'd', key: 'DROP', value: 'bye', secret: false };
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(reply({ version: 'v1', total: 2, items: [keep, drop] }))
    .mockResolvedValueOnce(reply(badDelete));
  vi.stubGlobal('fetch', request);
  render(<PersonalEnvVarsPanel />);
  await screen.findByTestId('env-row-DROP');
  await user.click(screen.getByTestId('btn-delete-env-DROP'));
  await user.click(screen.getByTestId('btn-confirm-delete-env'));
  expect(await screen.findByRole('alert')).toHaveTextContent('workspace');
  expect(screen.getByTestId('btn-open-add-env')).toBeDisabled();
  expect(screen.queryByTestId('env-action-banner')).toBeNull();
});
