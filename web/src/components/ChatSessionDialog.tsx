import { useId, useState, type ReactNode } from 'react';
import { AccessibleModal } from './AccessibleModal';
import { Button } from './ui/Button';
import { TextField } from './ui/FormControls';

export function ChatSessionDialog({ action, title, pending, blocked, feedback, close, submit }: {
  action: 'rename' | 'delete';
  title: string;
  pending: boolean;
  blocked?: boolean;
  feedback: ReactNode;
  close: () => void;
  submit: (name: string) => Promise<boolean | undefined>;
}) {
  const id = useId();
  const [name, setName] = useState(title);
  const rename = action === 'rename';
  const disabled = pending || blocked || (rename && !name.trim());
  return <AccessibleModal open title={rename ? '会话改名' : '永久删除会话？'}
    tone={rename ? 'default' : 'danger'} onClose={() => { if (!pending) close(); }}
    footer={<>
      <Button disabled={pending} data-initial-focus={!rename || undefined} onClick={close}>取消</Button>
      <Button form={id} type="submit" variant={rename ? 'primary' : 'danger'} loading={pending} disabled={disabled}>
        {rename ? '保存名称' : '确认永久删除'}
      </Button>
    </>}>
    <form id={id} className="space-y-3" onSubmit={async event => {
      event.preventDefault();
      if (!disabled && await submit(name.trim())) close();
    }}>
      {rename ? <TextField id={`${id}-name`} label="新名称" size="large" data-initial-focus
        value={name} onValue={setName} maxLength={128} disabled={pending}/> :
        <p className="leading-relaxed [overflow-wrap:anywhere]">将永久删除「{title}」及其未发送草稿，已分享的链接也将失效。此操作无法撤销。</p>}
      {feedback}
    </form>
  </AccessibleModal>;
}
