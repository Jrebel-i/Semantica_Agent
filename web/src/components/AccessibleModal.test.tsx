import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { AccessibleModal } from './AccessibleModal';
import { getFocusableElements, trapTabFocus } from '../lib/focus';

function ModalHarness() {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button type="button" onClick={() => setOpen(true)}>
        打开测试弹窗
      </button>
      <AccessibleModal open={open} title="键盘焦点验证" onClose={() => setOpen(false)}>
        <input aria-label="输入框" />
        <button type="button" onClick={() => setOpen(false)}>
          确认提交
        </button>
      </AccessibleModal>
    </div>
  );
}

describe('AccessibleModal', () => {
  it('wraps both ends of every visible control subset and captures attempts from outside', () => {
    for (let mask = 0; mask < 8; mask++) {
      const { getByTestId, unmount } = render(
        <>
          <button data-testid="outside">打开</button>
          <div data-testid="drawer">
            <button disabled={!(mask & 1)}>返回</button>
            <div hidden={!(mask & 2)}><a href="/">首页</a></div>
            <fieldset disabled={!(mask & 4)}><input /></fieldset>
          </div>
        </>,
      );
      const drawer = getByTestId('drawer');
      const outside = getByTestId('outside');
      const visible = Array.from(drawer.querySelectorAll<HTMLElement>('button, a, input'))
        .filter((_, i) => mask & (1 << i));
      expect(getFocusableElements(drawer)).toEqual(visible);
      for (const shiftKey of [false, true]) {
        const edge = shiftKey ? visible[0] : visible.at(-1);
        const target = shiftKey ? visible.at(-1) : visible[0];
        for (const source of [outside, ...visible]) {
          source.focus();
          let captured = false;
          trapTabFocus(drawer, { shiftKey, preventDefault: () => { captured = true; } });
          expect(captured).toBe(source === outside || source === edge);
          expect(document.activeElement).toBe(captured && target ? target : source);
        }
      }
      unmount();
    }
  });

  it('includes the danger footer in the focus loop and associates the description', async () => {
    const user = userEvent.setup();
    render(<AccessibleModal open title="确认删除" description="此操作无法撤销" tone="danger" onClose={() => {}}
      footer={<button data-initial-focus>取消</button>}><input aria-label="确认名称" /></AccessibleModal>);
    expect(screen.getByRole('dialog')).toHaveAccessibleDescription('此操作无法撤销');
    expect(screen.getByText('取消')).toHaveFocus();
    await user.tab();
    expect(screen.getByLabelText('关闭弹窗')).toHaveFocus();
  });

  it('closes only the top dialog and skips hidden and disabled controls', async () => {
    function Nested() {
      const [inner, setInner] = useState(false);
      const [outer, setOuter] = useState(true);
      return <AccessibleModal open={outer} title="外层" onClose={() => setOuter(false)}>
        <button onClick={() => setInner(true)}>继续</button>
        <AccessibleModal open={inner} title="内层" onClose={() => setInner(false)}>
          <div hidden><input /></div><fieldset disabled><input /></fieldset>
          <button>完成</button>
        </AccessibleModal>
      </AccessibleModal>;
    }
    const user = userEvent.setup();
    render(<Nested />);
    const trigger = screen.getByText('继续');
    await user.click(trigger);
    await user.tab();
    expect(screen.getByText('完成')).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(trigger).toHaveFocus();
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
  });

  it('跳过隐藏、非首个摘要及折叠内容',()=>{
    const {container}=render(<><details hidden><summary>隐藏依据</summary></details>
      <details><summary>可见依据</summary><summary tabIndex={0}>重复摘要</summary><button>展开后操作</button></details></>);
    expect(getFocusableElements(container)).toEqual([screen.getByText('可见依据')]);
  });

  it('弹窗内多个物理依据摘要可正反向 Tab 并循环',async()=>{
    const user=userEvent.setup();
    render(<AccessibleModal open title="核对依据" onClose={()=>{}}>
      <details><summary>依据一</summary><code>条件一</code></details>
      <details><summary>依据二</summary><code>条件二</code></details>
    </AccessibleModal>);
    const close=screen.getByRole('button',{name:'关闭弹窗'});
    const first=screen.getByText('依据一'),last=screen.getByText('依据二');
    expect(getFocusableElements(screen.getByRole('dialog'))).toEqual([close,first,last]);
    for(const element of [first,last,close]){await user.tab();expect(element).toHaveFocus();}
    for(const element of [last,first,close]){await user.tab({shift:true});expect(element).toHaveFocus();}
  });

  it('traps Tab/Shift+Tab inside dialog and restores focus on Escape', async () => {
    const user = userEvent.setup();
    render(<ModalHarness />);

    const trigger = screen.getByRole('button', { name: '打开测试弹窗' });
    await user.click(trigger);

    const closeBtn = screen.getByRole('button', { name: '关闭弹窗' });
    const input = screen.getByLabelText('输入框');
    const submitBtn = screen.getByRole('button', { name: '确认提交' });

    expect(closeBtn).toHaveFocus();
    await user.tab();
    expect(input).toHaveFocus();
    await user.tab();
    expect(submitBtn).toHaveFocus();

    // Tab on last focusable wraps back to first focusable inside modal.
    await user.tab();
    expect(closeBtn).toHaveFocus();

    // Shift+Tab on first focusable wraps back to last focusable inside modal.
    await user.tab({ shift: true });
    expect(submitBtn).toHaveFocus();

    // Escape closes modal and restores focus to trigger button.
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });
});
