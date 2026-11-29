(function () {
  "use strict";

  let ctx;

  function renderChapterToolbar() {
    const { $, getRecording } = ctx;
    const state = getRecording() || {};
    const btn = $("btnGenChapters");
    const hasTranscript = Boolean(state.transcriptLines?.length);
    btn.disabled = !hasTranscript || state.chaptersInFlight;
    $("btnGenChaptersLabel").textContent = state.chaptersInFlight ? "正在生成…"
      : state.chaptersError ? "重试生成" : state.chaptersData?.length ? "重新生成" : "生成章节";

    const meta = $("chapterMeta");
    meta.classList.toggle("feedback-error", Boolean(state.chaptersError));
    const stale = state.chaptersGeneratedAt && state.chaptersVersion !== state.transcript_version;
    const message = state.chaptersError ? "章节生成失败。" + state.chaptersError
      : state.chaptersGeneratedAt ? "上次更新 " + new Date(state.chaptersGeneratedAt).toLocaleTimeString() + (stale ? " · 转录已更新" : "")
      : "尚未生成";
    if (meta.textContent !== message) meta.textContent = message;
  }

  function renderChapterList() {
    const { $, escHtml, fmtMS, getRecording } = ctx;
    const state = getRecording() || {};
    const box = $("chapterList");
    const chapters = state.chaptersData || [];
    if (!chapters.length) {
      box.innerHTML = '<p class="summary-placeholder">' + (state.chaptersInFlight ? "正在分析转录…"
        : !state.transcriptLines?.length ? (state.source === "upload" && state.saved_at ? "暂无转录可生成章节" : "有转录后即可生成章节")
        : state.chaptersGeneratedAt ? "暂无可显示的章节" : "生成后可从这里跳转到对应原文") + "</p>";
      return;
    }
    box.innerHTML = chapters.map((chapter, idx) => {
      const startMs = Number.isFinite(chapter.start_ms) ? chapter.start_ms : null;
      const endMs = Number.isFinite(chapter.end_ms) ? chapter.end_ms : startMs;
      const speakers = state.speaker_identification_enabled
        ? (chapter.speakers || []).filter(name => name && name !== "未知" && name !== "未知说话人") : [];
      const metadata = [];
      if (speakers.length) metadata.push(speakers.join("、"));
      if (endMs !== null && startMs !== null) metadata.push("时长 " + fmtMS((endMs - startMs) / 1000));
      if (chapter.line_count) metadata.push(chapter.line_count + " 段");
      return '<article class="chapter-card">' +
        '<button type="button" class="head" data-chapter="' + idx + '" title="跳转到原文">' +
        (startMs === null ? "" : '<span class="ts-badge">' + fmtMS(startMs / 1000) + "</span>") +
        '<span class="title">' + escHtml(chapter.title || "（无标题）") + "</span></button>" +
        (chapter.summary ? '<div class="summary">' + escHtml(chapter.summary) + "</div>" : "") +
        (metadata.length ? '<div class="footer">' + escHtml(metadata.join(" · ")) + "</div>" : "") +
        "</article>";
    }).join("");
  }

  function renderChapters() {
    renderChapterToolbar();
    renderChapterList();
  }

  async function requestChapters() {
    const state = ctx.getRecording();
    if (!state || state.chaptersInFlight || !state.transcriptLines.length) return;
    state.chaptersInFlight = true;
    state.chaptersError = null;
    renderChapters();
    try {
      const data = await ctx.api(ctx.recordingPath(state, "/chapters"), { method: "POST" });
      state.chaptersData = data.result;
      state.chaptersVersion = data.transcript_version;
      state.chaptersGeneratedAt = Date.parse(data.generated_at);
    } catch (err) {
      state.chaptersError = err.message || String(err);
    } finally {
      state.chaptersInFlight = false;
      if (state === ctx.getRecording()) renderChapters();
    }
  }

  function openChapter(event) {
    const button = event.target.closest("button[data-chapter]");
    if (!button) return;
    const state = ctx.getRecording();
    const chapter = state?.chaptersData?.[Number(button.dataset.chapter)];
    if (!chapter) return;
    const lines = state.transcriptLines;
    const startMs = Number.isFinite(chapter.start_ms) ? chapter.start_ms : null;
    const startLine = chapter.start_line == null || chapter.start_line === "" ? -1 : Number(chapter.start_line);
    let idx = Number.isInteger(startLine) && startLine >= 0 && startLine < lines.length ? startLine : -1;
    if (idx < 0 && startMs !== null) {
      idx = lines.findIndex((line) => Number.isFinite(line.start_ms) && line.start_ms >= startMs);
    }
    const followsAudio = Boolean(state.audio_url && startMs !== null);
    if (followsAudio) ctx.seekAudioTo(startMs / 1000);
    ctx.scrollTranscriptToLineIdx(idx < 0 ? Math.max(0, lines.length - 1) : idx, followsAudio);
  }

  window.EchoPassChapters = {
    init(context) {
      ctx = context;
      ctx.$("btnGenChapters").addEventListener("click", requestChapters);
      ctx.$("chapterList").addEventListener("click", openChapter);
    },
    renderChapters,
    renderChapterToolbar,
    requestChapters,
  };
})();
