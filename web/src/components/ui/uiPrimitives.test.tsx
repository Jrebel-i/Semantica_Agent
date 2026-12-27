import { render, screen } from '@testing-library/react';
import { createRef, useState } from 'react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import { WorkbenchTabs } from '../WorkbenchTabs';
import { governanceTab } from '../WorkbenchView';
import type { SessionData } from '../../lib/authApi';
import { Button } from './Button';
import { IconButton } from './IconButton';
import { SelectField, TextareaField, TextField } from './FormControls';
import { PageControls } from './PageControls';
import { SplitPane } from './SplitPane';
import { Toolbar } from './Toolbar';
import { TableContainer } from './TableContainer';
import { Panel } from './Panel';
import { ActionBanner } from '../RequestStateView';

it('distinguishes failure and success with different feedback icons', () => {
  const { rerender } = render(<ActionBanner icon testId="result" banner={{ kind: 'ok', text: '已保存' }} />);
  const success = screen.getByRole('status').querySelector('svg')!.innerHTML;
  rerender(<ActionBanner icon testId="result" banner={{ kind: 'error', text: '提交失败' }} />);
  const failure = screen.getByRole('alert').querySelector('svg');
  expect(failure).toBeInTheDocument();
  expect(failure?.innerHTML).not.toBe(success);
});

it('keeps keyboard actions separate from form submission and blocks loading clicks', async () => {
  const user = userEvent.setup();
  const click = vi.fn();
  const submit = vi.fn();
  const ref = createRef<HTMLButtonElement>();
  render(<form onSubmit={e => { e.preventDefault(); submit(); }}>
    <Button ref={ref} onClick={click}>返回</Button>
    <IconButton label="收藏" active>☆</IconButton>
    <Button loading onClick={click}>保存</Button>
    <Button type="submit">提交</Button>
  </form>);
  await user.tab();
  expect(ref.current).toHaveFocus();
  await user.keyboard('{Enter}');
  await user.click(screen.getByRole('button', { name: '保存' }));
  expect(click).toHaveBeenCalledOnce();
  expect(submit).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: '收藏', pressed: true })).toHaveAttribute('title', '收藏');
  await user.click(screen.getByText('提交'));
  expect(submit).toHaveBeenCalledOnce();
});

it('associates field help and validation with the native controls', () => {
  render(<><p id="outside">外部提示</p>
    <TextField label="名称" id="name" value="" onValue={vi.fn()} aria-describedby="outside" hint="必填" error="名称为空" />
    <SelectField label="类别" id="type" hint="选择类别"><option>文档</option></SelectField>
    <TextareaField label="说明" id="memo" value="" onValue={vi.fn()} error="请补充说明" />
  </>);
  expect(screen.getByLabelText('名称')).toHaveAccessibleDescription('外部提示 必填 名称为空');
  expect(screen.getByLabelText('类别')).toHaveAccessibleDescription('选择类别');
  expect(screen.getByLabelText('说明')).toBeInvalid();
});

it('keeps a blocked tab focused and wraps navigation with linked panels', async () => {
  const user = userEvent.setup();
  function Tabs() {
    const [active, select] = useState('a');
    return <WorkbenchTabs label="模块" active={active} tabs={{ a: '甲', b: '乙', c: '丙' }}
      select={id => id === 'b' ? false : select(id)}>{active}</WorkbenchTabs>;
  }
  render(<Tabs />);
  await user.tab();
  await user.keyboard('{ArrowRight}');
  expect(screen.getByText('甲')).toHaveFocus();
  await user.keyboard('{ArrowLeft}');
  expect(screen.getByRole('tabpanel', { name: '丙' })).toHaveTextContent('c');
  await user.keyboard('{Home}');
  expect(screen.getByText('甲')).toHaveFocus();
  await user.click(screen.getByText('乙'));
  expect(screen.getByText('甲')).toHaveFocus();
  expect(screen.getByRole('tabpanel', { name: '甲' })).toHaveTextContent('a');
  await user.keyboard('{End}');
  expect(screen.getByText('丙')).toHaveFocus();
});

it.each([
  ['admin', '?tab=audit', 'audit', '审计台账', true],
  ['admin', '?tab=unknown', 'projects', '项目空间', true],
  ['admin', '', 'projects', '项目空间', true],
  ['member', '?tab=platform', 'rbac', '角色与成员授权', false],
  ['member', '?tab=projects', 'rbac', '角色与成员授权', false],
] as const)('resolves governanceTab for %s with %s', (role, search, expectedKey, expectedLabel, expectedAdmin) => {
  const session = {
    user: {
      status: 'active',
      role_id: role === 'admin' ? 'platform_admin' : 'project_admin',
      permissions: role === 'admin' ? ['admin:platform', 'iam:grant_users'] : ['iam:grant_users'],
    },
  } as SessionData;
  expect(governanceTab(session, search)).toEqual({ key: expectedKey, label: expectedLabel, admin: expectedAdmin });
});

it('supports focusable table scroll, batch context and bounded pagination in a split panel', async () => {
  const user = userEvent.setup();
  const ref = createRef<HTMLDivElement>();
  function List() {
    const [page, setPage] = useState(1);
    return <SplitPane master={<Toolbar selectionBar="已选 1 项" actions="导出">筛选</Toolbar>} detail={
      <Panel title="列表"><TableContainer stickyHeader ref={ref} aria-label="记录"><table /></TableContainer>
        <PageControls page={page} totalPages={2} setPage={setPage} prefix="test" /></Panel>} />;
  }
  render(<List />);
  expect(screen.getByRole('heading', { level: 2 })).toHaveTextContent('列表');
  expect(screen.getByText('已选 1 项')).toBeVisible();
  await user.tab();
  expect(ref.current).toHaveFocus();
  expect(screen.getByTestId('btn-test-prev-page')).toBeDisabled();
  await user.tab();
  await user.keyboard('{Enter}');
  expect(screen.getByTestId('btn-test-next-page')).toBeDisabled();
  expect(screen.getByText('第 2 / 2 页')).toBeVisible();
});
