import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { UnifiedDiffView } from './UnifiedDiffView';

it('tracks both columns across hunks without counting file headers or newline notices', () => {
  render(<UnifiedDiffView diffText={'--- a/x\r\n+++ b/x\r\n@@ -7,2 +9,2 @@ title\n old\n--- old\n\\ No newline at end of file\n+++ new\n@@ -20 +30 @@\n tail\n'} />);
  for (const [content, old, next, sign] of [
    ['--- a/x', '', '', ''], ['+++ b/x', '', '', ''], ['old', '7', '9', ''],
    ['-- old', '8', '', '−'], ['++ new', '', '10', '+'], ['tail', '20', '30', ''],
  ]) {
    const cells = screen.getByText(content).parentElement!.children;
    expect(Array.from(cells, cell => cell.textContent)).toEqual([old, next, sign, content]);
    expect(cells[0]).toHaveClass('select-none');
    expect(cells[1]).toHaveClass('select-none');
  }
});

it.each([6, 7, 12])('keeps three lines at each end of %i context lines', count => {
  const context = Array.from({ length: count }, (_, i) => ` line${i}`).join('\n');
  render(<UnifiedDiffView diffText={`@@ -1,${count} +1,${count + 1} @@\n${context}\n+tail`} />);
  expect(screen.getByText('line2')).toBeVisible();
  expect(screen.getByText(`line${count - 3}`)).toBeVisible();
  if (count > 6) {
    expect(screen.queryByText('line3')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: `展开 ${count - 6} 行未变更上下文` }));
  }
  expect(screen.getByText('line3')).toBeVisible();
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.getByText('tail').parentElement!.children[1].textContent).toBe(String(count + 1));
});

it('keeps unnumbered fragments and literal markup', () => {
  render(<UnifiedDiffView diffText={'- old\nplain\n+ <script>new</script>'} />);
  expect(screen.getByText('plain')).toBeVisible();
  expect(screen.getByText('old').parentElement).toHaveTextContent('− old');
  expect(screen.getByText('<script>new</script>').parentElement).toHaveTextContent('+ <script>new</script>');
});

it.each([
  { diffText: '', emptyText: undefined, expected: '暂无文件差异' },
  { diffText: ' \n', emptyText: '无变化', expected: '无变化' },
])('shows fallback for $diffText', ({ diffText, emptyText, expected }) => {
  render(<UnifiedDiffView diffText={diffText} emptyText={emptyText} />);
  expect(screen.getByText(expected)).toBeVisible();
});
