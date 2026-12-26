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

function jsonResponse(body, status = 200, headers = { 'content-type': 'application/json; charset=utf-8' }) {
  return new Response(JSON.stringify(body), {
    status,
    headers,
  });
}

function makeMockFetch({
  ucpRow = {},
  euRow = {},
  ucpStatus = 200,
  euStatus = 200,
  ucpHeaders,
  euHeaders,
  euThrows = false,
  delayMs = 0,
} = {}) {
  const calls = [];
  let inFlight = 0;
  let maxInFlight = 0;

  const fetchImpl = async (url, opts) => {
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);
    calls.push({ url, opts });
    try {
      if (delayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, delayMs));
      }
      const parsed = new URL(url);
      const targetOrigin = parsed.searchParams.get('url') || 'https://eurocompliancestudio.com';
      const targetHost = new URL(targetOrigin).hostname.toLowerCase();
      const targetDomain = targetHost.replace(/^www\./, '');
      const baseUcp = {
        domain: targetDomain,
        url: targetOrigin,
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
        domain: targetDomain,
        url: targetOrigin,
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

      if (parsed.pathname === '/v1/ucp-audit') {
        return jsonResponse({ count: 1, data: [baseUcp] }, ucpStatus, ucpHeaders);
      }
      if (parsed.pathname === '/v1/eu-site-compliance') {
        if (euThrows) throw new Error('simulated upstream timeout');
        return jsonResponse({ count: 1, data: [baseEu] }, euStatus, euHeaders);
      }
      throw new Error(`Unexpected path: ${parsed.pathname}`);
    } finally {
      inFlight -= 1;
    }
  };
  return { fetchImpl, calls, getMaxInFlight: () => maxInFlight };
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

test('gracefully handles EU compliance outage while failing closed on partial UCP audit even at threshold 0', async () => {
  const { fetchImpl: euDownFetch } = makeMockFetch({ euThrows: true });
  const res = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '50', fetchImpl: euDownFetch });
  assert.equal(res.passed, true);
  assert.equal(res.outputs.geo_score, '95');
  assert.match(res.markdown, /Unavailable \(EU compliance endpoint unavailable\)/);

  const { fetchImpl: partialUcpFetch } = makeMockFetch({
    ucpRow: { partial: true, unavailable: ['robots.txt'], agentic_commerce_score: 60 },
  });
  const advPartial = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '0', fetchImpl: partialUcpFetch });
  assert.equal(advPartial.passed, false);
  assert.equal(advPartial.outputs.geo_score, '');
  assert.equal(advPartial.outputs.ai_crawlers_allowed, 'unknown');
  assert.match(advPartial.markdown, /FAIL \(incomplete\/unverified audit\)/);

  const strictPartial = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '10', fetchImpl: partialUcpFetch });
  assert.equal(strictPartial.passed, false);
});

test('fails closed on missing Content-Type, mismatched domain/origin, and invalid http_status', async () => {
  const { fetchImpl: missingCtFetch } = makeMockFetch({ ucpHeaders: {} });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: missingCtFetch }),
    (err) => err instanceof PreflightError && /non-JSON/i.test(err.message),
  );

  const { fetchImpl: wrongDomainFetch } = makeMockFetch({ ucpRow: { domain: 'other-site.example' } });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: wrongDomainFetch }),
    (err) => err instanceof PreflightError && /mismatched domain/i.test(err.message),
  );

  const { fetchImpl: wrongOriginFetch } = makeMockFetch({ ucpRow: { url: 'https://www.eurocompliancestudio.com' } });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: wrongOriginFetch }),
    (err) => err instanceof PreflightError && /mismatched origin/i.test(err.message),
  );

  const { fetchImpl: badHttpStatusFetch } = makeMockFetch({ ucpRow: { http_status: 502 } });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: badHttpStatusFetch }),
    (err) => err instanceof PreflightError && /HTTP 502/i.test(err.message),
  );

  // Mutant M6 kill: 3xx redirect status (e.g. 302) must fail closed, never pass as valid origin status.
  const { fetchImpl: redirect302Fetch } = makeMockFetch({ ucpRow: { http_status: 302 } });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: redirect302Fetch }),
    (err) => err instanceof PreflightError && /HTTP 302/i.test(err.message),
  );

  // HTTP 404 is a valid missing-UCP observation when has_ucp_manifest is false.
  const { fetchImpl: missingUcpOkFetch } = makeMockFetch({
    ucpRow: { http_status: 404, has_ucp_manifest: false, ucp_valid: false, agentic_commerce_score: 40 },
  });
  const ok404 = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '0', fetchImpl: missingUcpOkFetch });
  assert.equal(ok404.passed, true);
  assert.equal(ok404.outputs.geo_score, '40');

  // HTTP 404 with ucp_valid: true (even when has_ucp_manifest is omitted) MUST fail closed as inconsistent.
  const { fetchImpl: inconsistent404Fetch } = makeMockFetch({
    ucpRow: { http_status: 404, has_ucp_manifest: undefined, ucp_valid: true, agentic_commerce_score: 50 },
  });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: inconsistent404Fetch }),
    (err) => err instanceof PreflightError && /inconsistent/i.test(err.message),
  );

  // Defense-in-depth: even if a custom fetch implementation ignores redirect:'error' and returns
  // a 200 JSON response with redirected:true, fetchJsonBounded MUST fail closed.
  const redirectedFetch = async () => ({
    status: 200,
    redirected: true,
    headers: new Headers({ 'content-type': 'application/json' }),
    body: { cancel: async () => {} },
    text: async () => JSON.stringify({
      data: [{
        domain: 'eurocompliancestudio.com',
        url: 'https://eurocompliancestudio.com',
        http_status: 200,
        has_ucp_manifest: true,
        ucp_valid: true,
        has_llms_txt: true,
        blocked_ai_bots: [],
        agentic_commerce_score: 95,
      }],
    }),
  });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: redirectedFetch }),
    (err) => err instanceof PreflightError && /redirected/i.test(err.message),
  );
});

test('runs /v1/ucp-audit and /v1/eu-site-compliance sequentially (maxInFlight === 1)', async () => {
  const { fetchImpl, calls, getMaxInFlight } = makeMockFetch({ delayMs: 25 });
  const result = await runGeoPreflight({
    domain: 'eurocompliancestudio.com',
    minGeoScore: '0',
    fetchImpl,
  });
  assert.equal(result.passed, true);
  assert.equal(calls.length, 2);
  assert.equal(new URL(calls[0].url).pathname, '/v1/ucp-audit');
  assert.equal(new URL(calls[1].url).pathname, '/v1/eu-site-compliance');
  assert.equal(getMaxInFlight(), 1);
});

test('input validation rejects unsafe domains, private hosts, credentials and invalid thresholds', async () => {
  for (const bad of ['', 'localhost', 'http://example.org', 'user:pass@example.org', 'example.org:8443', 'box.local', '127.0.0.1', '127.0.0.1.traefik.me', 'app.localho.st']) {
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

  // Apex v2: rebinding hosts rejected, omitted core booleans fail closed as incomplete, oversize >256 KiB rejected
  for (const rebind of ['127.0.0.1.nip.io', '10.0.0.1.sslip.io', 'app.lvh.me', 'shop.vcap.me', 'metadata.goog']) {
    assert.throws(() => normalizeDomain(rebind), PreflightError, rebind);
  }
  const { fetchImpl: omittedSignalsFetch } = makeMockFetch({
    ucpRow: { has_llms_txt: undefined, ucp_valid: undefined, blocked_ai_bots: undefined, agentic_commerce_score: 90 },
  });
  const omittedRes = await runGeoPreflight({ domain: 'eurocompliancestudio.com', minGeoScore: '0', fetchImpl: omittedSignalsFetch });
  assert.equal(omittedRes.passed, false, 'Omitted core UCP signals must fail closed');
  const oversizeFetch = async () => new Response('x'.repeat(270_000), { status: 200, headers: { 'content-type': 'application/json' } });
  await assert.rejects(
    () => runGeoPreflight({ domain: 'eurocompliancestudio.com', fetchImpl: oversizeFetch }),
    (err) => err instanceof PreflightError && /256 KiB/.test(err.message),
  );
});
