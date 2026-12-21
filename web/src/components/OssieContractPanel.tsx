import { BookOpen, ChevronRight, Copy, Download, Info } from 'lucide-react';
import { useState } from 'react';
import contract from '../generated/ossieContract.generated.json';
import { StatusBadge } from './ui/StatusBadge';

const models = {
  ontology: {
    label: '本体模型',
    title: '本体模型规范',
    pattern: 'ontology/*.ontology.yaml',
    summary: '定义业务概念、类型与概念间关系，并承载项目级规则与业务场景。',
    constraints:
      '每个概念须提供 description 和 annotations.semantica 下的 ref、display_name。文件级 rules、scenarios、pending_metrics 放在根 annotations.semantica 中。',
  },
  semantic: {
    label: '语义模型',
    title: '语义模型规范',
    pattern: 'semantic_models/*.semantic_model.yaml',
    summary: '定义逻辑数据集、字段以及指标计算口径（仅适用于数仓项目）。',
    constraints:
      '数据集使用三段 source 和非空 fields。指标按模型或数据集作用域声明 expression.sql，并在唯一的 nonportable_extensions 中用 vendor_name: SEMANTICA 和 data.ref 标识指标。',
  },
  mapping: {
    label: '映射模型',
    title: '映射模型规范',
    pattern: 'mappings/*.mapping.yaml',
    summary: '将本体概念绑定到语义模型数据集字段，并声明可复用筛选切片（仅适用于数仓项目）。',
    constraints:
      '按 name 引用本体及语义模型。另须提供唯一的 nonportable_extensions，vendor_name: SEMANTICA，data 中提供 bindings 或 segments。字段顺序须与概念映射一致。',
  },
  knowledge: {
    label: '知识专题',
    title: '知识专题规范',
    pattern: 'knowledge/<目录>/<专题>.md',
    summary: '使用纯 Markdown 沉淀跨概念的业务口径、例外条款与经营分析专题。',
    constraints:
      'knowledge/<目录>/<专题>.md 须有一级标题和正文段落。禁止文档头、HTML、脚本、嵌入资源和 A 区原文出处。模型通过 knowledge_refs 引用。',
  },
} as const;

type Model = keyof typeof models;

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
  const info = models[model];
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
    <article className="min-w-0 space-y-5 pb-10 text-sm leading-relaxed [overflow-wrap:anywhere]">
      {/* Hero Contract Band matching S18 prototype */}
      <header className="rounded-[12px] bg-[var(--tint2)] px-5 py-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3.5">
            <span className="grid h-10 w-10 shrink-0 place-items-center rounded-[10px] bg-[var(--tint)] text-[var(--accent)] max-[720px]:hidden">
              <BookOpen size={19} />
            </span>
            <div>
              <h3 className="text-[17px] font-semibold tracking-tight text-[var(--ink)]">
                Apache Ossie{' '}
                <span className="font-mono text-[var(--accent)]">{contract.version}</span>
              </h3>
              <p className="mt-0.5 text-[13px] text-[var(--sub)]">
                {contract.draft} · Semantica 扩展 v1 · 只读参考
              </p>
            </div>
          </div>
        </div>

        <details className="group mt-3 border-t border-[var(--line)] pt-2.5 text-[12.5px]">
          <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 font-medium text-[var(--accent)] hover:underline [&::-webkit-details-marker]:hidden">
            <Info size={14} />
            <span>版本详情与许可</span>
            <ChevronRight size={13.5} className="transition-transform group-open:rotate-90" />
          </summary>
          <div className="mt-2.5 space-y-1.5 text-[12px] text-[var(--sub)]">
            <p>
              锁定修订 <code className="font-mono text-[var(--ink)]">{contract.revision}</code>
            </p>
            {Object.values(contract.schemas).map((s) => (
              <p key={s.path} className="font-mono text-[11.5px]">
                {s.path} · SHA-256 <code>{s.sha256}</code>
              </p>
            ))}
            <p className="pt-1 font-medium text-[var(--ink)]">Apache-2.0 · LICENSE 与 NOTICE</p>
            <pre className="max-h-56 overflow-auto rounded-[9px] border border-[var(--line)] bg-[var(--rail)] p-3 font-mono text-[11px] leading-relaxed text-[var(--ink)]">
              {contract.NOTICE}
              {'\n'}
              {contract.LICENSE}
            </pre>
          </div>
        </details>
      </header>

      {/* Segmented Model Switcher */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="wb-segment text-[13px]" role="group" aria-label="契约模型类型">
          {(Object.keys(models) as Model[]).map((key) => (
            <button
              type="button"
              className="wb-segment-btn"
              key={key}
              aria-pressed={model === key}
              onClick={() => {
                setModel(key);
                setRaw(false);
                setNotice('');
              }}
            >
              {models[key].label}
            </button>
          ))}
        </div>
        <span className="text-[12px] text-[var(--muted)] max-[720px]:hidden">
          Semantica 扩展 · v1
        </span>
      </div>

      {/* Balanced 2-Column Spec & Live Template/Schema Viewer */}
      <div className="grid min-w-0 gap-7 lg:grid-cols-[42%_minmax(0,1fr)]">
        <section className="space-y-4">
          <div className="space-y-1">
            <h4 className="text-[18px] font-semibold text-[var(--ink)]">{info.title}</h4>
            <p className="text-[13px] leading-relaxed text-[var(--sub)]">{info.summary}</p>
            <code className="block pt-0.5 font-mono text-[12px] text-[var(--accent)]">
              {info.pattern}
            </code>
          </div>

          {schema && (
            <div className="space-y-1.5">
              <h5 className="text-[12.5px] font-semibold text-[var(--muted)]">上游必填字段</h5>
              <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">
                {schema.required.map((field) => (
                  <div key={field} className="flex items-center justify-between gap-2 py-2.5">
                    <code className="font-mono text-[13.5px] font-semibold text-[var(--ink)]">
                      {field}
                    </code>
                    <StatusBadge tone="green">必填</StatusBadge>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="space-y-2">
            <h5 className="text-[12.5px] font-semibold text-[var(--muted)]">Semantica 项目约束</h5>
            <p className="text-[13px] leading-[1.75] text-[var(--sub)]">{info.constraints}</p>
            <p className="text-[12.5px] leading-[1.7] text-[var(--muted)]">
              扩展使用整数 <code className="font-mono text-[var(--ink)]">schema_version: 1</code>。
              <code className="font-mono text-[var(--ink)]">version</code> 是 Ossie 文件版本，
              <code className="font-mono text-[var(--ink)]">template_version</code> 是文件接口返回的模板版本。
            </p>
            <p className="text-[12.5px] leading-[1.7] text-[var(--muted)]">
              语义模型和映射模型仅适用于数仓项目。复制和下载只保存到本地，不创建草稿或发布。
              <code className="font-mono text-[var(--ink)]">commit_sha</code> 标识 C 区提交，
              <code className="font-mono text-[var(--ink)]">release_id</code> 标识知识发布，最终以服务端完整候选树校验为准。
            </p>
          </div>

          {schema && (
            <div className="rounded-[9px] bg-[var(--tint2)] px-3.5 py-2.5 font-mono text-[11px] text-[var(--muted)]">
              <div>{schema.path}</div>
              <div className="mt-0.5 break-all">
                SHA-256 <code className="text-[var(--sub)]">{schema.sha256}</code>
              </div>
            </div>
          )}
        </section>

        <section className="min-w-0 space-y-2.5 lg:sticky lg:top-4 lg:self-start">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="wb-segment text-[12.5px]" role="group" aria-label="契约源码切换">
              <button
                type="button"
                className="wb-segment-btn"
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
                  type="button"
                  className="wb-segment-btn"
                  aria-pressed={raw}
                  onClick={() => {
                    setRaw(true);
                    setNotice('');
                  }}
                >
                  上游 JSON Schema
                </button>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-1">
              <button
                type="button"
                className="wb-btn !min-h-[30px] !px-2.5 !py-1 !text-[12px]"
                onClick={copy}
              >
                <Copy size={13.5} />
                <span>复制{raw ? ' Schema' : '模板'}</span>
              </button>
              <button
                type="button"
                className="wb-btn !min-h-[30px] !px-2.5 !py-1 !text-[12px]"
                onClick={() => downloadText(template.path, template.text)}
              >
                <Download size={13.5} />
                <span>下载模板</span>
              </button>
              {schema && (
                <button
                  type="button"
                  className="wb-btn !min-h-[30px] !px-2.5 !py-1 !text-[12px]"
                  onClick={() => downloadText(schema.path, schema.text)}
                >
                  <Download size={13.5} />
                  <span>下载 Schema</span>
                </button>
              )}
            </div>
          </div>

          {notice && (
            <p role="status" className="text-[12px] font-medium text-[var(--accent)]">
              {notice}
            </p>
          )}

          <div className="overflow-hidden rounded-[10px] border border-[var(--line)] bg-[var(--rail)]">
            <div className="border-b border-[var(--line)] px-4 py-2 font-mono text-[12px] text-[var(--sub)]">
              <code>{source.path}</code>
            </div>
            <pre
              tabIndex={0}
              className="max-h-[58vh] overflow-auto px-4 py-3.5 font-mono text-[12.5px] leading-[1.7] text-[var(--ink)]"
            >
              {source.text}
            </pre>
          </div>
        </section>
      </div>
    </article>
  );
}

