"use strict";

// The shared API holds the session. This view retains only the current
// selection and the exact revision that the user has seen.
(() => {
  const page = el("fields");
  const dialog = el("fieldReview");
  const label = id => el(id).selectedOptions[0].textContent;
  const topic = () => val("fieldTopic") || val("fieldCustom");
  const key = () => [val("project"), doc(), topic()].join("/");
  let generation = 0, snapshot = null, proposal = null, busy = false;
  const labels = {
    waiting: "等待确认", withdrawn: "已撤回", confirmed: "已确认", unpublished: "等待正式版",
    answered: "已送达", expired: "已到期", closed: "已关闭", exhausted: "已达跟进上限",
    blocked: "暂无权限", queued: "待处理",
  };

  function say(text = "", error = false) {
    el("fieldFeedback").textContent = text;
    el("fieldFeedback").toggleAttribute("data-error", error);
  }

  function details(id, rows) {
    const list = el(id);
    list.replaceChildren();
    for (const [name, value] of rows) {
      const dt = document.createElement("dt");
      const dd = document.createElement("dd");
      dt.textContent = name;
      dd.textContent = value;
      list.append(dt, dd);
    }
  }

  function reset() {
    generation++;
    if (dialog.open) dialog.close();
    proposal = snapshot = null;
    el("fieldCard").hidden = el("fieldReceipt").hidden = true;
    for (const id of ["fieldDiff", "fieldEvidence", "fieldValue", "fieldSource", "fieldStatus",
                      "fieldReceipt", "fieldTasks", "fieldFile"]) el(id).replaceChildren();
    el("fieldInput").value = "";
    say();
  }

  function showSelection() {
    el("fieldFile").textContent = doc()
      ? "所选文件 · " + doc()
      : "请先在项目文件中选择一份文件。";
    el("fieldCheck").disabled = !doc() || !topic() || busy;
  }

  function lock(state) {
    busy = state;
    for (const control of page.querySelectorAll("button,select,input,textarea")) {
      control.disabled = state;
    }
    if (!busy) showSelection();
  }

  function fresh(capture) {
    return capture.generation === generation && capture.key === key() && !page.hidden;
  }

  function ticket(row, item) {
    const line = document.createElement("div");
    line.className = "field-ticket";
    const title = document.createElement("div");
    title.textContent = "任务 " + item.task + " · " + labels[item.state];
    const sub = document.createElement("small");
    sub.textContent = item.confirmer ? "指定确认人 " + item.confirmer : "接受任一有权发布者";
    title.append(sub);
    line.append(title);
    const operations = document.createElement("div");
    const button = (text, action) => {
      const b = document.createElement("button");
      b.className = "secondary";
      b.textContent = text;
      b.onclick = () => execute(action);
      operations.append(b);
    };
    button("查看回执", async () => {
      const messages = await api("inbox", {task: item.task});
      if (!fresh(row)) return;
      const last = messages.at(-1);
      const panel = el("fieldReceipt");
      let text = "任务 " + item.task + " · ";
      if (!last) text += "暂无回执。";
      else if (!last.field) {
        reset();
        say(text + "原确认已失效，请停止使用并重新核对。", true);
        return;
      }
      else if (last.field.event !== row.event || last.field.version !== row.version) {
        throw Error("回执已变化，请重新核对最新记录。");
      } else {
        text += (last.kind === "correction" ? "更正" : "确认") + " #" + last.id;
        if (last.replaces) text += "，替代 #" + last.replaces;
        text += " · " + last.field.author + "\n" + last.text;
      }
      panel.textContent = text;
      panel.hidden = false;
    });
    button("关闭跟进", async () => {
      await api("cancel", {task: item.task, nonce: nonce()});
      return "已关闭跟进。";
    });
    line.append(operations);
    return line;
  }

  function render(row) {
    snapshot = row;
    const state = labels[row.state];
    el("fieldCard").hidden = false;
    el("fieldStatus").textContent = state;
    el("fieldSource").textContent = row.author ? row.author + " · 记录 #" + row.event : "";
    el("fieldValue").textContent = row.value || "";
    details("fieldEvidence", [
      ["文件编号", row.doc], ["正式版本", row.version || "尚未发布"],
      ["事项代号", row.topic], ["当前记录", row.event || "无"],
    ]);
    el("fieldEdit").hidden = !row.can_publish || !row.version;
    el("fieldPreview").textContent = row.state === "confirmed" ? "核对更正" : "核对后发布";
    el("fieldWithdraw").hidden = row.state !== "confirmed";
    const list = el("fieldTasks");
    list.replaceChildren(...row.active.map(item => ticket(row, item)));
    if (!row.active.length) list.textContent = "暂无进行中的跟进。";
    duplicate();
  }

  function duplicate() {
    const match = snapshot?.active.some(t => t.confirmer === (val("fieldAuthor") || null));
    el("fieldFollow").disabled = busy || !!match;
    el("fieldFollow").textContent = match ? "已在跟进" : "开始跟进";
  }

  async function execute(action) {
    if (busy) return;
    const capture = {generation, key: key()};
    let receipt = "";
    lock(true);
    try {
      if (action) {
        if (!snapshot || !fresh(snapshot)) throw Error("请重新核对最新记录。");
        receipt = await action();
        if (!receipt || !fresh(capture)) return;
      }
      reset();
      capture.generation = generation;
      say("正在核对…");
      const where = {doc: doc(), topic: topic()};
      const row = await api("field.get", {...where, include_follows: true});
      if (!fresh(capture)) return;
      render({...capture, ...row});
      say(receipt);
    } catch (error) {
      if (!fresh(capture)) return;
      reset();
      const cause = error.status === 409 ? "记录已变化，请重新核对后再决定。"
        : error.status === 404 ? "当前记录不可用，请检查阅读或发布权限。"
        : error.status === 401 ? "会话已失效，请退出并重新登录。"
        : error.status === 400 ? "请检查事项代号、确认人编号和输入内容。"
        : action && !receipt ? "提交结果待核实。请先查当前记录和我的任务，避免重复提交。"
        : error.message;
      say(receipt + cause, true);
    } finally {
      lock(false);
      if (snapshot) {
        el("fieldFile").textContent = snapshot.title || "所选文件 · " + snapshot.doc;
        duplicate();
      }
    }
  }

  function preview(withdraw) {
    if (!snapshot || !fresh(snapshot)) return;
    const value = withdraw ? null : el("fieldInput").value;
    if (!withdraw && !value.trim()) {
      say("请先填写确认内容。", true);
      el("fieldInput").focus();
      return;
    }
    proposal = {
      doc: snapshot.doc, topic: snapshot.topic, version: snapshot.version,
      value, expected: snapshot.event, nonce: nonce(),
    };
    details("fieldDiff", [
      ["文件", snapshot.title || snapshot.doc], ["正式版本", snapshot.version],
      ["事项", val("fieldTopic") ? label("fieldTopic") : snapshot.topic],
      ["原记录", snapshot.value || labels[snapshot.state]],
      ["本次变更", withdraw ? "撤回原确认" : value],
      ["提交人", el("who").textContent],
    ]);
    el("fieldCommit").textContent = withdraw ? "确认撤回" : "确认发布";
    el("fieldCommit").toggleAttribute("data-withdraw", withdraw);
    dialog.showModal();
  }

  el("fieldPreview").onclick = () => preview(false);
  el("fieldWithdraw").onclick = () => preview(true);
  el("fieldDismiss").onclick = () => dialog.close();
  dialog.onclose = () => { proposal = null; el("fieldDiff").replaceChildren(); };
  el("fieldCommit").onclick = () => {
    const intent = proposal;
    if (!intent || busy) return;
    dialog.close();
    execute(async () => {
      const result = await api("field.set", intent);
      return (intent.value === null ? "已撤回" : "已发布") + " · 记录 #" + result.event;
    });
  };
  el("fieldFollow").onclick = () => execute(async () => {
    const result = await api("field.follow", {
      doc: snapshot.doc, topic: snapshot.topic, confirmer: val("fieldAuthor") || null,
      ttl: 86400, budget: 16, nonce: nonce(),
    });
    return "已开始跟进 · 任务 " + result.task;
  });
  el("fieldCheck").onclick = () => execute();
  el("fieldAuthor").oninput = duplicate;
  el("pickFile").onclick = () => tab("files");
  el("fieldTopic").onchange = () => {
    reset();
    el("fieldCustomLabel").hidden = !!val("fieldTopic");
    showSelection();
  };
  el("fieldCustom").oninput = () => { reset(); showSelection(); };
  document.addEventListener("office:project", () => {
    reset();
    el("fieldAuthor").value = "";
    showSelection();
  });
  document.addEventListener("office:tab", event => {
    reset();
    el("fieldAuthor").value = "";
    el("result").parentElement.hidden = event.detail === "fields";
    if (event.detail === "fields") {
      display("就绪");
      showSelection();
    }
  });
  window.addEventListener("pagehide", reset);
})();
