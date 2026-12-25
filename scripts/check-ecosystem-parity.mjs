import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const args = process.argv.slice(2);
const requireSiblings = args.includes('--require-siblings');
const unknownArgs = args.filter((a) => a !== '--require-siblings');
if (unknownArgs.length) {
  console.error(`Unknown argument(s): ${unknownArgs.join(', ')}. Usage: node scripts/check-ecosystem-parity.mjs [--require-siblings]`);
  process.exit(1);
}

const hubRoot = process.cwd();
const deployRoot = resolve(hubRoot, '..');
const errors = [];

function check(cond, msg) {
  if (!cond) errors.push(msg);
}

// 1. Validate Hub openapi.json core contract invariants
const oaRaw = readFileSync(join(hubRoot, 'openapi.json'), 'utf8');
const oa = JSON.parse(oaRaw);
const oaPaths = new Set(Object.keys(oa.paths || {}));
check(oa.openapi === '3.1.0', `Unexpected OpenAPI version: ${oa.openapi}`);
check(oaPaths.size === 50, `Expected 50 OpenAPI paths, got ${oaPaths.size}`);

const gnewsParams = oa.paths['/v1/google-news']?.get?.parameters || [];
const gnewsLimit = gnewsParams.find((p) => p.name === 'limit');
check(gnewsLimit?.schema?.maximum === 50, `Expected /v1/google-news limit.maximum === 50, got ${gnewsLimit?.schema?.maximum}`);
const compDemoParams = oa.paths['/v1/demo/company-compliance-dd']?.get?.parameters || [];
check(compDemoParams.some((p) => p.name === 'url'), '/v1/demo/company-compliance-dd missing optional url parameter');

const fundProps = Object.keys(oa.components?.schemas?.SecResult?.properties?.fundamentals?.properties || {}).sort();
check(fundProps.length === 24, `Expected 24 EquityFundamentals fields in OpenAPI, got ${fundProps.length}`);

// 2. Validate Hub Postman collection references ONLY real OpenAPI paths (non-vacuous!)
const postmanPath = join(hubRoot, 'postman_collection.json');
check(existsSync(postmanPath), `Missing Postman collection at ${postmanPath}`);
if (existsSync(postmanPath)) {
  const pm = readFileSync(postmanPath, 'utf8');
  const seenPostmanPaths = new Set();
  for (const m of pm.matchAll(/\/v1\/[a-z0-9/_-]+/gi)) {
    const p = m[0].replace(/\/+$/, '');
    seenPostmanPaths.add(p);
    check(oaPaths.has(p), `Postman references unknown path: ${p}`);
  }
  check(seenPostmanPaths.size === oaPaths.size, `Postman covers ${seenPostmanPaths.size}/${oaPaths.size} unique OpenAPI paths`);
  check(pm.includes('X-Polar-License-Key'), 'Postman collection missing X-Polar-License-Key header');
  check(pm.includes('/v1/auth-check?strict=1'), 'Postman collection missing strict=1 on /v1/auth-check');
}

// 3. Validate ALL n8n_templates/*.json reference real OpenAPI paths (non-vacuous!)
const n8nTplDir = join(hubRoot, 'n8n_templates');
check(existsSync(n8nTplDir), `Missing n8n_templates directory at ${n8nTplDir}`);
let tplCount = 0;
const tplActorSlugs = new Set();
if (existsSync(n8nTplDir)) {
  for (const file of readdirSync(n8nTplDir).filter((f) => f.endsWith('.json'))) {
    tplCount++;
    const txt = readFileSync(join(n8nTplDir, file), 'utf8');
    for (const m of txt.matchAll(/https:\/\/api\.eurocompliancestudio\.com(\/v1\/[a-z0-9/_-]+)/gi)) {
      const p = m[1].replace(/\/+$/, '');
      check(oaPaths.has(p), `n8n template ${file} references unknown gateway path: ${p}`);
    }
    for (const m of txt.matchAll(/ultrathink-labs~([a-z0-9-]+)/gi)) {
      tplActorSlugs.add(m[1]);
    }
  }
  check(tplCount >= 10, `Expected >=10 n8n templates, found ${tplCount}`);
}

// 4. Cross-repo parity checks when sibling repos exist locally in deploy_repos/
let siblingChecks = 0;
const gwRoot = join(deployRoot, 'ultrathink-api-gateway');
if (existsSync(join(gwRoot, 'package.json'))) {
  siblingChecks++;
  const gwPkg = JSON.parse(readFileSync(join(gwRoot, 'package.json'), 'utf8'));
  const gwSrv = JSON.parse(readFileSync(join(gwRoot, 'server.json'), 'utf8'));
  check(oa.info.version === gwPkg.version, `Hub openapi.json (${oa.info.version}) !== Gateway package.json (${gwPkg.version})`);
  check(gwPkg.version === gwSrv.version, `Gateway package.json (${gwPkg.version}) !== server.json (${gwSrv.version})`);

  // Byte-for-byte OpenAPI check against live gateway buildOpenApi()
  const { buildOpenApi } = await import(pathToFileURL(join(gwRoot, 'src', 'openapi.js')).href);
  const expectedOa = JSON.stringify(buildOpenApi('https://api.eurocompliancestudio.com'), null, 2) + '\n';
  check(oaRaw.replace(/\r\n/g, '\n') === expectedOa, 'Hub openapi.json drifted from gateway buildOpenApi() output');

  // Verify every actor slug referenced in n8n_templates exists in gateway data/actors.json
  const actorsPath = join(gwRoot, 'data', 'actors.json');
  if (existsSync(actorsPath)) {
    const actors = JSON.parse(readFileSync(actorsPath, 'utf8'));
    const validSlugs = new Set((actors.actors || actors).map((a) => a.slug));
    for (const slug of tplActorSlugs) {
      check(validSlugs.has(slug), `n8n template references unknown Apify actor slug: ${slug}`);
    }
  }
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
  const claudeEx = join(deskRoot, 'examples', 'claude-agent-sdk.mjs');
  if (existsSync(claudeEx)) {
    const exText = readFileSync(claudeEx, 'utf8');
    check(exText.includes('revenue_latest_usd') && !exText.includes('annual_revenue_usd'), 'Decision Desk claude-agent-sdk.mjs uses stale revenue field name');
  }
}

const n8nRoot = join(deployRoot, 'n8n-nodes-ultrathink-data');
const n8nDistNode = join(n8nRoot, 'dist', 'nodes', 'UltrathinkData', 'UltrathinkData.node.js');
if (existsSync(n8nDistNode)) {
  siblingChecks++;
  const { UltrathinkData } = await import(pathToFileURL(n8nDistNode).href);
  const props = new UltrathinkData().description.properties.filter((p) => p.name === 'limit');
  const expectedLimits = { secForm4Buys: 40, atsJobs: 100, googleNews: 50, substackPosts: 30, podcastLeads: 15, equityDd: 8 };
  for (const [op, cap] of Object.entries(expectedLimits)) {
    const match = props.find((p) => p.displayOptions?.show?.operation?.includes(op));
    check(match?.typeOptions?.maxValue === cap, `n8n ${op} limit maxValue expected ${cap}, got ${match?.typeOptions?.maxValue}`);
  }
}

const shopifyRoot = join(deployRoot, 'ultrathink-shopify-geo-recall');
if (existsSync(join(shopifyRoot, 'shopify.app.toml'))) {
  siblingChecks++;
  const appToml = readFileSync(join(shopifyRoot, 'shopify.app.toml'), 'utf8');
  const wrToml = readFileSync(join(shopifyRoot, 'wrangler.toml'), 'utf8');
  check(!appToml.includes('"2026-01"'), 'Shopify shopify.app.toml still pinned to retiring 2026-01 API');
  check(!wrToml.includes('"2026-01"'), 'Shopify wrangler.toml still pinned to retiring 2026-01 API');
}

if (requireSiblings) {
  check(siblingChecks >= 4, `Expected all 4 sibling repos verified under --require-siblings, got ${siblingChecks}`);
}

if (errors.length) {
  console.error('FAIL Unified Ecosystem Contract Parity Gate:\n - ' + errors.join('\n - '));
  process.exit(1);
}
console.log(`PASS Unified Ecosystem Contract Parity Gate (OpenAPI ${oa.info.version}, ${oaPaths.size} paths, ${tplCount} n8n templates, ${fundProps.length} fundamentals fields, ${siblingChecks} sibling repos verified)`);
