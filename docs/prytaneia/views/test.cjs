const assert=require('node:assert/strict')
class E {
 constructor(){this.children=[];this.style={}}
 replaceChildren(){this.children=[]}
 append(...a){this.children.push(...a)}
 setAttribute(k,v){this[k]=v}
 focus(){}
 querySelector(){return this.children[0].children[0]}
}
const nodes={},document={getElementById:id=>nodes[id]??=new E(),createElement:()=>new E()}
eval(require('fs').readFileSync('demo.html','utf8').split('<script>')[1].split('</script>')[0])
const click=k=>nodes[k].onclick(), panel=()=>nodes.panel.children
click('mode');click('sort');click('source');click('erp');assert.match(nodes.detail.textContent,/0012/)
click('wx');assert.match(panel()[1].value,/0012/)
const old=panel()[2];nodes.rows.children[0].children[0].onclick();old.onclick();assert.equal(nodes.log,undefined)
click('wx');const ok=panel()[2];ok.onclick();ok.onclick();click('wx');assert.equal(panel().length,0)
click('mail');panel()[1].value='<b>测试</b>';panel()[2].onclick();assert.equal(nodes.log.textContent.split('\n').length,2);assert.match(nodes.log.textContent,/<b>/);console.log(nodes.log.textContent)
