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
