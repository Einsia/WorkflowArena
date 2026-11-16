import Ajv from '../workflow-generator/node_modules/ajv/dist/2020.js';
const ajv = new Ajv({allErrors: true, strict: false, validateFormats: false});
export function compileSchema(schema) {
  if (!schema || typeof schema !== 'object' || Array.isArray(schema) || schema.type !== 'object')
    throw new Error('agent schema must have an object root');
  function check(s) {
    if (!s || typeof s !== 'object') return;
    if (s.additionalProperties === false && s.required?.some(k =>
      !Object.hasOwn(s.properties ?? {}, k) &&
      !Object.keys(s.patternProperties ?? {}).some(p => new RegExp(p).test(k))))
      throw new Error('schema requires a forbidden property');
    for (const value of Object.values(s)) {
      if (Array.isArray(value)) value.forEach(check); else if (value && typeof value === 'object') check(value);
    }
  }
  check(schema);
  const validate = ajv.compile(schema);
  return value => validate(value) ? null : ajv.errorsText(validate.errors);
}
