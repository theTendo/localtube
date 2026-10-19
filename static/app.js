const searchInput = document.querySelector("#global-search");
const toast = document.querySelector("#app-toast");
let toastTimer = null;

function isTypingContext() {
  const active = document.activeElement;
  const tag = active?.tagName?.toLowerCase();
  return (
    tag === "input" ||
    tag === "textarea" ||
    tag === "select" ||
    active?.isContentEditable
  );
}

function focusSearch() {
  if (!searchInput) return;
  searchInput.focus();
  searchInput.select();
}

function showToast(message) {
  if (!toast) return;
  toast.textContent = message;
  toast.classList.add("show");
  if (toastTimer) {
    clearTimeout(toastTimer);
  }
  toastTimer = setTimeout(() => {
    toast.classList.remove("show");
  }, 1400);
}

document.addEventListener("keydown", (event) => {
  const key = event.key;
  const command = event.ctrlKey || event.metaKey;

  if (!isTypingContext() && key === "/" && !event.shiftKey && !command && !event.altKey) {
    event.preventDefault();
    focusSearch();
    return;
  }

  if (command && key.toLowerCase() === "k") {
    event.preventDefault();
    focusSearch();
    return;
  }

  if (!isTypingContext() && (key === "[" || key === "]")) {
    const selector = key === "[" ? "#prev-page" : "#next-page";
    const link = document.querySelector(selector);
    if (link?.href) {
      window.location.assign(link.href);
    }
  }
});

searchInput?.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    searchInput.blur();
  }
});

document.querySelectorAll("[data-copy]").forEach((button) => {
  button.addEventListener("click", async () => {
    const text = button.getAttribute("data-copy");
    if (!text) return;

    try {
      await navigator.clipboard.writeText(text);
      const old = button.textContent;
      button.textContent = "Copied";
      showToast("Path copied to clipboard");
      setTimeout(() => {
        button.textContent = old;
      }, 950);
    } catch {
      window.prompt("Clipboard access blocked. Copy manually:", text);
      showToast("Clipboard blocked, showing path prompt");
    }
  });
});

function setButtonBusy(button, busy, busyLabel) {
  if (!button) return;
  if (!button.dataset.defaultLabel) {
    button.dataset.defaultLabel = button.textContent || "";
  }
  button.disabled = !!busy;
  button.classList.toggle("busy", !!busy);
  button.textContent = busy ? (busyLabel || "Working...") : button.dataset.defaultLabel;
}

async function parseJsonResponse(response) {
  let data = {};
  try {
    data = await response.json();
  } catch {
    throw new Error(`The server returned an unreadable response (${response.status}). Try again.`);
  }
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : `Request failed (${response.status})`;
    throw new Error(detail);
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error("The server returned an invalid response. Try again.");
  }
  return data;
}

function showTaskFeedback(button, message, failures = []) {
  const container = button.closest(".bulk-actions, .video-actions, .button-row") || button.parentElement;
  let panel = container.nextElementSibling;
  if (!panel?.hasAttribute("data-task-feedback")) {
    panel = document.createElement("section");
    panel.className = "task-feedback";
    panel.setAttribute("data-task-feedback", "");
    panel.setAttribute("role", "status");
    container.insertAdjacentElement("afterend", panel);
  }
  panel.replaceChildren();
  const summary = document.createElement("p");
  summary.textContent = message;
  panel.append(summary);
  if (failures.length) {
    const list = document.createElement("ul");
    list.className = "task-issue-list";
    for (const failure of failures) {
      const item = document.createElement("li");
      const detail = document.createElement("p");
      detail.textContent = `${failure.title || "Video"}: ${failure.detail || "Download failed"}`;
      item.append(detail);
      if (failure.video_id) {
        const link = document.createElement("a");
        link.href = `/watch/${encodeURIComponent(failure.video_id)}`;
        link.textContent = "Open video and retry";
        item.append(link);
      }
      list.append(item);
    }
    panel.append(list);
  }
  return panel;
}

async function pollDownloadJob(jobId, label) {
  while (true) {
    const response = await fetch(`/api/download/jobs/${encodeURIComponent(jobId)}`);
    const job = await parseJsonResponse(response);
    if (!["queued", "running", "completed", "failed"].includes(job.status)) {
      throw new Error("The download status could not be read. Retry or reconnect after checking the server.");
    }

    if (job.status === "completed") {
      return job;
    }
    if (job.status === "failed") {
      throw new Error(job.error || "Download job failed");
    }

    if (job.total > 1) {
      showToast(`${label}: ${job.done}/${job.total}`);
    }

    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
}

async function startSingleRetry(button) {
  const videoId = button.getAttribute("data-video-id");
  if (!videoId) return;

  setButtonBusy(button, true, "Queued...");
  try {
    const response = await fetch(`/api/download/missing/${encodeURIComponent(videoId)}`, {
      method: "POST",
    });
    const payload = await parseJsonResponse(response);
    showToast("Download job started");

    const result = await pollDownloadJob(payload.job_id, "Retrying");
    if (result.ok > 0) {
      showToast("Download finished. Refreshing...");
      setTimeout(() => window.location.reload(), 900);
      return;
    }

    const last = Array.isArray(result.results) && result.results.length
      ? result.results[result.results.length - 1]
      : null;
    const detail = last?.detail || "No media downloaded";
    showTaskFeedback(button, `${detail} You can use Try download to retry.`);
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
    showTaskFeedback(button, `${msg} You can retry with the download button.`);
    showToast(msg);
  } finally {
    setButtonBusy(button, false);
  }
}

function buildBulkRetryUrl(button) {
  const query = new URLSearchParams();
  const q = button.getAttribute("data-q") || "";
  const source = button.getAttribute("data-source") || "";
  const collectionName = button.getAttribute("data-collection-name") || "";

  if (q) query.set("q", q);
  if (source) query.set("source", source);
  if (collectionName) query.set("collection_name", collectionName);

  const filters = new URLSearchParams(button.getAttribute("data-filter-query") || "");
  filters.forEach((value, name) => query.set(name, value));

  const qs = query.toString();
  return qs ? `/api/download/missing/all?${qs}` : "/api/download/missing/all";
}

function validateFilterRanges(form) {
  form.querySelectorAll("[data-filter-range]").forEach((range) => {
    const [minimum, maximum] = range.querySelectorAll("input");
    const reversed = minimum.value !== "" && maximum.value !== ""
      && Number(minimum.value) > Number(maximum.value);
    maximum.setCustomValidity(reversed ? "The maximum must be greater than or equal to the minimum." : "");
  });
}

document.querySelectorAll("[data-video-filters]").forEach((form) => {
  form.addEventListener("input", () => validateFilterRanges(form));
  form.addEventListener("submit", (event) => {
    validateFilterRanges(form);
    if (!form.reportValidity()) event.preventDefault();
  });
});

async function startBulkRetry(button) {
  if (!window.confirm("Start download retry for all metadata-only matches on this view?")) {
    return;
  }

  setButtonBusy(button, true, "Queued...");
  try {
    const response = await fetch(buildBulkRetryUrl(button), { method: "POST" });
    const payload = await parseJsonResponse(response);
    showToast(`Queued ${payload.total} items`);

    const result = await pollDownloadJob(payload.job_id, "Bulk retry");
    showToast(`Done: ${result.ok}/${result.total} downloaded`);
    if (result.failed > 0) {
      const failures = Array.isArray(result.failures)
        ? result.failures
        : (Array.isArray(result.results) ? result.results : []).filter((item) => !item.ok);
      const panel = showTaskFeedback(
        button,
        `${result.ok}/${result.total} downloaded; ${result.failed} failed. Recent failures are listed below. Retry individual videos, or run the batch again for remaining missing media.`,
        failures,
      );
      const refresh = document.createElement("a");
      refresh.href = window.location.href;
      refresh.textContent = "Refresh library";
      panel.append(refresh);
    } else if (result.ok > 0) {
      setTimeout(() => window.location.reload(), 1100);
    }
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
    showTaskFeedback(button, `${msg} Retry the batch once the problem is resolved.`);
    showToast(msg);
  } finally {
    setButtonBusy(button, false);
  }
}

document.querySelectorAll("[data-download-missing-one]").forEach((button) => {
  button.addEventListener("click", () => {
    startSingleRetry(button);
  });
});

document.querySelectorAll("[data-download-missing-all]").forEach((button) => {
  button.addEventListener("click", () => {
    startBulkRetry(button);
  });
});

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function reindexProgressPercent(job) {
  const total = Number(job.collections_total || 0);
  const done = Number(job.collections_done || 0);

  if (total > 0) {
    const value = Math.round((done / total) * 100);
    return Math.max(0, Math.min(100, value));
  }

  return job.status === "completed" ? 100 : 0;
}

function reindexStatusText(job) {
  const status = String(job.status || "");
  if (status === "running") return "running";
  if (status === "queued") return "queued";
  if (status === "completed") return job.issue_count ? "completed with issues" : "completed";
  if (status === "failed") return "failed";
  return "idle";
}

function showReindexError(panel, message) {
  const errorNode = panel.querySelector("[data-reindex-error]");
  const textNode = panel.querySelector("[data-reindex-error-message]");
  if (errorNode) errorNode.hidden = false;
  if (textNode) textNode.textContent = message;
  setButtonBusy(panel.querySelector("[data-reindex-start]"), false);
}

function renderReindexJob(panel, job) {
  const startButton = panel.querySelector("[data-reindex-start]");
  const statusNode = panel.querySelector("[data-reindex-state]");
  const summaryNode = panel.querySelector("[data-reindex-summary]");
  const currentNode = panel.querySelector("[data-reindex-current]");
  const progressNode = panel.querySelector("[data-reindex-progress-fill]");
  const progressTrack = panel.querySelector(".reindex-progress-track");
  const logNode = panel.querySelector("[data-reindex-log]");

  if (!job) {
    if (statusNode) statusNode.textContent = "idle";
    if (summaryNode) summaryNode.textContent = "No reindex job yet.";
    if (currentNode) currentNode.textContent = "Ready.";
    if (progressNode) progressNode.style.width = "0%";
    if (progressTrack) progressTrack.setAttribute("aria-valuenow", "0");
    if (logNode) logNode.textContent = "";
    if (startButton) {
      if (!startButton.dataset.defaultLabel) {
        startButton.dataset.defaultLabel = startButton.textContent || "Run reindexing";
      }
      startButton.disabled = false;
      startButton.classList.remove("busy");
      startButton.textContent = startButton.dataset.defaultLabel;
    }
    return;
  }

  const totalCollections = Number(job.collections_total || 0);
  const doneCollections = Number(job.collections_done || 0);
  const visibleItems = Number(job.total_items || 0);
  const mediaFiles = Number(job.total_media || 0);
  const infoFiles = Number(job.total_info || 0);
  const percent = reindexProgressPercent(job);
  const isRunning = job.status === "running" || job.status === "queued";
  const issueCount = Number(job.issue_count || 0);
  const issuesNode = panel.querySelector("[data-reindex-issues]");
  const issueCountNode = panel.querySelector("[data-reindex-issue-count]");
  const issueList = panel.querySelector("[data-reindex-issue-list]");
  const errorNode = panel.querySelector("[data-reindex-error]");
  if (errorNode) errorNode.hidden = job.status !== "failed";
  if (job.status === "failed") showReindexError(panel, job.error || "Reindexing failed. Retry after resolving the problem.");
  if (issuesNode) {
    issuesNode.hidden = issueCount === 0;
    if (issueCount) issuesNode.open = true;
  }
  if (issueCountNode) issueCountNode.textContent = String(issueCount);
  if (issueList) {
    issueList.replaceChildren();
    for (const issue of (Array.isArray(job.issues) ? job.issues : [])) {
      const item = document.createElement("li");
      const path = document.createElement("code");
      path.textContent = issue.path || "Metadata file";
      const message = document.createElement("p");
      message.textContent = issue.message || "Could not read metadata";
      const action = document.createElement("p");
      action.textContent = `${issue.action || "Fix the file and run reindexing again."}${issue.retained ? " Previous catalog entry kept." : ""}`;
      item.append(path, message, action);
      issueList.append(item);
    }
  }

  if (statusNode) {
    statusNode.textContent = reindexStatusText(job);
  }

  if (summaryNode) {
    const parts = [
      `${doneCollections}/${totalCollections} collections`, `${visibleItems} visible items`,
      `${mediaFiles} media files`, `${infoFiles} info JSON`,
    ];
    for (const [field, label] of [
      ["files_read", "metadata read"], ["files_reused", "metadata reused"], ["files_removed", "metadata removed"],
    ]) {
      if (job[field] !== undefined && job[field] !== null) parts.push(`${Number(job[field])} ${label}`);
    }
    summaryNode.textContent = parts.join(" • ");
  }

  if (currentNode) {
    if (job.status === "failed" && job.error) {
      currentNode.textContent = `Error: ${job.error}`;
    } else if (job.phase === "publishing") {
      currentNode.textContent = "Publishing the completed catalog...";
    } else if (job.current_source && job.current_collection) {
      currentNode.textContent = `Current: ${job.current_source}/${job.current_collection}`;
    } else if (job.last_collection) {
      currentNode.textContent = String(job.last_collection);
    } else if (job.status === "completed") {
      currentNode.textContent = "Last run completed.";
    } else {
      currentNode.textContent = "Ready.";
    }
  }

  if (progressNode) {
    progressNode.style.width = `${percent}%`;
  }
  if (progressTrack) {
    progressTrack.setAttribute("aria-valuenow", String(percent));
  }

  if (logNode) {
    const lines = Array.isArray(job.logs)
      ? job.logs.map((line) => String(line?.message || "")).filter(Boolean)
      : [];
    logNode.textContent = lines.join("\n");
    logNode.scrollTop = logNode.scrollHeight;
  }

  if (startButton) {
    if (!startButton.dataset.defaultLabel) {
      startButton.dataset.defaultLabel = startButton.textContent || "Run reindexing";
    }
    startButton.disabled = isRunning;
    startButton.classList.toggle("busy", isRunning);
    startButton.textContent = isRunning ? "Reindexing..." : startButton.dataset.defaultLabel;
  }
}

async function pollReindexJob(panel, jobId) {
  while (true) {
    const response = await fetch(`/api/reindex/jobs/${encodeURIComponent(jobId)}`);
    const job = await parseJsonResponse(response);
    if (!["queued", "running", "completed", "failed"].includes(job.status)) {
      throw new Error("The reindex status could not be read. Use Run reindexing to reconnect or retry.");
    }
    renderReindexJob(panel, job);
    panel.dataset.reindexJobId = String(job.id || "");

    if (job.status === "completed") {
      return job;
    }
    if (job.status === "failed") {
      throw new Error(job.error || "Reindex job failed");
    }

    await delay(1500);
  }
}

function buildReindexUrl(panel) {
  const params = new URLSearchParams();
  const collection = panel.querySelector("[data-reindex-collection]")?.value || "";
  const separator = collection.indexOf("/");
  if (separator > 0 && separator < collection.length - 1) {
    params.set("source", collection.slice(0, separator));
    params.set("collection_name", collection.slice(separator + 1));
  }
  if (panel.querySelector("[data-reindex-full]")?.checked) params.set("full", "true");
  const query = params.toString();
  return `/api/reindex/start${query ? `?${query}` : ""}`;
}

function initReindexPanel(panel) {
  const startButton = panel.querySelector("[data-reindex-start]");
  if (!startButton) return;

  const existingJobId = panel.dataset.reindexJobId || "";

  if (existingJobId) {
    pollReindexJob(panel, existingJobId).catch((error) => {
      const msg = error instanceof Error ? error.message : String(error);
      showReindexError(panel, msg);
      showToast(msg);
    });
  } else {
    renderReindexJob(panel, null);
  }

  startButton.addEventListener("click", async () => {
    const ok = window.confirm(
      "Refresh the selected collections from your media folders? The current catalog stays available until the new index is ready."
    );
    if (!ok) return;

    setButtonBusy(startButton, true, "Starting...");
    try {
      const response = await fetch(buildReindexUrl(panel), {
        method: "POST",
      });
      const payload = await parseJsonResponse(response);
      const job = payload.job || null;
      const jobId = payload.job_id || job?.id || "";
      if (!jobId) {
        throw new Error("Missing reindex job id");
      }

      if (job) {
        renderReindexJob(panel, job);
      }

      if (payload.already_running) {
        showToast("Reindex is already running");
      } else {
        showToast("Reindex started");
      }

      const result = await pollReindexJob(panel, jobId);
      if (result.issue_count > 0) {
        showToast(`Reindex completed with ${result.issue_count} issues. Review the report below.`);
        return;
      }
      showToast(
        `Reindex done: ${Number(result.total_items || 0)} items, ${Number(result.total_media || 0)} media`
      );
      setTimeout(() => {
        window.location.reload();
      }, 1000);
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      showReindexError(panel, msg);
      showToast(msg);
    } finally {
      setButtonBusy(startButton, false);
    }
  });
}

document.querySelectorAll("[data-reindex-panel]").forEach((panel) => {
  initReindexPanel(panel);
});
