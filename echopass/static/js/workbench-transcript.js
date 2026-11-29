(function () {
  'use strict';

  function parseTerms(value) {
    const terms = new Map();
    for (const [index, line] of value.split(/\r?\n/).entries()) {
      if (!line.trim()) continue;
      const separator = /→|->/.exec(line);
      const source = separator ? line.slice(0, separator.index).trim() : '';
      if (!source) throw new Error('第 ' + (index + 1) + ' 行需要填写识别写法和箭头。');
      if (terms.has(source)) throw new Error('第 ' + (index + 1) + ' 行的识别写法重复。');
      terms.set(source, line.slice(separator.index + separator[0].length).trim());
    }
    const literals = [...terms.keys()].sort((a, b) => b.length - a.length)
      .map(term => term.replace(/[.*+?^\${}()|[\]\\]/g, '\\$&'));
    const pattern = literals.length ? new RegExp(literals.join('|'), 'gu') : null;
    return text => pattern ? text.replace(pattern, match => terms.get(match)) : text;
  }

  function timeline(line, idx) {
    const start = Number.isFinite(line.start_ms) && line.start_ms >= 0 ? line.start_ms : null;
    const end = start !== null && Number.isFinite(line.end_ms) && line.end_ms >= start ? line.end_ms : null;
    return { id: line.id ? 'id:' + line.id : 'line:' + idx, start, end, idx };
  }

  function build(lines, { getSpeaker, applyTerms, rawView, revisions }) {
    const groups = [];
    const indexToGroup = new Map();
    const idToGroup = new Map();
    const byMember = new Map();
    for (const revision of revisions) {
      for (const id of revision.members) {
        if (!byMember.has(id)) byMember.set(id, []);
        byMember.get(id).push(revision);
      }
    }
    for (const [idx, line] of lines.entries()) {
      const raw = String(line.text_raw || line.raw || line.text || '').trim();
      const source = String(line.text || raw).trim();
      if (!/[^\p{P}\s\p{Cf}]/u.test(rawView ? raw : source)) continue;
      const entry = timeline(line, idx);
      const speaker = getSpeaker(line);
      const previous = groups.at(-1);
      const gap = previous?.end == null || entry.start === null ? -1 : entry.start - previous.end;
      const merge = speaker && previous?.speaker === speaker && entry.end !== null && gap >= 0 && gap < 2000;
      const group = merge ? previous : {
        index: groups.length, key: entry.id, speaker, start: entry.start,
        first: idx, members: [], spans: [], text: '', end: null, playbackEnd: null,
      };
      if (!merge) groups.push(group);
      group.members.push({ ...entry, source, raw });
      group.end = entry.end;
      group.playbackEnd = entry.end ?? (entry.start === null ? null : entry.start + (line.duration_sec || 0) * 1000);
      if (group.text) group.text += ' ';
      const a = group.text.length;
      group.text += rawView ? raw : applyTerms(source);
      group.spans.push({ a, b: group.text.length, time: entry.start });
      indexToGroup.set(idx, group.index);
      idToGroup.set(entry.id, group.index);
    }
    for (const group of groups) {
      group.signature = JSON.stringify(group.members.map(({ id, start, end, source, raw }) => [id, start, end, source, raw]));
      const candidates = [...new Set(group.members.flatMap(({ id }) => byMember.get(id) || []))]
        .sort((a, b) => b.updatedAt - a.updatedAt);
      group.edit = candidates.find(revision => revision.signature === group.signature);
      group.conflicts = candidates.filter(revision => !revision.reviewed && revision.signature !== group.signature);
      group.hasLocalText = !rawView && Boolean(group.edit || group.text !== group.members.map(entry => entry.source).join(' '));
      if (!rawView && group.edit) {
        group.text = group.edit.text;
        group.spans = [];
      }
    }
    return { groups, indexToGroup, idToGroup };
  }

  function nearestGroup(model, index, count) {
    if (!model || !count) return undefined;
    const target = Math.max(0, Math.min(count - 1, index));
    for (let distance = 0; distance < count; distance++) {
      const result = model.indexToGroup.get(target - distance) ?? model.indexToGroup.get(target + distance);
      if (result !== undefined) return result;
    }
  }

  function hitTime(group, offset, length) {
    return group.spans.find(span => offset >= span.a && offset + length <= span.b)?.time ?? group.start;
  }

  let database;
  function transaction(mode, operation) {
    database ??= new Promise((resolve, reject) => {
      const request = indexedDB.open('echopass-transcript-edits', 1);
      request.onupgradeneeded = () => {
        const records = request.result.createObjectStore('edits', { keyPath: ['recordingId', 'id'] });
        records.createIndex('recording', 'recordingId');
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error('浏览器校订存储正在被占用'));
    }).catch(error => { database = null; throw error; });
    return database.then(db => new Promise((resolve, reject) => {
      const tx = db.transaction('edits', mode);
      const request = operation(tx.objectStore('edits'));
      tx.oncomplete = () => resolve(request?.result);
      tx.onabort = () => reject(tx.error || new Error('无法访问本地校订'));
    }));
  }

  const edits = {
    read(recordingId) {
      return transaction('readonly', store => store.index('recording').getAll(recordingId));
    },
    save(revision, reviewed) {
      return transaction('readwrite', store => {
        for (const previous of reviewed) store.put({ ...previous, reviewed: true });
        return store.put(revision);
      });
    },
    remove(recordingId) {
      return transaction('readwrite', store => {
        const request = store.index('recording').openCursor(recordingId);
        request.onsuccess = () => {
          const cursor = request.result;
          if (cursor) {
            cursor.delete();
            cursor.continue();
          }
        };
      });
    },
  };

  window.EchoPassTranscript = { build, nearestGroup, hitTime, parseTerms, edits };
})();
