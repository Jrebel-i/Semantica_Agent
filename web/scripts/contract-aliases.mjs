import ts from 'typescript';

const marker = '\n// Shared shapes extracted from openapi-typescript output.\n';
const parse = input => ts.createSourceFile('schema.ts', input, ts.ScriptTarget.Latest, true);

function aliasName(node) {
  const name = node.parent.name?.text;
  const fields = node.members.map(member => member.name?.text).join(',');
  if (name?.startsWith('ApiEnvelope_')) return 'ApiEnvelope';
  if (fields === 'items,page,page_size,total,total_pages') return 'ApiPage';
  if (name === 'requestBody') return 'JsonRequest';
  if (name === 'responses') {
    if (fields === '200,422') return 'ValidatedResponses';
    if (fields === '201,422') return 'CreatedResponses';
    if (fields === '200') return 'OkResponses';
  }
  if (name === 'parameters' && fields === 'query,header,path,cookie') {
    if (node.members.every(item => item.type?.kind === ts.SyntaxKind.NeverKeyword)) {
      return 'EmptyParameters';
    }
    const path = node.members[2].type;
    if (path && ts.isTypeLiteralNode(path) && path.members.length === 1 &&
        path.members[0].name?.text === 'project_id') return 'ProjectParameters';
  }
}

// Recognise closed object types only. No generic, computed, template or local names.
// The only non-primitive leaf allowed is an existing reference to a schema.
const allowed = new Set([
  'TypeLiteral', 'PropertySignature', 'IndexSignature', 'Parameter', 'ArrayType',
  'UnionType', 'LiteralType', 'Identifier', 'NumericLiteral', 'StringLiteral',
  'QuestionToken', 'NullKeyword', 'StringKeyword', 'NumberKeyword', 'NeverKeyword',
  'UnknownKeyword', 'ReadonlyKeyword',
].map(key => ts.SyntaxKind[key]));

function candidate(node, name) {
  let ref;
  function unsupported(part) {
    if (ts.isIndexedAccessTypeNode(part) &&
        /^components\["schemas"\]\["\w+"\]$/.test(part.getText())) {
      ref ??= part;
      return false;
    }
    return !allowed.has(part.kind) || ts.forEachChild(part, unsupported);
  }
  if (unsupported(node)) return;
  const raw = node.getText();
  const indent = raw.split('\n').at(-1).match(/^ */)[0];
  if (raw.includes('\\') || !indent || !raw.endsWith('\n' + indent + '}')) return;
  const start = node.getStart();
  const literal = ref
    ? raw.slice(0, ref.getStart() - start) + 'ContractPayload' + raw.slice(ref.getEnd() - start)
    : raw;
  const body = literal.replaceAll('\n' + indent, '\n');
  if (body.replaceAll('\n', '\n' + indent) !== literal) return;
  const definition = 'type ' + name + (ref ? '<ContractPayload>' : '') + ' = ' + body + ';';
  const call = name + (ref ? '<' + ref.getText() + '>' : '');
  return { definition, site: { start, end: node.getEnd(), call } };
}

// Only consider direct fields of generated routes, operations and schemas.
// Group the entire body including documentation, nullable types and modifiers.
export function factorContract(input) {
  if (input.includes(marker) || input.includes('ContractPayload')) return input;
  const source = parse(input);
  const names = new Set();
  function reserve(node) {
    if (ts.isIdentifier(node)) names.add(node.text);
    ts.forEachChild(node, reserve);
  }
  reserve(source);
  const groups = new Map();
  for (const root of source.statements) {
    if (!ts.isInterfaceDeclaration(root) || root.typeParameters ||
        !['paths', 'operations', 'components'].includes(root.name.text)) continue;
    for (const section of root.members) {
      if (!ts.isPropertySignature(section) || !section.type || !ts.isTypeLiteralNode(section.type)) continue;
      for (const field of section.type.members) {
        if (!ts.isPropertySignature(field) || !field.type || !ts.isTypeLiteralNode(field.type)) continue;
        const name = aliasName(field.type);
        if (!name || names.has(name)) continue;
        const item = candidate(field.type, name);
        if (!item) continue;
        const group = groups.get(item.definition) ?? { name, definition: item.definition, sites: [] };
        group.sites.push(item.site);
        groups.set(item.definition, group);
      }
    }
  }
  // One common shape per name. Distinct and rare variants stay inline.
  const chosen = new Map();
  for (const group of groups.values()) {
    if (group.sites.length > (chosen.get(group.name)?.sites.length ?? 2)) {
      chosen.set(group.name, group);
    }
  }
  if (!chosen.size) return input;
  const aliases = [...chosen.values()];
  const sites = aliases.flatMap(group => group.sites).sort((a, b) => a.start - b.start);
  const parts = [];
  let cursor = 0;
  for (const { start, end, call } of sites) {
    parts.push(input.slice(cursor, start), call);
    cursor = end;
  }
  parts.push(input.slice(cursor), marker, aliases.map(group => group.definition).join('\n\n'), '\n');
  return parts.join('');
}

// Re-parse the actual output without relying on the factoring pass or its metadata.
export function expandContract(output) {
  const split = output.indexOf(marker);
  if (split < 0) return output;
  const aliases = new Map();
  const section = parse(output.slice(split + marker.length));
  for (const node of section.statements) {
    if (!ts.isTypeAliasDeclaration(node) || node.modifiers) throw Error('Expected private alias');
    aliases.set(node.name.text, node);
  }
  const header = output.slice(0, split);
  const parts = [];
  let cursor = 0;
  function expand(node) {
    const alias = ts.isTypeReferenceNode(node) && aliases.get(node.typeName.getText());
    if (!alias) return ts.forEachChild(node, expand);
    const start = node.getStart();
    const indent = header.slice(header.lastIndexOf('\n', start) + 1, start).match(/^ */)[0];
    const param = alias.typeParameters?.[0]?.name.text;
    let body = alias.type.getText();
    if (param) body = body.replaceAll(param, node.typeArguments[0].getText());
    parts.push(header.slice(cursor, start), body.replaceAll('\n', '\n' + indent));
    cursor = node.getEnd();
  }
  expand(parse(header));
  return parts.join('') + header.slice(cursor);
}
