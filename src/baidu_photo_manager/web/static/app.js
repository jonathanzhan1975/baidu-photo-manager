const state = {
  mediaPage: 1,
  mediaView: "grid",
  dedupPage: 1,
  selectedFsIds: new Set(),
  scanPollTimer: null,
  archivePollTimer: null,
};

function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(2)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

function escHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

async function apiJson(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `HTTP ${resp.status}`);
  }
  return data;
}

function setupTabs() {
  document.querySelectorAll("#nav-tabs .tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#nav-tabs .tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      const target = btn.dataset.tab;
      document.getElementById(`tab-${target}`).classList.add("active");
      if (target === "directories") loadDirectories();
      if (target === "media") loadMedia();
      if (target === "dedup") loadDedup();
      if (target === "export") loadOverview();
      if (target === "archive") loadArchiveStatus();
    });
  });
}

async function loadConfigStatus() {
  const data = await apiJson("/api/config/status");
  const el = document.getElementById("cred-status");
  if (data.configured) {
    el.textContent = `已保存凭据 (${data.mode})：BDUSS=${data.bduss_masked} | STOKEN=${data.stoken_masked}`;
  } else {
    el.textContent = "尚未配置百度网盘 Cookie 凭据";
  }
}

async function loadOverview() {
  const ov = await apiJson("/api/overview");
  const cards = [
    ["全盘媒体总数", ov.total_media],
    ["总占用体积", fmtBytes(ov.total_bytes)],
    ["照片总数", ov.photos_count],
    ["视频总数", ov.videos_count],
    ["Live Photo 伴随视频", ov.live_photos_count],
    ["疑似照片压缩包", ov.archives_count],
    ["已排除/去重跳过", ov.excluded_or_skipped_count],
    ["最终待保留", `${ov.effective_keep_count} (${fmtBytes(ov.effective_keep_bytes)})`],
  ];
  document.getElementById("overview-stats").innerHTML = cards
    .map(([lbl, num]) => `<div class="stat-card"><div class="lbl">${escHtml(lbl)}</div><div class="num">${escHtml(num)}</div></div>`)
    .join("");
  document.getElementById("export-summary").textContent =
    `当前待保留 ${ov.effective_keep_count} 个媒体文件（${fmtBytes(ov.effective_keep_bytes)}），已排除或去重跳过 ${ov.excluded_or_skipped_count} 个文件。`;
}

async function loadScanStatus() {
  const data = await apiJson("/api/scan/status");
  const box = document.getElementById("scan-status-box");
  if (!data.job) {
    box.textContent = "暂无扫描任务";
    return;
  }
  const j = data.job;
  box.innerHTML =
    `<div><strong>任务 ${escHtml(j.job_id)}</strong> | 模式：${escHtml(j.mode)} | 状态：<b>${escHtml(j.status)}</b> ${data.running ? "(运行中...)" : ""}</div>` +
    `<div>已发现：${Number(j.total_discovered || 0)}（照片 ${Number(j.photos_count || 0)}，视频 ${Number(j.videos_count || 0)}，压缩包 ${Number(j.archives_count || 0)}）| 已扫目录：${Number(j.dirs_scanned || 0)} | 失败目录：${Number(j.dirs_failed || 0)}</div>` +
    (j.last_error ? `<div style="color:#b91c1c">提示：${escHtml(j.last_error)}</div>` : "");
  if (data.running) {
    if (!state.scanPollTimer) {
      state.scanPollTimer = setInterval(async () => {
        await loadScanStatus();
        await loadOverview();
      }, 1500);
    }
  } else if (state.scanPollTimer) {
    clearInterval(state.scanPollTimer);
    state.scanPollTimer = null;
    await loadOverview();
  }
}

async function loadDirectories() {
  const search = document.getElementById("dir-search").value.trim();
  const hideExcluded = document.getElementById("dir-hide-excluded").checked;
  const depth = document.getElementById("dir-depth").value;
  const data = await apiJson(
    `/api/directories?search=${encodeURIComponent(search)}&hide_excluded=${hideExcluded}&depth=${depth}&limit=200`
  );
  const tbody = document.getElementById("dir-tbody");
  tbody.innerHTML = data.items
    .map((d) => {
      const pillCls = d.effective_action === "exclude" ? "exclude" : d.effective_action === "include" ? "include" : "";
      const safePath = escHtml(d.dir_path);
      return `<tr>
        <td><code>${safePath}</code></td>
        <td>${Number(d.total_count || 0)}</td>
        <td>${Number(d.photo_count || 0)}</td>
        <td>${Number(d.video_count || 0)}</td>
        <td>${Number(d.archive_count || 0)}</td>
        <td>${Number(d.small_junk_count || 0)}</td>
        <td>${escHtml(fmtBytes(d.total_bytes))}</td>
        <td><span class="pill ${pillCls}">${escHtml(d.effective_action)}</span></td>
        <td class="row">
          <button type="button" class="btn ok dir-rule-btn" data-dir-path="${safePath}" data-dir-action="include">纳管</button>
          <button type="button" class="btn danger dir-rule-btn" data-dir-path="${safePath}" data-dir-action="exclude">整目录排除</button>
          <button type="button" class="btn dir-rule-btn" data-dir-path="${safePath}" data-dir-action="unset">重置</button>
        </td>
      </tr>`;
    })
    .join("");
}

async function applyDirRule(dirPath, action) {
  await apiJson("/api/directories/rule", {
    method: "POST",
    body: JSON.stringify({ dir_path: dirPath, action }),
  });
  await loadDirectories();
  await loadOverview();
}

async function loadMedia() {
  const params = new URLSearchParams({
    media_kind: document.getElementById("f-kind").value,
    source_tag: document.getElementById("f-tag").value,
    decision: document.getElementById("f-decision").value,
    min_size: String((Number(document.getElementById("f-min-size").value || 0)) * 1024),
    inferred_ym: document.getElementById("f-ym").value.trim(),
    dir_prefix: document.getElementById("f-dir").value.trim(),
    search: document.getElementById("f-search").value.trim(),
    only_effective: String(document.getElementById("f-only-effective").checked),
    page: String(state.mediaPage),
    page_size: "40",
  });
  const data = await apiJson(`/api/media?${params.toString()}`);
  document.getElementById("media-total-label").textContent = `共 ${data.total} 条匹配记录`;
  document.getElementById("media-page-label").textContent = `第 ${data.page} 页`;
  state.selectedFsIds.clear();

  const container = document.getElementById("media-container");
  container.className = state.mediaView === "grid" ? "media-grid" : "media-list";
  container.innerHTML = data.items
    .map((item) => {
      const fid = Number(item.fs_id);
      const safeName = escHtml(item.filename);
      const thumb = item.media_kind === "archive_suspect"
        ? ""
        : `<img loading="lazy" src="/api/thumbnail/${fid}" alt="${safeName}" onerror="this.style.display='none'" />`;
      return `<div class="media-card">
        ${state.mediaView === "grid" ? thumb : ""}
        <label class="checkbox">
          <input type="checkbox" class="media-check" value="${fid}" />
          <strong>${safeName}</strong>
        </label>
        <div class="media-meta">${escHtml(item.path)}</div>
        <div class="row">
          <span class="pill">${escHtml(item.media_kind)}</span>
          <span class="pill">${escHtml(item.source_tag)}</span>
          <span class="pill">${escHtml(item.decision_status)}</span>
          <span class="muted">${escHtml(fmtBytes(item.size))} · ${escHtml(item.inferred_ym)}</span>
        </div>
      </div>`;
    })
    .join("");
}

function renderDedupItemStatus(it) {
  if (it.decision_status === "keep") {
    return '<span class="pill include">已保留主本</span>';
  }
  if (it.decision_status === "duplicate_skip") {
    return '<span class="pill exclude">已跳过副本</span>';
  }
  if (it.is_primary) {
    return '<span class="pill">推荐主本（待应用）</span>';
  }
  return escHtml(it.decision_status);
}

async function loadDedup() {
  const data = await apiJson(`/api/dedup/groups?page=${state.dedupPage}&page_size=20`);
  const s = data.summary;
  document.getElementById("dedup-summary").textContent =
    `共发现 ${s.group_count} 组重复文件，涉及 ${s.total_dup_files} 个文件，其中可去重副本 ${s.redundant_files} 个（已完成去重标记 ${s.already_skipped || 0} / ${s.redundant_files}），预计可释放/免下载 ${fmtBytes(s.wasted_bytes)}。`;
  document.getElementById("dedup-page-label").textContent = `第 ${data.page} 页 / 共 ${Math.max(1, Math.ceil(data.total / 20))} 页`;

  document.getElementById("dedup-groups").innerHTML = data.groups
    .map((g) => {
      const groupIds = g.items.map((x) => Number(x.fs_id)).join(",");
      return `<div class="dedup-group">
      <div class="row" style="justify-content:space-between;margin-bottom:8px;">
        <strong>MD5: <code>${escHtml(g.md5)}</code> · 单文件 ${escHtml(fmtBytes(g.size))} · 共 ${Number(g.count || 0)} 份（可省 ${escHtml(fmtBytes(g.wasted_bytes))}）</strong>
      </div>
      <table>
        <thead><tr><th>路径</th><th>标签</th><th>目录策略</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          ${g.items.map((it) => `<tr>
            <td><code>${escHtml(it.path)}</code></td>
            <td>${escHtml(it.source_tag)}</td>
            <td>${escHtml(it.dir_action)}</td>
            <td>${renderDedupItemStatus(it)}</td>
            <td><button type="button" class="btn dedup-primary-btn" data-group-ids="${escHtml(groupIds)}" data-primary-id="${Number(it.fs_id)}">设为主本</button></td>
          </tr>`).join("")}
        </tbody>
      </table>
    </div>`;
    })
    .join("");
}

async function setPrimaryInGroup(allIds, chosenId) {
  const others = allIds.filter((id) => id !== chosenId);
  await apiJson("/api/media/decision", {
    method: "POST",
    body: JSON.stringify({ fs_ids: [chosenId], status: "keep", primary_fs_id: chosenId }),
  });
  if (others.length) {
    await apiJson("/api/media/decision", {
      method: "POST",
      body: JSON.stringify({ fs_ids: others, status: "duplicate_skip", primary_fs_id: chosenId }),
    });
  }
  await loadDedup();
  await loadOverview();
}

function bindEvents() {
  document.getElementById("cred-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const bduss = document.getElementById("input-bduss").value;
    const stoken = document.getElementById("input-stoken").value;
    await apiJson("/api/config/credentials", {
      method: "POST",
      body: JSON.stringify({ bduss, stoken }),
    });
    document.getElementById("input-bduss").value = "";
    document.getElementById("input-stoken").value = "";
    await loadConfigStatus();
    document.getElementById("conn-result").textContent = "凭据已安全保存至本地。";
  });

  document.getElementById("btn-test-conn").addEventListener("click", async () => {
    const out = document.getElementById("conn-result");
    out.textContent = "测试中...";
    try {
      const r = await apiJson("/api/config/test", { method: "POST" });
      out.textContent = `连通成功！总空间 ${fmtBytes(r.total_bytes)}，已用 ${fmtBytes(r.used_bytes)}，剩余 ${fmtBytes(r.free_bytes)}，会员=${r.is_vip ? "是" : "否"}`;
    } catch (err) {
      out.textContent = `连通失败：${err.message}`;
    }
  });

  document.getElementById("btn-scan-start").addEventListener("click", async () => {
    await apiJson("/api/scan/start", {
      method: "POST",
      body: JSON.stringify({
        mode: document.getElementById("scan-mode").value,
        root_path: document.getElementById("scan-root").value || "/",
        include_videos: document.getElementById("scan-include-videos").checked,
        defer_my_resources: document.getElementById("scan-defer-my-resources").checked,
      }),
    });
    await loadScanStatus();
  });

  document.getElementById("btn-scan-my-resources").addEventListener("click", async () => {
    if (!confirm("确认开始二期扫描 /我的资源 吗？已排除的子目录（如网课/资料目录等）会继续自动跳过。")) {
      return;
    }
    await apiJson("/api/scan/my-resources", { method: "POST" });
    await loadScanStatus();
    await loadOverview();
  });

  document.getElementById("btn-scan-pause").addEventListener("click", async () => {
    await apiJson("/api/scan/pause", { method: "POST" });
    await loadScanStatus();
  });

  document.getElementById("btn-scan-resume").addEventListener("click", async () => {
    await apiJson("/api/scan/resume", { method: "POST", body: JSON.stringify({}) });
    await loadScanStatus();
  });

  document.getElementById("btn-scan-retry").addEventListener("click", async () => {
    await apiJson("/api/scan/retry-failed", { method: "POST", body: JSON.stringify({}) });
    await loadScanStatus();
  });

  document.getElementById("btn-dir-refresh").addEventListener("click", loadDirectories);
  document.getElementById("dir-depth").addEventListener("change", loadDirectories);
  document.getElementById("dir-hide-excluded").addEventListener("change", loadDirectories);
  document.getElementById("btn-media-search").addEventListener("click", () => {
    state.mediaPage = 1;
    loadMedia();
  });
  document.getElementById("btn-view-grid").addEventListener("click", () => {
    state.mediaView = "grid";
    loadMedia();
  });
  document.getElementById("btn-view-list").addEventListener("click", () => {
    state.mediaView = "list";
    loadMedia();
  });
  document.getElementById("btn-select-all").addEventListener("click", () => {
    document.querySelectorAll(".media-check").forEach((cb) => { cb.checked = true; });
  });
  const batchUpdate = async (status) => {
    const ids = Array.from(document.querySelectorAll(".media-check:checked")).map((cb) => Number(cb.value));
    if (!ids.length) return;
    await apiJson("/api/media/decision", { method: "POST", body: JSON.stringify({ fs_ids: ids, status }) });
    await loadMedia();
    await loadOverview();
  };
  document.getElementById("btn-batch-keep").addEventListener("click", () => batchUpdate("keep"));
  document.getElementById("btn-batch-ignore").addEventListener("click", () => batchUpdate("ignore"));

  document.getElementById("btn-media-prev").addEventListener("click", () => {
    if (state.mediaPage > 1) { state.mediaPage -= 1; loadMedia(); }
  });
  document.getElementById("btn-media-next").addEventListener("click", () => {
    state.mediaPage += 1; loadMedia();
  });

  document.getElementById("btn-dedup-analyze").addEventListener("click", async () => {
    const notice = document.getElementById("dedup-notice");
    notice.textContent = "正在刷新去重统计...";
    try {
      await apiJson("/api/dedup/analyze", { method: "POST" });
      await loadDedup();
      notice.textContent = "去重统计已刷新。";
    } catch (err) {
      notice.textContent = `刷新失败：${err.message}`;
    }
  });
  document.getElementById("btn-dedup-auto").addEventListener("click", async () => {
    const btn = document.getElementById("btn-dedup-auto");
    const notice = document.getElementById("dedup-notice");
    btn.disabled = true;
    notice.textContent = "正在自动优选主本并标记副本，请稍候...";
    try {
      const res = await apiJson("/api/dedup/apply-auto", { method: "POST" });
      await loadDedup();
      await loadOverview();
      notice.textContent = `✅ 自动去重完成：处理 ${res.groups_processed} 组，保留主本 ${res.primary_kept} 个，已跳过副本 ${res.duplicates_skipped} 个。`;
    } catch (err) {
      notice.textContent = `❌ 自动去重失败：${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("btn-dedup-prev").addEventListener("click", () => {
    if (state.dedupPage > 1) { state.dedupPage -= 1; loadDedup(); }
  });
  document.getElementById("btn-dedup-next").addEventListener("click", () => {
    state.dedupPage += 1; loadDedup();
  });

  document.getElementById("btn-arch-preview").addEventListener("click", previewArchive);
  document.getElementById("btn-arch-trial").addEventListener("click", () => startArchive(10));
  document.getElementById("btn-arch-start").addEventListener("click", () => {
    const limitVal = Number(document.getElementById("arch-limit").value || 0);
    if (limitVal === 0 && !confirm("确认对全部待保留文件启动云端安全复制归集吗？（仅复制，绝不删改原文件）")) {
      return;
    }
    startArchive(limitVal);
  });
  document.getElementById("btn-arch-pause").addEventListener("click", async () => {
    await apiJson("/api/archive/pause", { method: "POST" });
    await loadArchiveStatus();
  });
  document.getElementById("btn-arch-resume").addEventListener("click", async () => {
    await apiJson("/api/archive/resume", { method: "POST", body: JSON.stringify({}) });
    await loadArchiveStatus();
  });
  document.getElementById("btn-arch-retry").addEventListener("click", async () => {
    await apiJson("/api/archive/retry-failed", { method: "POST", body: JSON.stringify({}) });
    await loadArchiveStatus();
  });

  document.getElementById("dir-tbody").addEventListener("click", async (e) => {
    const btn = e.target.closest(".dir-rule-btn");
    if (!btn) return;
    await applyDirRule(btn.dataset.dirPath || "", btn.dataset.dirAction || "unset");
  });

  document.getElementById("dedup-groups").addEventListener("click", async (e) => {
    const btn = e.target.closest(".dedup-primary-btn");
    if (!btn) return;
    const allIds = (btn.dataset.groupIds || "").split(",").map((x) => Number(x)).filter((n) => n > 0);
    const chosenId = Number(btn.dataset.primaryId || 0);
    if (allIds.length && chosenId > 0) {
      await setPrimaryInGroup(allIds, chosenId);
    }
  });
}

async function previewArchive() {
  const notice = document.getElementById("arch-notice");
  notice.textContent = "正在生成演练预览...";
  try {
    const data = await apiJson("/api/archive/preview", {
      method: "POST",
      body: JSON.stringify({
        target_root: document.getElementById("arch-target-root").value || "/集中照片归档",
        layout: document.getElementById("arch-layout").value,
        limit_items: Number(document.getElementById("arch-limit").value || 0),
      }),
    });
    document.getElementById("arch-preview-box").textContent =
      `预览：共计划归集 ${data.total_items} 个文件（${fmtBytes(data.total_bytes)}），目标目录 ${data.target_root}（涉及 ${data.required_dirs_count} 个目录，同名自动加ID防覆盖 ${data.renamed_collisions} 个）。以下展示前 ${data.sample_items.length} 条映射样例：`;
    document.getElementById("arch-preview-tbody").innerHTML = data.sample_items
      .map((it) => `<tr><td><code>${escHtml(it.src_path)}</code></td><td><code>${escHtml(it.dest_path)}</code></td><td>${escHtml(fmtBytes(it.size))}</td></tr>`)
      .join("");
    notice.textContent = "预览完成（只读，未改动网盘）。";
  } catch (err) {
    notice.textContent = `预览失败：${err.message}`;
  }
}

async function startArchive(limitItems) {
  const notice = document.getElementById("arch-notice");
  notice.textContent = "正在启动云端安全复制归集...";
  try {
    await apiJson("/api/archive/start", {
      method: "POST",
      body: JSON.stringify({
        target_root: document.getElementById("arch-target-root").value || "/集中照片归档",
        layout: document.getElementById("arch-layout").value,
        limit_items: limitItems,
        batch_size: 50,
      }),
    });
    notice.textContent = "云端归集任务已启动。";
    await loadArchiveStatus();
  } catch (err) {
    notice.textContent = `启动失败：${err.message}`;
  }
}

async function loadArchiveStatus() {
  const data = await apiJson("/api/archive/status");
  const box = document.getElementById("arch-status-box");
  if (!data.job) {
    box.textContent = "暂无云端归集任务";
    return;
  }
  const j = data.job;
  const okCnt = Number(j.done_items || 0) + Number(j.skipped_existing_items || 0);
  const completedCnt = okCnt + Number(j.failed_items || 0);
  const pct = j.total_items > 0 ? ((completedCnt / j.total_items) * 100).toFixed(1) : "0.0";
  const okPct = j.total_items > 0 ? ((okCnt / j.total_items) * 100).toFixed(1) : "0.0";
  const statusLabel = j.status === "completed_with_errors" ? "completed_with_errors（含失败项，请重试）" : j.status;
  box.innerHTML =
    `<div><strong>任务 ${escHtml(j.job_id)}</strong> | 目标：<code>${escHtml(j.target_root)}</code> | 状态：<b>${escHtml(statusLabel)}</b> ${data.running ? "(归集中...)" : ""}</div>` +
    `<div>处理进度：${completedCnt} / ${j.total_items} (${pct}%) · 有效成功：${okCnt} (${okPct}%) · 成功复制 ${j.done_items} · 已存在跳过 ${j.skipped_existing_items} · 失败 ${j.failed_items} · 总体积 ${escHtml(fmtBytes(j.total_bytes))}</div>` +
    (j.last_error ? `<div style="color:#b91c1c">提示：${escHtml(j.last_error)}</div>` : "");
  if (data.running) {
    if (!state.archivePollTimer) {
      state.archivePollTimer = setInterval(loadArchiveStatus, 1500);
    }
  } else if (state.archivePollTimer) {
    clearInterval(state.archivePollTimer);
    state.archivePollTimer = null;
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  setupTabs();
  bindEvents();
  await loadConfigStatus();
  await loadOverview();
  await loadScanStatus();
  await loadArchiveStatus();
});
