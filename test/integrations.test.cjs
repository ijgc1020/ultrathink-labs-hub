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
    assert.ok(request.header.some(h=>h.key==='X-API-Key' && h.value==='{{ULTRATHINK_API_KEY}}'),p);
    if (request.method==='POST') {
      assert.ok(request.body.raw,p);
      const type = request.header.find(h=>h.key==='Content-Type')?.value;
      assert.ok(api.paths[p].post.requestBody.content[type],p+' '+type);
      if (request.body.options?.raw?.language==='json') JSON.parse(request.body.raw);
    }
    if (request.method==='GET') {
      const params = new Set(api.paths[p].get.parameters?.map(x=>x.name));
      for (const q of request.url.query || []) assert.ok(params.has(q.key),p+' '+q.key);
    }
    methods.delete(p);
  }
  assert.deepEqual([...methods.keys()],[]);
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

function format(prefix,rows) {
  const [,wf]=workflows.find(([file])=>file.startsWith(prefix));
  const {parameters}=wf.nodes.find(n=>n.type.endsWith('.code'));
  const items=rows.map(json=>({json}));
  const context={$input:{all:()=>items, first:()=>items[0]}};
  return vm.runInNewContext('(function(){'+parameters.jsCode+'\n})()',context,{timeout:500}).map(item=>item.json);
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

test('comparison output preserves zero and rejects incomplete responses', () => {
  const pair={winner:'two.example',score_margin:89,domain_a:{domain:'one.example',agentic_commerce_score:0},domain_b:{domain:'two.example',agentic_commerce_score:89}};
  const [result]=format('google_ucp',[{data:[pair]}]);
  assert.equal(result.score_a,0);
  assert.equal(result.battle_card_url,'https://eurocompliancestudio.com/compare?a=one.example&b=two.example');
  for (const data of [[],[{}],[{domain_a:pair.domain_a}],[{...pair,partial:true,winner:null}]]) {
    assert.throws(()=>format('google_ucp',[{data}]),/incomplete/);
  }
});
