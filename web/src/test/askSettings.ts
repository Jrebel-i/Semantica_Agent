import { screen, within } from '@testing-library/react';
import type userEvent from '@testing-library/user-event';

export async function ensureAskSettings(user: ReturnType<typeof userEvent.setup>) {
  if (!screen.queryByRole('dialog', { name: '问数设置' })) {
    await user.click(await screen.findByRole('button', { name: '问数设置' }));
  }
}

export async function askControl(user: ReturnType<typeof userEvent.setup>, label: string) {
  await ensureAskSettings(user);
  return screen.getByLabelText(label);
}

export async function askButton(user: ReturnType<typeof userEvent.setup>, testId: string) {
  await ensureAskSettings(user);
  return screen.getByTestId(testId);
}

export async function askText(user: ReturnType<typeof userEvent.setup>, matcher: RegExp) {
  await ensureAskSettings(user);
  return screen.getByText(matcher);
}

export async function goPersonalSettings(user: ReturnType<typeof userEvent.setup>) {
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', { name: '问数设置' })).getByRole('link', { name: '个人设置' }));
}

export async function goModelSettings(user: ReturnType<typeof userEvent.setup>) {
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', { name: '问数设置' })).getByRole('link', { name: '模型偏好' }));
}
