import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { AccessibleModal } from './AccessibleModal';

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
