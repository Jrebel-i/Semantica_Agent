import { useState } from 'react';
import contract from '../generated/ossieContract.generated.json';

const models = {
  ontology: [
    '本体模型',
    '每个概念须提供 description 和 annotations.semantica 下的 ref、display_name。文件级 rules、scenarios、pending_metrics 放在根 annotations.semantica 中。',
  ],
  semantic: [
    '语义模型',
    '数据集使用三段 source 和非空 fields。指标按模型或数据集作用域声明 expression.sql，并在唯一的 nonportable_extensions 中用 vendor_name: SEMANTICA 和 data.ref 标识指标。',
  ],
  mapping: [
    '映射模型',
    '按 name 引用本体及语义模型。另须提供唯一的 nonportable_extensions，vendor_name: SEMANTICA，data 中提供 bindings 或 segments。字段顺序须与概念映射一致。',
  ],
  knowledge: [
    '知识专题',
    'knowledge/<目录>/<专题>.md 须有一级标题和正文段落。禁止文档头、HTML、脚本、嵌入资源和 A 区原文出处。模型通过 knowledge_refs 引用。',
  ],
};
type Model = keyof typeof models;
const control =
  'rounded-lg border border-[var(--line)] px-3 py-2 hover:bg-[var(--hover)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold';

export function downloadText(path: string, text: string) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
  link.download = path.split('/').at(-1)!;
  link.click();
  URL.revokeObjectURL(link.href);
}

export function OssieContractPanel() {
  const [model, setModel] = useState<Model>('ontology');
  const [raw, setRaw] = useState(false);
  const [notice, setNotice] = useState('');
  const schema = model === 'knowledge' ? null : contract.schemas[model];
  const template = contract.templates[model];
  const source = raw && schema ? schema : template;
  async function copy() {
    try {
      await navigator.clipboard.writeText(source.text);
      setNotice(`已复制 ${source.path}`);
    } catch {
      setNotice('无法访问剪贴板，请选中原文复制。');
    }
  }
  return (
    <article className="min-w-0 space-y-4 text-sm leading-relaxed [overflow-wrap:anywhere]">
      <header className="rounded-xl bg-[var(--tint2)] p-4">
        <h3 className="text-xl font-semibold">Apache Ossie {contract.version}</h3>
        <p>{contract.draft} · Semantica 扩展 v1 · 只读参考</p>
        <details>
          <summary className="cursor-pointer text-[var(--accent)]">版本详情与许可</summary>
          <p>
            锁定修订 <code>{contract.revision}</code>
          </p>
          {Object.values(contract.schemas).map((s) => (
            <p key={s.path}>
              {s.path} · SHA-256 <code>{s.sha256}</code>
            </p>
          ))}
          <p>Apache-2.0 · LICENSE 与 NOTICE</p>
          <pre className="max-h-64 overflow-auto text-xs">
            {contract.NOTICE}
            {'\n'}
            {contract.LICENSE}
          </pre>
        </details>
      </header>
      <div className="flex flex-wrap gap-2">
        {(Object.keys(models) as Model[]).map((key) => (
          <button
            className={control}
            key={key}
            aria-pressed={model === key}
            onClick={() => {
              setModel(key);
              setRaw(false);
              setNotice('');
            }}
          >
            {models[key][0]}
          </button>
        ))}
      </div>
      <p>语义模型和映射模型仅适用于数仓项目。复制和下载只保存到本地，不创建草稿或发布。</p>
      <div className="grid min-w-0 gap-5 lg:grid-cols-[32%_minmax(0,1fr)]">
        <section className="space-y-3">
          {schema && (
            <>
              <h4 className="font-semibold">上游必填字段</h4>
              <code>{schema.required.join(', ')}</code>
              <p>
                {schema.path} · SHA-256 <code>{schema.sha256}</code>
              </p>
            </>
          )}
          <h4 className="font-semibold">Semantica 项目约束</h4>
          <p>{models[model][1]}</p>
          <p>
            扩展使用整数 schema_version: 1。version 是 Ossie 文件版本，template_version
            是文件接口返回的模板版本。
          </p>
          <p>commit_sha 标识 C 区提交，release_id 标识知识发布。最终以服务端完整候选树校验为准。</p>
        </section>
        <section className="min-w-0 space-y-3">
          <div className="flex flex-wrap gap-2">
            <button
              className={control}
              aria-pressed={!raw}
              onClick={() => {
                setRaw(false);
                setNotice('');
              }}
            >
              {schema ? 'YAML' : 'Markdown'} 模板
            </button>
            {schema && (
              <button
                className={control}
                aria-pressed={raw}
                onClick={() => {
                  setRaw(true);
                  setNotice('');
                }}
              >
                上游 JSON Schema
              </button>
            )}
            <button className={control} onClick={copy}>
              复制{raw ? ' Schema' : '模板'}
            </button>
            <button className={control} onClick={() => downloadText(template.path, template.text)}>
              下载模板
            </button>
            {schema && (
              <button className={control} onClick={() => downloadText(schema.path, schema.text)}>
                下载 Schema
              </button>
            )}
          </div>
          <p role="status">{notice}</p>
          <code>{source.path}</code>
          <pre
            tabIndex={0}
            className="max-h-[60vh] overflow-auto rounded-lg bg-[var(--rail)] p-4 text-xs leading-6"
          >
            {source.text}
          </pre>
        </section>
      </div>
    </article>
  );
}
