import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { jsonResponse } from '../test/httpFixtures';
import { SystemEventsPanel } from './SystemEventsPanel';
import { SystemJobsPanel } from './SystemJobsPanel';

const ok = (data: unknown) => jsonResponse({ code: 'OK', request_id: 'req-records', data });
const page = (items: unknown[], page = 1) => ok({ items, page, page_size: 5, total: 6, total_pages: 2 });

describe.each([
  { name: 'event', Panel: SystemEventsPanel },
  { name: 'job', Panel: SystemJobsPanel },
])('$name list and detail', ({ name, Panel }) => {
  const row = (id: string, project_id = 'air') => name === 'event'
    ? { project_id, id, title: id, category: 'note', severity: 'info', detail: '说明' }
    : { project_id, job_id: id, kind: 'system.noop', state: 'succeeded', dedupe_key: 'dedupe' };
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it('shows the full identifier in detail and copies it without truncation', async () => {
    const id = '12345678-1234-4321-9876-123456789abc';
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([row(id)])).mockResolvedValueOnce(ok(row(id))));
    render(<Panel projectId="air" />);
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(id) }));
    expect(await screen.findByTestId(name + '-detail-card')).toHaveTextContent(id);
    fireEvent.click(screen.getByRole('button', { name: name === 'job' ? '复制任务编号' : '复制事件编号' }));
    expect(await screen.findByText('已复制')).toBeVisible();
    expect(writeText).toHaveBeenCalledWith(id);
  });

  it('checks every project and identifier match, including a failed read followed by retry', async () => {
    for (let mismatch = 0; mismatch < 4; mismatch++) {
      const fetch = vi.fn()
        .mockResolvedValueOnce(page([row('first'), row('other', 'elsewhere')]))
        .mockResolvedValueOnce(page([row('first')]))
        .mockResolvedValueOnce(ok(row(mismatch & 1 ? 'other' : 'first', mismatch & 2 ? 'elsewhere' : 'air')))
        .mockResolvedValueOnce(ok(row('first')));
      vi.stubGlobal('fetch', fetch);
      const view = render(<Panel projectId="air" />);
      expect(await screen.findByRole('alert')).toHaveTextContent('req-records');
      expect(screen.queryByText('first')).toBeNull();
      fireEvent.click(screen.getByText('重试'));
      fireEvent.click(await screen.findByText('first'));
      if (mismatch) {
        expect(await screen.findByRole('alert')).toHaveTextContent('req-records');
        expect(screen.queryByTestId(name + '-detail-card')).toBeNull();
        fireEvent.click(screen.getByText('重试'));
      }
      expect(await screen.findByTestId(name + '-detail-card')).toHaveTextContent('first');
      expect(fetch).toHaveBeenCalledTimes(mismatch ? 4 : 3);
      view.unmount();
    }
  });

  it('returns focus to the search field if paging removed the selected row', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([row('first')]))
      .mockResolvedValueOnce(ok(row('first'))).mockResolvedValueOnce(page([row('second')], 2)));
    render(<Panel projectId="air" />);
    fireEvent.click(await screen.findByRole('button', { name: /first/ }));
    await screen.findByTestId(name + '-detail-card');
    fireEvent.click(screen.getByText('下一页'));
    await screen.findByText('second');
    fireEvent.click(screen.getByRole('button', { name: /返回.*列表/ }));
    expect(screen.getByRole('searchbox')).toHaveFocus();
  });

  it('keeps the latest page, selection, focus and scroll when old reads complete late', async () => {
    for (const status of [200, 401, 403]) {
      let finish!: (response: Response) => void;
      const waiting = new Promise<Response>(resolve => { finish = resolve; });
      const denied = vi.fn();
      const fetch = vi.fn().mockResolvedValueOnce(page([row('first')]))
        .mockResolvedValueOnce(page([row('second'), row('third')], 2))
        .mockReturnValueOnce(waiting).mockResolvedValueOnce(ok(row('third')));
      vi.stubGlobal('fetch', fetch);
      const view = render(<Panel projectId="air" onUnauthorized={denied} />);
      fireEvent.click(await screen.findByText('下一页'));
      const button = (await screen.findByText('second')).closest('button')!;
      const list = screen.getByTestId(name + 's-list-scroll');
      list.scrollTop = 72;
      button.focus();
      fireEvent.click(button);
      const back = screen.getByText(/返回.*列表/).closest('button')!;
      expect(button).toHaveFocus();
      expect(button).toHaveAttribute('aria-current', 'true');
      expect(list).toBeVisible();
      list.scrollTop = 96;
      back.focus();
      fireEvent.click(back);
      expect(button).toHaveFocus();
      expect(list.scrollTop).toBe(96);
      fireEvent.click(screen.getByText('third'));
      const detail = await screen.findByTestId(name + '-detail-card');
      await act(async () => {
        finish(status === 200 ? ok(row('second')) : jsonResponse({ code: 'DENIED' }, status));
        await waiting;
      });
      expect(detail).toBeInTheDocument();
      expect(detail).toHaveTextContent('third');
      expect(denied).not.toHaveBeenCalled();
      expect(screen.getByText('下一页').closest('button')).toBeDisabled();
      expect(fetch.mock.calls[2][1].signal.aborted).toBe(true);
      view.unmount();
    }
  });
});
