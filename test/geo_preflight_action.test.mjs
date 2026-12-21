import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  PreflightError,
  normalizeDomain,
  parseMinGeoScore,
  runGeoPreflight,
} from '../scripts/geo_preflight_action.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8' },
  });
}

function makeMockFetch({ ucpRow = {}, euRow = {}, ucpStatus = 200, euStatus = 200, euThrows = false } = {}) {
  const calls = [];
  const baseUcp = {
    domain: 'eurocompliancestudio.com',
    url: 'https://eurocompliancestudio.com',
    http_status: 200,
    agentic_commerce_score: 95,
    has_ucp_manifest: true,
    ucp_valid: true,
    ucp_version: '2026-01-23',
    has_llms_txt: true,
    has_a2a_agent_card: true,
    blocked_ai_bots: [],
    partial: false,
    unavailable: [],
    ...ucpRow,
  };
  const baseEu = {
    domain: 'eurocompliancestudio.com',
    url: 'https://eurocompliancestudio.com',
    http_status: 200,
    compliance_score: 92,
    partial: false,
    unavailable: [],
    bfsg_accessibility: {
      has_html_lang: true,
      images_total: 4,
      images_missing_alt: 0,
      has_accessibility_statement: true,
    },
    dsgvo_privacy: {
      remote_google_fonts_detected: false,
      html_trackers_detected: [],
      has_impressum: true,
      has_privacy_policy: true,
    },
    email_auth: {
      has_dmarc: true,
      has_spf: true,
    },
    ai_search_geo: {
      has_llms_txt: true,
      blocked_ai_bots: [],
    },
    findings: [],
    ...euRow,
  };

  const fetchImpl = async (url, opts) => {
    calls.push({ url, opts });
    const parsed = new URL(url);
    if (parsed.pathname === '/v1/ucp-audit') {
      return jsonResponse({ count: 1, data: [baseUcp] }, ucpStatus);
    }
    if (parsed.pathname === '/v1/eu-site-compliance') {
      if (euThrows) throw new Error('simulated upstream timeout');
      return jsonResponse({ count: 1, data: [baseEu] }, euStatus);
    }
    throw new Error(`Unexpected path: ${parsed.pathname}`);
  };
  return { fetchImpl, calls };
}

test('action.yml defines required inputs, outputs and script entrypoint', () => {
  const yml = fs.readFileSync(path.join(ROOT, 'action.yml'), 'utf8');
  for (const needle of [
    'domain:',
    'compare-against:',
    'min-geo-score:',
    'geo_score:',
    'has_llms_txt:',
    'has_ucp:',
    'ai_crawlers_allowed:',
    'scripts/geo_preflight_action.mjs',
  ]) {
    assert.ok(yml.includes(needle), `action.yml missing ${needle}`);
  }
});

test('happy path writes GITHUB_OUTPUT, GITHUB_STEP_SUMMARY Markdown table and compare link', async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'geo-preflight-'));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const outputPath = path.join(tmp, 'output.txt');
  const summaryPath = path.join(tmp, 'summary.md');

  const { fetchImpl, calls } = makeMockFetch();
  const result = await runGeoPreflight({
    domain: 'eurocompliancestudio.com',
    compareAgainst: 'amazon.com',
    minGeoScore: '80',
    fetchImpl,
    githubOutputPath: outputPath,
    githubStepSummaryPath: summaryPath,
  });

  assert.equal(result.passed, true);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].opts.redirect, 'error');
  assert.equal(calls[0].opts.credentials, 'omit');
  assert.deepEqual(result.outputs, {
    geo_score: '95',
    has_llms_txt: 'true',
    has_ucp: 'true',
    ai_crawlers_allowed: 'true',
  });

  const outFile = fs.readFileSync(outputPath, 'utf8');
  assert.match(outFile, /geo_score=95/);
  assert.match(outFile, /has_llms_txt=true/);
  assert.match(outFile, /has_ucp=true/);
  assert.match(outFile, /ai_crawlers_allowed=true/);

  const summary = fs.readFileSync(summaryPath, 'utf8');
  assert.match(summary, /\| GEO \/ UCP Score \| \*\*95\/100\*\* \|/);
  assert.match(summary, /\| EU Compliance Score \| \*\*92\/100\*\* \|/);
  assert.match(summary, /PASS \(>= 80\/100\)/);
  assert.ok(summary.includes('https://eurocompliancestudio.com/compare?a=eurocompliancestudio.com&b=amazon.com'));
});

test('min-geo-score gate fails CI only when threshold > 0 and score is below threshold', async () => {
  const { fetchImpl } = makeMockFetch({
    ucpRow: {
      agentic_commerce_score: 25,
      ucp_valid: false,
      has_ucp_manifest: false,
      has_llms_txt: false,
      blocked_ai_bots: ['gptbot', 'claudebot'],
    },
  });

  const advisory = await runGeoPreflight({
    domain: 'https://example.org/pricing?utm=1',
    minGeoScore: '0',
    fetchImpl,
  });
  assert.equal(advisory.passed, true);
  assert.deepEqual(advisory.outputs, {
    geo_score: '25',
    has_llms_txt: 'false',
    has_ucp: 'false',
    ai_crawlers_allowed: 'false',
  });
  assert.match(advisory.markdown, /gptbot, claudebot/);

  const gated = await runGeoPreflight({
    domain: 'example.org',
    minGeoScore: '60',
    fetchImpl,
  });
  assert.equal(gated.passed, false);
  assert.match(gated.markdown, /FAIL \(< 60\/100\)/);

  const exactMatch = await runGeoPreflight({
    domain: 'example.org',
    minGeoScore: '25',
    fetchImpl,
  });
  assert.equal(exactMatch.passed, true);
});

test('gracefully handles EU compliance outage while failing positive gate on partial UCP score', async () => {
  const { fetchImpl: euDownFetch } = makeMockFetch({ euThrows: true });
  const res = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '50', fetchImpl: euDownFetch });
  assert.equal(res.passed, true);
  assert.equal(res.outputs.geo_score, '95');
  assert.match(res.markdown, /Unavailable \(EU compliance endpoint unavailable\)/);

  const { fetchImpl: partialUcpFetch } = makeMockFetch({
    ucpRow: { partial: true, unavailable: ['robots.txt'], agentic_commerce_score: 60 },
  });
  const advPartial = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '0', fetchImpl: partialUcpFetch });
  assert.equal(advPartial.passed, true);
  assert.equal(advPartial.outputs.geo_score, '');
  assert.equal(advPartial.outputs.ai_crawlers_allowed, 'unknown');

  const strictPartial = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '10', fetchImpl: partialUcpFetch });
  assert.equal(strictPartial.passed, false);
});

test('input validation rejects unsafe domains, private hosts, credentials and invalid thresholds', async () => {
  for (const bad of ['', 'localhost', 'http://example.org', 'user:pass@example.org', 'example.org:8443', 'box.local', '127.0.0.1']) {
    assert.throws(() => normalizeDomain(bad), PreflightError, bad);
  }
  assert.deepEqual(normalizeDomain('WWW.Stripe.COM/docs'), {
    domain: 'stripe.com',
    host: 'www.stripe.com',
    origin: 'https://www.stripe.com',
  });
  for (const badScore of ['-1', '101', 'abc', '10px']) {
    assert.throws(() => parseMinGeoScore(badScore), PreflightError, badScore);
  }
  assert.equal(parseMinGeoScore(''), 0);
  assert.equal(parseMinGeoScore('75'), 75);

  const { fetchImpl: failingFetch } = makeMockFetch({ ucpStatus: 503 });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: failingFetch }),
    PreflightError,
  );
});
