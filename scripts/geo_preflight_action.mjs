#!/usr/bin/env node
/**
 * Zero-dependency Shift-Left GitHub Action runner for Ultrathink AI-Search GEO & EU Compliance Preflight.
 * Queries public EuroCompliance Studio endpoints using Node built-in fetch (Node.js 20+).
 */
import { appendFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export const GATEWAY_BASE = 'https://api.eurocompliancestudio.com';
export const STUDIO_BASE = 'https://eurocompliancestudio.com';

const DEFAULT_TIMEOUT_MS = 25_000;
const MAX_RESPONSE_BYTES = 256 * 1024;
const RESERVED_SUFFIX_RE = /(?:^|\.)(?:local|localhost|internal|lan|test|invalid|example|arpa|localtest\.me|lvh\.me|vcap\.me|traefik\.me|localho\.st|nip\.io|sslip\.io|xip\.io|metadata\.goog)$/i;
const KNOWN_AI_BOTS = new Set([
  'gptbot',
  'claudebot',
  'anthropic-ai',
  'perplexitybot',
  'oai-searchbot',
  'google-extended',
  '*(all-bots)',
]);

export class PreflightError extends Error {}

export function normalizeDomain(raw, label = 'domain') {
  const text = String(raw ?? '').trim();
  const msg = `Set ${label} to a public domain or HTTPS URL without credentials or a custom port.`;
  if (!text || /[\s\\\x00-\x1f\x7f]/.test(text)) {
    throw new PreflightError(msg);
  }
  const withScheme = text.includes('://') ? text : `https://${text}`;
  const authority = /^https:\/\/([^/?#]+)/i.exec(withScheme)?.[1];
  if (!authority || /[@%]/.test(authority) || authority.endsWith(':')) {
    throw new PreflightError(msg);
  }
  let parsed;
  try {
    parsed = new URL(withScheme);
  } catch {
    throw new PreflightError(msg);
  }
  const host = parsed.hostname.toLowerCase().replace(/\.$/, '');
  const domain = host.replace(/^www\./, '');
  const labels = domain.split('.');
  if (
    parsed.protocol !== 'https:' ||
    parsed.port ||
    parsed.username ||
    parsed.password ||
    host.length > 253 ||
    labels.length < 2 ||
    RESERVED_SUFFIX_RE.test(domain) ||
    /^\d+$/.test(labels.at(-1)) ||
    labels.some((part) => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(part))
  ) {
    throw new PreflightError(msg);
  }
  return { domain, host, origin: `https://${host}` };
}

export function parseMinGeoScore(raw) {
  const text = String(raw ?? '').trim();
  if (!text) return 0;
  if (!/^\d+(?:\.\d+)?$/.test(text)) {
    throw new PreflightError('Set min-geo-score to a number from 0 through 100.');
  }
  const value = Number(text);
  if (!Number.isFinite(value) || value < 0 || value > 100) {
    throw new PreflightError('Set min-geo-score to a number from 0 through 100.');
  }
  return value;
}

async function readBoundedText(response, maxBytes = MAX_RESPONSE_BYTES) {
  if (response.body && typeof response.body[Symbol.asyncIterator] === 'function') {
    const chunks = [];
    let total = 0;
    for await (const chunk of response.body) {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      total += buf.byteLength;
      if (total > maxBytes) {
        throw new PreflightError('Gateway response exceeded the 256 KiB safety limit.');
      }
      chunks.push(buf);
    }
    return Buffer.concat(chunks).toString('utf8');
  }
  const text = await response.text();
  if (Buffer.byteLength(text, 'utf8') > maxBytes) {
    throw new PreflightError('Gateway response exceeded the 256 KiB safety limit.');
  }
  return text;
}

export async function fetchJsonBounded(url, { fetchImpl = globalThis.fetch, timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
  if (typeof fetchImpl !== 'function') {
    throw new PreflightError('Node.js 20+ with built-in fetch is required.');
  }
  let response;
  try {
    response = await fetchImpl(url, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch {
    throw new PreflightError('Could not reach api.eurocompliancestudio.com. Retry the preflight.');
  }
  if (response.redirected) {
    response.body?.cancel?.().catch?.(() => {});
    throw new PreflightError(`Gateway redirected request unexpectedly for ${new URL(url).pathname}.`);
  }
  if (response.status !== 200) {
    response.body?.cancel?.().catch?.(() => {});
    throw new PreflightError(`Gateway returned HTTP ${response.status} for ${new URL(url).pathname}.`);
  }
  const contentType = (response.headers?.get?.('content-type') || '').trim();
  if (!contentType || !/^application\/json(?:;|\s|$)/i.test(contentType)) {
    response.body?.cancel?.().catch?.(() => {});
    throw new PreflightError('Gateway returned a non-JSON response.');
  }
  let raw;
  try {
    raw = await readBoundedText(response);
  } catch (err) {
    if (err instanceof PreflightError) throw err;
    throw new PreflightError('Gateway response stream interrupted or timed out. Retry the preflight.');
  }
  try {
    return JSON.parse(raw);
  } catch {
    throw new PreflightError('Gateway returned unreadable JSON.');
  }
}

export function parseUcpPayload(payload, target = null) {
  const row = payload?.data?.[0];
  if (!Array.isArray(payload?.data) || payload.data.length !== 1 || !row || typeof row !== 'object') {
    throw new PreflightError('Gateway returned an invalid UCP/GEO audit envelope.');
  }
  for (const record of [payload, row]) {
    if (record.error || record.blocked_ssrf) {
      throw new PreflightError('The UCP/GEO audit could not inspect the target origin.');
    }
    if (
      (record.partial !== undefined && typeof record.partial !== 'boolean') ||
      (record.unavailable !== undefined && !Array.isArray(record.unavailable))
    ) {
      throw new PreflightError('Gateway returned an invalid UCP/GEO audit envelope.');
    }
  }
  if (target) {
    if (typeof row.domain !== 'string' || row.domain.toLowerCase() !== target.domain) {
      throw new PreflightError('Gateway returned a UCP/GEO audit for a mismatched domain.');
    }
    if (typeof row.url !== 'string') {
      throw new PreflightError('Gateway returned a UCP/GEO audit with a missing URL.');
    }
    let rowOrigin;
    try {
      rowOrigin = new URL(row.url).origin.toLowerCase();
    } catch {
      throw new PreflightError('Gateway returned a UCP/GEO audit with an invalid URL.');
    }
    if (rowOrigin !== target.origin) {
      throw new PreflightError('Gateway returned a UCP/GEO audit for a mismatched origin.');
    }
  }
  const httpStatus = row.http_status;
  if (!Number.isInteger(httpStatus)) {
    throw new PreflightError('Gateway returned an invalid UCP/GEO audit HTTP status.');
  }
  // A missing UCP file (404/410) is a valid observation; failure to reach the origin is not.
  const missingUcp = httpStatus === 404 || httpStatus === 410;
  if (!missingUcp && (httpStatus < 200 || httpStatus > 299)) {
    throw new PreflightError(`Could not verify the target origin (HTTP ${httpStatus}). Retry the preflight.`);
  }
  if (
    (missingUcp && (row.has_ucp_manifest === true || row.ucp_valid === true)) ||
    (row.ucp_valid === true && row.has_ucp_manifest !== true)
  ) {
    throw new PreflightError('Gateway returned an inconsistent UCP/GEO audit envelope.');
  }
  const unavailable = [
    ...(Array.isArray(payload.unavailable) ? payload.unavailable : []),
    ...(Array.isArray(row.unavailable) ? row.unavailable : []),
  ];
  const hasLlmsTxt = typeof row.has_llms_txt === 'boolean' ? row.has_llms_txt : null;
  const hasUcp = typeof row.ucp_valid === 'boolean' ? row.ucp_valid : null;
  const hasA2a = typeof row.has_a2a_agent_card === 'boolean' ? row.has_a2a_agent_card : null;
  const ucpVersion = typeof row.ucp_version === 'string' && /^v?\d{1,4}(?:[.-]\d{1,4}){1,3}$/.test(row.ucp_version)
    ? row.ucp_version
    : '';

  const robotsUnavailable = unavailable.some((u) => String(u).toLowerCase() === 'robots.txt');
  let blockedAiBots = null;
  if (!robotsUnavailable && Array.isArray(row.blocked_ai_bots)) {
    blockedAiBots = row.blocked_ai_bots
      .map((name) => String(name).trim().toLowerCase())
      .filter((name) => name.length > 0);
  }
  const aiCrawlersAllowed = blockedAiBots === null ? null : blockedAiBots.length === 0;
  const missingCoreSignals = hasLlmsTxt === null || hasUcp === null || aiCrawlersAllowed === null;
  const partial = Boolean(payload.partial === true || row.partial === true || unavailable.length > 0 || missingCoreSignals);
  const rawScore = row.agentic_commerce_score;
  const scoreValid = Number.isFinite(rawScore) && rawScore >= 0 && rawScore <= 100;
  const geoScore = !partial && scoreValid ? rawScore : null;

  return {
    partial,
    unavailable,
    httpStatus,
    geoScore,
    hasLlmsTxt,
    hasUcp,
    hasA2a,
    ucpVersion,
    blockedAiBots,
    aiCrawlersAllowed,
  };
}

export function parseEuPayload(payload, target = null) {
  const row = payload?.data?.[0];
  if (!Array.isArray(payload?.data) || payload.data.length !== 1 || !row || typeof row !== 'object') {
    return { available: false, reason: 'Invalid EU compliance payload' };
  }
  if (payload.error || row.error || payload.blocked_ssrf || row.blocked_ssrf) {
    return { available: false, reason: 'Target page unavailable for EU compliance scan' };
  }
  if (target) {
    if (typeof row.domain !== 'string' || row.domain.toLowerCase() !== target.domain) {
      return { available: false, reason: 'Missing or mismatched domain in EU compliance payload' };
    }
    if (typeof row.url !== 'string') {
      return { available: false, reason: 'Missing URL in EU compliance payload' };
    }
    let rowOrigin;
    try {
      rowOrigin = new URL(row.url).origin.toLowerCase();
    } catch {
      return { available: false, reason: 'Invalid URL in EU compliance payload' };
    }
    if (rowOrigin !== target.origin) {
      return { available: false, reason: 'Mismatched origin in EU compliance payload' };
    }
  }
  const unavailable = [
    ...(Array.isArray(payload.unavailable) ? payload.unavailable : []),
    ...(Array.isArray(row.unavailable) ? row.unavailable : []),
  ];
  const score = Number.isFinite(row.compliance_score) && row.compliance_score >= 0 && row.compliance_score <= 100
    ? row.compliance_score
    : null;
  const bfsg = row.bfsg_accessibility && typeof row.bfsg_accessibility === 'object' ? row.bfsg_accessibility : {};
  const dsgvo = row.dsgvo_privacy && typeof row.dsgvo_privacy === 'object' ? row.dsgvo_privacy : {};
  const email = row.email_auth && typeof row.email_auth === 'object' ? row.email_auth : {};
  const geo = row.ai_search_geo && typeof row.ai_search_geo === 'object' ? row.ai_search_geo : {};
  const findingsCount = Array.isArray(row.findings) ? row.findings.length : 0;

  return {
    available: true,
    partial: Boolean(payload.partial === true || row.partial === true || unavailable.length > 0),
    unavailable,
    complianceScore: score,
    hasHtmlLang: typeof bfsg.has_html_lang === 'boolean' ? bfsg.has_html_lang : null,
    imagesTotal: Number.isInteger(bfsg.images_total) ? bfsg.images_total : null,
    imagesMissingAlt: Number.isInteger(bfsg.images_missing_alt) ? bfsg.images_missing_alt : null,
    hasAccessibilityStmt: typeof bfsg.has_accessibility_statement === 'boolean' ? bfsg.has_accessibility_statement : null,
    remoteGoogleFonts: typeof dsgvo.remote_google_fonts_detected === 'boolean' ? dsgvo.remote_google_fonts_detected : null,
    htmlTrackersCount: Array.isArray(dsgvo.html_trackers_detected) ? dsgvo.html_trackers_detected.length : null,
    hasImpressum: typeof dsgvo.has_impressum === 'boolean' ? dsgvo.has_impressum : null,
    hasPrivacyPolicy: typeof dsgvo.has_privacy_policy === 'boolean' ? dsgvo.has_privacy_policy : null,
    hasDmarc: typeof email.has_dmarc === 'boolean' ? email.has_dmarc : null,
    hasSpf: typeof email.has_spf === 'boolean' ? email.has_spf : null,
    hasLlmsTxt: typeof geo.has_llms_txt === 'boolean' ? geo.has_llms_txt : null,
    findingsCount,
  };
}

function fmtBool(value, yes = 'Yes', no = 'No') {
  if (value === true) return yes;
  if (value === false) return no;
  return 'Unverified';
}

function fmtBlockedBots(bots) {
  if (bots === null) return 'Unverified';
  if (bots.length === 0) return 'None detected';
  const safe = bots.every((bot) => KNOWN_AI_BOTS.has(bot)) && bots.length <= KNOWN_AI_BOTS.size;
  return safe ? bots.join(', ') : `${bots.length} reported`;
}

export function formatSummaryMarkdown({ target, peer, ucp, eu, minGeoScore, passed }) {
  const reportUrl = target.host === target.domain
    ? `${STUDIO_BASE}/audit/${target.domain}`
    : `${STUDIO_BASE}/ucp-validator?url=${encodeURIComponent(target.origin)}`;
  const incomplete = Boolean(ucp.partial || ucp.geoScore === null);
  const gateText = incomplete
    ? 'FAIL (incomplete/unverified audit)'
    : minGeoScore > 0
      ? (passed ? `PASS (>= ${minGeoScore}/100)` : `FAIL (< ${minGeoScore}/100)`)
      : 'Advisory (threshold 0)';
  const scoreCell = ucp.geoScore === null ? 'Incomplete / Unverified' : `**${ucp.geoScore}/100**`;
  const ucpLabel = fmtBool(ucp.hasUcp, 'Valid', 'Missing') + (ucp.ucpVersion ? ` (${ucp.ucpVersion})` : '');

  const lines = [
    `## Ultrathink AI-Search GEO & EU Compliance Preflight — \`${target.host}\``,
    '',
    '### AI-Search GEO & Agentic Commerce (`/v1/ucp-audit`)',
    '',
    '| Check | Result |',
    '| --- | --- |',
    `| GEO / UCP Score | ${scoreCell} |`,
    `| CI Gate | ${gateText} |`,
    `| \`/llms.txt\` | ${fmtBool(ucp.hasLlmsTxt, 'Found', 'Missing')} |`,
    `| Google UCP (\`/.well-known/ucp\`) | ${ucpLabel} |`,
    `| A2A Agent Card | ${fmtBool(ucp.hasA2a, 'Found', 'Missing')} |`,
    `| AI Crawlers Allowed | ${fmtBool(ucp.aiCrawlersAllowed, 'Yes', 'Blocked')} |`,
    `| Blocked AI Crawlers | ${fmtBlockedBots(ucp.blockedAiBots)} |`,
    '',
    '### EU Website Compliance (`/v1/eu-site-compliance`)',
    '',
  ];

  if (!eu.available) {
    lines.push('| Check | Result |', '| --- | --- |', `| Status | Unavailable (${eu.reason || 'retry later'}) |`);
  } else {
    const euScoreCell = eu.complianceScore === null
      ? 'Unverified'
      : `**${eu.complianceScore}/100**${eu.partial ? ' (partial)' : ''}`;
    const altCell = eu.imagesTotal !== null && eu.imagesMissingAlt !== null
      ? (eu.imagesMissingAlt === 0 ? `All ${eu.imagesTotal} images have alt` : `${eu.imagesMissingAlt}/${eu.imagesTotal} missing alt`)
      : 'Unverified';
    lines.push(
      '| Check | Result |',
      '| --- | --- |',
      `| EU Compliance Score | ${euScoreCell} |`,
      `| BFSG \`<html lang>\` | ${fmtBool(eu.hasHtmlLang)} |`,
      `| BFSG Image Alt Coverage | ${altCell} |`,
      `| Accessibility Statement | ${fmtBool(eu.hasAccessibilityStmt, 'Found', 'Missing')} |`,
      `| Remote Google Fonts (DSGVO) | ${fmtBool(eu.remoteGoogleFonts, 'Detected', 'None detected')} |`,
      `| Pre-Consent HTML Trackers | ${eu.htmlTrackersCount === null ? 'Unverified' : String(eu.htmlTrackersCount)} |`,
      `| Impressum / Privacy Policy | ${fmtBool(eu.hasImpressum, 'Found', 'Missing')} / ${fmtBool(eu.hasPrivacyPolicy, 'Found', 'Missing')} |`,
      `| Email Auth (DMARC / SPF) | ${fmtBool(eu.hasDmarc, 'Present', 'Missing')} / ${fmtBool(eu.hasSpf, 'Present', 'Missing')} |`,
      `| Review Findings Count | ${eu.findingsCount} |`,
    );
  }

  lines.push('', `[Open full scorecard](${reportUrl})`);
  if (peer) {
    const compareParams = new URLSearchParams({ a: target.domain, b: peer.domain });
    lines.push(` · [Compare \`${target.domain}\` vs \`${peer.domain}\`](${STUDIO_BASE}/compare?${compareParams})`);
  }
  return lines.join('\n');
}

export async function runGeoPreflight({
  domain,
  compareAgainst = '',
  minGeoScore = '0',
  fetchImpl = globalThis.fetch,
  githubOutputPath = '',
  githubStepSummaryPath = '',
  gatewayBase = GATEWAY_BASE,
  timeoutMs = DEFAULT_TIMEOUT_MS,
} = {}) {
  const target = normalizeDomain(domain, 'domain');
  const peer = String(compareAgainst ?? '').trim() ? normalizeDomain(compareAgainst, 'compare-against') : null;
  const threshold = parseMinGeoScore(minGeoScore);

  const ucpUrl = new URL('/v1/ucp-audit', gatewayBase);
  ucpUrl.searchParams.set('url', target.origin);
  const euUrl = new URL('/v1/eu-site-compliance', gatewayBase);
  euUrl.searchParams.set('url', target.origin);

  // Execute audits sequentially so target storefronts are not hit with concurrent scan bursts.
  let ucpPayload;
  try {
    ucpPayload = await fetchJsonBounded(ucpUrl.toString(), { fetchImpl, timeoutMs });
  } catch (err) {
    throw err instanceof PreflightError
      ? err
      : new PreflightError('UCP/GEO audit request failed.');
  }
  const ucp = parseUcpPayload(ucpPayload, target);

  let eu;
  try {
    const euPayload = await fetchJsonBounded(euUrl.toString(), { fetchImpl, timeoutMs });
    eu = parseEuPayload(euPayload, target);
  } catch {
    eu = { available: false, reason: 'EU compliance endpoint unavailable' };
  }

  const effectiveLlms = ucp.hasLlmsTxt !== null
    ? ucp.hasLlmsTxt
    : (eu.available && eu.hasLlmsTxt !== null ? eu.hasLlmsTxt : null);

  const outputs = {
    geo_score: ucp.geoScore === null ? '' : String(ucp.geoScore),
    has_llms_txt: effectiveLlms === null ? 'unknown' : String(effectiveLlms),
    has_ucp: ucp.hasUcp === null ? 'unknown' : String(ucp.hasUcp),
    ai_crawlers_allowed: ucp.aiCrawlersAllowed === null ? 'unknown' : String(ucp.aiCrawlersAllowed),
  };

  // Incomplete/partial audits fail closed even when min-geo-score === 0 (matching gateway/action.yml).
  const incomplete = ucp.partial || ucp.geoScore === null;
  const passed = !incomplete && (threshold === 0 || ucp.geoScore >= threshold);
  const markdown = formatSummaryMarkdown({ target, peer, ucp, eu, minGeoScore: threshold, passed });

  if (githubOutputPath) {
    const outputLines = Object.entries(outputs).map(([k, v]) => `${k}=${v}`).join('\n') + '\n';
    appendFileSync(githubOutputPath, outputLines, 'utf8');
  }
  if (githubStepSummaryPath) {
    appendFileSync(githubStepSummaryPath, markdown + '\n', 'utf8');
  }

  return { target, peer, threshold, ucp, eu, outputs, passed, markdown };
}

async function main() {
  const result = await runGeoPreflight({
    domain: process.env.INPUT_DOMAIN,
    compareAgainst: process.env.INPUT_COMPARE_AGAINST,
    minGeoScore: process.env.INPUT_MIN_GEO_SCORE,
    githubOutputPath: process.env.GITHUB_OUTPUT || '',
    githubStepSummaryPath: process.env.GITHUB_STEP_SUMMARY || '',
  });
  console.log(result.markdown);
  if (!result.passed) {
    if (result.ucp.partial || result.ucp.geoScore === null) {
      console.error('::error::Could not verify the site. One or more discovery files were unavailable (incomplete audit).');
    } else {
      console.error(`::error::GEO/UCP score (${result.ucp.geoScore}/100) is below min-geo-score (${result.threshold}).`);
    }
    process.exitCode = 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((err) => {
    const message = err instanceof PreflightError
      ? err.message
      : 'GEO & EU Compliance Preflight failed. Check runner network and inputs.';
    console.error(`::error::${message}`);
    process.exitCode = 1;
  });
}
