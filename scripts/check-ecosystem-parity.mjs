import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { join, resolve } from 'node:path';

const hubRoot = process.cwd();
const deployRoot = resolve(hubRoot, '..');
const errors = [];

function check(cond, msg) {
  if (!cond) errors.push(msg);
}

// 1. Validate Hub openapi.json core contract invariants
const oa = JSON.parse(readFileSync(join(hubRoot, 'openapi.json'), 'utf8'));
const oaPaths = new Set(Object.keys(oa.paths || {}));
check(oa.openapi === '3.1.0', `Unexpected OpenAPI version: ${oa.openapi}`);
check(oaPaths.size === 50, `Expected 50 OpenAPI paths, got ${oaPaths.size}`);

// Verify /v1/google-news limit maximum is 50 and /v1/demo/company-compliance-dd accepts url
const gnewsParams = oa.paths['/v1/google-news']?.get?.parameters || [];
const gnewsLimit = gnewsParams.find((p) => p.name === 'limit');
check(gnewsLimit?.schema?.maximum === 50, `Expected /v1/google-news limit.maximum === 50, got ${gnewsLimit?.schema?.maximum}`);
const compDemoParams = oa.paths['/v1/demo/company-compliance-dd']?.get?.parameters || [];
check(compDemoParams.some((p) => p.name === 'url'), '/v1/demo/company-compliance-dd missing optional url parameter');

// Verify SecResult.fundamentals has 24 fields
const fundProps = Object.keys(oa.components?.schemas?.SecResult?.properties?.fundamentals?.properties || {}).sort();
check(fundProps.length === 24, `Expected 24 EquityFundamentals fields in OpenAPI, got ${fundProps.length}`);

// 2. Validate Hub Postman collection & n8n templates reference real OpenAPI paths (non-vacuous!)
const postmanPath = join(hubRoot, 'postman_collection.json');
check(existsSync(postmanPath), `Missing Postman collection at ${postmanPath}`);
if (existsSync(postmanPath)) {
  const pm = readFileSync(postmanPath, 'utf8');
  let checkedPaths = 0;
  for (const m of pm.matchAll(/\/v1\/[a-z0-9/_-]+/gi)) {
    const p = m[0].replace(/\/+$/, '');
    if (p === '/v1/x402/catalog') continue;
    checkedPaths++;
    check(oaPaths.has(p), `Postman references unknown path: ${p}`);
  }
  check(checkedPaths >= 10, `Postman parity check saw too few /v1/ paths (${checkedPaths})`);
}

// 3. Cross-repo parity checks when sibling repos exist locally in deploy_repos/
let siblingChecks = 0;
const gwRoot = join(deployRoot, 'ultrathink-api-gateway');
if (existsSync(join(gwRoot, 'package.json'))) {
  siblingChecks++;
  const gwPkg = JSON.parse(readFileSync(join(gwRoot, 'package.json'), 'utf8'));
  const gwSrv = JSON.parse(readFileSync(join(gwRoot, 'server.json'), 'utf8'));
  check(oa.info.version === gwPkg.version, `Hub openapi.json (${oa.info.version}) !== Gateway package.json (${gwPkg.version})`);
  check(gwPkg.version === gwSrv.version, `Gateway package.json (${gwPkg.version}) !== server.json (${gwSrv.version})`);
  for (const skill of readdirSync(join(gwRoot, 'skills'))) {
    const sp = join(gwRoot, 'skills', skill, 'SKILL.md');
    if (!existsSync(sp)) continue;
    const text = readFileSync(sp, 'utf8');
    check(text.includes(`version: "${gwPkg.version}"`), `Gateway skill ${skill} version mismatch`);
    check(!text.includes('prediction-edge?q='), `Gateway skill ${skill} still uses non-canonical ?q= instead of ?query=`);
  }
}

const deskRoot = join(deployRoot, 'ultrathink-decision-desk');
if (existsSync(join(deskRoot, 'index.d.ts'))) {
  siblingChecks++;
  const dts = readFileSync(join(deskRoot, 'index.d.ts'), 'utf8');
  const ifaceMatch = dts.match(/export interface EquityFundamentals\s*\{([\s\S]*?)\}/);
  check(Boolean(ifaceMatch), 'Decision Desk index.d.ts missing EquityFundamentals interface');
  if (ifaceMatch) {
    for (const field of fundProps) {
      check(new RegExp(`\\b${field}\\s*:`).test(ifaceMatch[1]), `Decision Desk EquityFundamentals missing field: ${field}`);
    }
  }
}

const n8nRoot = join(deployRoot, 'n8n-nodes-ultrathink-data');
if (existsSync(join(n8nRoot, 'nodes', 'UltrathinkData', 'UltrathinkData.node.ts'))) {
  siblingChecks++;
  const n8nSrc = readFileSync(join(n8nRoot, 'nodes', 'UltrathinkData', 'UltrathinkData.node.ts'), 'utf8');
  check(n8nSrc.includes("operation: ['substackPosts']") && n8nSrc.includes('maxValue: 30'), 'n8n substackPosts missing maxValue: 30');
  check(n8nSrc.includes("operation: ['atsJobs']") && n8nSrc.includes('maxValue: 100'), 'n8n atsJobs missing maxValue: 100');
}

if (errors.length) {
  console.error('FAIL Unified Ecosystem Contract Parity Gate:\n - ' + errors.join('\n - '));
  process.exit(1);
}
console.log(`PASS Unified Ecosystem Contract Parity Gate (OpenAPI ${oa.info.version}, ${oaPaths.size} paths, ${fundProps.length} fundamentals fields, ${siblingChecks} sibling repos verified)`);
