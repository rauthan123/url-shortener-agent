const STORAGE_KEY = "shortly.recent-links.v1";
const HISTORY_LIMIT = 10;

const form = document.querySelector("#shortenForm");
const targetInput = document.querySelector("#targetUrl");
const aliasInput = document.querySelector("#customAlias");
const idempotencyInput = document.querySelector("#idempotencyKey");
const submitButton = document.querySelector("#submitButton");
const formMessage = document.querySelector("#formMessage");
const resultCard = document.querySelector("#resultCard");
const resultUrl = document.querySelector("#resultUrl");
const resultTarget = document.querySelector("#resultTarget");
const resultClicks = document.querySelector("#resultClicks");
const resultMessage = document.querySelector("#resultMessage");
const historyList = document.querySelector("#historyList");
const emptyHistory = document.querySelector("#emptyHistory");
const linkCount = document.querySelector("#linkCount");
const clearHistoryButton = document.querySelector("#clearHistory");
const aliasPrefix = document.querySelector("#aliasPrefix");

let recentLinks = [];
let activeResult = null;

aliasPrefix.textContent = `${window.location.host}/r/`;

function showFormMessage(message, kind = "error") {
  formMessage.textContent = message;
  formMessage.className = `form-message ${kind}`;
  formMessage.hidden = false;
}

function hideFormMessage() {
  formMessage.hidden = true;
  formMessage.textContent = "";
}

function getErrorMessage(payload, fallback) {
  if (typeof payload?.detail === "string") return payload.detail;
  if (Array.isArray(payload?.detail)) {
    return payload.detail.map((issue) => issue.msg).filter(Boolean).join(" ");
  }
  return fallback;
}

async function readResponse(response) {
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(getErrorMessage(payload, `Request failed (${response.status}).`));
  }
  return payload;
}

function saveHistory() {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(recentLinks));
}

function loadHistory() {
  const stored = localStorage.getItem(STORAGE_KEY);
  if (!stored) return [];

  const parsed = JSON.parse(stored);
  if (!Array.isArray(parsed)) {
    throw new Error("Saved link history is in an unexpected format. Clear it to continue.");
  }
  return parsed
    .filter(
      (item) =>
        item &&
        typeof item.code === "string" &&
        typeof item.short_url === "string" &&
        typeof item.target_url === "string",
    )
    .slice(0, HISTORY_LIMIT);
}

function shortPath(code) {
  return `/r/${encodeURIComponent(code)}`;
}

function setStatsText(element, clicks) {
  element.textContent = `${clicks} ${clicks === 1 ? "click" : "clicks"}`;
}

function makeHistoryRow(item) {
  const row = document.createElement("article");
  row.className = "history-item";

  const main = document.createElement("div");
  main.className = "history-main";

  const short = document.createElement("a");
  short.className = "history-short";
  short.href = shortPath(item.code);
  short.target = "_blank";
  short.rel = "noreferrer";
  short.textContent = item.short_url;

  const openIcon = document.createElement("span");
  openIcon.textContent = "↗";
  openIcon.setAttribute("aria-hidden", "true");
  short.append(openIcon);

  const target = document.createElement("p");
  target.className = "history-target";
  target.textContent = item.target_url;
  target.title = item.target_url;
  main.append(short, target);

  const meta = document.createElement("div");
  meta.className = "history-meta";

  const clicks = document.createElement("span");
  clicks.className = "history-clicks";
  clicks.textContent = "Loading…";
  clicks.dataset.code = item.code;

  const actions = document.createElement("div");
  actions.className = "history-actions";

  const copyButton = document.createElement("button");
  copyButton.className = "history-action";
  copyButton.type = "button";
  copyButton.textContent = "Copy";
  copyButton.addEventListener("click", () => copyLink(item.short_url, copyButton));

  const statsButton = document.createElement("button");
  statsButton.className = "history-action";
  statsButton.type = "button";
  statsButton.textContent = "↻ Stats";
  statsButton.addEventListener("click", () =>
    refreshHistoryStats(item.code, clicks, statsButton),
  );

  actions.append(copyButton, statsButton);
  meta.append(clicks, actions);
  row.append(main, meta);
  return row;
}

function renderHistory() {
  historyList.replaceChildren(...recentLinks.map(makeHistoryRow));
  linkCount.textContent = String(recentLinks.length);
  emptyHistory.hidden = recentLinks.length > 0;
  clearHistoryButton.hidden = recentLinks.length === 0;
  recentLinks.forEach((item) => {
    const count = historyList.querySelector(
      `[data-code="${CSS.escape(item.code)}"]`,
    );
    if (count) refreshHistoryStats(item.code, count);
  });
}

async function refreshHistoryStats(code, countElement, button) {
  if (button) {
    button.disabled = true;
    button.textContent = "…";
  }
  try {
    const stats = await readResponse(
      await fetch(`/urls/${encodeURIComponent(code)}/stats`),
    );
    setStatsText(countElement, stats.clicks);
  } catch (error) {
    countElement.textContent = "Unavailable";
    countElement.title = error.message;
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = "↻ Stats";
    }
  }
}

async function refreshActiveStats() {
  if (!activeResult) return;
  resultMessage.textContent = "Updating…";
  try {
    const stats = await readResponse(
      await fetch(`/urls/${encodeURIComponent(activeResult.code)}/stats`),
    );
    resultClicks.textContent = String(stats.clicks);
    resultMessage.textContent = "Stats are up to date.";
    const historyCount = historyList.querySelector(
      `[data-code="${CSS.escape(activeResult.code)}"]`,
    );
    if (historyCount) setStatsText(historyCount, stats.clicks);
  } catch (error) {
    resultMessage.textContent = error.message;
  }
}

async function copyLink(value, button) {
  const originalContent = button.innerHTML;
  const originalLabel = button.getAttribute("aria-label");
  try {
    await navigator.clipboard.writeText(value);
    button.textContent = "Copied!";
    if (originalLabel) button.setAttribute("aria-label", "Copied to clipboard");
    window.setTimeout(() => {
      button.innerHTML = originalContent;
      if (originalLabel) button.setAttribute("aria-label", originalLabel);
    }, 1400);
  } catch {
    showFormMessage("Could not access the clipboard. Select and copy the link instead.");
  }
}

function showResult(item) {
  activeResult = item;
  resultUrl.href = shortPath(item.code);
  resultUrl.textContent = item.short_url;
  resultTarget.textContent = item.target_url;
  resultClicks.textContent = "0";
  resultMessage.textContent = "";
  resultCard.hidden = false;
  resultCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  hideFormMessage();

  const targetUrl = targetInput.value.trim();
  try {
    const parsedUrl = new URL(targetUrl);
    if (!["http:", "https:"].includes(parsedUrl.protocol)) {
      throw new Error("Enter a URL that starts with http:// or https://.");
    }
  } catch (error) {
    showFormMessage(
      error instanceof TypeError
        ? "Enter a valid destination URL, including https://."
        : error.message,
    );
    targetInput.focus();
    return;
  }

  const customAlias = aliasInput.value.trim();
  if (customAlias && !/^[A-Za-z0-9_-]{1,48}$/.test(customAlias)) {
    showFormMessage("Custom endings can use letters, numbers, dashes, and underscores.");
    aliasInput.focus();
    return;
  }

  const payload = { target_url: targetUrl };
  if (customAlias) payload.custom_alias = customAlias;

  const headers = { "Content-Type": "application/json" };
  const idempotencyKey = idempotencyInput.value.trim();
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;

  submitButton.disabled = true;
  submitButton.querySelector("span").textContent = "Creating your link…";
  try {
    const created = await readResponse(
      await fetch("/urls", {
        method: "POST",
        headers,
        body: JSON.stringify(payload),
      }),
    );
    const item = {
      code: created.code,
      short_url: created.short_url,
      target_url: created.target_url,
    };
    recentLinks = [
      item,
      ...recentLinks.filter((link) => link.code !== item.code),
    ].slice(0, HISTORY_LIMIT);

    try {
      saveHistory();
    } catch {
      showFormMessage(
        "Link created, but browser storage is unavailable; it won’t be saved to recent links.",
        "success",
      );
    }
    renderHistory();
    showResult(item);
  } catch (error) {
    showFormMessage(error.message);
  } finally {
    submitButton.disabled = false;
    submitButton.querySelector("span").textContent = "Shorten URL";
  }
});

document.querySelector("#copyResult").addEventListener("click", (event) => {
  if (activeResult) copyLink(activeResult.short_url, event.currentTarget);
});

document.querySelector("#refreshResult").addEventListener("click", refreshActiveStats);

clearHistoryButton.addEventListener("click", () => {
  try {
    localStorage.removeItem(STORAGE_KEY);
    recentLinks = [];
    resultCard.hidden = true;
    activeResult = null;
    renderHistory();
    hideFormMessage();
  } catch {
    showFormMessage("Could not clear saved history in this browser.");
  }
});

try {
  recentLinks = loadHistory();
  renderHistory();
} catch (error) {
  showFormMessage(error.message);
}
