document.documentElement.classList.add("js");
// Warn before leaving a form with unsaved typing. Saving or submitting clears the warning.
(function () {
  var dirty = new Set();
  document.addEventListener("input", function (event) {
    const form = event.target.closest("form[data-guard]");
    if (form) { dirty.add(form); }
  });
  document.addEventListener("submit", function (event) {
    if (event.target.matches("form[data-guard]")) { dirty.clear(); }
  });
  window.addEventListener("beforeunload", function (event) {
    if (dirty.size) { event.preventDefault(); event.returnValue = ""; }
  });
})();

// Keep the newest assistant message in view.
document.querySelectorAll(".messages, .thread").forEach(function (box) { box.scrollTop = box.scrollHeight; });

// Send one chat turn at a time. The server renders and validates the entire reply.
(function () {
  let active;
  let leaving = false;

  function toEnd(thread) {
    thread.scrollTop = thread.scrollHeight;
  }

  function reveal(thread, bubble) {
    if (!bubble || matchMedia("(prefers-reduced-motion: reduce)").matches) { return; }
    const text = bubble.textContent;
    const words = text.match(/\S+\s*/g) || [];
    if (words.length < 4) { return; }
    // About 40 words a second, like a streamed chat reply, but never longer than 1.8 s in total.
    // The text was already validated in full on the server; this only paces its display.
    const duration = Math.max(450, Math.min(1800, words.length * 25));
    const extras = [...bubble.parentElement.children].filter(el => el !== bubble && !el.hidden);
    extras.forEach(el => { el.hidden = true; });
    let start;
    let count = 0;
    thread.setAttribute("aria-busy", "true");
    bubble.textContent = "";
    function frame(time) {
      start ??= time;
      const next = Math.min(words.length, Math.max(2, Math.ceil((time - start) / duration * words.length)));
      if (next !== count) {
        const following = thread.scrollHeight - thread.clientHeight - thread.scrollTop < 64;
        bubble.textContent = next === words.length ? text : words.slice(0, next).join("");
        if (following) { toEnd(thread); }
        count = next;
      }
      if (count < words.length) { requestAnimationFrame(frame); }
      else {
        extras.forEach(el => { el.hidden = false; });
        thread.removeAttribute("aria-busy");
        toEnd(thread);
      }
    }
    requestAnimationFrame(frame);
  }

  document.addEventListener("keydown", function (event) {
    const area = event.target.closest("form[data-chat] textarea");
    if (!area || event.key !== "Enter" || event.shiftKey || event.isComposing) { return; }
    event.preventDefault();
    if (!active && !event.repeat && area.value.trim()) { area.form.requestSubmit(); }
  });

  window.addEventListener("pagehide", function () {
    leaving = true;
    if (active) { active.abort(); }
  });
  window.addEventListener("pageshow", function () { leaving = false; });

  document.addEventListener("submit", async function (event) {
    const form = event.target.closest("form[data-chat]");
    if (!form || !window.fetch || !window.AbortController) { return; }
    const chat = form.closest(".deskchat");
    if (!chat) { return; }
    event.preventDefault();
    if (active) { return; }

    const controller = new AbortController();
    active = controller;
    const request = new FormData(form);
    const oldThread = chat.querySelector(".thread");
    const oldLast = [...oldThread.querySelectorAll(".turn.assistant")].at(-1)?.dataset.messageId;
    const status = chat.querySelector("[data-chat-status]");
    const stop = chat.querySelector("[data-chat-stop]");
    const buttons = [...chat.querySelectorAll("form[data-chat] button:not([disabled]), .sidepanel button:not([disabled])")];
    const waiting = chat.querySelector("form[data-chat] textarea");
    const localTurn = document.createElement("div");
    localTurn.className = "turn employee optimistic";
    const localBubble = document.createElement("div");
    localBubble.className = "bubble";
    localBubble.textContent = request.get("text") || "Continue in a new conversation";
    localTurn.append(localBubble);
    oldThread.append(localTurn);
    toEnd(oldThread);
    buttons.forEach(button => { button.disabled = true; });
    if (waiting) { waiting.readOnly = true; }
    if (status) { status.textContent = "Working on it…"; }
    // Where the reply will appear: shows that DataDesk is working, without pretending to know the answer yet.
    const thinking = document.createElement("div");
    thinking.className = "turn assistant thinking";
    thinking.setAttribute("aria-hidden", "true");
    thinking.innerHTML = '<div class="bubble"><i></i><i></i><i></i></div>';
    const showThinking = setTimeout(() => { if (active === controller) { oldThread.append(thinking); toEnd(oldThread); } }, 350);
    // Multi-step answers take a few seconds; say so without claiming specific steps.
    const slow = setTimeout(() => {
      if (active === controller && status) { status.textContent = "Still working: checking details and writing the answer…"; }
    }, 2500);
    if (stop) {
      stop.hidden = false;
      stop.onclick = () => controller.abort();
    }

    try {
      const response = await fetch(form.action, {method: "POST", body: request, signal: controller.signal});
      const destination = new URL(response.url || form.action);
      if (destination.origin !== location.origin) { throw new Error("Unexpected destination"); }
      if (!response.ok) { throw new Error("Chat unavailable"); }
      const nextDoc = new DOMParser().parseFromString(await response.text(), "text/html");
      const next = nextDoc.querySelector(".deskchat");
      if (!next) {
        if (response.redirected) { location.assign(destination); return; }
        throw new Error("Missing conversation");
      }
      chat.replaceWith(next);
      document.title = nextDoc.title;
      history.replaceState(history.state, "", destination);
      const thread = next.querySelector(".thread");
      const last = [...thread.querySelectorAll(".turn.assistant")].at(-1);
      toEnd(thread);
      if (last && last.dataset.messageId !== oldLast) {
        reveal(thread, last.querySelector(".bubble"));
      }
      next.querySelector("form[data-chat] textarea")?.focus({preventScroll: true});
      const alert = nextDoc.querySelector("main > [role=alert]");
      if (alert) { next.querySelector(".chatpane").insertBefore(alert, thread); }
    } catch (error) {
      if (leaving) { return; }
      if (status) {
        status.textContent = error.name === "AbortError"
          ? "Stopped waiting. The request may still finish."
          : "Couldn't load the reply. It may already be saved.";
        const refresh = document.createElement("a");
        refresh.href = chat.dataset.recovery || location.href;
        refresh.textContent = "Check for a reply";
        status.append(" ", refresh);
      }
    } finally {
      clearTimeout(slow);
      clearTimeout(showThinking);
      thinking.remove();
      localTurn.remove();
      if (waiting) { waiting.readOnly = false; }
      buttons.forEach(button => { button.disabled = false; });
      if (stop) { stop.hidden = true; stop.onclick = null; }
      active = null;
    }
  });
})();

// Add a field using the same accessible form controls Django validates on submit.
document.querySelectorAll("[data-family-editor]").forEach(function (form) {
  const count = form.querySelector("[name='fields-TOTAL_FORMS']");
  const max = form.querySelector("[name='fields-MAX_NUM_FORMS']");
  const add = form.querySelector("[data-add-field]");
  const rows = form.querySelector("[data-family-fields]");
  const template = form.querySelector("[data-family-template]");
  function updateLimit() { add.disabled = Number(count.value) >= Number(max.value); }
  add.addEventListener("click", function () {
    if (add.disabled) { return; }
    const index = Number(count.value);
    rows.insertAdjacentHTML("beforeend", template.innerHTML.replaceAll("__prefix__", String(index)));
    count.value = index + 1;
    count.dispatchEvent(new Event("input", { bubbles: true }));
    updateLimit();
    rows.lastElementChild.querySelector("input").focus();
  });
  updateLimit();
});

// Small conveniences; every one of them also works without a script.
document.addEventListener("click", function (event) {
  const fill = event.target.closest("[data-fill]");
  if (fill) {                                  // "Outer diameter" in the plan: start the sentence for the employee
    const area = document.getElementById("reply");
    if (!area || area.readOnly) { return; }
    const start = area.value.trim() ? area.value.replace(/\s*$/, ", ") : "";
    area.value = start + (start ? fill.dataset.fill.toLowerCase() : fill.dataset.fill);
    area.focus();
    area.setSelectionRange(area.value.length, area.value.length);
    return;
  }
  const use = event.target.closest("[data-use]");
  if (use) {                                   // the next free product code
    const input = document.getElementById(use.dataset.use);
    const family = document.getElementById("family");
    if (input) { input.value = use.dataset.value; input.dispatchEvent(new Event("input", { bubbles: true })); input.focus(); }
    if (family && use.dataset.family && family.tagName === "SELECT") { family.value = use.dataset.family; }
  }
});
document.addEventListener("change", function (event) {
  if (event.target.matches("select[data-autosubmit]")) { event.target.form.requestSubmit(); }
});
document.addEventListener("input", function (event) {
  if (event.target.id !== "reply") { return; }
  event.target.style.height = "auto";          // the message box grows with the message (up to its maximum)
  event.target.style.height = Math.min(event.target.scrollHeight + 2, 180) + "px";
});
// A link to a product's change form opens it.
if (location.hash === "#change") { document.getElementById("change")?.setAttribute("open", ""); }
// On a phone the results come first; the filters fold away until they are wanted (or already in use).
if (matchMedia("(max-width:1100px)").matches) {
  document.querySelectorAll("[data-fold-small]").forEach(function (el) { if (el.dataset.foldSmall !== "keep") { el.removeAttribute("open"); } });
}

// Session 31 (D-200): changing a value clears its Verify box; a changed value is verified after it is saved.
document.addEventListener("input", function (event) {
  const input = event.target;
  const field = input.closest && input.closest(".field[data-field]");
  if (!field || !input.matches("input[data-saved]")) { return; }
  const box = field.querySelector("input[name=verify]");
  const note = field.querySelector(".verifynote");
  if (!box) { return; }
  const changed = input.value !== input.dataset.saved;
  if (changed) { box.checked = false; }
  box.disabled = changed;
  if (note) { note.hidden = !changed; }
});
