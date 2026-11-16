// Parse the public workflow file contract without executing generated code.
import fs from 'node:fs';
import {fileURLToPath} from 'node:url';
import {parse} from 'acorn';

export function parseWorkflow(source) {
  return parse(source, {ecmaVersion: 'latest', sourceType: 'module',
    allowAwaitOutsideFunction: true, allowReturnOutsideFunction: true, locations: true});
}

function literal(node) {
  if (node?.type === 'Literal' && !node.regex && typeof node.value !== 'bigint') return node.value;
  if (node?.type === 'UnaryExpression' && ['+', '-'].includes(node.operator) &&
      node.argument.type === 'Literal' && typeof node.argument.value === 'number')
    return node.operator === '-' ? -node.argument.value : node.argument.value;
  if (node?.type === 'ArrayExpression') return node.elements.map(literal);
  if (node?.type === 'ObjectExpression') {
    const result = Object.create(null);
    for (const p of node.properties) {
      if (p.type !== 'Property' || p.computed || p.method || p.shorthand || p.kind !== 'init')
        throw new Error('meta accepts literal properties only');
      result[p.key.name ?? p.key.value] = literal(p.value);
    }
    return result;
  }
  throw new Error('meta cannot contain variables, calls, spreads, or interpolation');
}

export function validate(source) {
  const errors = [];
  const result = {valid: false, errors, warnings: [], meta: null,
    scope: 'File syntax and literal metadata only. Agent options and schemas are checked at invocation.'};
  const fail = (message, node) => errors.push({message, line: node?.loc?.start?.line ?? null});
  let ast;
  try { ast = parseWorkflow(source); }
  catch (e) { fail(e.message); return result; }
  const first = ast.body[0], declaration = first?.declaration;
  try {
    if (first?.type !== 'ExportNamedDeclaration' || declaration?.kind !== 'const' ||
        declaration.declarations.length !== 1 || declaration.declarations[0].id.name !== 'meta' ||
        declaration.declarations[0].init?.type !== 'ObjectExpression')
      throw new Error('First statement must be export const meta = { ... }');
    const meta = literal(declaration.declarations[0].init);
    if (typeof meta.name !== 'string' || !meta.name.trim() ||
        typeof meta.description !== 'string' || !meta.description.trim())
      throw new Error('meta requires nonempty name and description');
    if (meta.phases !== undefined && (!Array.isArray(meta.phases) || meta.phases.some(p =>
      !(typeof p === 'string' || (p && typeof p.title === 'string')))))
      throw new Error('meta.phases must contain titles or {title, detail?, model?} objects');
    result.meta = meta;
  } catch (e) { fail(e.message, first); }
  function walk(node) {
    if (!node || typeof node !== 'object') return;
    if (node.type?.startsWith('Import')) fail('Module loading is unavailable in workflows', node);
    if (node.type?.startsWith('Export') && node !== first) fail('Only meta may be exported', node);
    for (const [key, value] of Object.entries(node)) {
      if (key === 'loc') continue;
      if (Array.isArray(value)) value.forEach(walk);
      else if (value && typeof value === 'object') walk(value);
    }
  }
  walk(ast);
  result.valid = errors.length === 0;
  return result;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const result = validate(fs.readFileSync(process.argv[2], 'utf8'));
  console.log(JSON.stringify(result, null, 2));
  process.exitCode = result.valid ? 0 : 1;
}
