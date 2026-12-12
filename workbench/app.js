"use strict";
const el = id => document.getElementById(id);
const val = id => el(id).value.trim();
let token = "";
const nonce = () => crypto.randomUUID();
const display = v => {el("result").textContent = typeof v === "string" ? v : JSON.stringify(v,null,2);};
async function api(op,args={},binary=false){
  const r=await fetch("/api/"+op,{method:"POST",credentials:"omit",cache:"no-store",headers:{"Authorization":"Bearer "+token,"Content-Type":"application/json"},body:JSON.stringify(args)});
  if(!r.ok){let v;try{v=await r.json();}catch{v={error:"授权或连接状态已变化"};}throw Object.assign(Error(v.error),{status:r.status});}
  return binary ? r.blob() : r.json();
}
function run(id,fn){el(id).onclick=async()=>{try{const r=await fn();if(r!==undefined)display(r);}catch(e){display(e.message);}};}
function tab(id){document.dispatchEvent(new CustomEvent("office:tab",{detail:id}));document.querySelectorAll(".tab").forEach(s=>s.hidden=s.id!==id);document.querySelectorAll("[data-tab]").forEach(b=>b.setAttribute("aria-current",String(b.dataset.tab===id)));}
document.querySelectorAll("[data-tab]").forEach(b=>b.onclick=()=>tab(b.dataset.tab));
for(const s of "discover read download edit publish grant history".split(" ")){el("action").add(new Option(s,s));}
const doc=()=>val("doc"), head=()=>val("head")||null, version=()=>val("v"), target=()=>val("target")||doc();
let fileSearch=0;
async function files(search=false){
 const project=val("project"),q=val("q"),request=++fileSearch;
 const rows=await api(search&&q?"search":"list",search&&q?{project,query:q}:{project});
 if(request!==fileSearch || project!==val("project")) return;
 el("documents").replaceChildren();
 for(const row of rows){const b=document.createElement("button");b.textContent=row.title;b.dataset.docId=row.id;b.onclick=()=>{for(const button of el("documents").children)button.setAttribute("aria-pressed",String(button===b));el("doc").value=row.id;el("target").value=row.id;el("head").value=row.head||"";el("v").value="";display(row);};b.setAttribute("aria-pressed",String(doc()===row.id));el("documents").append(b);}
 return rows;
}
run("enter",async()=>{token=val("token");const me=await api("me");el("token").value="";el("project").replaceChildren(...me.projects.map(s=>new Option(s,s)));el("who").textContent=me.principal;el("login").hidden=true;el("app").hidden=false;tab("files");const h=await api("health");el("backend").textContent=h.backend==="off"?"模型已关闭 · 手动协作可用":h.backend+" · "+h.compute.status;await files();return "已登录";});
run("logout",()=>{token="";location.reload();});
el("project").onchange=async()=>{
  for(const id of ["doc","head","target","v"]) el(id).value="";
  el("documents").replaceChildren();
  display("就绪");
  document.dispatchEvent(new Event("office:project"));
  try { display(await files()); } catch(e) { display(e.message); }
};
run("refresh",()=>files());run("search",()=>files(true));
run("create",async()=>{const r=await api("create",{project:val("project"),title:val("title"),nonce:nonce()});el("doc").value=r.doc;el("target").value=r.doc;el("head").value="";await files();return r;});
async function selected(id){const f=el(id).files[0];if(!f||f.size>2097152)throw Error("请选择 2 MiB 以下的文件");const bytes=new Uint8Array(await f.arrayBuffer());let s="";for(let i=0;i<bytes.length;i+=8192)s+=String.fromCharCode(...bytes.subarray(i,i+8192));return {title:f.name,body:btoa(s)};}
run("makeDraft",async()=>{const f=await selected("upload");const r=await api("draft",{doc:doc(),parent:head(),source:f.title,body:f.body,nonce:nonce()});el("v").value=r.draft;return r;});
run("review",()=>api("review",{doc:doc(),draft:version(),nonce:nonce()}));
for(const op of ["publish","restore"])run(op,async()=>{const r=await api(op,{doc:doc(),v:version(),expected:head(),nonce:nonce()});el("head").value=r.version;await files();return r;});
run("read",()=>api("read",{doc:doc()}));run("hist",()=>api("history",{doc:doc()}));run("diff",()=>api("diff",{doc:doc(),left:version(),right:val("other")}));
function save(blob){const a=document.createElement("a"),url=URL.createObjectURL(blob);a.href=url;a.download="office-document.bin";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
run("download",async()=>save(await api("download",{doc:doc()},true)));
run("put",async()=>{const f=await selected("scratchfile");const r=await api("space.put",{...f,ttl:86400,nonce:nonce()});el("item").value=r.item;return r;});
run("spaces",()=>api("space.list"));run("loadSpace",async()=>{const r=await api("space.get",{item:val("item")});save(new Blob([Uint8Array.from(atob(r.base64),c=>c.charCodeAt(0))]));});
run("promote",async()=>{const r=await api("space.draft",{item:val("item"),doc:doc(),parent:head(),nonce:nonce()});el("v").value=r.draft;return r;});
run("clear",()=>api("space.clear",{item:val("item"),nonce:nonce()}));
run("watch",async()=>{const selector=val("selector");const r=await api("watch",{doc:doc(),question:val("question"),selector,pinned:selector==="exact"?head():null,topics:val("topic")?[val("topic")]:[],ttl:86400,budget:16,nonce:nonce()});el("task").value=r.task;return r;});
run("inspect",()=>api("task",{task:Number(val("task"))}));run("tasklist",()=>api("tasks"));run("inbox",()=>api("inbox"));run("cancel",()=>api("cancel",{task:Number(val("task")),nonce:nonce()}));
run("request",()=>api("access",{doc:target(),action:val("action"),nonce:nonce()}));run("requests",()=>api("requests",{doc:target()}));
for(const [btn,approve] of [["allow",true],["deny",false]])run(btn,()=>api("decide",{doc:target(),request:val("req"),approve,nonce:nonce()}));
for(const [btn,active] of [["grant",true],["revoke",false]])run(btn,()=>api("grant",{doc:target(),whom:val("whom"),action:val("action"),active,expires:active?Date.now()/1000+86400:null,nonce:nonce()}));
run("proposal",async()=>{const r=await api("propose",{doc:doc(),v:head(),dest:"fixture:inbox",purpose:val("purpose"),body:val("body"),expiry:Date.now()/1000+600,nonce:nonce()});el("effect").value=r.proposal;return r;});
run("preview",()=>api("preview",{i:val("effect")}));run("approve",()=>api("approve",{i:val("effect"),digest:val("digest"),nonce:nonce()}));run("send",()=>api("deliver",{i:val("effect"),digest:val("digest")}));
