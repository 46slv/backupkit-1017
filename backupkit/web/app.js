"use strict";

const state = {
  config: null,
  dest: "J:\\",
  volumes: [],
  selected: null,
  folders: [],
  plan: null,
  busy: false,
  scanToken: 0,
};

const $ = (id) => document.getElementById(id);
const ui = {};

const STATUS = new Set(["complete", "partial", "missing", "unknown"]);
const REASON_JA = {
  backup_dir_missing: "保存先がまだありません",
  backup_dir_empty: "保存先が空です",
  fingerprint_match: "前回の指紋と一致",
  fingerprint_changed: "前回の指紋から差分あり",
  manifest_missing: "マニフェストなし（中断/部分）",
  manifest_not_complete: "マニフェストが未完了",
  manifest_invalid_json: "マニフェスト JSON が不正",
  manifest_schema_mismatch: "マニフェスト形式が不明",
  payload_missing: "files フォルダがありません",
  state_in_progress: "コピー中（中断の可能性）",
  state_failed: "前回のコピーが失敗",
  current_fingerprint_not_computed: "指紋は未計算（再スキャンで判定）",
  destination_unavailable: "保存先ドライブが未接続",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function safeStatus(status) {
  return STATUS.has(status) ? status : "unknown";
}

function statusChip(status, label) {
  const value = safeStatus(status);
  return el("span", `status-chip ${value}`, label || value);
}

function fmtBytes(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v.toLocaleString("ja-JP", { maximumFractionDigits: i === 0 ? 0 : 1 })} ${units[i]}`;
}

function fmtCount(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("ja-JP") : "—";
}

function fmtGB(value) {
  const n = Number(value);
  return Number.isFinite(n) ? `${n.toLocaleString("ja-JP", { maximumFractionDigits: 1 })} GB` : "— GB";
}

function fmtDate(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("ja-JP", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  });
}

function maskSerial(serial) {
  const text = String(serial || "");
  if (text.length <= 4) return text || "—";
  return text.slice(0, 4) + "••••";
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    cache: "no-store",
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  let data = null;
  try {
    data = await response.json();
  } catch {
    throw new Error(`サーバー応答を読めません (HTTP ${response.status})`);
  }
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

function toast(message, kind = "") {
  ui.toast.textContent = message;
  ui.toast.className = `toast show ${kind}`.trim();
  window.clearTimeout(toast.timer);
  toast.timer = window.setTimeout(() => {
    ui.toast.className = "toast";
  }, 4200);
}

function addActivity(text, detail = "", kind = "info") {
  const empty = ui.activityList.querySelector(".activity-empty");
  if (empty) empty.remove();
  const item = el("div", "activity-item");
  const time = el("span", "activity-time", new Date().toLocaleTimeString("ja-JP", { hour12: false }));
  const dot = el("span", `activity-dot ${kind}`);
  const body = el("div", "activity-text", text);
  if (detail) {
    body.appendChild(document.createElement("br"));
    body.appendChild(el("small", "", detail));
  }
  item.append(time, dot, body);
  ui.activityList.prepend(item);
  while (ui.activityList.children.length > 40) {
    ui.activityList.lastElementChild.remove();
  }
}

function setJobState(text, busy) {
  ui.jobState.replaceChildren();
  if (busy) ui.jobState.appendChild(el("span", "spinner"));
  ui.jobState.appendChild(document.createTextNode(text));
  ui.jobState.classList.toggle("busy", Boolean(busy));
}

function setBusy(busy, text = "") {
  state.busy = busy;
  setJobState(busy ? (text || "処理中…") : "待機中", busy);
  updateButtons();
}

function updateButtons() {
  const hasSource = Boolean(state.selected) && state.folders.length > 0;
  const idle = !state.busy;
  ui.scanBtn.disabled = !idle;
  ui.planBtn.disabled = !idle || !hasSource;
  ui.dryBtn.disabled = !idle || !hasSource;
  ui.destApply.disabled = !idle;
  ui.destDefault.disabled = !idle;
  const canRun = idle && state.plan && state.plan.action !== "skip";
  ui.runBtn.disabled = !canRun;
}

function resetPlan() {
  state.plan = null;
  ui.planPanel.hidden = true;
  ui.metricVerdict.textContent = "—";
  ui.metricVerdict.className = "metric-value status-text unknown";
  ui.metricReason.textContent = "プラン未作成";
  ui.metricAction.textContent = "—";
  ui.metricActionSub.textContent = "plan で確認";
  ui.metricFiles.textContent = "—";
  ui.metricFolders.textContent = "0 フォルダ";
  ui.metricBytes.textContent = "—";
  ui.metricLatest.textContent = "最新 mtime: —";
  ui.planRows.replaceChildren();
  ui.planWarnings.replaceChildren();
  ui.fpKey.textContent = "—";
  ui.commands.textContent = "—";
  updateButtons();
}

function destinationLetter() {
  const match = /^([A-Za-z]):/.exec(String(state.dest || "").trim());
  return match ? match[1].toUpperCase() : null;
}

function destinationRoots() {
  if (!state.config) return [];
  return [state.config.default_destination, ...(state.config.secondary_destinations || [])];
}

function isDestinationDrive(letter) {
  return destinationRoots().some((root) => String(root).toUpperCase().startsWith(`${letter}:`));
}

function renderDestInfo() {
  ui.destInput.value = state.dest;
  const letter = destinationLetter();
  const volume = state.volumes.find((v) => v.letter === letter);
  ui.destState.replaceChildren();
  if (volume) {
    ui.destState.appendChild(statusChip("complete", `${letter}: 接続OK`));
    ui.destFree.textContent = `空き ${fmtGB(volume.free_gb)} / ${fmtGB(volume.total_gb)}`;
  } else {
    ui.destState.appendChild(statusChip("unknown", letter ? `${letter}: 未接続` : "未入力"));
    ui.destFree.textContent = "空き容量: —";
  }
}

function appendBusChips(container, volume) {
  if (volume.is_usb) container.appendChild(el("span", "chip usb", "USB"));
  if (volume.bus_type_name && !(volume.is_usb && volume.bus_type_name === "USB")) {
    container.appendChild(el("span", "chip", volume.bus_type_name));
  }
}

function renderVolumes() {
  ui.volumeList.replaceChildren();
  if (!state.volumes.length) {
    const empty = el("div", "empty-state", "");
    empty.append(el("p", "", "接続ドライブが見つかりません。USB/カメラを接続して再スキャンしてください。"));
    ui.volumeList.appendChild(empty);
    return;
  }
  for (const volume of state.volumes) {
    const card = el("button", "volume-card");
    card.type = "button";
    card.dataset.letter = volume.letter;
    card.setAttribute("aria-pressed", state.selected?.letter === volume.letter ? "true" : "false");
    if (state.selected?.letter === volume.letter) card.classList.add("selected");

    card.appendChild(el("div", "volume-letter", `${volume.letter}:`));

    const body = el("div", "volume-body");
    const top = el("div", "volume-top");
    top.appendChild(el("span", "volume-name", volume.label || "(no label)"));
    appendBusChips(top, volume);
    if (volume.camera?.is_camera) top.appendChild(el("span", "chip camera", "カメラ"));

    const meta = el("div", "volume-meta",
      `${fmtGB(volume.total_gb)} · 空き ${fmtGB(volume.free_gb)} · ${volume.filesystem || "FS?"}`);
    const bar = el("div", "volume-bar");
    const progress = el("progress", "vol-progress");
    progress.max = Math.max(1, Number(volume.total_gb) || 1);
    progress.value = Math.max(0, Number(volume.used_gb) || 0);
    bar.appendChild(progress);

    const foot = el("div", "volume-foot");
    foot.appendChild(el("span", "volume-serial", `serial ${maskSerial(volume.serial)}`));
    foot.appendChild(statusChip(volume.backup?.status, volume.backup?.verdict));

    body.append(top, meta, bar, foot);
    card.appendChild(body);
    card.addEventListener("click", () => selectVolume(volume.letter));
    ui.volumeList.appendChild(card);
  }
}

function cameraFolders(volume) {
  return Array.isArray(volume?.camera?.folders) ? volume.camera.folders.slice() : [];
}

function selectVolume(letter, keepPlan = false) {
  const volume = state.volumes.find((v) => v.letter === letter);
  if (!volume) return;
  state.selected = volume;
  const folders = cameraFolders(volume);
  state.folders = folders;
  if (!keepPlan) resetPlan();
  renderVolumes();
  renderSource();
  renderDestInfo();
  updateButtons();
}

function toggleFolder(path, checked) {
  if (checked) {
    if (!state.folders.includes(path)) state.folders.push(path);
  } else {
    state.folders = state.folders.filter((item) => item !== path);
  }
  resetPlan();
  renderSource();
  updateButtons();
}

function renderSource() {
  ui.sourceHead.replaceChildren();
  ui.folderList.replaceChildren();
  const volume = state.selected;
  if (!volume) {
    ui.sourceBadge.textContent = "ドライブ未選択";
    ui.sourceHead.appendChild(el("p", "source-empty", "左の一覧からカメラボリュームを選択してください。"));
    updateButtons();
    return;
  }
  ui.sourceBadge.textContent = `${volume.letter}: ${volume.label || "(no label)"}`;

  const title = el("p", "source-title");
  title.appendChild(el("strong", "", `${volume.letter}: ${volume.label || "(no label)"}`));
  appendBusChips(title, volume);
  if (volume.camera?.is_camera) title.appendChild(el("span", "chip camera", "カメラ判定"));
  ui.sourceHead.appendChild(title);

  const sub = el("p", "source-sub",
    `${fmtGB(volume.total_gb)} / 空き ${fmtGB(volume.free_gb)} / 判定: ${volume.backup?.verdict || "不明"}`);
  ui.sourceHead.appendChild(sub);
  if (volume.camera?.reasons?.length) {
    ui.sourceHead.appendChild(el("p", "source-sub", `検出理由: ${volume.camera.reasons.join(" / ")}`));
  }

  const folders = cameraFolders(volume);
  if (!folders.length) {
    const label = el("label", "folder-option whole-drive");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = state.folders.includes(volume.root);
    input.addEventListener("change", () => toggleFolder(volume.root, input.checked));
    label.appendChild(input);
    label.appendChild(el("span", "folder-path", `${volume.root} （ドライブ全体）`));
    ui.folderList.appendChild(label);
    ui.sourceHead.appendChild(el("p", "source-sub",
      "カメラフォルダ（DCIM 等）は未検出です。全体を対象にする場合のみチェックしてください。"));
    return;
  }

  for (const folder of folders) {
    const label = el("label", "folder-option");
    if (state.folders.includes(folder)) label.classList.add("checked");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = state.folders.includes(folder);
    input.addEventListener("change", () => {
      label.classList.toggle("checked", input.checked);
      toggleFolder(folder, input.checked);
    });
    label.appendChild(input);
    label.appendChild(el("span", "folder-path", folder));
    ui.folderList.appendChild(label);
  }
}

async function scan() {
  if (state.busy) return;
  const token = ++state.scanToken;
  setBusy(true, "スキャン中…");
  addActivity("スキャン", `保存先 ${state.dest}`, "info");
  try {
    const query = new URLSearchParams({ dest: state.dest });
    const data = await api(`/api/scan?${query.toString()}`);
    if (token !== state.scanToken) return;
    state.volumes = data.volumes || [];
    renderVolumes();

    const previous = state.selected?.letter;
    let next = previous && state.volumes.find((v) => v.letter === previous);
    if (!next) {
      next = state.volumes.find((v) => v.camera?.is_camera && v.is_usb && !isDestinationDrive(v.letter))
        || state.volumes.find((v) => v.camera?.is_camera)
        || state.volumes.find((v) => !isDestinationDrive(v.letter))
        || state.volumes[0];
    }
    if (next) selectVolume(next.letter);
    renderDestInfo();
    addActivity("スキャン完了", `${state.volumes.length} ボリュームを検出`, "ok");
  } catch (error) {
    addActivity("スキャン失敗", error.message, "err");
    toast(error.message, "error");
    ui.volumeList.replaceChildren();
    ui.volumeList.appendChild(el("div", "empty-state", "スキャンに失敗しました。"));
  } finally {
    if (token === state.scanToken) setBusy(false);
  }
}

async function waitForJob(jobId, label) {
  for (;;) {
    await sleep(800);
    const data = await api(`/api/job?id=${encodeURIComponent(jobId)}`);
    const job = data.job;
    if (job.status !== "running") return job;
    setJobState(`${label}…`, true);
  }
}

async function startJob(path, payload, label) {
  setBusy(true, `${label}中…`);
  addActivity(label, "開始", "info");
  try {
    const started = await api(path, { method: "POST", body: JSON.stringify(payload) });
    const job = await waitForJob(started.job.id, label);
    if (job.status === "failed") {
      addActivity(`${label} 失敗`, job.error || "不明なエラー", "err");
      toast(job.error || `${label} に失敗しました`, "error");
      return null;
    }
    addActivity(`${label} 完了`, "", "ok");
    return job;
  } catch (error) {
    addActivity(`${label} 失敗`, error.message, "err");
    toast(error.message, "error");
    return null;
  } finally {
    setBusy(false);
  }
}

function selectionPayload() {
  return {
    dest: state.dest,
    drive: state.selected?.letter,
    sources: state.folders.slice(),
  };
}

async function makePlan() {
  if (!state.selected) {
    toast("先にボリュームを選択してください", "error");
    return;
  }
  if (!state.folders.length) {
    toast("バックアップ対象フォルダを選択してください", "error");
    return;
  }
  const job = await startJob("/api/plan", selectionPayload(), "プラン作成");
  if (!job) return;
  state.plan = job.result;
  renderPlan(job.result);
  addActivity("プラン", `${job.result.action_ja} / ${job.result.destination?.verdict || "?"}`, "info");
}

function translateReason(reason) {
  if (!reason) return "";
  if (reason.startsWith("state_")) return REASON_JA[reason] || "状態ファイルが未完了";
  return REASON_JA[reason] || reason;
}

function renderPlan(data) {
  state.plan = data;
  ui.planPanel.hidden = false;
  const destination = data.destination || {};
  const status = safeStatus(destination.status);
  const totals = data.totals || {};
  const fp = data.fingerprint || {};

  ui.metricVerdict.textContent = destination.verdict || "不明";
  ui.metricVerdict.className = `metric-value status-text ${status}`;
  ui.metricReason.textContent = translateReason(destination.reason) || "—";
  ui.metricAction.textContent = data.action_ja || data.action || "—";
  ui.metricActionSub.textContent = data.action === "skip"
    ? "コピー不要"
    : `plan 終了コード ${data.exit_code}`;
  ui.metricFiles.textContent = fmtCount(totals.file_count);
  ui.metricFolders.textContent = `${data.items?.length || 0} フォルダ`;
  ui.metricBytes.textContent = fmtBytes(totals.bytes);
  ui.metricLatest.textContent = `最新 mtime: ${fmtDate(fp.latest_mtime)}`;

  ui.planStamp.textContent = `generated ${fmtDate(data.generated_at)}`;

  ui.planWarnings.replaceChildren();
  for (const warning of data.warnings || []) {
    ui.planWarnings.appendChild(el("div", "warning-item", warning));
  }

  ui.planRows.replaceChildren();
  for (const item of data.items || []) {
    const row = document.createElement("tr");
    const source = el("td", "path", item.source);
    const target = el("td", "path", item.target);
    const files = el("td", "num", fmtCount(item.file_count));
    const bytes = el("td", "num", fmtBytes(item.bytes));
    row.append(source, target, files, bytes);
    ui.planRows.appendChild(row);
  }
  if (!(data.items || []).length) {
    const row = document.createElement("tr");
    const cell = el("td", "path", "対象フォルダがありません。");
    cell.colSpan = 4;
    row.appendChild(cell);
    ui.planRows.appendChild(row);
  }

  ui.fpKey.textContent = fp.key || "—";
  ui.fpKey.title = fp.key || "";
  ui.commands.textContent = (data.commands || [])
    .map((command) => command.map((part) => (String(part).includes(" ") ? `"${part}"` : part)).join(" "))
    .join("\n") || "—";
  updateButtons();
}

async function dryRun() {
  if (!state.plan) {
    toast("先にプランを作成してください", "error");
    return;
  }
  const payload = { ...selectionPayload(), dry_run: true, confirm: false };
  const job = await startJob("/api/run", payload, "ドライラン");
  if (!job) return;
  const result = job.result || {};
  if (result.plan) renderPlan(result.plan);
  const count = (result.commands || []).length;
  addActivity("ドライラン", `${count} コマンド / 書込みなし`, "info");
  toast(`ドライラン完了: ${count} コマンド（コピーしていません）`, "ok");
}

function openConfirm() {
  if (!state.plan || state.plan.action === "skip") return;
  const destination = state.plan.destination || {};
  const totals = state.plan.totals || {};
  ui.confirmText.replaceChildren();
  ui.confirmText.append(
    document.createTextNode("保存先 "),
    el("code", "", destination.backup_dir || state.dest),
    document.createTextNode(
      ` へ ${fmtCount(totals.file_count)} ファイル / ${fmtBytes(totals.bytes)} をコピーします。既存ファイルは削除しません。`
    )
  );
  ui.confirmCheck.checked = false;
  ui.confirmRun.disabled = true;
  ui.confirmDialog.showModal();
}

async function executeRun() {
  if (!ui.confirmCheck.checked) return;
  ui.confirmDialog.close();
  const payload = { ...selectionPayload(), dry_run: false, confirm: true };
  const job = await startJob("/api/run", payload, "バックアップ実行");
  if (!job) return;
  const result = job.result || {};
  if (result.ok) {
    addActivity("バックアップ成功", result.manifest_path || "", "ok");
    toast("バックアップが完了しました", "ok");
    resetPlan();
    await scan();
  } else {
    addActivity("バックアップ失敗", result.error || "robocopy エラー", "err");
    toast(result.error || "バックアップに失敗しました", "error");
    await scan();
  }
}

async function applyDestination() {
  const value = ui.destInput.value.trim();
  if (!value) {
    toast("保存先を入力してください", "error");
    return;
  }
  state.dest = value;
  resetPlan();
  await scan();
}

function bind() {
  ui.scanBtn = $("scanBtn");
  ui.volumeList = $("volumeList");
  ui.destInput = $("destInput");
  ui.destOptions = $("destOptions");
  ui.destApply = $("destApply");
  ui.destDefault = $("destDefault");
  ui.destState = $("destState");
  ui.destFree = $("destFree");
  ui.sourceBadge = $("sourceBadge");
  ui.sourceHead = $("sourceHead");
  ui.folderList = $("folderList");
  ui.metricVerdict = $("metricVerdict");
  ui.metricReason = $("metricReason");
  ui.metricAction = $("metricAction");
  ui.metricActionSub = $("metricActionSub");
  ui.metricFiles = $("metricFiles");
  ui.metricFolders = $("metricFolders");
  ui.metricBytes = $("metricBytes");
  ui.metricLatest = $("metricLatest");
  ui.planBtn = $("planBtn");
  ui.dryBtn = $("dryBtn");
  ui.runBtn = $("runBtn");
  ui.jobState = $("jobState");
  ui.planPanel = $("planPanel");
  ui.planStamp = $("planStamp");
  ui.planWarnings = $("planWarnings");
  ui.planRows = $("planRows");
  ui.fpKey = $("fpKey");
  ui.commands = $("commands");
  ui.activityList = $("activityList");
  ui.clearActivity = $("clearActivity");
  ui.confirmDialog = $("confirmDialog");
  ui.confirmText = $("confirmText");
  ui.confirmCheck = $("confirmCheck");
  ui.confirmRun = $("confirmRun");
  ui.toast = $("toast");

  ui.scanBtn.addEventListener("click", scan);
  ui.destApply.addEventListener("click", applyDestination);
  ui.destDefault.addEventListener("click", () => {
    if (state.config) state.dest = state.config.default_destination;
    ui.destInput.value = state.dest;
    applyDestination();
  });
  ui.destInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      applyDestination();
    }
  });
  ui.planBtn.addEventListener("click", makePlan);
  ui.dryBtn.addEventListener("click", dryRun);
  ui.runBtn.addEventListener("click", openConfirm);
  ui.confirmCheck.addEventListener("change", () => {
    ui.confirmRun.disabled = !ui.confirmCheck.checked;
  });
  ui.confirmRun.addEventListener("click", executeRun);
  ui.clearActivity.addEventListener("click", () => {
    ui.activityList.replaceChildren(el("div", "activity-empty", "まだ操作はありません。"));
  });
}

async function init() {
  bind();
  try {
    const data = await api("/api/config");
    state.config = data.config;
    state.dest = data.config.default_destination || "J:\\";
    ui.destOptions.replaceChildren();
    for (const root of destinationRoots()) {
      const option = document.createElement("option");
      option.value = root;
      ui.destOptions.appendChild(option);
    }
    renderDestInfo();
    updateButtons();
    await scan();
  } catch (error) {
    toast(`初期化に失敗: ${error.message}`, "error");
    setBusy(false);
  }
}

document.addEventListener("DOMContentLoaded", init);
