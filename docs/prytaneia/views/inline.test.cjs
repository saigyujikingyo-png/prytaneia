// 仅运行同目录内已审查的合成演示。这里验证事件和可见文案，不测真实浏览器或后端。
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const html = fs.readFileSync(path.join(__dirname,'inline.html'),'utf8')
const body = html.split('<script>')[1].split('</script>')[0]

function demo() {
  let now=0, focus, tick, keydown
  const nodes=new Map(), tabs={}
  class Element {
    constructor(){this.children=[];this.attrs={};this.style={};this.dataset={};this.hidden=false;this.value=''}
    set textContent(text){this.text=String(text);this.replaceChildren()}
    get textContent(){return (this.text||'')+this.children.map(x=>x.textContent).join('')}
    append(...nodes){this.children.push(...nodes)}
    replaceChildren(){this.children=[]}
    setAttribute(k,v){this.attrs[k]=v}
    focus(){focus=this.id}
    click(){if(!this.disabled && !this.hidden) this.onclick()}
    contains(target){return get(target.id)===target}
  }
  for(const [,tag] of html.split('<script>')[0].matchAll(/<([a-z][^>]*)>/g)) {
    const id=tag.match(/\bid="([^"]+)"/)?.[1]
    const mode=tag.match(/data-mode="([^"]+)"/)?.[1]
    if(!id&&!mode) continue
    const n=new Element()
    if(id){assert(!nodes.has(id));n.id=id;nodes.set(id,n)}
    if(mode){tabs[mode]=n;n.dataset.mode=mode}
    n.hidden=/\bhidden\b/.test(tag);n.disabled=/\bdisabled\b/.test(tag)
  }
  function get(id) {
    function find(n){return n.id===id?n:n.children.map(find).find(Boolean)}
    return nodes.get(id)||find(nodes.get('rows'))||find(nodes.get('editor'))
  }
  const document={getElementById:get,createElement:()=>new Element(),
    querySelectorAll:()=>Object.values(tabs),addEventListener:(name,f)=>{if(name==='keydown')keydown=f}}
  vm.runInNewContext(body,{document,Date:{now:()=>now},setInterval:f=>{tick=f}})
  return {get, tabs, click:id=>get(id).click(), input:(id,v)=>{const n=get(id);n.value=v;n.oninput()},
    advance:n=>{now+=n;tick()}, focus:()=>focus, esc:id=>keydown({key:'Escape',target:get(id)})}
}
test('无网络、模型或 HTML 注入接口，沿用三种原生输入控件',()=>{
  assert.match(html,/default-src 'none'/)
  assert.doesNotMatch(body,/innerHTML|insertAdjacentHTML|fetch\(|WebSocket|XMLHttpRequest|postMessage|localStorage/)
  for(const kind of ['select','input','textarea']) assert(body.includes("'"+kind+"'"))
})
test('展开、重排一百次、切换与 Escape 聚焦保持身份',()=>{
  const d=demo()
  for(let i=0;i<100;i++)d.click('sort')
  d.click('open-SO-002')
  assert.match(d.get('heading').textContent,/002/)
  d.click('sort')
  assert.match(d.get('items').textContent,/100 kg/)
  d.click('prepare');d.esc('cancel')
  assert.equal(d.focus(),'prepare')
  d.esc('prepare');assert.equal(d.focus(),'open-SO-002')
  d.click('open-SO-003');assert(d.get('prepare').hidden)
})
test('确认前核对整单，5 秒前不提交，双击只产生一条模拟回执',()=>{
  const d=demo()
  d.input('warehouse','成品二仓');d.click('prepare')
  assert.match(d.get('previewText').textContent,/苹果酸.*300 kg\n柠檬酸.*200 kg\n.*二仓/)
  d.advance(4999);d.click('commit')
  assert.equal(d.get('history').children.length,0)
  d.advance(1);d.click('commit');d.get('commit').onclick()
  assert.equal(d.get('history').children.length,1)
  assert.match(d.get('receipt').textContent,/已交仓，尚未出库或发货/)
  assert(d.get('prepare').hidden)
})
test('改仓、订单同值换版、过期都会撤销预览',()=>{
  const d=demo()
  d.click('prepare');d.input('warehouse','成品二仓');assert(d.get('preview').hidden)
  d.click('prepare');d.click('stale');assert(d.get('preview').hidden)
  assert.match(d.get('source').textContent,/v2/)
  d.click('prepare');d.advance(60000);assert(d.get('preview').hidden)
  d.get('commit').onclick();assert.equal(d.get('history').children.length,0)
})
test('保留人工改稿，正文按纯文本，不能用旧确认，存稿不发信',()=>{
  const d=demo();d.tabs.mail.click()
  d.input('subject','');d.click('prepare');assert(d.get('preview').hidden)
  d.input('subject','询期');d.click('prepare')
  d.input('body','<b>测试</b>');assert(d.get('preview').hidden)
  d.tabs.chat.click();d.tabs.mail.click();assert.equal(d.get('body').value,'<b>测试</b>')
  d.click('prepare');assert.match(d.get('previewText').textContent,/<b>测试<\/b>/)
  d.click('commit');assert.match(d.get('receipt').textContent,/草稿，未发送/)
})
test('丢回包后换行再返回，只能查原受理号，企微送达未知',()=>{
  const d=demo();d.tabs.chat.click()
  d.get('lost').checked=true;d.click('prepare');d.click('commit')
  assert.match(d.get('receipt').textContent,/结果未知/)
  d.click('open-SO-002');d.click('open-SO-001');d.tabs.chat.click()
  assert(d.get('prepare').hidden);assert(!d.get('recover').hidden)
  d.click('recover');assert.match(d.get('receipt').textContent,/TEST-001.*已受理，送达状态未知/)
  d.tabs.mail.click();d.click('prepare');d.click('commit')
  assert.equal(d.get('history').children.length,2)
  assert.match(d.get('history').textContent,/TEST-002.*未发送/)
})
test('撤权清除可见内容和待确认操作',()=>{
  const d=demo();d.click('prepare');d.advance(5001);d.click('revoke')
  assert(d.get('reply').hidden);assert(d.get('commit').disabled)
  assert.equal(d.get('rows').children.length,0)
  assert.equal(d.get('previewText').textContent,'')
  assert.equal(d.get('history').children.length,0)
  assert.match(d.get('notice').textContent,/撤回查看权/)
})
