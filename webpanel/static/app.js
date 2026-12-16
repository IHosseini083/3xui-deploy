(function () {
  "use strict";

  const THEME_STORAGE_KEY = "3xui_deploy_theme";

  const VIEW_META = {
    overview: ["Dashboard", "System health, containers & live metrics"],
    certs: ["SSL Certificates", "Let's Encrypt issuance, renewal & revocation"],
    network: [
      "Domains & Network",
      "Reverse proxy, listen IP, DNS, BBR & firewall",
    ],
    probe: [
      "Decoy & Stealth",
      "Bot/probe redirection, simulator & decoy website",
    ],
    inbounds: [
      "Inbounds & Audit",
      "Xray listeners, Caddy routing & security audit",
    ],
    deploy: [
      "Deploy & Updates",
      "Stack setup, 3x-ui compatibility & rollbacks",
    ],
    operations: [
      "Backups, Logs & History",
      "Archives, cron schedules, logs & task history",
    ],
    settings: [
      "Settings & Access",
      "Credentials, session timeout & active sessions",
    ],
  };

  const state = {
    authenticated: false,
    username: "",
    csrfToken: "",
    domain: "",
    basePath: "/deploy/",
    version: "",
    currentView: "overview",
    activeTabs: {
      network: "proxy",
      probe: "rules",
      operations: "backups",
    },
    activeJobId: "",
    watchedJobId: "",
    jobRunning: false,
    jobStream: null,
    jobPollTimer: null,
    jobCursor: 0,
    jobLines: [],
    inFlightOps: new Set(),
    confirmResolve: null,
    confirmCleanup: null,
    decoyCustomActive: false,
    loadSeq: 0,
    lastLoadedAt: null,
    suppressHash: false,
  };

  function el(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function showToast(msg, kind) {
    const container = el("toast-container");
    if (!container) return;
    const item = document.createElement("div");
    item.className =
      "toast" +
      (kind === "ok" ? " toast-ok" : kind === "err" ? " toast-err" : "");
    item.textContent = msg;
    item.setAttribute("role", kind === "err" ? "alert" : "status");
    item.title = "Dismiss";
    item.addEventListener("click", () => item.remove());
    container.appendChild(item);
    window.setTimeout(() => item.remove(), 5200);
  }

  function makePill(text, tone) {
    const span = document.createElement("span");
    span.className = "pill pill-" + (tone || "neutral");
    span.textContent = text;
    span.title = text;
    return span;
  }


  const SVG_NS = "http://www.w3.org/2000/svg";
  function makeIcon(pathData) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", pathData);
    svg.appendChild(path);
    return svg;
  }

  const ICON_PATHS = {
    load: "M3.5 18.49l6-6.01 4 4L22 6.92l-1.41-1.41-7.09 7.97-4-4L2 16.99z",
    memory: "M15 9H9v6h6V9zm-2 4h-2v-2h2v2zm8-2V9h-2V7a2 2 0 0 0-2-2h-2V3h-2v2h-2V3H9v2H7a2 2 0 0 0-2 2v2H3v2h2v2H3v2h2v2a2 2 0 0 0 2 2h2v2h2v-2h2v2h2v-2h2a2 2 0 0 0 2-2v-2h2v-2h-2v-2h2z",
    disk: "M2 20h20v-4H2v4zm2-3h2v2H4v-2zM2 4v4h20V4H2zm4 3H4V5h2v2zm-4 7h20v-4H2v4zm2-3h2v2H4v-2z",
    network: "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-1 17.93c-3.95-.49-7-3.85-7-7.93 0-.62.08-1.21.21-1.79L9 15v1c0 1.1.9 2 2 2v1.93zm6.9-2.54c-.26-.81-1-1.39-1.9-1.39h-1v-3c0-.55-.45-1-1-1H8v-2h2c.55 0 1-.45 1-1V7h2c1.1 0 2-.9 2-2v-.41c2.93 1.19 5 4.06 5 7.41 0 2.08-.8 3.97-2.1 5.39z",
    empty: "M20 6h-8l-2-2H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2zm0 12H4V8h16v10z",
  };

  function makeEmptyState(title, hint) {
    const box = document.createElement("div");
    box.className = "empty-state";
    const iconWrap = document.createElement("span");
    iconWrap.className = "empty-state-icon";
    iconWrap.appendChild(makeIcon(ICON_PATHS.empty));
    const t = document.createElement("div");
    t.className = "empty-state-title";
    t.textContent = title;
    box.appendChild(iconWrap);
    box.appendChild(t);
    if (hint) {
      const h = document.createElement("div");
      h.className = "empty-state-hint";
      h.textContent = hint;
      box.appendChild(h);
    }
    return box;
  }

  function makeMeter(pct, tone) {
    const bar = document.createElement("progress");
    bar.className = "meter meter-" + (tone || "accent");
    bar.max = 100;
    bar.value = Math.max(0, Math.min(100, Number(pct) || 0));
    return bar;
  }

  function copyText(value, label) {
    if (!value) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard
        .writeText(value)
        .then(() => showToast((label || "Text") + " copied.", "ok"))
        .catch(() => showToast("Copy unavailable in browser context.", "err"));
    } else {
      showToast("Clipboard API unavailable.", "err");
    }
  }

  function setBusy(button, busy, busyText) {
    if (!button) return;
    if (busy) {
      if (!button.dataset.prevText)
        button.dataset.prevText = button.textContent || "";
      if (busyText) button.textContent = busyText;
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    } else {
      button.disabled = false;
      button.removeAttribute("aria-busy");
      if (button.dataset.prevText) {
        button.textContent = button.dataset.prevText;
        delete button.dataset.prevText;
      }
    }
  }

  function submitButton(event, form) {
    if (event && event.submitter) return event.submitter;
    const f = form || (event && event.target);
    return f ? f.querySelector('[type="submit"]') : null;
  }

  /* Dirty-form tracking (F-04): loaders must never overwrite edits. */
  function markFormDirty(form) {
    if (form) form.dataset.dirty = "1";
  }
  function markFormClean(formOrId) {
    const form =
      typeof formOrId === "string" ? el(formOrId) : formOrId;
    if (form) delete form.dataset.dirty;
  }
  function isFormDirty(formOrId) {
    const form =
      typeof formOrId === "string" ? el(formOrId) : formOrId;
    return !!(form && form.dataset.dirty === "1");
  }
  function anyDirtyForm() {
    return !!document.querySelector('form[data-dirty="1"]');
  }
  /* Run fn (writing server values into a form) only if it is not dirty.
     Returns true when applied. */
  function applyToForm(formId, fn) {
    if (isFormDirty(formId)) return false;
    fn();
    markFormClean(formId);
    return true;
  }

  /* Global in-flight guard for direct (non-job) mutations (F-03/F-10).
     Returns null when the same operation is already running. */
  async function guardMutation(key, button, fn) {
    if (state.inFlightOps.has(key)) {
      showToast("That operation is already running.", "err");
      return null;
    }
    state.inFlightOps.add(key);
    if (button) setBusy(button, true, "Working...");
    try {
      return await fn();
    } finally {
      state.inFlightOps.delete(key);
      if (button) setBusy(button, false);
    }
  }

  function askConfirm(optsOrTitle, legacyMsg) {
    const opts =
      typeof optsOrTitle === "string"
        ? { title: optsOrTitle, message: legacyMsg || "" }
        : optsOrTitle || {};

    return new Promise((resolve) => {
      // Re-entrancy (F-23): a second call cancels the first.
      if (state.confirmCleanup) state.confirmCleanup(false);
      state.confirmResolve = resolve;
      const previouslyFocused = document.activeElement;
      const modal = el("confirm-modal");
      const badge = el("confirm-tone-badge");
      const bulletsEl = el("confirm-bullets");
      const phraseWrap = el("confirm-phrase-wrap");
      const phraseInput = el("confirm-phrase-input");
      const acceptBtn = el("confirm-accept");
      const cancelBtn = el("confirm-cancel");

      const tone = opts.tone || "warn";
      badge.textContent =
        tone === "danger"
          ? "High Risk"
          : tone === "info"
            ? "Notice"
            : "Confirm";
      badge.className =
        "pill " +
        (tone === "danger"
          ? "pill-err"
          : tone === "info"
            ? "pill-info"
            : "pill-warn");

      el("confirm-title").textContent = opts.title || "Confirm Action";
      el("confirm-message").textContent = opts.message || "";

      clearNode(bulletsEl);
      if (Array.isArray(opts.bullets) && opts.bullets.length > 0) {
        opts.bullets.forEach((b) => {
          const li = document.createElement("li");
          li.textContent = b;
          bulletsEl.appendChild(li);
        });
        bulletsEl.classList.remove("hidden");
      } else {
        bulletsEl.classList.add("hidden");
      }

      const reqPhrase = (opts.requirePhrase || "").trim();
      phraseInput.value = "";
      if (reqPhrase) {
        el("confirm-phrase-label").textContent =
          "Type '" + reqPhrase + "' to confirm";
        phraseInput.placeholder = reqPhrase;
        phraseWrap.classList.remove("hidden");
        acceptBtn.disabled = true;
      } else {
        phraseWrap.classList.add("hidden");
        acceptBtn.disabled = false;
      }

      acceptBtn.textContent = opts.confirmLabel || "Confirm";
      acceptBtn.className =
        "btn " + (tone === "danger" ? "btn-danger" : "btn-primary");
      modal.classList.remove("hidden");

      const onInput = () => {
        if (reqPhrase) {
          acceptBtn.disabled = phraseInput.value.trim() !== reqPhrase;
        }
      };

      let settled = false;
      const cleanup = (val) => {
        if (settled) return;
        settled = true;
        if (state.confirmResolve === resolve) {
          state.confirmResolve = null;
          state.confirmCleanup = null;
        }
        modal.classList.add("hidden");
        acceptBtn.disabled = false;
        acceptBtn.removeEventListener("click", onYes);
        cancelBtn.removeEventListener("click", onNo);
        phraseInput.removeEventListener("input", onInput);
        modal.removeEventListener("click", onBackdrop);
        document.removeEventListener("keydown", onKey, true);
        if (
          previouslyFocused &&
          typeof previouslyFocused.focus === "function" &&
          document.contains(previouslyFocused)
        ) {
          previouslyFocused.focus();
        }
        resolve(val);
      };
      state.confirmCleanup = cleanup;
      const onYes = () => cleanup(true);
      const onNo = () => cleanup(false);
      const onBackdrop = (e) => {
        if (e.target === modal) cleanup(false);
      };
      const onKey = (e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          cleanup(false);
          return;
        }
        if (e.key !== "Tab") return;
        // Focus trap (F-01): cycle within the modal only.
        const focusables = Array.from(
          modal.querySelectorAll(
            'button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])',
          ),
        ).filter((n) => !n.closest(".hidden"));
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        } else if (!modal.contains(document.activeElement)) {
          e.preventDefault();
          first.focus();
        }
      };

      phraseInput.addEventListener("input", onInput);
      acceptBtn.addEventListener("click", onYes);
      cancelBtn.addEventListener("click", onNo);
      modal.addEventListener("click", onBackdrop);
      document.addEventListener("keydown", onKey, true);
      // Autofocus: phrase input, else Cancel (safer default).
      (reqPhrase ? phraseInput : cancelBtn).focus();
    });
  }

  async function api(path, options, isRetry) {
    const opts = Object.assign(
      { method: "GET", credentials: "same-origin" },
      options || {},
    );
    opts.headers = Object.assign({}, opts.headers || {});
    if (opts.body !== undefined && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
      opts.headers["Content-Type"] = "application/json";
    }
    const isMutation = opts.method !== "GET" && opts.method !== "HEAD";
    if (isMutation && state.csrfToken) {
      opts.headers["X-CSRF-Token"] = state.csrfToken;
    }
    // Timeout so a hung connection cannot spin forever (F-07).
    let timer = null;
    if (!opts.signal && typeof AbortController === "function") {
      const controller = new AbortController();
      opts.signal = controller.signal;
      timer = window.setTimeout(() => controller.abort(), 30000);
    }
    const cleanPath = path.replace(/^\/+/, "");
    let resp;
    try {
      resp = await fetch("./" + cleanPath, opts);
    } catch (err) {
      if (err && err.name === "AbortError") {
        const timeoutErr = new Error(
          "Request timed out after 30s. Check the connection and retry.",
        );
        timeoutErr.status = 0;
        throw timeoutErr;
      }
      throw err;
    } finally {
      if (timer) window.clearTimeout(timer);
    }
    let data = {};
    try {
      data = await resp.json();
    } catch (_err) {
      data = {};
    }

    if (resp.status === 401 && cleanPath !== "api/auth/login") {
      setLoggedOut();
      const err = new Error(
        data.error || "Session expired. Please sign in again.",
      );
      err.status = 401;
      throw err;
    }
    if (!resp.ok) {
      // Stale/empty CSRF token: refresh once and retry once (F-07).
      if (
        resp.status === 403 &&
        isMutation &&
        !isRetry &&
        cleanPath !== "api/auth/login"
      ) {
        try {
          const status = await api("api/auth/status", {}, true);
          if (status && status.authenticated && status.csrf_token) {
            state.csrfToken = status.csrf_token;
            return api(path, options, true);
          }
        } catch (_refreshErr) {
          // fall through to the original error
        }
      }
      const err = new Error(
        data.error || data.output || "Request failed (" + resp.status + ")",
      );
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function renderKvList(container, rows, copyableKeys) {
    clearNode(container);
    const copySet = new Set(copyableKeys || []);
    rows.forEach(([k, v]) => {
      const row = document.createElement("div");
      row.className = "kv-row";
      const kEl = document.createElement("span");
      kEl.className = "kv-key";
      kEl.textContent = k;

      const wrap = document.createElement("div");
      wrap.className = "kv-val-wrap";
      const vEl = document.createElement("span");
      vEl.className = "kv-val";
      vEl.textContent = v || "-";
      wrap.appendChild(vEl);

      if (v && v !== "-" && v !== "disabled" && copySet.has(k)) {
        const cBtn = document.createElement("button");
        cBtn.type = "button";
        cBtn.className = "btn btn-ghost btn-sm";
        cBtn.textContent = "Copy";
        cBtn.addEventListener("click", () => copyText(v, k));
        wrap.appendChild(cBtn);
      }
      row.appendChild(kEl);
      row.appendChild(wrap);
      container.appendChild(row);
    });
  }

  /* ── Theme Management ── */
  function effectiveTheme() {
    const set = document.documentElement.dataset.theme;
    if (set === "light" || set === "dark") return set;
    return window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  }

  function applyTheme(theme, persist) {
    const next = theme === "light" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    if (persist) {
      try {
        window.localStorage.setItem(THEME_STORAGE_KEY, next);
      } catch (_err) {
        // ignore storage failure
      }
    }
    const label = el("theme-toggle-label");
    if (label) label.textContent = next === "dark" ? "Light" : "Dark";
    const loginBtn = el("login-theme-toggle");
    if (loginBtn) loginBtn.textContent = next === "dark" ? "Light" : "Dark";
  }

  function initTheme() {
    let saved = "";
    try {
      saved = window.localStorage.getItem(THEME_STORAGE_KEY) || "";
    } catch (_err) {
      saved = "";
    }
    // OS-derived choice is not persisted, so OS changes stay followed.
    applyTheme(saved || effectiveTheme(), false);
  }

  /* ── Live Task Drawer & SSE / Polling Runner ── */
  function stopJobWatchers() {
    if (state.jobStream) {
      try {
        state.jobStream.close();
      } catch (_err) {
        // ignore
      }
      state.jobStream = null;
    }
    if (state.jobPollTimer) {
      window.clearTimeout(state.jobPollTimer);
      state.jobPollTimer = null;
    }
  }

  function openTaskDrawer(focusClose) {
    el("task-drawer").classList.remove("hidden");
    el("activity-pill").setAttribute("aria-expanded", "true");
    if (focusClose) el("task-close-btn").focus();
  }

  function closeTaskDrawer(returnFocus) {
    el("task-drawer").classList.add("hidden");
    el("activity-pill").setAttribute("aria-expanded", "false");
    if (returnFocus) el("activity-pill").focus();
  }

  function renderJobSnapshot(job, appendNewLines) {
    if (!job) return;
    state.activeJobId = job.id || state.activeJobId;

    el("task-title").textContent = job.title || "Operation";
    const st = job.status || "running";
    const pill = el("task-status-pill");
    pill.textContent = st;
    pill.className =
      "pill " +
      (st === "succeeded"
        ? "pill-ok"
        : st === "failed"
          ? "pill-err"
          : "pill-info");

    const pct = Number(job.progress || 0);
    el("task-stage").textContent = "Stage: " + (job.stage || st);
    el("task-pct").textContent = pct + "%";

    const bar = el("task-progress-bar");
    bar.value = pct;
    bar.className =
      "meter " +
      (st === "succeeded"
        ? "meter-ok"
        : st === "failed"
          ? "meter-err"
          : "meter-accent");

    const summaryEl = el("task-summary");
    if (job.summary && (st === "succeeded" || st === "failed")) {
      summaryEl.textContent = job.summary;
      summaryEl.className =
        "alert " + (st === "succeeded" ? "alert-ok" : "alert-error");
      summaryEl.classList.remove("hidden");
    } else {
      summaryEl.classList.add("hidden");
    }

    if (appendNewLines && Array.isArray(job.lines) && job.lines.length > 0) {
      state.jobLines = state.jobLines.concat(job.lines);
      state.jobCursor = Number(job.next_index || state.jobLines.length);
    } else if (!appendNewLines && Array.isArray(job.lines)) {
      state.jobLines = job.lines.slice();
      state.jobCursor = Number(job.next_index || state.jobLines.length);
    }

    const outEl = el("task-output");
    const pinned =
      outEl.scrollHeight - outEl.scrollTop - outEl.clientHeight < 48;
    outEl.textContent = state.jobLines.length
      ? state.jobLines.join("\n")
      : "(waiting for output...)";
    if (pinned) outEl.scrollTop = outEl.scrollHeight;

    const metaParts = [];
    if (job.actor) metaParts.push("Actor: " + job.actor);
    if (job.duration_ms)
      metaParts.push((job.duration_ms / 1000).toFixed(1) + "s");
    el("task-meta").textContent = metaParts.join(" · ");

    const actBtn = el("activity-pill");
    const actLbl = el("activity-label");
    state.jobRunning = st === "queued" || st === "running";
    if (state.jobRunning) {
      actBtn.classList.add("is-running");
      actLbl.textContent = "Running: " + (job.stage || st);
      actBtn.title = (job.title || "Operation") + ": open console";
    } else {
      actBtn.classList.remove("is-running");
      actLbl.textContent = "Console";
      actBtn.title = "Open Live Operation Console";
    }
    pill.title = st;
    el("task-title").title = job.title || "Operation";
  }

  function finishJob(job, onComplete) {
    stopJobWatchers();
    renderJobSnapshot(job, false);
    if (job.status === "succeeded") {
      showToast(job.summary || job.title + " completed.", "ok");
    } else {
      showToast(job.summary || job.title + " failed.", "err");
    }
    if (job.meta && job.meta.new_webpanel_url) {
      showToast("WebPanel URL updated: " + job.meta.new_webpanel_url, "ok");
    }
    if (typeof onComplete === "function") {
      onComplete(job);
    }
    state.watchedJobId = "";
    state.jobRunning = false;
    if (job.status === "succeeded" && job.meta && job.meta.restart_required) {
      showToast(
        "3xui-deploy updated to v" +
          (job.meta.updated_to || "latest") +
          ". Reloading WebPanel...",
        "ok",
      );
      window.setTimeout(() => {
        window.location.reload();
      }, 3000);
      return;
    }
    if (anyDirtyForm()) {
      showToast(
        "Unsaved form edits were preserved; other data was refreshed.",
        "ok",
      );
    }
    loadActiveView();
  }

  function pollJobIncremental(jobId, onComplete) {
    stopJobWatchers();
    let delay = 1300;
    const startedAt = Date.now();
    const tick = async () => {
      if (document.hidden) {
        state.jobPollTimer = window.setTimeout(tick, delay);
        return;
      }
      try {
        const snap = await api(
          "api/jobs/" +
            encodeURIComponent(jobId) +
            "?since=" +
            encodeURIComponent(String(state.jobCursor)),
        );
        delay = 1300;
        // Dedupe by cursor: only append lines beyond what we have (F-05).
        const nextIndex = Number(snap.next_index || 0);
        if (Array.isArray(snap.lines) && snap.lines.length) {
          const fresh =
            nextIndex > state.jobCursor
              ? snap.lines.slice(
                  Math.max(0, snap.lines.length - (nextIndex - state.jobCursor)),
                )
              : [];
          state.jobLines = state.jobLines.concat(fresh);
        }
        if (nextIndex > state.jobCursor) state.jobCursor = nextIndex;
        renderJobSnapshot(
          Object.assign({}, snap, { lines: state.jobLines }),
          false,
        );
        if (snap.status === "succeeded" || snap.status === "failed") {
          finishJob(
            Object.assign({}, snap, { lines: state.jobLines }),
            onComplete,
          );
          return;
        }
      } catch (err) {
        if (err && (err.status === 401 || err.status === 404)) {
          state.watchedJobId = "";
          state.jobRunning = false;
          if (typeof onComplete === "function") {
            onComplete({ status: "failed", summary: err.message });
          }
          return; // never poll a dead session/job forever
        }
        if (Date.now() - startedAt > 15 * 60 * 1000) {
          showToast(
            "Lost connection to the running job. Reopen it from History.",
            "err",
          );
          state.watchedJobId = "";
          if (typeof onComplete === "function") {
            onComplete({ status: "failed", summary: "Connection lost." });
          }
          return;
        }
        delay = Math.min(delay * 2, 10000); // exponential backoff, capped
      }
      state.jobPollTimer = window.setTimeout(tick, delay);
    };
    state.jobPollTimer = window.setTimeout(tick, 900);
  }

  function watchJob(initialJob, onComplete, opts) {
    const inspect = !!(opts && opts.inspect);
    const terminal =
      initialJob.status === "succeeded" || initialJob.status === "failed";
    if (
      state.jobRunning &&
      state.watchedJobId &&
      initialJob.id !== state.watchedJobId
    ) {
      showToast(
        "Another operation is still running; its console stays open so completion is not lost.",
        "err",
      );
      openTaskDrawer(false);
      return false;
    }
    stopJobWatchers();
    state.jobLines = Array.isArray(initialJob.lines)
      ? initialJob.lines.slice()
      : [];
    state.jobCursor = Number(initialJob.next_index || state.jobLines.length);
    state.watchedJobId = initialJob.id || "";
    renderJobSnapshot(initialJob, false);
    openTaskDrawer(false);

    if (terminal) {
      if (inspect) {
        // Viewing history: render only, no toast/reload side effects.
        state.watchedJobId = "";
        state.jobRunning = false;
        return true;
      }
      finishJob(initialJob, onComplete);
      return true;
    }

    if (typeof window.EventSource === "function") {
      const es = new window.EventSource(
        "./api/jobs/" + encodeURIComponent(initialJob.id) + "/stream",
      );
      state.jobStream = es;

      const handleEvent = (ev) => {
        try {
          const payload = JSON.parse(ev.data || "{}");
          if (ev.type === "state") {
            // Full snapshot replaces, never appends.
            state.jobLines = Array.isArray(payload.lines)
              ? payload.lines.slice()
              : [];
            state.jobCursor = Number(
              payload.next_index || state.jobLines.length,
            );
            renderJobSnapshot(
              Object.assign({}, payload, { lines: state.jobLines }),
              false,
            );
            if (
              payload.status === "succeeded" ||
              payload.status === "failed"
            ) {
              finishJob(
                Object.assign({}, payload, { lines: state.jobLines }),
                onComplete,
              );
            }
            return;
          }
          // update/done: append only lines beyond the cursor (F-05).
          // Server repeats the final chunk on "done"; dedupe by index.
          const nextIndex = Number(payload.next_index || 0);
          if (Array.isArray(payload.lines) && payload.lines.length) {
            const fresh =
              nextIndex > state.jobCursor
                ? payload.lines.slice(
                    Math.max(
                      0,
                      payload.lines.length - (nextIndex - state.jobCursor),
                    ),
                  )
                : [];
            state.jobLines = state.jobLines.concat(fresh);
          }
          if (nextIndex > state.jobCursor) state.jobCursor = nextIndex;
          const full = Object.assign({}, payload, { lines: state.jobLines });
          renderJobSnapshot(full, false);
          if (
            ev.type === "done" ||
            payload.status === "succeeded" ||
            payload.status === "failed"
          ) {
            finishJob(full, onComplete);
          }
        } catch (_err) {
          // ignore malformed chunk
        }
      };

      es.addEventListener("state", handleEvent);
      es.addEventListener("update", handleEvent);
      es.addEventListener("done", handleEvent);
      es.onerror = () => {
        es.close();
        if (state.jobStream === es) state.jobStream = null;
        if (state.watchedJobId === initialJob.id) {
          pollJobIncremental(initialJob.id, onComplete);
        }
      };
    } else {
      pollJobIncremental(initialJob.id, onComplete);
    }
    return true;
  }

  async function runOperation(path, body, opts) {
    const cfg = opts || {};
    const key = cfg.opKey || (cfg.method || "POST") + " " + path;
    if (state.inFlightOps.has(key)) {
      showToast("That operation is already running.", "err");
      return null;
    }
    state.inFlightOps.add(key);
    const payload = Object.assign({}, body || {}, { async: true });
    const form =
      cfg.form || (cfg.button ? cfg.button.closest("form") : null);
    const submitBtn = form ? form.querySelector('[type="submit"]') : null;
    const buttons = [cfg.button, submitBtn].filter(
      (b, i, arr) => b && arr.indexOf(b) === i,
    );
    buttons.forEach((b) => setBusy(b, true, cfg.busyText || "Running..."));
    let released = false;
    const release = (job) => {
      if (released) return;
      released = true;
      state.inFlightOps.delete(key);
      buttons.forEach((b) => setBusy(b, false));
      if (form && job && job.status === "succeeded") markFormClean(form);
    };
    try {
      const res = await api(path, {
        method: cfg.method || "POST",
        body: payload,
      });
      if (res && res.accepted && res.job) {
        // Stay disabled until the job COMPLETES, not on 202 (F-03).
        const started = watchJob(res.job, (job) => {
          release(job);
          if (typeof cfg.onComplete === "function") cfg.onComplete(job);
        });
        if (!started) release(null);
        return res;
      }
      if (res && res.ok === false) {
        const failMsg =
          res.error || res.output || cfg.failureMsg || "Operation failed.";
        release({ status: "failed" });
        if (cfg.onComplete) cfg.onComplete(res);
        showToast(String(failMsg), "err");
        loadActiveView();
        return res;
      }
      release({ status: "succeeded" });
      if (cfg.onComplete) cfg.onComplete(res);
      showToast(cfg.successMsg || "Operation completed.", "ok");
      loadActiveView();
      return res;
    } catch (err) {
      release(null);
      showToast(err.message, "err");
      return null; // toast already shown; no unhandled rejection (F-10)
    }
  }

  /* ── Navigation & Sub-tabs ── */
  function setSidebarOpen(open, returnFocus) {
    el("sidebar").classList.toggle("open", open);
    el("sidebar-overlay").classList.toggle("hidden", !open);
    document.body.classList.toggle("scroll-locked", open);
    ["sidebar-open", "mobile-more-btn"].forEach((id) => {
      const btn = el(id);
      if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
    });
    if (open) {
      const first = el("sidebar").querySelector(".nav-item.active, .nav-item");
      if (first) first.focus();
    } else if (returnFocus) {
      el("sidebar-open").focus();
    }
  }

  function closeMobileSidebar() {
    setSidebarOpen(false, false);
  }

  function writeHash() {
    if (state.suppressHash) return;
    const tab = state.activeTabs[state.currentView];
    const hash =
      "#/" + state.currentView + (tab ? "/" + tab : "");
    if (window.location.hash !== hash) {
      state.suppressHash = true;
      window.location.hash = hash;
      window.setTimeout(() => {
        state.suppressHash = false;
      }, 0);
    }
  }

  function readHash() {
    const parts = window.location.hash.replace(/^#\/?/, "").split("/");
    return { view: parts[0] || "", tab: parts[1] || "" };
  }

  function switchSubTab(groupName, targetName, focusTab) {
    const strip = document.querySelector(
      '.tab-strip[data-tab-group="' + groupName + '"]',
    );
    if (
      strip &&
      !strip.querySelector('[data-tab-target="' + targetName + '"]')
    ) {
      return;
    }
    state.activeTabs[groupName] = targetName;
    if (strip) {
      strip.querySelectorAll(".tab-btn").forEach((btn) => {
        const selected = btn.dataset.tabTarget === targetName;
        btn.classList.toggle("active", selected);
        btn.setAttribute("aria-selected", selected ? "true" : "false");
        btn.tabIndex = selected ? 0 : -1;
        if (selected && focusTab) btn.focus();
      });
    }
    document
      .querySelectorAll('[data-tab-panel^="' + groupName + ':"]')
      .forEach((panel) => {
        panel.classList.toggle(
          "hidden",
          panel.dataset.tabPanel !== groupName + ":" + targetName,
        );
      });
    if (state.currentView === groupName) writeHash();
  }

  function initTabs() {
    document.querySelectorAll(".tab-strip").forEach((strip) => {
      const group = strip.dataset.tabGroup;
      strip.setAttribute("aria-label", group + " sections");
      const tabs = Array.from(strip.querySelectorAll(".tab-btn"));
      tabs.forEach((btn) => {
        const target = btn.dataset.tabTarget;
        btn.id = "tab-" + group + "-" + target;
        btn.setAttribute("aria-controls", "panel-" + group + "-" + target);
        const panel = document.querySelector(
          '[data-tab-panel="' + group + ":" + target + '"]',
        );
        if (panel) {
          panel.id = "panel-" + group + "-" + target;
          panel.setAttribute("role", "tabpanel");
          panel.setAttribute("aria-labelledby", btn.id);
        }
      });
      strip.addEventListener("keydown", (e) => {
        const idx = tabs.indexOf(document.activeElement);
        if (idx < 0) return;
        let next = null;
        if (e.key === "ArrowRight") next = tabs[(idx + 1) % tabs.length];
        else if (e.key === "ArrowLeft")
          next = tabs[(idx - 1 + tabs.length) % tabs.length];
        else if (e.key === "Home") next = tabs[0];
        else if (e.key === "End") next = tabs[tabs.length - 1];
        if (next) {
          e.preventDefault();
          switchSubTab(group, next.dataset.tabTarget, true);
        }
      });
      switchSubTab(group, state.activeTabs[group] || tabs[0].dataset.tabTarget);
    });
  }

  function switchView(viewName) {
    if (!VIEW_META[viewName]) viewName = "overview";
    const changed = state.currentView !== viewName;
    state.currentView = viewName;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle("active", active);
      if (active) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    document.querySelectorAll(".bottom-nav-btn[data-view]").forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle("active", active);
      if (active) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    document.querySelectorAll(".view-section").forEach((sec) => {
      sec.classList.toggle("hidden", sec.id !== "view-" + viewName);
      sec.classList.remove("just-opened");
    });
    if (changed) {
      const section = el("view-" + viewName);
      if (section) {
        // Force reflow so the staggered rise replays on entry,
        // then drop the class so data refreshes never replay it.
        void section.offsetWidth;
        section.classList.add("just-opened");
        window.setTimeout(() => section.classList.remove("just-opened"), 800);
      }
      const scroller = document.querySelector(".main-column");
      if (scroller) scroller.scrollTop = 0;
    }
    const meta = VIEW_META[viewName] || ["Dashboard", ""];
    el("view-title").textContent = meta[0];
    el("view-subtitle").textContent = meta[1];
    document.title = meta[0] + " · 3xui-deploy";
    closeMobileSidebar();
    writeHash();
    loadActiveView();
  }

  function setLoggedOut() {
    stopJobWatchers();
    state.watchedJobId = "";
    state.jobRunning = false;
    state.authenticated = false;
    state.csrfToken = "";
    state.username = "";
    el("app-shell").classList.add("hidden");
    el("login-view").classList.remove("hidden");
  }

  function setLoggedIn(authData) {
    state.authenticated = true;
    state.username = authData.username || "admin";
    state.csrfToken = authData.csrf_token || "";
    el("sidebar-username").textContent = state.username;
    const avatar = el("operator-avatar");
    if (avatar && state.username) avatar.textContent = state.username.charAt(0);
    el("topbar-domain").textContent = state.domain || window.location.hostname;
    el("profile-name").textContent = state.username;
    const pAvatar = el("profile-avatar");
    if (pAvatar && state.username) pAvatar.textContent = state.username.charAt(0);
    el("profile-menu-domain").textContent =
      state.domain || window.location.hostname;
    el("profile-menu-version").textContent = state.version
      ? "3xui-deploy v" + state.version
      : "3xui-deploy";
    el("login-view").classList.add("hidden");
    el("app-shell").classList.remove("hidden");
    switchView(state.currentView || "overview");
  }

  /* ── View 1: Overview / Dashboard ── */
  async function loadOverview() {
    const [data, jobsData] = await Promise.all([
      api("api/overview"),
      api("api/jobs?limit=6").catch(() => ({ jobs: [] })),
    ]);

    const summary = data.summary || {};
    const m = data.metrics || {};
    const hPill = el("hero-health-pill");
    const hs =
      summary.health_status || (data.deployed ? "healthy" : "not_deployed");
    hPill.textContent =
      hs === "healthy"
        ? "Healthy"
        : hs === "attention"
          ? "Attention Needed"
          : hs === "degraded"
            ? "Degraded"
            : "Not Deployed";
    hPill.className =
      "pill " +
      (hs === "healthy"
        ? "pill-ok"
        : hs === "attention"
          ? "pill-warn"
          : hs === "degraded"
            ? "pill-err"
            : "pill-neutral");

    el("hero-version-pill").textContent = "3x-ui " + (data.xui_tag || "--");
    el("hero-db-pill").textContent =
      "DB: " + (summary.db_backend || "unknown").toUpperCase();
    el("hero-host-meta").textContent =
      (m.os_name || "Linux") +
      (m.kernel ? " (" + m.kernel + ")" : "") +
      " · Uptime: " +
      (m.uptime || "-") +
      " · Dir: " +
      (data.install_dir || "-");

    const banner = el("attention-banner");
    const alerts = [];
    if (hs === "degraded" || hs === "attention")
      alerts.push("Health status: " + hs.replace("_", " ") + ".");
    if (summary.certs_expired)
      alerts.push(summary.certs_expired + " certificate(s) expired.");
    if (summary.certs_expiring)
      alerts.push(summary.certs_expiring + " certificate(s) expiring soon.");
    setAlerts(alerts, hs === "degraded" || summary.certs_expired ? "err" : "warn");
    if (alerts.length) {
      banner.textContent = alerts.join(" ");
      banner.className =
        "alert " + (hs === "degraded" || summary.certs_expired ? "alert-error" : "alert-warn");
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }

    const kpiBox = el("overview-kpis");
    clearNode(kpiBox);
    const bbrOn = String(m.tcp_cc || "").toLowerCase().indexOf("bbr") !== -1;
    const kpiDefs = [
      {
        label: "Load Average",
        icon: "load",
        value: m.load_avg || "unavailable",
        sub: (m.cpu_cores || 1) + " CPU cores · " + (m.arch || "host"),
        pct: Math.min(
          100,
          Math.round(((m.load_1m || 0) / (m.cpu_cores || 1)) * 100),
        ),
      },
      {
        label: "Memory & Swap",
        icon: "memory",
        value: m.memory || "unavailable",
        sub:
          (m.mem_percent || 0) +
          "% RAM" +
          (m.swap_total_mb
            ? " · Swap " +
              m.swap_used_mb +
              "/" +
              m.swap_total_mb +
              " MiB (" +
              (m.swap_percent || 0) +
              "%)"
            : " · Swap none"),
        pct: m.mem_percent || 0,
      },
      {
        label: "Disk Usage (/)",
        icon: "disk",
        value: m.disk_root || "unavailable",
        sub:
          "Backups: " +
          (summary.backup_count || 0) +
          (summary.backup_cron_enabled ? " · Cron ON" : ""),
        pct: m.disk_percent || 0,
      },
      {
        label: "TCP Congestion & TLS",
        icon: "network",
        value: (m.tcp_cc || "unknown") + " / " + (m.qdisc || "unknown"),
        sub:
          "BBR " +
          (bbrOn ? "active" : "inactive") +
          " · " +
          (summary.certs_total || 0) +
          " cert(s) · " +
          (summary.certs_expiring || 0) +
          " expiring · " +
          (summary.certs_expired || 0) +
          " expired",
        pct: null,
      },
    ];

    kpiDefs.forEach((item) => {
      const card = document.createElement("div");
      card.className = "kpi-card";
      const top = document.createElement("div");
      top.className = "kpi-top";
      const l = document.createElement("div");
      l.className = "kpi-label";
      l.textContent = item.label;
      const iconWrap = document.createElement("span");
      iconWrap.className = "kpi-icon";
      iconWrap.appendChild(makeIcon(ICON_PATHS[item.icon] || ICON_PATHS.load));
      top.appendChild(l);
      top.appendChild(iconWrap);
      const v = document.createElement("div");
      v.className = "kpi-value";
      v.textContent = item.value;
      const s = document.createElement("div");
      s.className = "kpi-sub";
      s.textContent = item.sub;
      card.appendChild(top);
      card.appendChild(v);
      if (item.pct !== null) {
        const tone = item.pct >= 88 ? "err" : item.pct >= 72 ? "warn" : "ok";
        card.appendChild(makeMeter(item.pct, tone));
      }
      card.appendChild(s);
      kpiBox.appendChild(card);
    });

    const containers = data.containers || [];
    el("overview-container-count").textContent =
      (summary.running_containers || 0) + "/" + containers.length + " running";
    const contBox = el("overview-containers");
    clearNode(contBox);
    if (containers.length === 0) {
      contBox.appendChild(
        makeEmptyState(
          "No containers running",
          "Deploy the stack from Deploy & Updates to see 3xui_* services here.",
        ),
      );
    } else {
      containers.forEach((c) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const main = document.createElement("div");
        main.className = "list-item-main";
        const tRow = document.createElement("div");
        tRow.className = "list-item-title-row";
        const title = document.createElement("strong");
        title.textContent = c.name;
        tRow.appendChild(title);
        tRow.appendChild(
          makePill(c.state, c.state === "running" ? "ok" : "err"),
        );
        const meta = document.createElement("div");
        meta.className = "list-item-meta";
        const statsStr = c.cpu_perc
          ? " · CPU " + c.cpu_perc + " · MEM " + c.mem_usage
          : "";
        meta.textContent = c.image + " · " + c.status + statsStr;
        main.appendChild(tRow);
        main.appendChild(meta);
        row.appendChild(main);
        contBox.appendChild(row);
      });
    }

    renderKvList(
      el("overview-endpoints"),
      [
        ["Management URL", (data.proxy || {}).webpanel_url || "-"],
        ["Decoy Website", (data.proxy || {}).decoy_url || "-"],
        ["Subscription URL", (data.proxy || {}).sub_url || "disabled"],
        [
          "Probe Protection",
          (data.probe || {}).redirect_enabled
            ? data.probe.active_state + " -> " + data.probe.target
            : "disabled (decoy active)",
        ],
        [
          "WebPanel Bind",
          "127.0.0.1:" + ((data.webpanel || {}).port || "-") + " (" + ((data.webpanel || {}).path || "-") + ")",
        ],
      ],
      ["Management URL", "Decoy Website", "Subscription URL"],
    );

    const certBox = el("overview-certs");
    clearNode(certBox);
    if (!data.certs || data.certs.length === 0) {
      certBox.appendChild(
        makeEmptyState(
          "No certificates yet",
          "Issue a Let's Encrypt or self-signed certificate to secure the panel.",
        ),
      );
    } else {
      data.certs.forEach((cert) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const left = document.createElement("div");
        left.className = "list-item-main";
        const title = document.createElement("strong");
        title.textContent = cert.domain;
        const meta = document.createElement("div");
        meta.className = "list-item-meta";
        meta.textContent =
          (cert.source || "cert") +
          " · expires " +
          cert.expires +
          (cert.days_remaining !== null && cert.days_remaining !== undefined
            ? " (" + cert.days_remaining + "d)"
            : "");
        left.appendChild(title);
        left.appendChild(meta);
        row.appendChild(left);
        const tone =
          cert.status === "ok" || cert.status === "valid"
            ? "ok"
            : cert.status === "expired"
              ? "err"
              : "warn";
        row.appendChild(makePill(cert.status, tone));
        certBox.appendChild(row);
      });
    }

    const recentBox = el("overview-recent-ops");
    clearNode(recentBox);
    const jobs = jobsData.jobs || [];
    // Keep the alerts bell fed from the same live overview payload.
    setAlerts(alerts, hs === "degraded" || summary.certs_expired ? "err" : "warn");
    if (jobs.length === 0) {
      recentBox.appendChild(
        makeEmptyState(
          "No operations yet",
          "Actions you run from this panel will appear here with their outcome.",
        ),
      );
    } else {
      jobs.forEach((j) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const main = document.createElement("div");
        main.className = "list-item-main";
        const t = document.createElement("strong");
        t.textContent = j.title;
        const mEl = document.createElement("div");
        mEl.className = "list-item-meta";
        mEl.textContent =
          (j.started_at || "") + " · " + (j.summary || j.stage || "");
        main.appendChild(t);
        main.appendChild(mEl);
        row.appendChild(main);

        const right = document.createElement("div");
        right.className = "btn-row";
        const tone =
          j.status === "succeeded"
            ? "ok"
            : j.status === "failed"
              ? "err"
              : "info";
        right.appendChild(makePill(j.status, tone));
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-ghost btn-sm";
        btn.textContent = "Inspect";
        btn.addEventListener("click", async () => {
          try {
            const full = await api("api/jobs/" + encodeURIComponent(j.id));
            watchJob(full, null, { inspect: true });
          } catch (err) {
            showToast(err.message, "err");
          }
        });
        right.appendChild(btn);
        row.appendChild(right);
        recentBox.appendChild(row);
      });
    }
  }

  /* ── View 2: SSL Certificates ── */
  async function loadCerts() {
    const data = await api("api/certs");
    const statusPills = el("certs-status-pills");
    clearNode(statusPills);
    statusPills.appendChild(
      makePill(
        data.certbot_installed ? "Certbot Ready" : "Certbot Auto-Install",
        data.certbot_installed ? "ok" : "neutral",
      ),
    );
    statusPills.appendChild(
      makePill(
        data.proxy_enabled
          ? "Proxy: " + (data.panel_domain || "active")
          : "Proxy Disabled",
        data.proxy_enabled ? "info" : "neutral",
      ),
    );
    if (data.sub_domain) {
      statusPills.appendChild(makePill("Sub: " + data.sub_domain, "neutral"));
    }

    if (
      data.panel_domain &&
      !el("cert-issue-domain").value &&
      !isFormDirty("cert-issue-form")
    ) {
      el("cert-issue-domain").value = data.panel_domain;
    }

    const certs = data.certs || [];
    el("certs-count-pill").textContent = String(certs.length);
    const listBox = el("certs-list");
    clearNode(listBox);

    if (certs.length === 0) {
      listBox.appendChild(makeEmptyState("No certificates found in cert/ or Caddy ACME store yet.", ""));
      return;
    }

    certs.forEach((c) => {
      const card = document.createElement("div");
      card.className = "cert-card";

      const top = document.createElement("div");
      top.className = "cert-card-top";
      const titleWrap = document.createElement("div");
      const title = document.createElement("div");
      title.className = "cert-card-title";
      title.textContent = c.domain;
      const issuer = document.createElement("div");
      issuer.className = "list-item-meta";
      issuer.textContent = "Issuer: " + (c.issuer || "unknown");
      titleWrap.appendChild(title);
      titleWrap.appendChild(issuer);
      top.appendChild(titleWrap);

      const badges = document.createElement("div");
      badges.className = "btn-row";
      const tone =
        c.status === "valid"
          ? "ok"
          : c.status === "expired"
            ? "err"
            : c.status === "expiring_soon"
              ? "warn"
              : "neutral";
      const daysLbl =
        c.days_remaining !== null && c.days_remaining !== undefined
          ? " (" + c.days_remaining + "d)"
          : "";
      badges.appendChild(makePill(c.status + daysLbl, tone));
      badges.appendChild(makePill(c.source || "cert", "neutral"));
      top.appendChild(badges);
      card.appendChild(top);

      if (
        c.days_remaining !== null &&
        c.days_remaining !== undefined &&
        c.days_remaining <= 90
      ) {
        const pct = Math.max(
          0,
          Math.min(100, Math.round((c.days_remaining / 90) * 100)),
        );
        card.appendChild(makeMeter(pct, tone === "neutral" ? "accent" : tone));
      }

      const meta = document.createElement("div");
      meta.className = "list-item-meta";
      meta.textContent =
        "Expires: " +
        c.not_after +
        " · SANs: " +
        (c.domains || [c.domain]).join(", ") +
        (c.in_use_by && c.in_use_by.length
          ? " · Used by: " + c.in_use_by.join(", ")
          : "");
      card.appendChild(meta);

      const actions = document.createElement("div");
      actions.className = "btn-row";
      if (c.renewable) {
        const renewBtn = document.createElement("button");
        renewBtn.type = "button";
        renewBtn.className = "btn btn-ghost btn-sm";
        renewBtn.textContent = "Renew";
        renewBtn.addEventListener("click", async () => {
          const ok = await askConfirm({
            title: "Renew Certificate",
            message: "Renew Let's Encrypt certificate for " + c.domain + "?",
            bullets: [
              "Briefly stops containers so Certbot binds port 80.",
              "Reloads Caddy automatically on completion.",
            ],
            confirmLabel: "Renew Now",
          });
          if (!ok) return;
          runOperation(
            "api/certs/renew",
            { domain: c.domain },
            { button: renewBtn },
          );
        });
        actions.appendChild(renewBtn);
      }

      if (c.applicable_to_caddy) {
        const applyBtn = document.createElement("button");
        applyBtn.type = "button";
        applyBtn.className = "btn btn-ghost btn-sm";
        applyBtn.textContent = "Apply to Caddy";
        applyBtn.addEventListener("click", async () => {
          const ok = await askConfirm({
            title: "Apply Certificate to Caddy",
            message:
              "Point Caddy at the certificate for " + c.domain + "?",
            bullets: [
              "Caddy reloads and serves this certificate for matching domains.",
              "If the certificate does not match, HTTPS for that domain can break.",
            ],
            confirmLabel: "Apply to Caddy",
          });
          if (!ok) return;
          runOperation(
            "api/certs/apply",
            { domain: c.domain, target: "caddy" },
            { button: applyBtn },
          );
        });
        actions.appendChild(applyBtn);
      } else if (!data.proxy_enabled && c.source !== "caddy_acme") {
        const applyPanelBtn = document.createElement("button");
        applyPanelBtn.type = "button";
        applyPanelBtn.className = "btn btn-ghost btn-sm";
        applyPanelBtn.textContent = "Apply to 3X-UI Panel";
        applyPanelBtn.addEventListener("click", async () => {
          const ok = await askConfirm({
            title: "Apply Certificate to 3X-UI Panel",
            message:
              "Point the 3X-UI panel directly at the certificate for " +
              c.domain +
              "?",
            bullets: [
              "3X-UI restarts and serves HTTPS with this certificate.",
              "Only do this when Caddy is not fronting the panel.",
            ],
            confirmLabel: "Apply to Panel",
          });
          if (!ok) return;
          runOperation(
            "api/certs/apply",
            { domain: c.domain, target: "panel" },
            { button: applyPanelBtn },
          );
        });
        actions.appendChild(applyPanelBtn);
      }

      if (c.revocable) {
        const revokeBtn = document.createElement("button");
        revokeBtn.type = "button";
        revokeBtn.className = "btn btn-danger-outline btn-sm";
        revokeBtn.textContent = "Revoke & Delete";
        revokeBtn.addEventListener("click", async () => {
          const ok = await askConfirm({
            title: "Revoke & Delete Certificate",
            tone: "danger",
            message:
              "This permanently revokes any matching Let's Encrypt certificate and deletes " +
              c.domain +
              " from cert/.",
            bullets: [
              "If Caddy currently references this file, Caddy will safely fall back to ACME.",
              "Any 3X-UI direct webCertFile reference will be cleared.",
            ],
            requirePhrase: c.domain,
            confirmLabel: "Revoke & Delete",
          });
          if (!ok) return;
          runOperation(
            "api/certs/revoke",
            { domain: c.domain, reason: "unspecified" },
            { button: revokeBtn },
          );
        });
        actions.appendChild(revokeBtn);
      }

      if (actions.children.length > 0) {
        card.appendChild(actions);
      }
      listBox.appendChild(card);
    });
  }

  /* ── View 3: Domains & Network ── */
  function updateProxySubFieldsVisibility() {
    const mode = el("px-sub-mode").value;
    el("px-sub-fields").classList.toggle("hidden", mode === "none");
    el("px-sub-domain-wrap").classList.toggle("hidden", mode !== "dedicated");
  }

  async function loadNetwork() {
    const [net, fw] = await Promise.all([
      api("api/network"),
      api("api/network/firewall").catch(() => ({
        backend: "none",
        output: "",
      })),
    ]);

    const px = net.proxy || {};
    const panel = net.panel || {};
    const sub = net.subscription || {};
    const nw = net.network || {};

    const pxBadge = el("net-proxy-badge");
    pxBadge.textContent = px.enabled
      ? "Active (" + px.domain + ")"
      : "Disabled";
    pxBadge.className = "pill " + (px.enabled ? "pill-ok" : "pill-neutral");

    applyToForm("proxy-config-form", () => {
      el("px-domain").value = px.domain || "";
      el("px-port").value = px.port || "443";
      el("px-email").value = px.email || "";
      el("px-sub-mode").value = px.sub_mode || "none";
      el("px-sub-domain").value = px.sub_domain || sub.domain || "";
      el("px-sub-port").value = px.sub_port || sub.port || "2096";
      el("px-sub-path").value = px.sub_path || sub.path || "/sub/";
      el("px-sub-json-path").value =
        px.sub_json_path || sub.json_path || "/json/";
    });
    updateProxySubFieldsVisibility();

    renderKvList(
      el("net-topology-kv"),
      [
        ["Public IPv4", nw.public_ipv4 || "unavailable"],
        [
          "Panel Port / Path",
          (panel.port || "-") + " · " + (panel.path || "/"),
        ],
        ["Panel Listen IP", panel.listen_ip || "0.0.0.0 (all interfaces)"],
        ["Panel webDomain", panel.web_domain || "(unset)"],
        [
          "2FA / Session Age",
          (panel.two_factor ? "ON" : "OFF") +
            " · " +
            (panel.session_max_age
              ? panel.session_max_age + "m"
              : "default"),
        ],
        ["Subscription URI", sub.uri || "(none)"],
        ["Sub JSON URI", sub.json_uri || "(none)"],
      ],
      ["Subscription URI", "Sub JSON URI"],
    );

    applyToForm("panel-settings-form", () => {
      el("ps-port").value = panel.port || "2053";
      el("ps-session-age").value = panel.session_max_age || "60";
      el("ps-listen-ip").value = panel.listen_ip || "";
      el("ps-webpath").value = panel.path || "/";
      el("ps-webdomain").value = panel.web_domain || "";
    });
    applyToForm("panel-creds-form", () => {
      el("pc-user").value = panel.user || "admin";
    });
    // Warn clearly when default credentials or missing 2FA are detected.
    const defaultCredsBox = el("panel-default-creds-alert");
    if (defaultCredsBox) {
      if (panel.has_default_creds) {
        defaultCredsBox.textContent =
          "Default admin / admin credentials are still active on the 3X-UI panel. Reset them now.";
        defaultCredsBox.className = "alert alert-error";
        defaultCredsBox.classList.remove("hidden");
      } else {
        defaultCredsBox.classList.add("hidden");
      }
    }

    const subPill = el("sub-status-pill");
    subPill.textContent = sub.enable ? "Enabled" : "Disabled";
    subPill.className = "pill " + (sub.enable ? "pill-ok" : "pill-neutral");
    applyToForm("sub-settings-form", () => {
      el("sub-enable").checked = !!sub.enable;
      el("sub-mode").value = px.enabled
        ? px.sub_mode === "same"
          ? "same"
          : "dedicated"
        : "direct";
      el("sub-domain").value = sub.domain || "";
      el("sub-listen").value = sub.listen_ip || "";
      el("sub-port").value = sub.port || "2096";
      el("sub-path").value = sub.path || "/sub/";
      el("sub-json-path").value = sub.json_path || "/json/";
      el("sub-json-enable").checked = !!sub.json_enable;
      el("sub-encrypt").checked = !!sub.encrypt;
    });

    if (px.domain && !el("dns-check-domain").value) {
      el("dns-check-domain").value = px.domain;
    }
    const resBox = el("net-resolvers-list");
    clearNode(resBox);
    (nw.nameservers || []).forEach((ns) =>
      resBox.appendChild(makePill(ns, "neutral")),
    );
    if (!(nw.nameservers || []).length) {
      resBox.appendChild(makePill("unavailable", "neutral"));
    }
    const bbrPill = el("bbr-state-pill");
    if (bbrPill) {
      const bbrActive =
        String(nw.tcp_cc || "").toLowerCase().indexOf("bbr") !== -1;
      bbrPill.textContent = bbrActive ? "BBR Active" : "BBR Inactive";
      bbrPill.className = "pill " + (bbrActive ? "pill-ok" : "pill-warn");
    }
    el("net-interfaces-box").textContent =
      (nw.interfaces || []).join("\n") || "No host interface info available.";

    el("bbr-status-meta").textContent =
      "Congestion: " +
      (nw.tcp_cc || "unknown") +
      " · qdisc: " +
      (nw.qdisc || "unknown");

    el("fw-backend-pill").textContent = "Backend: " + (fw.backend || "none");
    el("firewall-output").textContent = fw.output || "No firewall output.";
  }

  /* ── View 4: Decoy & Probe ── */
  async function loadProbeAndDecoy() {
    const [probeRes, decoyRes] = await Promise.allSettled([
      api("api/probe"),
      api("api/decoy"),
    ]);
    if (probeRes.status === "rejected" && decoyRes.status === "rejected") {
      throw probeRes.reason;
    }
    if (probeRes.status === "fulfilled") {
      const bundle = probeRes.value || {};
      const cfg = bundle.config || {};
      const st = bundle.state || {};
      applyToForm("probe-form", () => {
        el("probe-enabled").checked = !!cfg.PROBE_REDIRECT_ENABLED;
        el("probe-target").value =
          cfg.PROBE_REDIRECT_TARGET || "https://www.cloudflare.com";
        el("probe-status").value = cfg.PROBE_REDIRECT_STATUS || "302";
        el("probe-interval").value = cfg.PROBE_CHECK_INTERVAL || 60;
        el("probe-fallback-mode").value = cfg.PROBE_FALLBACK_MODE || "decoy";
        el("probe-fallback-url").value = cfg.PROBE_FALLBACK_URL || "";
        el("rule-scanners").checked = !!cfg.PROBE_DETECT_SCANNERS;
        el("rule-cli").checked = !!cfg.PROBE_DETECT_CLI;
        el("rule-empty-ua").checked = !!cfg.PROBE_DETECT_EMPTY_UA;
        el("rule-methods").checked = !!cfg.PROBE_DETECT_BAD_METHODS;
        el("rule-paths").checked = !!cfg.PROBE_DETECT_PATHS;
        el("rule-crawlers").checked = !!cfg.PROBE_DETECT_CRAWLERS;
        el("probe-custom-ua").value = cfg.PROBE_CUSTOM_UA || "";
        el("probe-custom-paths").value = cfg.PROBE_CUSTOM_PATHS || "";
        el("probe-block-cidrs").value = cfg.PROBE_BLOCK_CIDRS || "";
        el("probe-allow-cidrs").value = cfg.PROBE_ALLOW_CIDRS || "";
      });
      const badge = el("probe-state-badge");
      const active = st.active_state || "primary";
      badge.textContent = active;
      badge.title = active;
      badge.className =
        "pill " +
        (active === "primary"
          ? "pill-ok"
          : active === "disabled"
            ? "pill-neutral"
            : "pill-warn");
      const banner = el("probe-health-banner");
      if (cfg.PROBE_REDIRECT_ENABLED && st.reason) {
        banner.textContent =
          "Active state: " +
          active +
          " · " +
          st.reason +
          (st.last_checked ? " (checked " + st.last_checked + ")" : "");
        banner.className =
          "alert " + (st.primary_ok ? "alert-ok" : "alert-warn");
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
      }
      const protBox = el("probe-protected-paths");
      clearNode(protBox);
      (bundle.protected_paths || []).forEach((path) => {
        protBox.appendChild(makePill(path, "ok"));
      });
    } else {
      showToast("Probe settings failed to load: " + probeRes.reason.message, "err");
    }
    if (decoyRes.status === "fulfilled") {
      const decoy = decoyRes.value || {};
      state.decoyCustomActive = !!decoy.custom_html_active;
      applyToForm("decoy-form", () => {
        el("decoy-theme").value = decoy.theme || "cloud";
        el("decoy-name").value = decoy.site_name || "";
        el("decoy-tagline").value = decoy.tagline || "";
        el("decoy-email").value = decoy.contact_email || "";
        // Populate existing custom HTML when the API returns it (F-04b);
        // otherwise leave the box blank and guard on submit.
        const existing =
          decoy.custom_html || decoy.custom_html_content || "";
        if (existing) el("decoy-custom-html").value = existing;
      });
      const customPill = el("decoy-custom-pill");
      customPill.textContent = decoy.custom_html_active
        ? "Custom HTML"
        : "Multi-Page Static";
      customPill.title = customPill.textContent;
      customPill.className =
        "pill " + (decoy.custom_html_active ? "pill-warn" : "pill-ok");
      el("decoy-custom-note").textContent = decoy.custom_html_active
        ? "Custom HTML is currently active. Applying with a blank box will ask before replacing it with the template."
        : "";
    } else {
      showToast("Decoy settings failed to load: " + decoyRes.reason.message, "err");
    }
  }

  /* ── View 5: Inbounds & Audit ── */
  async function loadInbounds() {
    const res = await api("api/inbounds");
    el("inbounds-output").textContent = res.output || "No inbound output.";
    const box = el("inbounds-list");
    clearNode(box);
    const rows = res.rows || [];
    if (rows.length === 0) {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent =
        res.output && res.output.trim()
          ? "See raw report below for inbound details."
          : "No inbounds configured.";
      box.appendChild(p);
      return;
    }

    rows.forEach((r) => {
      const card = document.createElement("div");
      card.className = "inbound-card";
      const top = document.createElement("div");
      top.className = "inbound-top";
      const title = document.createElement("strong");
      title.textContent =
        "#" +
        r.id +
        " · " +
        String(r.protocol || "unknown").toUpperCase() +
        (r.remark ? " (" + r.remark + ")" : "");
      const badges = document.createElement("div");
      badges.className = "btn-row";
      badges.appendChild(
        makePill(r.enabled ? "ON" : "OFF", r.enabled ? "ok" : "neutral"),
      );
      const liveTone = String(r.live || "").includes("LISTEN")
        ? "ok"
        : r.live === "DOWN"
          ? "err"
          : "warn";
      badges.appendChild(makePill(r.live || "unknown", liveTone));
      top.appendChild(title);
      top.appendChild(badges);

      const meta = document.createElement("div");
      meta.className = "inbound-meta";
      meta.textContent =
        "Bind: " +
        (r.listen || "-") +
        ":" +
        (r.port || "-") +
        " · Transport: " +
        (r.net_sec || "-") +
        " · FW: " +
        (r.fw_proto || "-") +
        " · Route: " +
        (r.route || "-");
      card.appendChild(top);
      card.appendChild(meta);
      box.appendChild(card);
    });
  }

  async function runAudit() {
    const btn = el("run-audit-btn");
    setBusy(btn, true, "Auditing...");
    try {
      const res = await api("api/audit", { method: "POST", body: {} });
      const countsBox = el("audit-counts");
      clearNode(countsBox);
      const counts = res.counts || {};
      countsBox.appendChild(makePill("PASS: " + (counts.pass || 0), "ok"));
      countsBox.appendChild(makePill("WARN: " + (counts.warn || 0), "warn"));
      countsBox.appendChild(
        makePill(
          "FAIL: " + (counts.fail || 0),
          counts.fail > 0 ? "err" : "neutral",
        ),
      );

      const listBox = el("audit-items");
      clearNode(listBox);
      if (!(res.items || []).length) {
        const p = document.createElement("p");
        p.className = "muted";
        p.textContent = "Audit returned no items.";
        listBox.appendChild(p);
      }
      (res.items || []).forEach((it) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const txt = document.createElement("span");
        txt.textContent = it.message;
        const tone =
          it.level === "PASS" ? "ok" : it.level === "WARN" ? "warn" : "err";
        row.appendChild(txt);
        row.appendChild(makePill(it.level, tone));
        listBox.appendChild(row);
      });
    } finally {
      setBusy(btn, false);
    }
  }

  /* ── View 6: Deploy & Updates ── */
  async function loadCompatAndDeploy() {
    const [ovRes, dataRes] = await Promise.allSettled([
      api("api/overview"),
      api("api/compat"),
    ]);
    if (ovRes.status === "rejected" && dataRes.status === "rejected") {
      throw ovRes.reason;
    }
    const ov = ovRes.status === "fulfilled" ? ovRes.value : {};
    const data = dataRes.status === "fulfilled" ? dataRes.value : {};
    const dp = el("deploy-state-pill");
    dp.textContent = ov.deployed
      ? "Deployed (" + ov.xui_tag + ")"
      : "Not Deployed";
    dp.className = "pill " + (ov.deployed ? "pill-ok" : "pill-warn");

    const verInfo = ov.version || {};
    const deployVer = verInfo.deploy || state.version || "--";
    const vp = el("deploy-ver-pill");
    vp.textContent = "v" + deployVer;
    vp.className =
      "pill mono-num " +
      (verInfo.in_sync === false ? "pill-warn" : "pill-neutral");

    const p = data.parsed || {};
    renderKvList(el("compat-summary"), [
      ["Detected Version", p.detected_version || "unknown"],
      ["Classification", p.classification || "unknown"],
      ["Panel Binary", p.binary || "unknown"],
      [
        "DB Path / Schema",
        (p.db_path || "-") + " (" + (p.schema || "unknown") + ")",
      ],
      ["Bin Folder", p.bin_dir || "-"],
    ]);
    el("compat-output").textContent = data.output || "";
  }

  /* ── View 7: Backups, Logs & History ── */
  function logsPath() {
    return (
      "api/logs?source=" +
      encodeURIComponent(el("log-source").value) +
      "&level=" +
      encodeURIComponent(el("log-level").value) +
      "&query=" +
      encodeURIComponent(el("log-query").value.trim()) +
      "&lines=200"
    );
  }

  async function loadLogsOnly() {
    const lData = await api(logsPath());
    el("logs-output").textContent =
      lData.lines && lData.lines.length
        ? lData.lines.join("\n")
        : lData.note || lData.error || "(empty)";
  }

  async function loadOperations() {
    const [bRes, lRes, jRes] = await Promise.allSettled([
      api("api/backups"),
      api(logsPath()),
      api("api/jobs?limit=50"),
    ]);
    if (
      bRes.status === "rejected" &&
      lRes.status === "rejected" &&
      jRes.status === "rejected"
    ) {
      throw bRes.reason;
    }
    const bData = bRes.status === "fulfilled" ? bRes.value : { backups: [] };
    const lData = lRes.status === "fulfilled" ? lRes.value : {};
    const jData = jRes.status === "fulfilled" ? jRes.value : { jobs: [] };
    if (bRes.status === "rejected")
      showToast("Backups failed to load: " + bRes.reason.message, "err");
    if (jRes.status === "rejected")
      showToast("History failed to load: " + jRes.reason.message, "err");

    const box = el("backups-list");
    clearNode(box);
    if (!bData.backups || bData.backups.length === 0) {
      box.appendChild(makeEmptyState("No backup archives found.", ""));
    } else {
      bData.backups.forEach((b) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const left = document.createElement("div");
        left.className = "list-item-main";
        const title = document.createElement("strong");
        title.textContent = b.name;
        const meta = document.createElement("div");
        meta.className = "list-item-meta";
        meta.textContent =
          Math.round(b.size_bytes / 1024) + " KiB · " + b.modified_at;
        left.appendChild(title);
        left.appendChild(meta);
        row.appendChild(left);

        const restoreBtn = document.createElement("button");
        restoreBtn.type = "button";
        restoreBtn.className = "btn btn-danger-outline btn-sm";
        restoreBtn.textContent = "Restore";
        restoreBtn.addEventListener("click", async () => {
          const ok = await askConfirm({
            title: "Restore Backup Archive",
            tone: "danger",
            message:
              "Restore " + b.name + " into the active installation directory?",
            bullets: [
              "Creates a pre_restore safety archive automatically first.",
              "Replaces active database, certificates, Caddy config, and compose.yaml.",
            ],
            requirePhrase: "RESTORE",
            confirmLabel: "Restore Archive",
          });
          if (!ok) return;
          runOperation(
            "api/backups/restore",
            { name: b.name },
            { button: restoreBtn },
          );
        });
        row.appendChild(restoreBtn);
        box.appendChild(row);
      });
    }

    const cron = bData.cron || {};
    const cPill = el("backup-cron-pill");
    cPill.textContent = cron.enabled
      ? "Daily @ " + String(cron.hour || 0).padStart(2, "0") + ":00 UTC"
      : "Disabled";
    cPill.className = "pill " + (cron.enabled ? "pill-ok" : "pill-neutral");
    applyToForm("backup-cron-form", () => {
      el("cron-enabled").checked = !!cron.enabled;
      el("cron-hour").value = cron.hour !== undefined ? cron.hour : 3;
      el("cron-keep").value = cron.keep !== undefined ? cron.keep : 7;
    });

    el("logs-output").textContent =
      lRes.status === "rejected"
        ? "Logs failed to load: " + lRes.reason.message
        : lData.lines && lData.lines.length
          ? lData.lines.join("\n")
          : lData.note || lData.error || "(empty)";

    const histBox = el("history-list");
    clearNode(histBox);
    const jobs = jData.jobs || [];
    if (jobs.length === 0) {
      histBox.appendChild(makeEmptyState("No recorded operations yet.", ""));
    } else {
      jobs.forEach((j) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const main = document.createElement("div");
        main.className = "list-item-main";
        const t = document.createElement("strong");
        t.textContent = j.title;
        const meta = document.createElement("div");
        meta.className = "list-item-meta";
        meta.textContent =
          (j.started_at || "") +
          " · Actor: " +
          (j.actor || "admin") +
          (j.duration_ms
            ? " · " + (j.duration_ms / 1000).toFixed(1) + "s"
            : "") +
          (j.summary ? " · " + j.summary : "");
        main.appendChild(t);
        main.appendChild(meta);
        row.appendChild(main);

        const right = document.createElement("div");
        right.className = "btn-row";
        const tone =
          j.status === "succeeded"
            ? "ok"
            : j.status === "failed"
              ? "err"
              : "info";
        right.appendChild(makePill(j.status, tone));
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-ghost btn-sm";
        btn.textContent = "Output";
        btn.addEventListener("click", async () => {
          try {
            const full = await api("api/jobs/" + encodeURIComponent(j.id));
            watchJob(full, null, { inspect: true });
          } catch (err) {
            showToast(err.message, "err");
          }
        });
        right.appendChild(btn);
        row.appendChild(right);
        histBox.appendChild(row);
      });
    }
  }

  /* ── View 8: Settings & Access ── */
  async function loadSettingsAndSessions() {
    const [ovRes, sessRes] = await Promise.allSettled([
      api("api/overview"),
      api("api/auth/sessions"),
    ]);
    if (ovRes.status === "rejected" && sessRes.status === "rejected") {
      throw ovRes.reason;
    }
    const ov = ovRes.status === "fulfilled" ? ovRes.value : {};
    const sessData = sessRes.status === "fulfilled" ? sessRes.value : {};
    const wp = ov.webpanel || {};
    const proxy = ov.proxy || {};
    applyToForm("webpanel-settings-form", () => {
      el("wp-idle-input").value = wp.idle_minutes || "30";
    });
    const vInfo = ov.version || {};
    renderKvList(el("settings-summary"), [
      ["3xui-deploy Version", "v" + (vInfo.deploy || state.version || "--")],
      ["WebPanel Version", "v" + (vInfo.webpanel || state.version || "--")],
      ["Exclusive Path", wp.path || "-"],
      ["Allowed Domain", proxy.domain || state.domain || "-"],
      ["Loopback Bind", "127.0.0.1:" + (wp.port || "-")],
      ["Idle Timeout", (wp.idle_minutes || "-") + " minutes"],
    ]);

    const box = el("sessions-list");
    clearNode(box);
    if (sessRes.status === "rejected") {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "Sessions failed to load: " + sessRes.reason.message;
      box.appendChild(p);
      return;
    }
    if (!(sessData.sessions || []).length) {
      box.appendChild(makeEmptyState("No active sessions.", ""));
    }
    (sessData.sessions || []).forEach((sess) => {
      const row = document.createElement("div");
      row.className = "list-item";
      const left = document.createElement("div");
      left.className = "list-item-main";
      const title = document.createElement("strong");
      title.textContent =
        (sess.username || "admin") + " (" + (sess.ip || "-") + ")";
      const sub = document.createElement("div");
      sub.className = "list-item-meta";
      sub.textContent =
        "Last seen: " +
        (sess.last_seen || "-") +
        " · " +
        (sess.user_agent || "unknown agent");
      left.appendChild(title);
      left.appendChild(sub);
      row.appendChild(left);
      row.appendChild(
        makePill(
          sess.current ? "Current" : "Active",
          sess.current ? "ok" : "neutral",
        ),
      );
      box.appendChild(row);
    });
  }

  async function loadActiveView() {
    if (!state.authenticated) return;
    const seq = ++state.loadSeq;
    const view = state.currentView;
    const section = el("view-" + view);
    const refreshBtn = el("refresh-view-btn");
    const focused = document.activeElement;
    const focusId =
      focused && section && section.contains(focused) && focused.id
        ? focused.id
        : "";
    if (section) {
      section.setAttribute("aria-busy", "true");
      section.classList.add("is-loading");
    }
    if (refreshBtn) refreshBtn.disabled = true;
    try {
      switch (view) {
        case "overview":
          await loadOverview();
          break;
        case "certs":
          await loadCerts();
          break;
        case "network":
          await loadNetwork();
          break;
        case "probe":
          await loadProbeAndDecoy();
          break;
        case "inbounds":
          await loadInbounds();
          break;
        case "deploy":
          await loadCompatAndDeploy();
          break;
        case "operations":
          await loadOperations();
          break;
        case "settings":
          await loadSettingsAndSessions();
          break;
      }
      if (seq !== state.loadSeq) return;
      if (focusId && document.activeElement !== el(focusId)) {
        const target = el(focusId);
        if (target && !target.disabled) target.focus({ preventScroll: true });
      }
      state.lastLoadedAt = new Date();
      const fresh = el("data-freshness");
      if (fresh) {
        fresh.textContent =
          "Updated " + state.lastLoadedAt.toLocaleTimeString();
        fresh.classList.remove("is-stale");
      }
      el("view-alert").classList.add("hidden");
    } catch (err) {
      if (seq !== state.loadSeq) return;
      const fresh = el("data-freshness");
      if (fresh) {
        fresh.textContent = state.lastLoadedAt
          ? "Stale · " + state.lastLoadedAt.toLocaleTimeString()
          : "Load failed";
        fresh.classList.add("is-stale");
      }
      el("view-alert-text").textContent =
        "Could not refresh this view: " +
        err.message +
        " Showing previous data where available.";
      el("view-alert").classList.remove("hidden");
      showToast(err.message, "err");
    } finally {
      if (section) {
        section.removeAttribute("aria-busy");
        section.classList.remove("is-loading");
      }
      if (seq === state.loadSeq && refreshBtn) refreshBtn.disabled = false;
    }
  }

  function generateStrongPassword() {
    const upper = "ABCDEFGHJKLMNPQRSTUVWXYZ";
    const lower = "abcdefghijkmnopqrstuvwxyz";
    const digits = "23456789";
    const syms = "!@#$%^&*-_=+";
    const all = upper + lower + digits + syms;
    const pick = (chars) => {
      // Rejection sampling avoids modulo bias.
      const limit = Math.floor(0xffffffff / chars.length) * chars.length;
      const buf = new Uint32Array(1);
      do {
        window.crypto.getRandomValues(buf);
      } while (buf[0] >= limit);
      return chars[buf[0] % chars.length];
    };
    const out = [pick(upper), pick(lower), pick(digits), pick(syms)];
    while (out.length < 20) out.push(pick(all));
    for (let i = out.length - 1; i > 0; i--) {
      const j = Math.floor(
        (window.crypto.getRandomValues(new Uint32Array(1))[0] / 0x100000000) *
          (i + 1),
      );
      [out[i], out[j]] = [out[j], out[i]];
    }
    return out.join("");
  }

  function wireEvents() {
    initTabs();
    const nonDirtyForms = new Set(["login-form", "dns-check-form", "sim-form"]);
    const onFormEdit = (e) => {
      const form = e.target.closest && e.target.closest("form");
      if (form && !nonDirtyForms.has(form.id)) markFormDirty(form);
    };
    document.addEventListener("input", onFormEdit);
    document.addEventListener("change", onFormEdit);
    window.addEventListener("beforeunload", (e) => {
      if (anyDirtyForm()) {
        e.preventDefault();
        e.returnValue = "";
      }
    });
    window.addEventListener("hashchange", () => {
      if (state.suppressHash || !state.authenticated) return;
      const { view, tab } = readHash();
      if (VIEW_META[view] && view !== state.currentView) {
        switchView(view);
      }
      if (tab && state.activeTabs[state.currentView] !== undefined) {
        switchSubTab(state.currentView, tab);
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (!el("confirm-modal").classList.contains("hidden")) return;
      if (el("sidebar").classList.contains("open")) {
        setSidebarOpen(false, true);
      } else if (!el("task-drawer").classList.contains("hidden")) {
        closeTaskDrawer(true);
      }
    });
    el("view-alert-retry").addEventListener("click", loadActiveView);

    // Login & Logout
    el("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      el("login-error").classList.add("hidden");
      const btn = el("login-submit");
      setBusy(btn, true, "Signing in...");
      try {
        const res = await api("api/auth/login", {
          method: "POST",
          body: {
            username: el("login-username").value.trim(),
            password: el("login-password").value,
          },
        });
        el("login-password").value = "";
        setLoggedIn(res);
      } catch (err) {
        el("login-error").textContent = err.message;
        el("login-error").classList.remove("hidden");
      } finally {
        setBusy(btn, false);
      }
    });

    el("logout-btn").addEventListener("click", async () => {
      try {
        await api("api/auth/logout", { method: "POST", body: {} });
      } catch (_err) {
        // ignore error on logout
      }
      setLoggedOut();
    });

    // Show/hide password toggles
    document.querySelectorAll("[data-toggle-pw]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = el(btn.dataset.togglePw);
        if (!target) return;
        const show = target.type === "password";
        target.type = show ? "text" : "password";
        btn.textContent = show ? "Hide" : "Show";
      });
    });

    // Navigation, Mobile Drawer, Sub-tabs, Theme
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    document.querySelectorAll(".bottom-nav-btn[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    document.querySelectorAll("[data-nav-jump]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.navJump));
    });
    el("mobile-more-btn").addEventListener("click", () =>
      setSidebarOpen(true, false),
    );
    el("sidebar-open").addEventListener("click", () =>
      setSidebarOpen(true, false),
    );
    el("sidebar-close").addEventListener("click", () =>
      setSidebarOpen(false, true),
    );
    el("sidebar-overlay").addEventListener("click", closeMobileSidebar);
    el("refresh-view-btn").addEventListener("click", loadActiveView);

    document.querySelectorAll(".tab-strip").forEach((strip) => {
      const group = strip.dataset.tabGroup;
      strip.querySelectorAll(".tab-btn").forEach((btn) => {
        btn.addEventListener("click", () =>
          switchSubTab(group, btn.dataset.tabTarget),
        );
      });
    });

    const toggleTheme = () => {
      applyTheme(effectiveTheme() === "dark" ? "light" : "dark", true);
    };
    el("theme-toggle").addEventListener("click", toggleTheme);
    el("login-theme-toggle").addEventListener("click", toggleTheme);

    // Task Drawer Controls
    el("activity-pill").addEventListener("click", () => openTaskDrawer(true));
    el("task-close-btn").addEventListener("click", () => closeTaskDrawer(true));
    el("task-hide-btn").addEventListener("click", () => closeTaskDrawer(true));
    el("task-copy-btn").addEventListener("click", () =>
      copyText(el("task-output").textContent, "Operation output"),
    );

    // Overview Quick Backup & Lifecycle Actions
    el("hero-backup-btn").addEventListener("click", () => {
      runOperation("api/backups", {}, { button: el("hero-backup-btn") });
    });

    document.querySelectorAll("[data-lifecycle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = btn.dataset.lifecycle;
        if (action === "stop" || action === "restart") {
          const ok = await askConfirm({
            title: "Confirm Stack Action",
            tone: action === "stop" ? "danger" : "warn",
            message: "Execute '" + action + "' on the 3x-ui deployment stack?",
            confirmLabel: action === "stop" ? "Stop Stack" : "Restart Stack",
          });
          if (!ok) return;
        }
        runOperation("api/lifecycle", { action }, { button: btn });
      });
    });

    // SSL Certificates
    el("certs-renew-all-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Renew All Let's Encrypt Certificates",
        message: "Run certbot renewal and reload Caddy?",
        bullets: [
          "Temporarily stops the stack so port 80 is free for ACME HTTP-01.",
          "Syncs certificates into cert/ and restarts containers.",
        ],
        confirmLabel: "Renew All",
      });
      if (!ok) return;
      runOperation(
        "api/certs/renew",
        { domain: "", force: false },
        { button: el("certs-renew-all-btn") },
      );
    });

    el("certs-force-renew-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Force Renew All Certificates",
        tone: "warn",
        message:
          "Force immediate Let's Encrypt renewal? Avoid unnecessary calls due to ACME rate limits.",
        confirmLabel: "Force Renew",
      });
      if (!ok) return;
      runOperation(
        "api/certs/renew",
        { domain: "", force: true },
        { button: el("certs-force-renew-btn") },
      );
    });

    el("cert-issue-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const dom = el("cert-issue-domain").value.trim();
      const email = el("cert-issue-email").value.trim();
      const applyMode = el("cert-issue-apply").value;
      const ok = await askConfirm({
        title: "Issue Let's Encrypt Certificate",
        message:
          "Request SSL certificate for " + dom + " via HTTP-01 standalone?",
        bullets: [
          "Ensure DNS A/AAAA for " +
            dom +
            " points to this server and port 80 is reachable.",
          "Running containers will briefly pause during challenge validation.",
        ],
        confirmLabel: "Issue Certificate",
      });
      if (!ok) return;
      runOperation(
        "api/certs/issue",
        { domain: dom, email, apply_mode: applyMode },
        { button: submitButton(e), form: el("cert-issue-form") },
      );
    });

    el("cert-self-signed-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const applyMode = el("cert-ss-apply").value;
      if (applyMode !== "none") {
        const ok = await askConfirm({
          title: "Generate & Apply Self-Signed Certificate",
          message:
            "Generate a self-signed certificate and apply it to " +
            (applyMode === "caddy" ? "Caddy" : "the 3X-UI panel") +
            "?",
          bullets: [
            "Browsers will warn until the certificate is trusted.",
            "The target service reloads/restarts to serve it.",
          ],
          confirmLabel: "Generate & Apply",
        });
        if (!ok) return;
      }
      runOperation(
        "api/certs/self-signed",
        {
          host: el("cert-ss-host").value.trim(),
          days: Number(el("cert-ss-days").value || 3650),
          apply_mode: applyMode,
        },
        { button: submitButton(e), form: el("cert-self-signed-form") },
      );
    });

    // Network, Domains & Proxy
    el("px-sub-mode").addEventListener(
      "change",
      updateProxySubFieldsVisibility,
    );
    el("px-dns-btn").addEventListener("click", async () => {
      const dom = el("px-domain").value.trim();
      if (!dom) return;
      const box = el("px-dns-result");
      try {
        const res = await api("api/network/dns-check", {
          method: "POST",
          body: { domain: dom },
        });
        box.textContent =
          "Records: " +
          ((res.records || []).join(", ") || "none") +
          " · Server IPv4: " +
          (res.server_ipv4 || "unknown") +
          (res.matched ? " (MATCH)" : " (differs or proxied)");
        box.className = "alert " + (res.matched ? "alert-ok" : "alert-info");
        box.classList.remove("hidden");
      } catch (err) {
        box.textContent = err.message;
        box.className = "alert alert-error";
        box.classList.remove("hidden");
      }
    });

    el("proxy-config-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const dom = el("px-domain").value.trim();
      const ok = await askConfirm({
        title: "Update Reverse Proxy & Domain",
        tone: "warn",
        message: "Apply Caddy reverse-proxy configuration for " + dom + "?",
        bullets: [
          "Locks 3X-UI panel to 127.0.0.1 and updates webDomain to " +
            dom +
            ".",
          "Automatic rollback triggers if Caddy rejects the generated Caddyfile.",
        ],
        confirmLabel: "Apply & Sync Caddy",
      });
      if (!ok) return;
      runOperation(
        "api/network/proxy",
        {
          domain: dom,
          port: Number(el("px-port").value || 443),
          email: el("px-email").value.trim(),
          sub_mode: el("px-sub-mode").value,
          sub_domain: el("px-sub-domain").value.trim(),
          sub_port: Number(el("px-sub-port").value || 2096),
          sub_path: el("px-sub-path").value.trim(),
          sub_json_path: el("px-sub-json-path").value.trim(),
          use_panel_cert: el("px-use-panel-cert").checked,
          use_sub_cert: el("px-use-sub-cert").checked,
        },
        {
          method: "PUT",
          button: submitButton(e),
          form: el("proxy-config-form"),
        },
      );
    });

    el("px-disable-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Disable Reverse Proxy & WebPanel",
        tone: "danger",
        message:
          "Stopping Caddy reverse proxy will also disable this HTTPS Web Management Panel and revert 3X-UI to direct access.",
        requirePhrase: "DISABLE",
        confirmLabel: "Disable Proxy",
      });
      if (!ok) return;
      runOperation("api/network/proxy/disable", {}, { button: el("px-disable-btn") });
    });

    document.querySelectorAll("[data-listen-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        el("ps-listen-ip").value = btn.dataset.listenPreset;
        markFormDirty(el("panel-settings-form"));
      });
    });

    el("ps-randomize-path-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Randomize Panel Web Base Path",
        message:
          "Generate a random 12-character base path, restart 3X-UI, and sync Caddy?",
        confirmLabel: "Randomize Path",
      });
      if (!ok) return;
      runOperation(
        "api/network/panel",
        { randomize_path: true },
        { method: "PUT", button: el("ps-randomize-path-btn") },
      );
    });

    el("panel-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const ok = await askConfirm({
        title: "Apply 3X-UI Panel Settings",
        message:
          "Save updated port, listen IP, path, session timeout, and webDomain?",
        bullets: ["Restarts 3X-UI container and syncs Caddy if active."],
        confirmLabel: "Save & Restart 3X-UI",
      });
      if (!ok) return;
      runOperation(
        "api/network/panel",
        {
          port: Number(el("ps-port").value || 2053),
          listen_ip: el("ps-listen-ip").value.trim(),
          web_path: el("ps-webpath").value.trim(),
          session_max_age: Number(el("ps-session-age").value || 60),
          web_domain: el("ps-webdomain").value.trim(),
        },
        {
          method: "PUT",
          button: submitButton(e),
          form: el("panel-settings-form"),
        },
      );
    });

    let pcRemaskTimer = null;
    el("pc-gen-btn").addEventListener("click", () => {
      el("pc-pass").value = generateStrongPassword();
      el("pc-pass").type = "text";
      markFormDirty(el("panel-creds-form"));
      if (pcRemaskTimer) window.clearTimeout(pcRemaskTimer);
      pcRemaskTimer = window.setTimeout(() => {
        el("pc-pass").type = "password";
      }, 15000);
    });
    el("pc-copy-btn").addEventListener("click", () =>
      copyText(el("pc-pass").value, "Generated password"),
    );

    el("panel-creds-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const user = el("pc-user").value.trim();
      const pw = el("pc-pass").value;
      const ok = await askConfirm({
        title: "Update 3X-UI Panel Credentials",
        tone: "warn",
        message: "Reset 3X-UI panel admin credentials for '" + user + "'?",
        bullets: [
          "Password is transmitted via stdin and never logged.",
          "3X-UI container restarts to apply changes.",
        ],
        confirmLabel: "Update Credentials",
      });
      if (!ok) return;
      await runOperation(
        "api/network/panel/credentials",
        { username: user, password: pw },
        {
          button: submitButton(e),
          form: el("panel-creds-form"),
          onComplete: (job) => {
            // Clear only after the job succeeds, not on acceptance.
            if (job && job.status === "succeeded") el("pc-pass").value = "";
          },
        },
      );
    });

    el("pc-reset-2fa-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Reset 3X-UI Two-Factor Auth",
        tone: "danger",
        message: "Disable Two-Factor Authentication (2FA) on the 3X-UI panel?",
        confirmLabel: "Reset 2FA",
      });
      if (!ok) return;
      runOperation("api/network/panel/reset-2fa", {}, { button: el("pc-reset-2fa-btn") });
    });

    el("sub-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const ok = await askConfirm({
        title: "Apply Subscription Settings",
        message: "Save subscription server configuration?",
        bullets: [
          "The 3X-UI subscription server restarts; existing subscription links may change if path/domain/port changed.",
        ],
        confirmLabel: "Apply Subscription Config",
      });
      if (!ok) return;
      runOperation(
        "api/network/subscription",
        {
          enable: el("sub-enable").checked,
          mode: el("sub-mode").value,
          domain: el("sub-domain").value.trim(),
          listen_ip: el("sub-listen").value.trim(),
          port: Number(el("sub-port").value || 2096),
          path: el("sub-path").value.trim(),
          json_enable: el("sub-json-enable").checked,
          json_path: el("sub-json-path").value.trim(),
          encrypt: el("sub-encrypt").checked,
        },
        {
          method: "PUT",
          button: submitButton(e),
          form: el("sub-settings-form"),
        },
      );
    });

    el("dns-check-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const dom = el("dns-check-domain").value.trim();
      const box = el("dns-check-result");
      try {
        const res = await api("api/network/dns-check", {
          method: "POST",
          body: { domain: dom },
        });
        box.textContent =
          dom +
          " -> [" +
          ((res.records || []).join(", ") || "no records") +
          "] · Server IPv4: " +
          (res.server_ipv4 || "unknown") +
          (res.matched ? " · Exact Match" : " · Mismatch / Proxied");
        box.className = "alert " + (res.matched ? "alert-ok" : "alert-info");
        box.classList.remove("hidden");
      } catch (err) {
        box.textContent = err.message;
        box.className = "alert alert-error";
        box.classList.remove("hidden");
      }
    });

    el("apply-bbr-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Enable TCP BBR & Sysctl Tuning",
        message:
          "Write /etc/sysctl.d/99-3xui-optimizer.conf with BBR + FQ + 16MB TCP/UDP buffers?",
        confirmLabel: "Apply Tuning",
      });
      if (!ok) return;
      runOperation("api/network/bbr", {}, { button: el("apply-bbr-btn") });
    });

    el("fw-sync-btn").addEventListener("click", () => {
      runOperation(
        "api/network/firewall",
        { action: "sync" },
        { button: el("fw-sync-btn") },
      );
    });
    el("fw-refresh-btn").addEventListener("click", () => loadActiveView());

    el("firewall-port-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const port = Number(el("fw-port").value);
      const proto = el("fw-proto").value;
      const ok = await askConfirm({
        title: "Open Firewall Port",
        message: "Allow inbound traffic on port " + port + "/" + proto + "?",
        bullets: [
          "This exposes whatever listens on that port to the network.",
          "Only open ports you intend to serve publicly.",
        ],
        confirmLabel: "Open Port",
      });
      if (!ok) return;
      runOperation(
        "api/network/firewall",
        { action: "open", port, proto },
        { button: el("fw-open-btn"), form: el("firewall-port-form") },
      );
    });

    el("fw-close-btn").addEventListener("click", async () => {
      const port = Number(el("fw-port").value);
      const proto = el("fw-proto").value;
      if (!port) {
        showToast("Enter a port number first.", "err");
        return;
      }
      const ok = await askConfirm({
        title: "Close Firewall Port",
        tone: "danger",
        message:
          "Remove firewall allow rule for port " + port + "/" + proto + "?",
        bullets: [
          "SSH and active Caddy proxy ports are protected against accidental lockout.",
        ],
        confirmLabel: "Close Port",
      });
      if (!ok) return;
      runOperation(
        "api/network/firewall",
        { action: "close", port, proto },
        { button: el("fw-close-btn") },
      );
    });

    // Probe & Decoy
    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        el("probe-target").value = btn.dataset.preset;
        markFormDirty(el("probe-form"));
      });
    });

    el("probe-check-btn").addEventListener("click", async () => {
      const url = el("probe-target").value.trim();
      try {
        const res = await api("api/probe/check", {
          method: "POST",
          body: { url },
        });
        const p = res.probe || {};
        showToast(
          p.reachable
            ? "Reachable: HTTP " + p.status_code + " (" + p.latency_ms + "ms)"
            : "Unreachable: " + (p.error || "failed"),
          p.reachable ? "ok" : "err",
        );
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    el("probe-run-health-btn").addEventListener("click", async () => {
      try {
        const res = await api("api/probe/check", { method: "POST", body: {} });
        const healthy = !!(res.state && res.state.primary_ok);
        showToast(
          "Active state: " + (res.state ? res.state.active_state : "checked"),
          healthy ? "ok" : "err",
        );
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    el("probe-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      await guardMutation("PUT api/probe", submitButton(e), async () => {
      try {
        await api("api/probe", {
          method: "PUT",
          body: {
            PROBE_REDIRECT_ENABLED: el("probe-enabled").checked,
            PROBE_REDIRECT_TARGET: el("probe-target").value.trim(),
            PROBE_REDIRECT_STATUS: el("probe-status").value,
            PROBE_CHECK_INTERVAL: Number(el("probe-interval").value || 60),
            PROBE_FALLBACK_MODE: el("probe-fallback-mode").value,
            PROBE_FALLBACK_URL: el("probe-fallback-url").value.trim(),
            PROBE_DETECT_SCANNERS: el("rule-scanners").checked,
            PROBE_DETECT_CLI: el("rule-cli").checked,
            PROBE_DETECT_EMPTY_UA: el("rule-empty-ua").checked,
            PROBE_DETECT_BAD_METHODS: el("rule-methods").checked,
            PROBE_DETECT_PATHS: el("rule-paths").checked,
            PROBE_DETECT_CRAWLERS: el("rule-crawlers").checked,
            PROBE_CUSTOM_UA: el("probe-custom-ua").value.trim(),
            PROBE_CUSTOM_PATHS: el("probe-custom-paths").value.trim(),
            PROBE_BLOCK_CIDRS: el("probe-block-cidrs").value.trim(),
            PROBE_ALLOW_CIDRS: el("probe-allow-cidrs").value.trim(),
          },
        });
        showToast("Probe redirection rules saved and synced to Caddy.", "ok");
        markFormClean("probe-form");
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
      });
    });

    el("sim-preset-browser").addEventListener("click", () => {
      el("sim-method").value = "GET";
      el("sim-path").value = "/services.html";
      el("sim-ua").value =
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15";
    });
    el("sim-preset-scanner").addEventListener("click", () => {
      el("sim-method").value = "GET";
      el("sim-path").value = "/";
      el("sim-ua").value =
        "Mozilla/5.0 (compatible; Nuclei - Open-source project)";
    });
    el("sim-preset-env").addEventListener("click", () => {
      el("sim-method").value = "GET";
      el("sim-path").value = "/.env";
      el("sim-ua").value = "Mozilla/5.0";
    });

    el("sim-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("api/probe/simulate", {
          method: "POST",
          body: {
            method: el("sim-method").value,
            path: el("sim-path").value,
            user_agent: el("sim-ua").value,
            client_ip: el("sim-ip").value,
          },
        });
        const box = el("sim-result");
        box.textContent =
          "Decision: " +
          String(res.decision || "unknown").toUpperCase() +
          " (" +
          res.status +
          " -> " +
          res.target +
          ") · Rule: " +
          res.matched_rule +
          " · " +
          res.reason;
        box.className =
          "alert " + (res.decision === "redirect" ? "alert-info" : "alert-ok");
        box.classList.remove("hidden");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    el("decoy-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const customHtml = el("decoy-custom-html").value;
      // F-04b: never silently replace active custom HTML with template.
      if (state.decoyCustomActive && !customHtml.trim()) {
        const ok = await askConfirm({
          title: "Replace Custom HTML?",
          tone: "danger",
          message:
            "Custom HTML is currently active and the override box is empty. Applying will replace your custom site with the built-in template.",
          bullets: [
            "Cancel to keep the custom HTML untouched.",
            "To keep it while changing name/tagline, paste the custom HTML into the box first.",
          ],
          confirmLabel: "Replace With Template",
        });
        if (!ok) return;
      }
      await guardMutation("PUT api/decoy", submitButton(e), async () => {
        try {
          await api("api/decoy", {
            method: "PUT",
            body: {
              theme: el("decoy-theme").value,
              site_name: el("decoy-name").value.trim(),
              tagline: el("decoy-tagline").value.trim(),
              contact_email: el("decoy-email").value.trim(),
              custom_html: customHtml,
            },
          });
          showToast("Decoy website updated.", "ok");
          markFormClean("decoy-form");
          loadActiveView();
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });

    // Inbounds, Xray & Audit
    el("xray-status-btn").addEventListener("click", async () => {
      const btn = el("xray-status-btn");
      setBusy(btn, true, "Checking...");
      try {
        const res = await api("api/xray");
        const box = el("xray-status-output");
        box.textContent = res.output || "No Xray status output.";
        box.classList.remove("hidden");
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        setBusy(btn, false);
      }
    });

    el("run-audit-btn").addEventListener("click", () => {
      runAudit().catch((err) => showToast(err.message, "err"));
    });

    // Deploy, Compat, Updates & Self-Update
    el("deploy-db-type").addEventListener("change", () => {
      el("deploy-pg-user-wrap").classList.toggle(
        "hidden",
        el("deploy-db-type").value !== "postgres",
      );
    });

    el("deploy-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const dbType = el("deploy-db-type").value;
      const pgUser = el("deploy-pg-user").value.trim() || "xui";
      const ok = await askConfirm({
        title: "Deploy / Redeploy 3X-UI Stack",
        tone: "warn",
        message: "Generate compose.yaml (" + dbType + ") and start containers?",
        bullets: [
          "If already deployed, compose.yaml will be overwritten (existing db/ & cert/ data are preserved).",
        ],
        confirmLabel: "Deploy Stack",
      });
      if (!ok) return;
      runOperation(
        "api/deploy",
        { db_type: dbType, pg_user: pgUser },
        { button: submitButton(e), form: el("deploy-form") },
      );
    });

    el("check-self-update-btn").addEventListener("click", async () => {
      const btn = el("check-self-update-btn");
      const box = el("self-update-status");
      setBusy(btn, true, "Checking...");
      try {
        const res = await api("api/version?check=1");
        const cur = res.current_version || state.version || "--";
        const latest = res.latest_version || "unknown";
        const ref = res.latest_ref || "main";
        const chan = res.channel || "main";
        if (res.update_available === true) {
          box.textContent =
            "Update available: v" +
            cur +
            " -> v" +
            latest +
            " (" +
            chan +
            ": " +
            ref +
            ")";
          box.className = "alert alert-info";
        } else if (res.update_available === false) {
          box.textContent =
            "Up to date on v" + cur + " (" + chan + ": " + ref + ")";
          box.className = "alert alert-ok";
        } else {
          box.textContent =
            "Current v" + cur + " · Remote version unavailable.";
          box.className = "alert alert-info";
        }
        box.classList.remove("hidden");
      } catch (err) {
        box.textContent = err.message;
        box.className = "alert alert-error";
        box.classList.remove("hidden");
      } finally {
        setBusy(btn, false);
      }
    });

    el("self-update-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const target = el("self-update-target").value.trim();
      const force = el("self-update-force").checked;
      const ok = await askConfirm({
        title: "Update 3xui-deploy",
        message:
          "Download, checksum-verify, and apply " +
          (target || "the latest GitHub release") +
          "?",
        bullets: [
          "Updates manage.sh, global CLI, and all installed WebPanel files.",
          "If the WebPanel service restarts, the page will reload automatically.",
        ],
        confirmLabel: "Update 3xui-deploy",
      });
      if (!ok) return;
      runOperation(
        "api/self-update",
        { target, force },
        { button: el("self-update-btn"), form: el("self-update-form") },
      );
    });

    el("compat-refresh-btn").addEventListener("click", () => loadActiveView());

    el("compat-test-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const tag = el("compat-test-tag").value.trim();
      runOperation(
        "api/compat/test",
        { tag },
        { button: submitButton(e), form: el("compat-test-form") },
      );
    });

    el("update-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const tag = el("update-tag-input").value.trim();
      const force = el("update-force-compat").checked;
      const ok = await askConfirm({
        title: "Confirm 3x-ui Update",
        tone: force ? "danger" : "warn",
        message:
          "Pull and apply " +
          (tag || "latest release") +
          "? Automatic rollback is enabled if verification fails.",
        confirmLabel: "Pull & Update",
      });
      if (!ok) return;
      runOperation(
        "api/update",
        { tag: tag || null, force_compat: force },
        { button: submitButton(e), form: el("update-form") },
      );
    });

    el("rollback-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Confirm Version Rollback",
        tone: "danger",
        message: "Restore compose.yaml.bak and recreate previous containers?",
        confirmLabel: "Rollback Now",
      });
      if (!ok) return;
      runOperation("api/rollback", {}, { button: el("rollback-btn") });
    });

    // Backups, Cron, GeoIP, Logs & History
    el("create-backup-btn").addEventListener("click", () => {
      runOperation("api/backups", {}, { button: el("create-backup-btn") });
    });

    el("prune-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const keep = Number(el("prune-keep").value || 7);
      const ok = await askConfirm({
        title: "Prune Old Backups",
        tone: "warn",
        message: "Keep only the newest " + keep + " backup archives?",
        confirmLabel: "Prune Archives",
      });
      if (!ok) return;
      await guardMutation("POST api/backups/prune", submitButton(e), async () => {
      try {
        const res = await api("api/backups/prune", {
          method: "POST",
          body: { keep },
        });
        showToast(
          "Pruned " +
            (res.removed ? res.removed.length : 0) +
            " old archive(s).",
          "ok",
        );
        markFormClean("prune-form");
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
      });
    });

    el("backup-cron-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      await guardMutation("PUT api/backups/cron", submitButton(e), async () => {
      try {
        await api("api/backups/cron", {
          method: "PUT",
          body: {
            enabled: el("cron-enabled").checked,
            hour: Number(el("cron-hour").value || 3),
            keep: Number(el("cron-keep").value || 7),
          },
        });
        showToast("Backup cron schedule updated.", "ok");
        markFormClean("backup-cron-form");
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
      });
    });

    document.querySelectorAll("[data-geo]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const scope = btn.dataset.geo;
        const ok = await askConfirm({
          title: "Update GeoIP/GeoSite",
          message: "Download '" + scope + "' geo datasets and restart Xray?",
          confirmLabel: "Update GeoIP",
        });
        if (!ok) return;
        runOperation("api/geo-update", { scope }, { button: btn });
      });
    });

    const reloadLogs = () =>
      loadLogsOnly().catch((err) => showToast(err.message, "err"));
    el("logs-refresh-btn").addEventListener("click", reloadLogs);
    el("log-source").addEventListener("change", reloadLogs);
    el("log-level").addEventListener("change", reloadLogs);
    el("log-query").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        reloadLogs();
      }
    });
    el("health-diag-btn").addEventListener("click", async () => {
      const btn = el("health-diag-btn");
      setBusy(btn, true, "Running...");
      try {
        const res = await api("api/health");
        el("logs-output").textContent = res.output || "No health output.";
        showToast("System health snapshot loaded.", "ok");
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        setBusy(btn, false);
      }
    });
    el("history-refresh-btn").addEventListener("click", () =>
      loadActiveView(),
    );

    // Settings & Sessions
    el("password-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const cur = el("pw-current").value;
      const npw = el("pw-new").value;
      const cpw = el("pw-confirm").value;
      if (npw !== cpw) {
        showToast("New passwords do not match.", "err");
        return;
      }
      await guardMutation(
        "POST api/auth/change-password",
        submitButton(e),
        async () => {
      try {
        const res = await api("api/auth/change-password", {
          method: "POST",
          body: { current_password: cur, new_password: npw },
        });
        state.csrfToken = res.csrf_token || state.csrfToken;
        el("pw-current").value = "";
        el("pw-new").value = "";
        el("pw-confirm").value = "";
        showToast(res.message || "Password updated.", "ok");
        markFormClean("password-form");
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
        },
      );
    });

    el("webpanel-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      await guardMutation(
        "PUT api/webpanel/settings",
        submitButton(e),
        async () => {
      try {
        const idleMin = Number(el("wp-idle-input").value || 30);
        await api("api/webpanel/settings", {
          method: "PUT",
          body: { idle_minutes: idleMin },
        });
        showToast("Session idle timeout updated.", "ok");
        markFormClean("webpanel-settings-form");
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
        },
      );
    });

    el("revoke-others-btn").addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "Revoke Other Sessions",
        tone: "danger",
        message: "Sign out all other active browser sessions?",
        confirmLabel: "Revoke Sessions",
      });
      if (!ok) return;
      await guardMutation(
        "POST api/auth/sessions/revoke-others",
        el("revoke-others-btn"),
        async () => {
      try {
        const res = await api("api/auth/sessions/revoke-others", {
          method: "POST",
          body: {},
        });
        showToast("Revoked " + (res.revoked || 0) + " session(s).", "ok");
        loadActiveView();
      } catch (err) {
        showToast(err.message, "err");
      }
        },
      );
    });
  }


  /* ── Topbar: command palette, alerts, profile menu ── */
  let currentAlerts = [];
  let currentAlertTone = "warn";
  let alertsLoaded = false;

  function setAlerts(alerts, tone) {
    currentAlerts = alerts.slice();
    currentAlertTone = tone || "warn";
    alertsLoaded = true;
    const badge = el("alerts-badge");
    badge.textContent = String(currentAlerts.length);
    badge.classList.toggle("hidden", currentAlerts.length === 0);
    el("alerts-btn").setAttribute(
      "aria-label",
      currentAlerts.length
        ? "Alerts, " + currentAlerts.length + " active"
        : "Alerts, none active",
    );
    renderAlerts();
  }

  function renderAlerts() {
    const list = el("alerts-list");
    clearNode(list);
    if (!alertsLoaded) {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "Checking server health...";
      list.appendChild(p);
      return;
    }
    if (!currentAlerts.length) {
      const item = document.createElement("div");
      item.className = "popover-item";
      const dot = document.createElement("span");
      dot.className = "popover-dot ok";
      const text = document.createElement("span");
      text.textContent = "No active alerts. Health and certificates look fine.";
      item.appendChild(dot);
      item.appendChild(text);
      list.appendChild(item);
      return;
    }
    currentAlerts.forEach((msg) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "popover-item";
      const dot = document.createElement("span");
      dot.className = "popover-dot" + (currentAlertTone === "err" ? " err" : "");
      const text = document.createElement("span");
      text.textContent = msg;
      item.appendChild(dot);
      item.appendChild(text);
      item.addEventListener("click", () => {
        closePopovers();
        switchView("overview");
      });
      list.appendChild(item);
    });
  }

  async function refreshAlerts() {
    try {
      const data = await api("api/overview");
      const summary = data.summary || {};
      const hs =
        summary.health_status || (data.deployed ? "healthy" : "not_deployed");
      const alerts = [];
      if (hs === "degraded" || hs === "attention")
        alerts.push("Health status: " + hs.replace("_", " ") + ".");
      if (summary.certs_expired)
        alerts.push(summary.certs_expired + " certificate(s) expired.");
      if (summary.certs_expiring)
        alerts.push(summary.certs_expiring + " certificate(s) expiring soon.");
      setAlerts(alerts, hs === "degraded" || summary.certs_expired ? "err" : "warn");
    } catch (_err) {
      // Keep last known alerts; the view alert surfaces load errors.
    }
  }

  function closePopovers() {
    el("alerts-popover").classList.add("hidden");
    el("profile-menu").classList.add("hidden");
    el("alerts-btn").setAttribute("aria-expanded", "false");
    el("profile-btn").setAttribute("aria-expanded", "false");
  }

  function togglePopover(popId, btnId) {
    const pop = el(popId);
    const willOpen = pop.classList.contains("hidden");
    closePopovers();
    if (willOpen) {
      pop.classList.remove("hidden");
      el(btnId).setAttribute("aria-expanded", "true");
    }
    return willOpen;
  }

  const PALETTE_SECTIONS = [
    ["overview", "Dashboard", "health containers metrics load memory disk"],
    ["certs", "SSL Certificates", "tls https lets encrypt renew revoke expiry"],
    ["network", "Domains & Network", "caddy proxy domain dns bbr firewall port listen subscription"],
    ["probe", "Decoy & Stealth", "probe redirect bot decoy simulator stealth"],
    ["inbounds", "Inbounds & Audit", "xray listeners protocols security compliance audit"],
    ["deploy", "Deploy & Updates", "install redeploy version update rollback geo"],
    ["operations", "Backups, Logs & History", "backup restore logs jobs history cron"],
    ["settings", "Settings & Access", "password sessions webpanel access credentials"],
  ];

  let paletteItems = [];
  let paletteIndex = 0;

  function paletteEntries(query) {
    const q = query.trim().toLowerCase();
    const entries = [];
    PALETTE_SECTIONS.forEach(([view, title, keys]) => {
      if (!q || (title + " " + keys).toLowerCase().includes(q)) {
        entries.push({
          group: "Sections",
          title,
          hint: (VIEW_META[view] || ["", ""])[1],
          run: () => switchView(view),
        });
      }
    });
    const actions = [
      ["Refresh current view", "reload data", () => loadActiveView()],
      ["Open operation console", "jobs progress output", () => openTaskDrawer(true)],
      ["Toggle theme", "light dark appearance", () =>
        applyTheme(effectiveTheme() === "dark" ? "light" : "dark", true)],
      ["Back up now", "snapshot archive", () => {
        switchView("overview");
        runOperation("api/backups", {}, { button: el("hero-backup-btn") });
      }],
      ["Sign out", "logout session", () => el("logout-btn").click()],
    ];
    actions.forEach(([title, keys, run]) => {
      if (!q || (title + " " + keys).toLowerCase().includes(q)) {
        entries.push({ group: "Actions", title, hint: "", run });
      }
    });
    return entries;
  }

  function renderPalette() {
    const box = el("palette-results");
    clearNode(box);
    paletteItems = paletteEntries(el("palette-input").value);
    if (paletteIndex >= paletteItems.length) paletteIndex = 0;
    if (!paletteItems.length) {
      const empty = document.createElement("div");
      empty.className = "palette-empty";
      empty.textContent = "No section or action matches that search.";
      box.appendChild(empty);
      return;
    }
    let lastGroup = "";
    paletteItems.forEach((entry, i) => {
      if (entry.group !== lastGroup) {
        lastGroup = entry.group;
        const label = document.createElement("div");
        label.className = "palette-group-label";
        label.textContent = entry.group;
        box.appendChild(label);
      }
      const item = document.createElement("button");
      item.type = "button";
      item.className = "palette-item" + (i === paletteIndex ? " active" : "");
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", i === paletteIndex ? "true" : "false");
      const main = document.createElement("span");
      main.className = "palette-item-main";
      const title = document.createElement("span");
      title.className = "palette-item-title";
      title.textContent = entry.title;
      main.appendChild(title);
      if (entry.hint) {
        const hint = document.createElement("span");
        hint.className = "palette-item-hint";
        hint.textContent = "  " + entry.hint;
        main.appendChild(hint);
      }
      item.appendChild(main);
      item.addEventListener("click", () => runPaletteEntry(i));
      item.addEventListener("mouseenter", () => {
        paletteIndex = i;
        renderPaletteActive();
      });
      box.appendChild(item);
    });
  }

  function renderPaletteActive() {
    el("palette-results")
      .querySelectorAll(".palette-item")
      .forEach((node, i) => {
        node.classList.toggle("active", i === paletteIndex);
        node.setAttribute("aria-selected", i === paletteIndex ? "true" : "false");
      });
  }

  function runPaletteEntry(i) {
    const entry = paletteItems[i];
    closePalette();
    if (entry) entry.run();
  }

  function openPalette() {
    if (!state.authenticated) return;
    closePopovers();
    el("palette-backdrop").classList.remove("hidden");
    const input = el("palette-input");
    input.value = "";
    paletteIndex = 0;
    renderPalette();
    input.focus();
  }

  function closePalette() {
    el("palette-backdrop").classList.add("hidden");
  }

  function wireTopbar() {
    el("topbar-search").addEventListener("click", openPalette);
    el("palette-backdrop").addEventListener("click", (e) => {
      if (e.target === el("palette-backdrop")) closePalette();
    });
    el("palette-input").addEventListener("input", () => {
      paletteIndex = 0;
      renderPalette();
    });
    el("palette-input").addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (!paletteItems.length) return;
        paletteIndex =
          (paletteIndex + (e.key === "ArrowDown" ? 1 : -1) + paletteItems.length) %
          paletteItems.length;
        renderPaletteActive();
        const active = el("palette-results").querySelector(".palette-item.active");
        if (active) active.scrollIntoView({ block: "nearest" });
      } else if (e.key === "Enter") {
        e.preventDefault();
        runPaletteEntry(paletteIndex);
      } else if (e.key === "Escape") {
        closePalette();
        el("topbar-search").focus();
      }
    });
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (el("palette-backdrop").classList.contains("hidden")) openPalette();
        else closePalette();
      } else if (e.key === "Escape") {
        closePopovers();
      }
    });
    el("alerts-btn").addEventListener("click", () => {
      if (togglePopover("alerts-popover", "alerts-btn")) {
        renderAlerts();
        refreshAlerts();
      }
    });
    el("profile-btn").addEventListener("click", () =>
      togglePopover("profile-menu", "profile-btn"),
    );
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".popover-wrap")) closePopovers();
    });
    el("menu-settings-btn").addEventListener("click", () => {
      closePopovers();
      switchView("settings");
    });
    el("menu-theme-btn").addEventListener("click", () => {
      closePopovers();
      applyTheme(effectiveTheme() === "dark" ? "light" : "dark", true);
    });
    el("menu-logout-btn").addEventListener("click", () => {
      closePopovers();
      el("logout-btn").click();
    });
  }

  async function bootstrap() {
    initTheme();
    wireEvents();
    wireTopbar();
    renderAlerts();
    try {
      const status = await api("api/auth/status");
      state.domain = status.domain || window.location.hostname;
      state.basePath = status.base_path || "/deploy/";
      state.version = status.version || "";
      if (state.version) {
        el("login-version").textContent = "v" + state.version;
        el("sidebar-version").textContent = "v" + state.version;
      }
      if (state.domain) {
        const pill = el("login-domain-pill");
        pill.textContent =
          "Domain: " + state.domain + " (" + state.basePath + ")";
        pill.classList.remove("hidden");
      }
      const { view, tab } = readHash();
      if (VIEW_META[view]) {
        state.currentView = view;
        if (tab && state.activeTabs[view] !== undefined) {
          state.activeTabs[view] = tab;
          switchSubTab(view, tab);
        }
      }
      if (status.authenticated) {
        setLoggedIn(status);
      } else {
        setLoggedOut();
      }
    } catch (err) {
      setLoggedOut();
      el("login-error").textContent = err.message;
      el("login-error").classList.remove("hidden");
    }
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
