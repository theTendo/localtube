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
    data = {};
  }
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : `Request failed (${response.status})`;
    throw new Error(detail);
  }
  return data;
}

async function pollDownloadJob(jobId, label) {
  while (true) {
    const response = await fetch(`/api/download/jobs/${encodeURIComponent(jobId)}`);
    const job = await parseJsonResponse(response);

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
    showToast(detail);
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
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

  const qs = query.toString();
  return qs ? `/api/download/missing/all?${qs}` : "/api/download/missing/all";
}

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
    if (result.ok > 0) {
      setTimeout(() => window.location.reload(), 1100);
    }
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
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
  if (status === "completed") return "completed";
  if (status === "failed") return "failed";
  return "idle";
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

  if (statusNode) {
    statusNode.textContent = reindexStatusText(job);
  }

  if (summaryNode) {
    summaryNode.textContent = `${doneCollections}/${totalCollections} collections • ${visibleItems} visible items • ${mediaFiles} media files • ${infoFiles} info JSON`;
  }

  if (currentNode) {
    if (job.status === "failed" && job.error) {
      currentNode.textContent = `Error: ${job.error}`;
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

function initReindexPanel(panel) {
  const startButton = panel.querySelector("[data-reindex-start]");
  if (!startButton) return;

  const existingJobId = panel.dataset.reindexJobId || "";

  if (existingJobId) {
    pollReindexJob(panel, existingJobId).catch((error) => {
      const msg = error instanceof Error ? error.message : String(error);
      showToast(msg);
    });
  } else {
    renderReindexJob(panel, null);
  }

  startButton.addEventListener("click", async () => {
    const ok = window.confirm(
      "Reindex will rebuild the whole DB and replace current index data. Continue?"
    );
    if (!ok) return;

    setButtonBusy(startButton, true, "Starting...");
    try {
      const response = await fetch("/api/reindex/start", {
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
      showToast(
        `Reindex done: ${Number(result.total_items || 0)} items, ${Number(result.total_media || 0)} media`
      );
      setTimeout(() => {
        window.location.reload();
      }, 1000);
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      showToast(msg);
    } finally {
      if (!startButton.disabled) {
        setButtonBusy(startButton, false);
      }
    }
  });
}

document.querySelectorAll("[data-reindex-panel]").forEach((panel) => {
  initReindexPanel(panel);
});
