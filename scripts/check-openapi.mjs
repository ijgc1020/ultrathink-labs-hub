// Run from the repo root. Read-only by default. No credential helpers or API calls beyond the public schema.
import { readFile, writeFile } from 'node:fs/promises';
import { isDeepStrictEqual } from 'node:util';
import assert from 'node:assert/strict';

const canonical = 'https://api.eurocompliancestudio.com/openapi.json';
const snapshot = new URL('../openapi.json', import.meta.url);
const args = process.argv.slice(2);
assert.ok(args.length === 0 || (args.length === 1 && args[0] === '--write'), 'Usage: node scripts/check-openapi.mjs [--write]');
const response = await fetch(canonical, {redirect:'error', credentials:'omit', signal:AbortSignal.timeout(15000)});
assert.equal(response.status,200,'Public schema unavailable. Local file unchanged.');
assert.match(response.headers.get('content-type') || '',/^application\/json\b/);
const current = await response.json();
assert.equal(current.openapi,'3.1.0');
assert.equal(current.servers?.[0]?.url,new URL(canonical).origin);
assert.match(current.info?.version || '',/^\d+\.\d+\.\d+$/);
const local = JSON.parse(await readFile(snapshot,'utf8'));
for (const [path,entry] of Object.entries(local.paths)) {
  for (const verb of Object.keys(entry)) {
    assert.ok(current.paths?.[path]?.[verb],'Review removed operation before refreshing: '+verb+' '+path);
  }
}
if (!isDeepStrictEqual(current,local)) {
  if (args[0] !== '--write') {
    throw Error('Schema differs from '+canonical+'. Review changes, run again with --write and test the collection.');
  }
  await writeFile(snapshot,JSON.stringify(current,null,2)+'\n');
  console.log('Refreshed the compatibility snapshot. Review the diff before committing.');
}
console.log('Gateway '+current.info.version+' · '+Object.keys(current.paths).length+' paths · '+canonical);
