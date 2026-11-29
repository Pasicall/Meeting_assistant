(function () {
  const WINDOW_MS = 50;
  const HISTORY = 4000 / WINDOW_MS;
  const QUIET_WINDOWS = 3000 / WINDOW_MS;
  const LOUD_WINDOWS = 2000 / WINDOW_MS;
  // Fixed full-scale peaks, roughly −38 dBFS and −0.2 dBFS.
  const QUIET_PEAK = 0.012;
  const LOUD_PEAK = 0.98;
  const LOUD_MIN_WINDOWS = 12;

  function create(canvas, waiting, quality, sampleRate) {
    const context = canvas.getContext('2d');
    const windowSize = Math.round(sampleRate * WINDOW_MS / 1000);
    const peaks = new Float32Array(HISTORY);
    let next = 0;
    let count = 0;
    let pendingSamples = 0;
    let pendingPeak = 0;
    let quietWindows = 0;
    let qualityWindows = 0;
    let mode = 'off';
    let timer = null;
    let dirty = false;
    let color;

    function append(samples) {
      for (const sample of samples) {
        pendingPeak = Math.max(pendingPeak, Math.abs(sample));
        if (++pendingSamples < windowSize) continue;
        const peak = Math.min(pendingPeak, 1);
        peaks[next] = peak;
        next = (next + 1) % HISTORY;
        count = Math.min(count + 1, HISTORY);
        quietWindows = peak < QUIET_PEAK ? Math.min(quietWindows + 1, QUIET_WINDOWS) : 0;
        qualityWindows = Math.min(qualityWindows + 1, LOUD_WINDOWS);
        pendingSamples = pendingPeak = 0;
        dirty = true;
      }
    }

    function setQuality(label) {
      if (quality.textContent !== label) quality.textContent = label;
    }

    function refresh() {
      if (mode === 'off' || document.hidden) return;
      dirty = false;
      waiting.hidden = count > 0;
      canvas.hidden = count === 0;
      let loud = 0;
      for (let i = 1; i <= qualityWindows; i++) {
        if (peaks[(next + HISTORY - i) % HISTORY] >= LOUD_PEAK) loud++;
      }
      setQuality(mode !== 'live' ? '' : loud >= LOUD_MIN_WINDOWS ? '输入过强'
        : quietWindows >= QUIET_WINDOWS ? '输入很弱' : '');
      if (!count || !context) return;

      const dpr = window.devicePixelRatio || 1;
      const width = Math.round(canvas.clientWidth * dpr);
      const height = Math.round(canvas.clientHeight * dpr);
      if (!width || !height) return;
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      context.clearRect(0, 0, width, height);
      context.fillStyle = color ||= getComputedStyle(canvas).color;
      context.globalAlpha = 0.3;
      context.fillRect(0, Math.floor(height / 2), width, dpr);
      context.globalAlpha = 1;
      const step = width / HISTORY;
      const barWidth = Math.max(1, step * 0.65);
      for (let i = 0; i < count; i++) {
        const peak = peaks[(next + HISTORY - count + i) % HISTORY];
        const barHeight = peak * height;
        if (barHeight <= dpr) continue;
        const x = (HISTORY - count + i + 1) * step - barWidth;
        context.fillRect(x, (height - barHeight) / 2, barWidth, barHeight);
      }
    }

    function syncPainting() {
      clearInterval(timer);
      timer = null;
      refresh();
      if (mode === 'live' && !document.hidden) {
        timer = setInterval(() => { if (dirty) refresh(); }, WINDOW_MS);
      }
    }

    function setMode(nextMode) {
      if (mode === nextMode) return;
      mode = nextMode;
      syncPainting();
    }

    function reset() {
      next = count = pendingSamples = pendingPeak = quietWindows = qualityWindows = 0;
      setQuality('');
    }

    new ResizeObserver(() => { if (mode !== 'off') refresh(); }).observe(canvas);
    document.addEventListener('visibilitychange', syncPainting);
    return {
      append, setMode, reset,
      pause() {
        pendingSamples = pendingPeak = 0;
        quietWindows = qualityWindows = 0;
      },
      updateTheme() { color = ''; refresh(); },
    };
  }

  window.EchoPassCaptureWaveform = { create };
})();
