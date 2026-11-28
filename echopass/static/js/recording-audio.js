(function () {
  const CHUNK_SAMPLES = 5 * 16000;
  const MAX_SAMPLES = 6 * 60 * 60 * 16000;
  const memory = new Map();
  const uploads = new Map();
  let opening;

  function open() {
    if (!opening) {
      opening = new Promise((resolve, reject) => {
        const request = indexedDB.open('echopass-recording-audio', 1);
        request.onupgradeneeded = () => {
          request.result.createObjectStore('chunks', { keyPath: ['recordingId', 'sequence'] });
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
        request.onblocked = () => reject(new Error('录音缓存被其他页面占用'));
      }).catch((error) => {
        opening = null;
        throw error;
      });
    }
    return opening;
  }

  async function transaction(mode, operation) {
    const database = await open();
    return new Promise((resolve, reject) => {
      const tx = database.transaction('chunks', mode);
      const request = operation(tx.objectStore('chunks'));
      tx.oncomplete = () => resolve(request.result);
      tx.onabort = () => reject(tx.error || new Error('录音缓存写入失败'));
    });
  }

  function memoryChunks(id) {
    if (!memory.has(id)) memory.set(id, new Map());
    return memory.get(id);
  }

  function chunkRange(id) {
    return IDBKeyRange.bound([id, 0], [id, Number.MAX_SAFE_INTEGER]);
  }

  async function sequences(id) {
    const keys = await transaction('readonly', (store) => store.getAllKeys(chunkRange(id))).catch(() => []);
    return [...new Set([...keys.map((key) => key[1]), ...(memory.get(id)?.keys() || [])])].sort((a, b) => a - b);
  }

  async function discard(id) {
    await uploads.get(id)?.catch(() => {});
    memory.delete(id);
    await transaction('readwrite', (store) => store.delete(chunkRange(id)));
  }

  function upload(recording, request) {
    const id = recording.id;
    // A recording's chunks are always submitted in sequence, including on recovery.
    if (uploads.has(id)) return uploads.get(id);
    const task = (async () => {
      for (const sequence of await sequences(id)) {
        const chunk = memory.get(id)?.get(sequence) ||
          await transaction('readonly', (store) => store.get([id, sequence]));
        if (!chunk) continue;
        const data = await request('/api/recordings/' + id + '/chunks/' + sequence, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/octet-stream' },
          body: chunk.pcm,
          signal: AbortSignal.timeout(20000),
        });
        recording.chunk_count = Math.max(recording.chunk_count, data.chunk_count);
        memory.get(id)?.delete(sequence);
        await transaction('readwrite', (store) => store.delete([id, sequence])).catch(() => {});
      }
      return recording.chunk_count;
    })().finally(() => uploads.delete(id));
    uploads.set(id, task);
    return task;
  }

  function capture(recording, request, onError) {
    const bytes = new ArrayBuffer(CHUNK_SAMPLES * 2);
    const view = new DataView(bytes);
    let used = 0;
    let sequence = 0;
    let samples = 0;
    let writes = Promise.resolve();

    function checkpoint() {
      if (!used) return;
      const chunk = { recordingId: recording.id, sequence: sequence++, pcm: bytes.slice(0, used * 2) };
      used = 0;
      writes = writes.then(async () => {
        try {
          await transaction('readwrite', (store) => store.put(chunk));
        } catch (error) {
          memoryChunks(recording.id).set(chunk.sequence, chunk);
          onError('本地录音缓存写入失败，将尝试直接上传。');
        }
      });
      writes.then(() => upload(recording, request)).catch((error) => onError('音频暂未上传。' + error.message));
    }

    return {
      append(frame) {
        for (const sample of frame) {
          const value = Math.max(-1, Math.min(1, sample));
          view.setInt16(used++ * 2, Math.round(value * (value < 0 ? 32768 : 32767)), true);
          if (used === CHUNK_SAMPLES) checkpoint();
        }
        samples += frame.length;
      },
      get remainingSamples() { return MAX_SAMPLES - samples; },
      get durationSec() { return samples / 16000; },
      checkpoint,
      async finish() {
        checkpoint();
        await writes;
        // An earlier drain might have taken its snapshot before the last checkpoint.
        await upload(recording, request);
        if (recording.chunk_count < sequence) await upload(recording, request);
        return sequence;
      },
    };
  }

  window.EchoPassRecordingAudio = { open, upload, capture, discard };
})();
