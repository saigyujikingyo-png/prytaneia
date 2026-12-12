"use strict";

const el = id => document.getElementById(id);
const val = id => el(id).value.trim();
const doc = () => val("doc");
const head = () => val("head") || null;
const version = () => val("v");
const target = () => val("target") || doc();
const nonce = () => crypto.randomUUID();
const display = value => {
  mailBefore = null;
  el("mailPager").hidden = true;
  el("resultTitle").textContent = "操作结果";
  el("result").textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
};

let token = "";
let intent = 0;

async function api(op, args = {}, binary = false) {
  const response = await fetch("/api/" + op, {
    method: "POST", credentials: "omit", cache: "no-store",
    headers: {Authorization: "Bearer " + token, "Content-Type": "application/json"},
    body: JSON.stringify(args),
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({error: "授权或连接状态已变化"}));
    throw Object.assign(Error(data.error), {status: response.status});
  }
  return binary ? response.blob() : response.json();
}

// Bind each click to this selection, including when a person leaves and
// returns to the same file. The server still checks every version and right.
const changed = Symbol("selection changed");
const writes = new Set(["create", "draft", "review", "publish", "restore", "space.put",
  "space.draft", "space.clear", "watch", "cancel", "access", "decide", "grant", "propose", "approve", "deliver"]);
function run(id, action, event = "onclick") {
  const button = el(id);
  button[event] = async () => {
    if (button.disabled) return;
    const current = ++intent;
    if (event === "onclick") button.disabled = true;
    let submitted = false;
    const check = () => { if (intent !== current) throw changed; };
    async function request(op, args, binary) {
      check();
      if (writes.has(op)) submitted = true;
      const data = await api(op, args, binary);
      check();
      return data;
    }
    try {
      const result = await action(request);
      if (current === intent && result !== undefined) display(result);
    } catch (error) {
      if (current === intent) {
        display(submitted && (!error.status || error.status >= 500)
          ? "操作结果待核实，请先检查当前记录，避免重复提交。"
          : error.message);
      }
    } finally {
      if (event === "onclick") button.disabled = false;
      if (current !== intent && submitted && token) el("earlier").hidden = false;
    }
  };
}

function tab(id) {
  if (!el("mailPager").hidden) display("就绪");
  document.dispatchEvent(new CustomEvent("office:tab", {detail: id}));
  for (const panel of document.querySelectorAll(".tab")) panel.hidden = panel.id !== id;
  for (const b of document.querySelectorAll("[data-tab]")) {
    b.setAttribute("aria-current", String(b.dataset.tab === id));
  }
}

for (const b of document.querySelectorAll("[data-tab]")) {
  b.onclick = () => { intent++; tab(b.dataset.tab); };
}
for (const action of "discover read download edit publish grant history".split(" ")) {
  el("action").add(new Option(action, action));
}

function choose(id, parent) {
  el("doc").value = el("target").value = id;
  el("head").value = parent || "";
  for (const field of ["upload", "v", "other", "req", "whom", "item", "task", "topic",
                       "scratchfile", "purpose", "body", "effect", "digest"]) {
    el(field).value = "";
  }
  el("question").value = el("question").defaultValue;
  for (const button of el("documents").children) {
    button.setAttribute("aria-pressed", String(button.dataset.docId === id));
  }
}

el("doc").oninput = () => {
  intent++;
  choose(doc(), null);
  display("请核对文件和当前正式版本。");
};
for (const id of ["head", "v", "other", "upload", "scratchfile", "item", "task", "target",
                  "action", "whom", "req", "effect", "digest", "selector", "q"]) {
  el(id).addEventListener("input", () => { intent++; });
}

async function files(request, search = false) {
  const project = val("project");
  const query = val("q");
  const rows = search && query
    ? await request("search", {project, query})
    : await request("list", {project});
  el("documents").replaceChildren();
  for (const row of rows) {
    const b = document.createElement("button");
    b.textContent = row.title;
    b.dataset.docId = row.id;
    b.setAttribute("aria-pressed", String(doc() === row.id));
    b.onclick = () => {
      intent++;
      choose(row.id, row.head);
      display(row);
    };
    el("documents").append(b);
  }
  return rows;
}

run("enter", async request => {
  token = val("token");
  el("token").disabled = true;
  let me;
  try {
    me = await request("me");
  } catch (error) {
    token = "";
    throw error;
  } finally {
    el("token").value = "";
    el("token").disabled = false;
  }
  el("project").replaceChildren(...me.projects.map(s => new Option(s, s)));
  el("who").textContent = me.principal;
  el("login").hidden = true;
  el("app").hidden = false;
  tab("files");
  const h = await request("health");
  el("backend").textContent = h.backend === "off" ? "模型已关闭 · 手动协作可用" : h.backend + " · " + h.compute.status;
  await files(request);
  return "已登录";
});
run("logout", () => { token = ""; location.reload(); });

el("dismissEarlier").onclick = () => { el("earlier").hidden = true; };
run("project", request => {
  choose("", null);
  el("q").value = el("title").value = "";
  el("documents").replaceChildren();
  display("就绪");
  document.dispatchEvent(new Event("office:project"));
  return files(request);
}, "onchange");
run("refresh", request => files(request));
run("search", request => files(request, true));
run("create", async request => {
  const result = await request("create", {project: val("project"), title: val("title"), nonce: nonce()});
  choose(result.doc, null);
  await files(request);
  return result;
});

async function selected(id) {
  const file = el(id).files[0];
  if (!file || file.size > 2097152) throw Error("请选择 2 MiB 以下的文件");
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 8192) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  }
  return {title: file.name, body: btoa(binary)};
}

run("makeDraft", async request => {
  const destination = {doc: doc(), parent: head()};
  const file = await selected("upload");
  const result = await request("draft", {...destination, source: file.title, body: file.body, nonce: nonce()});
  el("v").value = result.draft;
  return result;
});
run("review", request => request("review", {doc: doc(), draft: version(), nonce: nonce()}));
for (const op of ["publish", "restore"]) {
  run(op, async request => {
    const result = await request(op, {doc: doc(), v: version(), expected: head(), nonce: nonce()});
    el("head").value = result.version;
    await files(request);
    return result;
  });
}
run("read", request => request("read", {doc: doc()}));
run("hist", request => request("history", {doc: doc()}));
run("diff", request => request("diff", {doc: doc(), left: version(), right: val("other")}));

function save(blob) {
  const link = document.createElement("a");
  const url = URL.createObjectURL(blob);
  link.href = url;
  link.download = "office-document.bin";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
run("download", async request => save(await request("download", {doc: doc()}, true)));
run("put", async request => {
  const file = await selected("scratchfile");
  const result = await request("space.put", {...file, ttl: 86400, nonce: nonce()});
  el("item").value = result.item;
  return result;
});
run("spaces", request => request("space.list"));
run("loadSpace", async request => {
  const result = await request("space.get", {item: val("item")});
  save(new Blob([Uint8Array.from(atob(result.base64), c => c.charCodeAt(0))]));
});
run("promote", async request => {
  const result = await request("space.draft", {item: val("item"), doc: doc(), parent: head(), nonce: nonce()});
  el("v").value = result.draft;
  return result;
});
run("clear", request => request("space.clear", {item: val("item"), nonce: nonce()}));

run("watch", async request => {
  const selector = val("selector");
  const result = await request("watch", {
    doc: doc(), question: val("question"), selector, pinned: selector === "exact" ? head() : null,
    topics: val("topic") ? [val("topic")] : [], ttl: 86400, budget: 16, nonce: nonce(),
  });
  el("task").value = result.task;
  return result;
});
for (const [button, op] of [["inspect", "task"], ["cancel", "cancel"]]) {
  run(button, request => request(op, {task: Number(val("task")), ...(op === "cancel" ? {nonce: nonce()} : {})}));
}
run("tasklist", request => request("tasks"));
// The inbox spans this person's projects. Keep only the paging boundary.
let mailBefore = null;
async function showInbox(request, before = null) {
  display("正在核对回执…");
  const {entries, before: next} = await request("inbox.page", {before});
  const result = el("result");
  result.replaceChildren();
  el("resultTitle").textContent = "我的收件箱";
  el("mailPager").hidden = false;
  el("olderMail").hidden = next === null;
  mailBefore = next;
  const active = entries.filter(item => item.kind !== "withdrawn").length;
  el("mailStatus").textContent = entries.length
    ? `${before === null ? "最新" : "较早"} ${entries.length} 条 · 本页有效 ${active} 条`
    : "还没有回执";
  for (const item of entries) {
    const card = document.createElement("span");
    const heading = document.createElement("strong");
    const summary = document.createElement("small");
    const expired = item.kind === "withdrawn";
    const kind = expired ? "已失效" : item.kind === "correction" ? "更正" : "新回执";
    card.className = expired ? "mail-entry expired" : "mail-entry";
    heading.textContent = `${kind} · 任务 ${item.task}`;
    if (item.field) {
      const topic = Array.from(el("fieldTopic").options).find(o => o.value === item.field.topic);
      heading.textContent += ` · ${topic?.textContent || item.field.topic} · ${item.field.author}`;
    }
    summary.textContent = `回执 #${item.id}` + (item.replaces ? ` · 关联 #${item.replaces}` : "");
    card.append(heading, summary);
    if (!expired) card.append(document.createTextNode(item.text));
    result.append(card);
  }
  result.scrollTop = 0;
}
run("inbox", request => showInbox(request));
run("latestMail", request => showInbox(request));
run("olderMail", request => showInbox(request, mailBefore));

run("request", request => request("access", {doc: target(), action: val("action"), nonce: nonce()}));
run("requests", request => request("requests", {doc: target()}));
for (const [button, approve] of [["allow", true], ["deny", false]]) {
  run(button, request => request("decide", {doc: target(), request: val("req"), approve, nonce: nonce()}));
}
for (const [button, active] of [["grant", true], ["revoke", false]]) {
  run(button, request => request("grant", {
    doc: target(), whom: val("whom"), action: val("action"), active,
    expires: active ? Date.now() / 1000 + 86400 : null, nonce: nonce(),
  }));
}
run("proposal", async request => {
  const result = await request("propose", {
    doc: doc(), v: head(), dest: "fixture:inbox", purpose: val("purpose"),
    body: val("body"), expiry: Date.now() / 1000 + 600, nonce: nonce(),
  });
  el("effect").value = result.proposal;
  el("digest").value = "";
  return result;
});
run("preview", request => request("preview", {i: val("effect")}));
run("approve", request => request("approve", {i: val("effect"), digest: val("digest"), nonce: nonce()}));
run("send", request => request("deliver", {i: val("effect"), digest: val("digest")}));
