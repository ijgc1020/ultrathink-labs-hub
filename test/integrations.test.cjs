const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const collection = require('../postman_collection.json');
const api = require('../openapi.json');
const dir = path.join(__dirname,'..','n8n_templates');
const workflows = fs.readdirSync(dir).filter(f => f.endsWith('.json')).map(f => [f,require(path.join(dir,f))]);

test('Postman examples cover every documented path and method once', () => {
  const methods = new Map(Object.entries(api.paths).map(([p, spec])=>[p,Object.keys(spec)[0]]));
  assert.equal(collection.variable.find(v=>v.key==='ULTRATHINK_API_KEY').value,'');
  assert.equal(collection.variable.find(v=>v.key==='BASE_URL').value, api.servers[0].url);
  for (const {request} of collection.item) {
    const target = request.url.raw.split('?')[0];
    const p = '/' + request.url.path.join('/');
    assert.equal(target,'{{BASE_URL}}'+p);
    assert.equal(methods.get(p),request.method.toLowerCase(),p);
    if (p.startsWith('/v1/demo/') || p.startsWith('/v1/x402/')) {
      assert.equal(request.method,'GET',p);
      assert.equal(request.auth?.type,'noauth',p);
      assert.deepEqual(request.header,[],p);
      assert.equal(request.body,undefined,p);
      if (p.startsWith('/v1/x402/') && p!=='/v1/x402/catalog') {
        assert.match(request.description,/HTTP 402/,p);
        assert.ok(api.paths[p].get.responses['402'].headers['PAYMENT-REQUIRED'],p);
      }
    } else {
      const apiKeyHeader = request.header.find(h=>h.key==='X-API-Key' && h.value==='{{ULTRATHINK_API_KEY}}');
      assert.ok(apiKeyHeader,p);
      const sec = api.paths[p][request.method.toLowerCase()].security || [];
      const requiresApiKey = sec.length > 0 && sec.every(req => Object.hasOwn(req, 'ApiKeyAuth'));
      if (requiresApiKey) {
        assert.notEqual(apiKeyHeader.disabled,true,p);
      } else {
        assert.equal(apiKeyHeader.disabled,true,p);
      }
    }
    if (request.method==='POST') {
      assert.ok(request.body.raw,p);
      const type = request.header.find(h=>h.key==='Content-Type')?.value;
      assert.ok(api.paths[p].post.requestBody.content[type],p+' '+type);
      if (type==='application/json') {
        const body = JSON.parse(request.body.raw);
        const schema = api.paths[p].post.requestBody.content[type].schema;
        for (const field of schema.required || []) assert.ok(Object.hasOwn(body,field),p+' '+field);
        if (p==='/v1/einvoice-generate') {
          assert.match(body.issueDate,/^\d{4}-\d{2}-\d{2}$/);
          assert.ok(body.buyerReference && body.vatRatePct>0);
        }
      }
    }
    if (request.method==='GET') {
      const params = new Map((api.paths[p].get.parameters||[]).map(x=>[x.name,x]));
      const values = new URL(request.url.raw.replace('{{BASE_URL}}',api.servers[0].url)).searchParams;
      assert.deepEqual([...values],(request.url.query||[]).map(q=>[q.key,q.value]),p);
      for (const q of request.url.query || []) {
        const field=params.get(q.key);
        assert.ok(field,p+' '+q.key);
        if (field.schema.enum) assert.ok(field.schema.enum.includes(q.value),p+' '+q.key);
      }
      for (const [key,field] of params) if (field.required) assert.ok(values.get(key),p+' '+key);
    }
    methods.delete(p);
  }
  assert.deepEqual([...methods.keys()],[]);
});

test('Current gateway documentation and credential-free sample coverage',()=>{
  const live='https://api.eurocompliancestudio.com/openapi.json';
  const readme=fs.readFileSync(path.join(__dirname,'..','README.md'),'utf8');
  assert.ok(readme.includes(live));
  assert.ok(!readme.includes('](openapi.json)'));
  assert.ok(collection.info.description.includes(live));
  assert.ok(!collection.event && !collection.auth);
  assert.equal(collection.item.filter(i=>i.request.url.path[1]==='demo').length,5);
  assert.equal(collection.item.filter(i=>i.request.url.path[1]==='x402').length,7);
  for(const item of collection.item){
    assert.ok(!item.event && !item.request.event);
    assert.doesNotMatch(item.request.url.raw,/api[_-]?key=|token=|payment-signature=|ULTRATHINK_API_KEY/i);
  }
});

for (const [filename,workflow] of workflows) test(filename + ' is inactive, connected and contains no URL credentials', () => {
  assert.equal(workflow.active,false);
  const names = new Set(workflow.nodes.map(n=>n.name));
  assert.equal(names.size, workflow.nodes.length);
  for (const [from,edges] of Object.entries(workflow.connections)) {
    assert.ok(names.has(from),from);
    for (const edge of edges.main.flat()) assert.ok(names.has(edge.node),edge.node);
  }
  for (const node of workflow.nodes) {
    const params=node.parameters;
    if (node.type.endsWith('.httpRequest')) {
      assert.doesNotMatch(params.url,/token=|api_key=|APIFY_TOKEN/i);
      if (params.url.includes('api.apify.com/')) {
        assert.equal(params.authentication,'genericCredentialType');
        assert.equal(params.genericAuthType,'httpHeaderAuth');
        assert.ok(params.options.timeout > 0);
        JSON.parse(params.jsonBody);
      }
    }
    if (node.type.endsWith('.code')) new vm.Script('(function(){'+params.jsCode+'\n})');
  }
});

const compiledScripts = new Map();
function format(prefix,rows) {
  let script = compiledScripts.get(prefix);
  if (!script) {
    const [,wf]=workflows.find(([file])=>file.startsWith(prefix));
    const {parameters}=wf.nodes.find(n=>n.type.endsWith('.code'));
    script = new vm.Script('(function(){'+parameters.jsCode+'\n})()');
    compiledScripts.set(prefix, script);
  }
  const items=rows.map(json=>({json}));
  const context={$input:{all:()=>items, first:()=>items[0]}};
  return script.runInNewContext(context,{timeout:5000}).map(item=>item.json);
}

test('Shopify review keeps missing inventory separate from explicit stock changes', () => {
  const row={store_domain:'store.example',product_id:'1',title:'Cotton tee'};
  const output=format('shopify_',[
    row,row,{...row,product_id:'2',discount_pct:15},
    {...row,product_id:'3',in_stock:false},
    {...row,product_id:'4',product_type:'sitemap_fallback',in_stock:false},
    {...row,product_id:'5',discount_pct:14.99},
    {...row,product_id:'6',error:'unavailable',discount_pct:90},
  ]);
  assert.deepEqual(Array.from(output,r=>r._high_priority),[false,true,true,false,false,false]);
  assert.match(output[0]._alert_line,/unknown/);
});

test('failed website checks do not create low-score alerts', () => {
  const output=format('eu_bfsg_',[
    {target:'a',score_or_area_ha:0,passed:false,findings:['Target URL unreachable or timed out']},
    {target:'b',score_or_area_ha:79,passed:false},
    {target:'c',score_or_area_ha:80,passed:true},
    {target:'d',passed:false},
    {target:'e',score_or_area_ha:0,passed:false,findings:['No page received (HTTP 403). Check the canonical URL.']},
    {target:'f',score_or_area_ha:0,passed:false,findings:['The response was not a recognizable HTML document.']},
  ]);
  assert.deepEqual(Array.from(output,r=>r._high_priority),[false,true,false,false,false,false]);
  assert.match(output[0]._alert_line,/incomplete/);
  assert.match(output[4]._alert_line,/incomplete/);
  assert.match(output[5]._alert_line,/incomplete/);
});

function sampleComparison(scoreA, scoreB, first) {
  const store = (domain,score,value) => ({
    domain,agentic_commerce_score:score,partial:false,unavailable:[],
    ucp_valid:value,has_a2a_agent_card:!value,has_llms_txt:value,
  });
  return {count:1,data:[{
    status:200,summary:'Comparison complete',score_margin:Math.abs(scoreA-scoreB),
    winner:scoreA>scoreB?'one.example':scoreB>scoreA?'two.example':'tie',
    domain_a:store('one.example',scoreA,first),domain_b:store('two.example',scoreB,!first),
  }]};
}

test('comparison preserves zero, either winner and ties with both sites’ signals', () => {
  for (const [scoreA,scoreB] of [[0,89],[100,7],[42,42]]) {
    for (const a of [true,false]) {
      const payload=sampleComparison(scoreA,scoreB,a);
      const [result]=format('google_ucp',[payload]);
      assert.equal(result.score_a,scoreA);
      assert.equal(result.score_b,scoreB);
      assert.equal(result.winner,payload.data[0].winner);
      assert.equal(result.score_margin,Math.abs(scoreA-scoreB));
      assert.equal(result.summary,payload.data[0].summary);
      assert.deepEqual([result.ucp_a,result.ucp_b,result.a2a_a,result.a2a_b,result.llms_a,result.llms_b],
        [a,!a,!a,a,a,!a]);
      assert.equal(result.battle_card_url,'https://eurocompliancestudio.com/compare?a=one.example&b=two.example');
    }
  }
});

test('each commerce signal is independent and a missing file can be a measured negative', () => {
  for (const key of ['ucp_valid','has_a2a_agent_card','has_llms_txt']) {
    for (const side of ['a','b']) {
      const p=sampleComparison(80,35,true),pair=p.data[0];
      for (const store of [pair.domain_a,pair.domain_b]) {
        Object.assign(store,{ucp_valid:false,has_a2a_agent_card:false,has_llms_txt:false,http_status:410});
      }
      Object.assign(pair['domain_'+side],{[key]:true,http_status:200});
      const [row]=format('google_ucp',[p]);
      const named={ucp_valid:'ucp',has_a2a_agent_card:'a2a',has_llms_txt:'llms'};
      for (const name of Object.values(named)) for (const suffix of ['a','b']) {
        assert.equal(row[name+'_'+suffix],name===named[key] && suffix===side);
      }
    }
  }
});

test('comparison rejects partial signals, unmeasured scores and contradictory outcomes', () => {
  const rejects=payload=>assert.throws(()=>format('google_ucp',[payload]),/incomplete/);
  for (const data of [[],[{}],[{domain_a:{}}],[{},{}],{},null]) rejects({data});
  for (const update of [
    {error:'provider'}, {truncated:true}, {incomplete:true}, {partial:true}, {partial:'false'}, {unavailable:['ucp']},
    {unavailable:{}}, {status:503}, {blocked_ssrf:true},
  ]) {
    for (const level of ['payload','pair','a','b']) {
      const p=sampleComparison(95,35,true), pair=p.data[0];
      Object.assign({payload:p,pair,a:pair.domain_a,b:pair.domain_b}[level],update);
      rejects(p);
    }
  }
  rejects({...sampleComparison(95,35,true),count:0});
  for (const change of [
    {score_margin:null},{score_margin:61},{score_margin:'60'},
    {winner:'two.example'},{winner:'tie'},{winner:null},{winner:'third.example'},
  ]) {
    const p=sampleComparison(95,35,true);
    Object.assign(p.data[0],change);
    rejects(p);
  }
  for (const change of [
    ...[null,undefined,false,-1,101,49.5,'95'].map(agentic_commerce_score=>({agentic_commerce_score})),
    {domain:'bad/path'},{domain:12},{domain:''},{http_status:429},{http_status:404,ucp_valid:true},
    {ucp_valid:null},{ucp_valid:true,has_ucp_manifest:false},{has_llms_txt:'true'},{has_a2a_agent_card:undefined},
  ]) {
    const p=sampleComparison(95,35,true);
    Object.assign(p.data[0].domain_a,change);
    rejects(p);
  }
});

test('SEC Form 4 template uses reserved @example.com placeholder to trigger fast-fail validation', () => {
  const [,wf]=workflows.find(([file])=>file==='sec_ceo_cluster_alert_n8n.json');
  const httpNode=wf.nodes.find(n=>n.type.endsWith('.httpRequest') && n.parameters.url.includes('sec-edgar-insider-clusters'));
  const body=JSON.parse(httpNode.parameters.jsonBody);
  assert.equal(body.secUserAgent,'YourCompany compliance@example.com');
  const sticky=wf.nodes.find(n=>n.id==='sticky-setup');
  assert.match(sticky.parameters.content,/secUserAgent/i);
});

test('Podcast template routes on transcript and website signals without requiring host_email', () => {
  const output=format('podcast_',[
    {podcast_name:'Founders Weekly',host_name:'Ada',host_email:'',feed_url:'https://a.example/rss',website_url:'https://founders.example',has_transcript:true,transcript_urls:['https://a.example/ep1.vtt']},
    {podcast_name:'Founders Weekly Duplicate',host_name:'Ada',host_email:'',feed_url:'https://a.example/rss',website_url:'https://founders.example',has_transcript:true,transcript_urls:['https://a.example/ep1.vtt']},
    {podcast_name:'AI Engineering Pod',host_name:'Grace',host_email:'',feed_url:'https://b.example/rss',website_url:'https://ai.example',has_transcript:false,transcript_urls:['https://b.example/ep2.srt']},
    {podcast_name:'Audio Only Show',host_name:'Lin',host_email:'',feed_url:'https://c.example/rss',website_url:'https://audio.example',has_transcript:false,transcript_urls:[]},
    {podcast_name:'Unchecked Show',host_name:'Sam',host_email:'',feed_url:'https://d.example/rss',website_url:'',has_transcript:null,transcript_urls:[]},
    {podcast_name:'Failed Feed',host_name:'',host_email:'',feed_url:'https://e.example/rss',error:'timeout',has_transcript:true,transcript_urls:['https://e.example/ep1.vtt']},
  ]);
  assert.deepEqual(Array.from(output,r=>r._high_priority),[true,true,false,false,false]);
  assert.match(output[0]._alert_line,/Founders Weekly/);
  assert.match(output[0]._alert_line,/https:\/\/founders\.example/);
  assert.match(output[0]._alert_line,/https:\/\/a\.example\/ep1\.vtt/);
  assert.doesNotMatch(output[0]._alert_line,/Email=/);
  assert.match(output[4]._alert_line,/Incomplete/i);
});

test('llms.txt GEO monitor guards error, partial and null checks against false alerts', () => {
  const output=format('llms_txt_geo_',[
    {url:'https://healthy.example',ai_geo_score:85,has_llms_txt:true,blocked_ai_bots:[],partial:false},
    {url:'https://missing-llms.example',ai_geo_score:0,has_llms_txt:false,blocked_ai_bots:[],partial:false},
    {url:'https://blocked-bot.example',ai_geo_score:70,has_llms_txt:true,blocked_ai_bots:['gptbot'],partial:false},
    {url:'https://errored.example',error:'timeout',ai_geo_score:0,has_llms_txt:false,blocked_ai_bots:['gptbot']},
    {url:'https://partial.example',ai_geo_score:40,has_llms_txt:false,blocked_ai_bots:[],partial:true},
    {url:'https://null-score.example',ai_geo_score:null,has_llms_txt:false,blocked_ai_bots:[],partial:false},
    {url:'https://null-llms.example',ai_geo_score:65,has_llms_txt:null,blocked_ai_bots:[],partial:false},
  ]);
  assert.deepEqual(Array.from(output,r=>r._high_priority),[false,true,true,false,false,false,false]);
  assert.match(output[1]._alert_line,/Score=0\/100/);
  for (const idx of [3,4,5,6]) assert.match(output[idx]._alert_line,/Incomplete/i);
});

test('SEO/GEO prospect audit guards error, partial and null scores from coercing to zero', () => {
  const output=format('seo_geo_prospect_',[
    {url:'https://healthy.example',seo_score:92,ai_geo_score:85,has_llms_txt:true,partial:false},
    {url:'https://low-seo.example',seo_score:75,ai_geo_score:85,has_llms_txt:true,partial:false},
    {url:'https://real-zero.example',seo_score:0,ai_geo_score:0,has_llms_txt:false,partial:false},
    {url:'https://errored.example',error:'HTTP 503',seo_score:0,ai_geo_score:0,has_llms_txt:false},
    {url:'https://partial.example',seo_score:50,ai_geo_score:40,has_llms_txt:false,partial:true},
    {url:'https://null-geo.example',seo_score:90,ai_geo_score:null,has_llms_txt:true,partial:false},
    {url:'https://null-seo.example',seo_score:null,ai_geo_score:90,has_llms_txt:true,partial:false},
    {url:'https://null-llms.example',seo_score:90,ai_geo_score:90,has_llms_txt:null,partial:false},
  ]);
  assert.deepEqual(Array.from(output,r=>r._high_priority),[false,true,true,false,false,false,false,false]);
  assert.match(output[2]._alert_line,/SEO=0\/100 GEO=0\/100/);
  for (const idx of [3,4,5,6,7]) assert.match(output[idx]._alert_line,/Incomplete/i);
});

test('App Store, SEC, ATS, TED, HN, ArXiv, Kalshi and TWSE templates guard error, zero, blank and missing fields', () => {
  const appOut = format('appstore_bug_', [
    { review_id: 'r0', app_id: '123', title: 'Zero stars', rating: 0, signal_tags: [] },
    { review_id: 'r1', app_id: '123', title: 'Blank rating', rating: '', signal_tags: [] },
    { review_id: 'r2', app_id: '123', title: 'Crash bug', rating: 5, signal_tags: ['BUG_CRASH'] },
    { review_id: 'r3', app_id: '123', title: 'Great app', rating: 5, signal_tags: [] },
    { review_id: 'r4', app_id: '123', error: 'timeout', rating: 1, signal_tags: ['BUG_CRASH'] },
    {},
  ]);
  assert.deepEqual(Array.from(appOut, r => r._high_priority), [true, false, true, false, false]);
  assert.match(appOut[0]._alert_line, /0★/);
  assert.match(appOut[1]._alert_line, /n\/a/);
  assert.match(appOut[4]._alert_line, /Incomplete/i);

  const secOut = format('sec_ceo_', [
    { ticker: 'NVDA', insider_name: 'CEO', insider_role: 'CEO', total_usd: 50000, filing_url: 'https://sec.example/1' },
    { ticker: 'AAPL', insider_name: 'Director', insider_role: 'Director', total_usd: 250000, filing_url: 'https://sec.example/2' },
    { ticker: 'MSFT', insider_name: 'VP', insider_role: 'VP', total_usd: '', filing_url: 'https://sec.example/3' },
    { ticker: 'AMD', insider_name: 'CEO', insider_role: 'CEO', total_usd: 500000, error: 'rate limited' },
    {},
  ]);
  assert.deepEqual(Array.from(secOut, r => r._high_priority), [true, true, false, false]);
  assert.match(secOut[2]._alert_line, /bought n\/a/);
  assert.match(secOut[3]._alert_line, /Incomplete/i);

  const atsOut = format('ats_hiring_', [
    { ats_provider: 'greenhouse', company_slug: 'stripe', job_id: '1', title: 'Staff AI Engineer', location: 'Remote' },
    { ats_provider: 'greenhouse', company_slug: 'stripe', job_id: '2', title: 'Retail Email Specialist', location: 'NYC' },
    { ats_provider: 'greenhouse', company_slug: 'stripe', job_id: '3', title: '', location: 'NYC' },
    { ats_provider: 'greenhouse', company_slug: 'stripe', job_id: '4', title: 'Staff Security Engineer', error: 'HTTP 503' },
    {},
  ]);
  assert.deepEqual(Array.from(atsOut, r => r._high_priority), [true, false, false, false]);
  assert.match(atsOut[2]._alert_line, /Incomplete/i);
  assert.match(atsOut[3]._alert_line, /Incomplete/i);

  const tedOut = format('eu_ted_', [
    { publication_number: '2026-1', buyer_country: 'DEU', title: 'Cloud Cybersecurity Platform', buyer_name: 'Ministry', notice_url: 'https://ted.example/1' },
    { publication_number: '2026-2', buyer_country: 'FRA', title: 'Railway Maintenance Works', buyer_name: 'Rail Org', notice_url: 'https://ted.example/2' },
    { publication_number: '2026-3', buyer_country: 'DEU', title: 'AI Cloud', error: 'portal unavailable' },
    {},
  ]);
  assert.deepEqual(Array.from(tedOut, r => r._high_priority), [true, false, false]);
  assert.match(tedOut[2]._alert_line, /Incomplete/i);

  const hnOut = format('hackernews_', [
    { object_id: '1', title: 'Show HN: Fast CLI', points: 120, story_url: 'https://cli.example' },
    { object_id: '2', title: 'Show HN: Small tool', points: '', story_url: 'https://small.example' },
    { object_id: '3', title: 'Show HN: Viral', points: 400, error: 'timeout' },
    {},
  ]);
  assert.deepEqual(Array.from(hnOut, r => r._high_priority), [true, false, false]);
  assert.match(hnOut[1]._alert_line, /Incomplete/i);
  assert.match(hnOut[2]._alert_line, /Incomplete/i);

  const arxivOut = format('arxiv_', [
    { arxiv_id: '2612.0001', title: 'Reasoning Model', code_urls: ['https://github.com/org/repo'] },
    { arxiv_id: '2612.0002', title: 'Theory Only', code_urls: [''] },
    { arxiv_id: '2612.0003', title: 'Broken', code_urls: ['https://github.com/org/repo'], error: 'parse_error' },
    {},
  ]);
  assert.deepEqual(Array.from(arxivOut, r => r._high_priority), [true, false, false]);
  assert.match(arxivOut[2]._alert_line, /Incomplete/i);

  const kalshiOut = format('kalshi_', [
    { ticker: 'MKT-1', side: 'YES', daily_pool_usd: 75, est_daily_roi_pct: 1.5 },
    { ticker: 'MKT-2', side: 'NO', daily_pool_usd: '', est_daily_roi_pct: '' },
    { ticker: 'MKT-3', error: 'unavailable', daily_pool_usd: 500 },
  ]);
  assert.deepEqual(Array.from(kalshiOut, r => r._high_priority), [true, false]);
  assert.match(kalshiOut[1]._alert_line, /Daily Pool=n\/a \| Est Daily ROI=n\/a/);

  const twseOut = format('taiwan_tsmc_', [
    { ticker: '2330', period_iso: '2026-11', yoy_change_pct: 22.5, monthly_revenue_twd_thousands: 100000 },
    { ticker: '2317', period_iso: '2026-11', yoy_change_pct: '', monthly_revenue_twd_thousands: '' },
    { ticker: '2454', period_iso: '2026-11', yoy_change_pct: 30, error: 'unavailable' },
  ]);
  assert.deepEqual(Array.from(twseOut, r => r._high_priority), [true, false]);
  assert.match(twseOut[1]._alert_line, /YoY=n\/a Rev=n\/ak TWD/);
});
