const artifactList = document.querySelector("#artifactList");
const artifactCount = document.querySelector("#artifactCount");
const artifactListStatus = document.querySelector("#artifactListStatus");
const artifactSearch = document.querySelector("#artifactSearch");
const categoryFilter = document.querySelector("#categoryFilter");
const refreshButton = document.querySelector("#refreshArtifacts");
const detailEmpty = document.querySelector("#detailEmpty");
const detailLoading = document.querySelector("#detailLoading");
const detailError = document.querySelector("#detailError");
const detailContent = document.querySelector("#detailContent");
const selectedArtifacts = new Set();

let artifacts = [];
let activeArtifactId = null;

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function makeElement(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function appendJsonValue(parent, value, depth = 0) {
  if (value !== null && typeof value === "object") {
    const details = makeElement("details", "json-group");
    const summary = makeElement(
      "summary",
      "",
      Array.isArray(value) ? `${value.length} items` : `${Object.keys(value).length} fields`,
    );
    details.append(summary);
    if (Array.isArray(value)) {
      value.forEach((item, index) => {
        const row = makeElement("div", "json-array-item");
        row.append(makeElement("span", "json-index", `#${index + 1}`));
        appendJsonValue(row, item, depth + 1);
        details.append(row);
      });
    } else {
      appendJsonFields(details, value, depth + 1);
    }
    parent.append(details);
    return;
  }

  const valueElement = makeElement(
    value === null ? "span" : typeof value === "string" ? "p" : "code",
    value === null ? "json-null" : "json-scalar",
    value === null ? "null" : typeof value === "string" ? value : String(value),
  );
  if (typeof value === "string" && value.includes("\n")) {
    valueElement.classList.add("json-multiline");
  }
  if (depth > 8) valueElement.textContent = "[nested value]";
  parent.append(valueElement);
}

function appendJsonFields(parent, value, depth = 0) {
  if (depth > 8) {
    parent.append(makeElement("p", "json-null", "Nested content omitted from this view."));
    return;
  }
  Object.entries(value).forEach(([key, item]) => {
    const row = makeElement("div", "json-field");
    row.append(makeElement("span", "json-key", key));
    appendJsonValue(row, item, depth);
    parent.append(row);
  });
}

function renderJson(content) {
  const section = makeElement("section", "content-section");
  section.append(makeElement("h3", "", "Recorded data"));
  if (content && typeof content === "object" && !Array.isArray(content)) {
    appendJsonFields(section, content);
  } else {
    appendJsonValue(section, content);
  }
  const raw = makeElement("details", "raw-content");
  raw.append(makeElement("summary", "", "View raw JSON"));
  raw.append(makeElement("pre", "", JSON.stringify(content, null, 2)));
  section.append(raw);
  return section;
}

function eventValue(event, field) {
  return event.data[field];
}

function renderEvent(event) {
  const data = event.data;
  const card = makeElement(
    "article",
    `event-card${event.handoff ? " event-passed" : ""}`,
  );
  const heading = makeElement("div", "event-heading");
  const title = makeElement("div", "event-title");
  title.append(
    makeElement("strong", "", data.stage || (data.event === "replan" ? "Replan" : "Run")),
    makeElement("span", "event-type", (data.event || "event").replaceAll("_", " ")),
  );
  heading.append(title);
  if (data.timestamp !== undefined) {
    const timestamp = typeof data.timestamp === "number"
      ? new Date(data.timestamp * 1000).toLocaleString()
      : formatDate(data.timestamp);
    heading.append(makeElement("time", "event-time", timestamp));
  }
  card.append(heading, makeElement("p", "event-summary", event.summary));

  if (event.handoff) {
    card.append(
      makeElement(
        "p",
        "handoff-note",
        "Handover: these outputs were merged into the shared context for dependent stages.",
      ),
    );
  }

  ["reason", "rationale", "error"].forEach((field) => {
    if (data[field]) {
      card.append(makeElement("p", "event-reason", `${field}: ${data[field]}`));
    }
  });

  ["inputs", "outputs"].forEach((field) => {
    if (data[field] === undefined) return;
    const details = makeElement("details", "event-data");
    details.append(
      makeElement(
        "summary",
        "",
        field === "inputs" ? "Context received" : "Stage outputs",
      ),
      makeElement("pre", "", JSON.stringify(eventValue(event, field), null, 2)),
    );
    card.append(details);
  });

  const extra = Object.fromEntries(
    Object.entries(data).filter(
      ([key]) =>
        !["stage", "event", "timestamp", "inputs", "outputs", "reason", "rationale", "error"].includes(key),
    ),
  );
  if (Object.keys(extra).length) {
    const details = makeElement("details", "event-data");
    details.append(
      makeElement("summary", "", "Other event details"),
      makeElement("pre", "", JSON.stringify(extra, null, 2)),
    );
    card.append(details);
  }
  return card;
}

function renderArtifactContent(artifact) {
  const content = document.querySelector("#artifactContent");
  content.replaceChildren();
  if (artifact.kind === "jsonl") {
    const timeline = makeElement("section", "content-section");
    const heading = makeElement("div", "timeline-heading");
    heading.append(
      makeElement("h3", "", "Run timeline"),
      makeElement("span", "count-badge", `${artifact.content.length} events`),
    );
    timeline.append(heading);
    if (artifact.content.length === 0) {
      timeline.append(makeElement("p", "json-null", "This log has no events."));
    } else {
      const list = makeElement("div", "event-timeline");
      artifact.content.forEach((event) => list.append(renderEvent(event)));
      timeline.append(list);
    }
    content.append(timeline);
  } else if (artifact.kind === "json" || artifact.kind === "backup") {
    content.append(renderJson(artifact.content));
  } else {
    const section = makeElement("section", "content-section");
    section.append(
      makeElement("h3", "", "Source diff"),
      makeElement("pre", "diff-content", artifact.content),
    );
    content.append(section);
  }
}

function setDetailState(state, message = "") {
  detailEmpty.hidden = state !== "empty";
  detailLoading.hidden = state !== "loading";
  detailError.hidden = state !== "error";
  detailContent.hidden = state !== "content";
  if (state === "error") detailError.textContent = message;
}

async function showArtifact(artifact) {
  activeArtifactId = artifact.id;
  selectedArtifacts.add(artifact.id);
  renderArtifactList();
  setDetailState("loading");
  try {
    const response = await fetch(`/api/artifacts/${encodeURIComponent(artifact.id)}`);
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(payload?.detail || `Could not load artifact (${response.status}).`);
    }

    document.querySelector("#detailCategory").textContent = payload.category;
    document.querySelector("#detailName").textContent = payload.name;
    document.querySelector("#detailPath").textContent = payload.path;
    document.querySelector("#detailDescription").textContent = payload.description;
    document.querySelector("#detailKind").textContent = payload.kind.toUpperCase();
    const meta = document.querySelector("#detailMeta");
    meta.replaceChildren(
      makeElement("span", "meta-chip", formatBytes(payload.size_bytes)),
      makeElement("span", "meta-chip", `Updated ${formatDate(payload.modified_at)}`),
    );
    renderArtifactContent(payload);
    setDetailState("content");
  } catch (error) {
    setDetailState("error", error.message);
  }
}

function renderArtifactList() {
  const query = artifactSearch.value.trim().toLowerCase();
  const category = categoryFilter.value;
  const visible = artifacts.filter((artifact) => {
    const matchesQuery = `${artifact.name} ${artifact.path} ${artifact.description} ${artifact.category}`
      .toLowerCase()
      .includes(query);
    return matchesQuery && (!category || artifact.category === category);
  });

  artifactList.replaceChildren();
  visible.forEach((artifact) => {
    const button = makeElement(
      "button",
      `artifact-row${selectedArtifacts.has(artifact.id) ? " active" : ""}`,
    );
    button.type = "button";
    button.setAttribute("aria-current", artifact.id === activeArtifactId ? "true" : "false");
    const top = makeElement("span", "artifact-row-top");
    top.append(
      makeElement("strong", "artifact-row-name", artifact.name),
      makeElement("span", "artifact-row-kind", artifact.kind.toUpperCase()),
    );
    button.append(
      top,
      makeElement("span", "artifact-row-category", artifact.category),
      makeElement("span", "artifact-row-description", artifact.description),
    );
    button.addEventListener("click", () => showArtifact(artifact));
    artifactList.append(button);
  });
  artifactListStatus.textContent = visible.length
    ? `${visible.length} shown`
    : "No matching artifacts.";
}

function populateCategories() {
  const categories = [...new Set(artifacts.map((artifact) => artifact.category))].sort();
  categoryFilter.replaceChildren(new Option("All groups", ""));
  categories.forEach((category) => categoryFilter.add(new Option(category, category)));
}

async function loadArtifacts(selectLatest = false) {
  refreshButton.disabled = true;
  artifactListStatus.textContent = "Loading files…";
  try {
    const response = await fetch("/api/artifacts");
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(payload?.detail || `Could not load artifacts (${response.status}).`);
    }
    artifacts = payload.artifacts;
    artifactCount.textContent = String(payload.count);
    populateCategories();
    renderArtifactList();
    if (selectLatest && artifacts.length) {
      const latestRun = artifacts.find(
        (artifact) =>
          artifact.category === "Audit and handovers" &&
          artifact.kind === "jsonl" &&
          artifact.name !== "approvals.jsonl",
      );
      await showArtifact(latestRun || artifacts[0]);
    }
  } catch (error) {
    setDetailState("error", error.message);
    artifactListStatus.textContent = "Could not load artifacts.";
  } finally {
    refreshButton.disabled = false;
  }
}

artifactSearch.addEventListener("input", renderArtifactList);
categoryFilter.addEventListener("change", renderArtifactList);
refreshButton.addEventListener("click", () => loadArtifacts(false));
loadArtifacts(true);
