'use strict';

// The host owns authentication, audio, saved revisions and navigation. Custom
// renderers receive only a projection of the active question through sandbox.js.
window.createProjects = function ({
  state,
  api,
  el,
  button,
  notice,
  fail,
  transition,
  showHall,
  dev,
  writable,
  table,
}) {
  const $ = (id) => document.getElementById('project-' + id);
  const study = window.createDialectStudy({ el, button, dev, writable });
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const path = (project) => '/api/projects/' + encodeURIComponent(project.id);
  const itemPath = (row) => path(row.project) + '/items/' + row.view.number;
  const link = (project) =>
    location.origin + location.pathname + '#project=' + encodeURIComponent(project.id);
  // Categories only organize projects already granted by /api/projects.
  const dialectRegions = new Map([
    ['dialect-tianjin', 'tianjin'],
    ['dialect-shanghai', 'shanghai'],
    ['dialect-chuanyu', 'southwest'],
  ]);
  const category = (p) => dialectRegions.get(p.id) || 'projects';
  const categories = () => new Set(entries.map(category));
  const available = () => entries.length > 0;
  let entries = [],
    current = null,
    statsProject = null,
    loadSerial = 0;
  const live = (row) => row === current && !!row && !state.sessionInvalid;
  const editable = (row) => live(row) && writable() && !row.view.done;
  const canEdit = (row) => editable(row) && !state.busy && !row.conflict;
  const required = (row) => row.tracks.filter((t) => row.view.step.listen?.includes(t.role));
  const ready = (row) => required(row).every((t) => row.heard.has(t.id));

  async function refresh() {
    try {
      entries = (await api('/api/projects', { timeoutMs: 6000, retries: 1 })).projects;
    } catch (error) {
      entries = [];
      notice('听测实验列表加载失败，请点击任务大厅重试。', 'warning');
    }
  }

  async function copyLink(project) {
    try {
      await navigator.clipboard.writeText(link(project));
      notice('已复制任务链接。打开链接仍需对应的访问码。');
    } catch {
      prompt('复制此任务链接', link(project));
    }
  }

  function cards(query, grid) {
    const visible = entries.filter(
      (p) =>
        (!state.region || category(p) === state.region) &&
        (p.title + ' ' + (p.description || '')).toLowerCase().includes(query)
    );
    for (const p of visible) {
      const card = el('article', null, 'task-card project-card');
      card.dataset.project = p.id;
      const header = el('div', null, 'task-card-head');
      const done = writable() && p.reviewed === p.count;
      const labelText = category(p) === 'projects' ? '听测实验' : '方言盲测';
      header.append(el('span', labelText, 'eyebrow'), el('span', done ? '已完成' : '已发布', 'tag active'));
      card.append(
        header,
        el('h2', p.title),
        el('p', p.description || '请按题目提示聆听并独立判断。', 'task-card-description')
      );
      if (writable()) {
        const bar = el('progress');
        bar.setAttribute('aria-label', '已完成题数');
        bar.max = p.count;
        bar.value = p.reviewed;
        card.append(bar);
      }
      const footer = el('div', null, 'task-card-footer');
      const count = el('div');
      count.append(el('strong', writable() ? p.reviewed + ' / ' + p.count : p.count), el('small', '题'));
      const label = !writable() ? '开始试听' : done ? '查看答卷' : p.reviewed ? '继续任务' : '进入任务';
      footer.append(
        count,
        button(label + ' →', () => transition(() => open(p.id)), 'primary')
      );
      card.append(footer);
      if (dev()) {
        const admin = el('div', null, 'task-card-admin');
        admin.append(
          button('统计与导出', () => stats(p)),
          button('复制链接', () => copyLink(p))
        );
        card.append(admin);
      }
      grid.append(card);
    }
    return visible.length;
  }

  async function stats(p) {
    const dialog = $('stats-dialog'),
      box = $('stats-content');
    statsProject = p;
    pause();
    $('stats-title').textContent = p.title + ' · 任务统计';
    box.textContent = '正在读取进度…';
    if (!dialog.open) dialog.showModal();
    try {
      const report = await api(path(p) + '/stats');
      if (statsProject !== p || !dialog.open || state.sessionInvalid) return;
      box.replaceChildren(
        el('p', '共 ' + report.count + ' 题，' + report.reviewers.length + ' 人有记录。', 'scope-note'),
        table(
          ['参与者', '身份', '已提交', '有草稿'],
          report.reviewers.map((r) => [
            r.reviewer,
            r.role === 'developer' ? '开发者' : '标注者',
            r.completed,
            r.drafts,
          ])
        )
      );
    } catch (e) {
      if (statsProject === p) box.textContent = e.message;
    }
  }
  $('stats-dialog').addEventListener('close', () => {
    statsProject = null;
    $('stats-content').replaceChildren();
  });
  $('refresh').onclick = () => stats(statsProject);
  $('export').onclick = async () => {
    const p = statsProject;
    try {
      const result = await api(path(p) + '/export');
      if (p !== statsProject || state.sessionInvalid) return;
      const a = el('a');
      a.href = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2)], { type: 'application/json' }));
      a.download = p.id + '-reviews.json';
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1500);
    } catch (e) {
      if (statsProject === p) $('stats-content').textContent = e.message;
    }
  };

  // Anonymous IDs are stable, but their order is specific to this participant.
  // Never sort candidate IDs or send the displayed letters as answers.
  function labels(tracks, dialect) {
    const seen = { candidate: 0, target: 0, reference: 0 };
    return tracks.map((t) => {
      if (dialect) return { ...t, label: t.role === 'reference' ? '参考原声' : '待评语音' };
      const n = ++seen[t.role];
      const letter = n <= 26 ? String.fromCharCode(64 + n) : n;
      const base = t.role === 'reference' ? '参考音' : '评测音频';
      const single = tracks.filter((x) => x.role === t.role).length === 1;
      const label = t.role === 'candidate' ? '候选 ' + letter : base + (single ? '' : ' ' + n);
      return { ...t, label };
    });
  }

  function pause(except = null) {
    for (const player of current?.players.values() || []) {
      if (player !== except) player.pause();
    }
  }

  function release() {
    study.clear();
    if (!current) return;
    const old = current;
    current = null;
    clearTimeout(old.timer);
    old.custom?.destroy();
    old.abort.abort();
    for (const player of old.players.values()) {
      player.pause();
      player.removeAttribute('src');
      player.load();
    }
    for (const url of old.urls) URL.revokeObjectURL(url);
    $('tracks').replaceChildren();
    $('fields').replaceChildren();
    $('locked').replaceChildren();
    $('alert').replaceChildren();
  }

  function close(logout = false) {
    ++loadSerial;
    release();
    $('page').hidden = true;
    if ($('stats-dialog').open) $('stats-dialog').close();
    if (logout) entries = [];
  }

  function invalidate() {
    pause();
    if (current) {
      clearTimeout(current.timer);
      current.abort.abort();
      current.custom?.destroy();
      current.custom = null;
      status('会话已切换，已停止保存', 'error');
      $('page').inert = true;
    }
    if ($('stats-dialog').open) $('stats-dialog').close();
  }

  function dialectList() {
    const choices = entries.filter((p) => p.renderer === 'dialect');
    if (!choices.length) throw new Error('当前访问码未开放方言听评。');
    release();
    history.replaceState(null, '', '#study=dialect');
    study.choose(choices, (p) => transition(() => open(p.id)));
  }

  async function open(slug) {
    const project = entries.find((p) => p.id === slug);
    if (!project) throw new Error('当前任务不可访问，请检查链接和访问码。');
    if (project.renderer === 'dialect' && !dev() && writable()) {
      const serial = ++loadSerial;
      const url = path(project) + '/enrollment';
      const profile = await api(url);
      if (serial !== loadSerial || state.sessionInvalid) return;
      if (profile.version !== project.version) throw new Error('任务版本已更新，请返回大厅后重试。');
      if (!profile.headphones_confirmed) {
        release();
        history.replaceState(null, '', link(project));
        study.enroll(
          project,
          async (level) => {
            if (serial !== loadSerial || state.sessionInvalid || state.busy) return;
            state.busy = true;
            $('welcome').inert = true;
            try {
              await api(url, {
                method: 'PUT',
                retries: 1,
                body: JSON.stringify({
                  version: project.version,
                  native_proficiency: level,
                  headphones_confirmed: true,
                }),
              });
              if (serial === loadSerial && !state.sessionInvalid)
                await load(project, project.resume || 1, false, serial);
            } finally {
              $('welcome').inert = false;
              state.busy = false;
            }
          },
          dialectList
        );
        return;
      }
    }
    await load(project, project.resume || 1);
  }

  async function load(project, number, discardLocal = false, serial = ++loadSerial) {
    const view = await api(path(project) + '/items/' + number);
    if (serial !== loadSerial || state.sessionInvalid) return;
    if (view.version !== project.version) throw new Error('任务版本已更新，请返回大厅后重试。');
    release();
    const row = (current = {
      project,
      view,
      tracks: labels(view.tracks, view.renderer === 'dialect'),
      heard: new Set(view.heard),
      draft: clone(view.draft),
      dirty: false,
      changed: 0,
      retry: 0,
      writing: null,
      custom: null,
      abort: new AbortController(),
      players: new Map(),
      urls: new Set(),
      key: JSON.stringify([
        'project-v1',
        state.session.role,
        state.session.reviewer,
        project.id,
        view.version,
        view.id,
      ]),
    });
    history.replaceState(null, '', link(project));
    document.getElementById('task-hall').hidden = true;
    document.getElementById('workspace-page').hidden = true;
    document.body.dataset.region = 'projects';
    $('page').hidden = false;
    $('title').textContent = project.title;
    $('intro').textContent = project.description || '';
    $('stats').hidden = !dev();
    $('stats').onclick = () => stats(project);
    $('link').onclick = () => copyLink(project);
    $('alert').hidden = true;
    $('error').hidden = true;
    status('');
    notice('');
    if (view.renderer === 'dialect') {
      row.clock = study.clock(row, () => {
        if (canEdit(row)) changed(row);
      });
      study.question(row, (number) => {
        if (!live(row) || number === row.view.number) return;
        guarded(async () => {
          if (await flush(row)) await load(row.project, number);
        });
      });
    }
    if (discardLocal) persist(row);
    else restore(row);
    renderPlayers(row);
    renderStep(row);
    window.scrollTo(0, 0);
  }

  function listened(player) {
    const played = player.played,
      duration = player.duration;
    if (!Number.isFinite(duration) || duration <= 0 || !played.length) return false;
    const slack = Math.min(0.1, duration * 0.025);
    let end = 0;
    for (let i = 0; i < played.length; ++i) {
      if (played.start(i) > end + slack) return false;
      end = Math.max(end, played.end(i));
    }
    return end >= duration - slack;
  }

  function renderPlayers(row) {
    const jobs = [];
    for (const track of row.tracks) {
      const box = el('div', null, 'project-track'),
        header = el('div', null, 'section-heading');
      const player = el('audio'),
        badge = el('small', '缓冲中…');
      player.controls = true;
      player.setAttribute('aria-label', track.label);
      row.players.set(track.id, player);
      const retry = button('重新加载', () => buffer());
      retry.hidden = true;
      header.append(el('strong', track.label), badge);
      box.append(header, player, retry);
      $('tracks').append(box);
      if (row.clock) study.transport(row, track, player, box, () => play(row, track.id), update);
      let busy = false,
        objectURL;
      function update() {
        const heard = row.heard.has(track.id);
        box.classList.toggle('heard', heard);
        badge.textContent = heard ? '已听完' : track.blocked ? '听完原声后解锁' : '可播放';
      }
      function unavailable() {
        if (!live(row)) return;
        badge.textContent = '音频未加载，请重试';
        retry.hidden = false;
      }
      async function buffer() {
        if (busy || !live(row)) return;
        busy = true;
        retry.hidden = true;
        badge.textContent = '缓冲中…';
        const request = new AbortController();
        const abort = () => request.abort();
        const timeout = setTimeout(abort, 45000);
        row.abort.signal.addEventListener('abort', abort, { once: true });
        try {
          const url = new URL(track.url, location.origin);
          if (url.origin !== location.origin || !url.pathname.startsWith(path(row.project) + '/'))
            throw Error();
          const response = await fetch(url, {
            cache: 'no-store',
            credentials: 'same-origin',
            signal: request.signal,
          });
          if (!response.ok) throw Error();
          const blob = await response.blob();
          if (!blob.size) throw Error();
          if (!live(row)) return;
          if (objectURL) {
            row.urls.delete(objectURL);
            URL.revokeObjectURL(objectURL);
          }
          objectURL = URL.createObjectURL(blob);
          row.urls.add(objectURL);
          player.src = objectURL;
          player.load();
          update();
        } catch {
          unavailable();
        } finally {
          clearTimeout(timeout);
          row.abort.signal.removeEventListener('abort', abort);
          busy = false;
        }
      }
      player.addEventListener('error', unavailable);
      if (row.clock)
        player.addEventListener('pause', () => {
          if (canEdit(row) && row.dirty && !player.ended) schedule(row, 50);
        });
      player.addEventListener('play', () => {
        if (!live(row) || player.paused || state.busy || track.blocked || (row.clock && document.hidden))
          return player.pause();
        pause(player);
        box.classList.add('playing');
      });
      player.addEventListener('pause', () => box.classList.remove('playing'));
      player.addEventListener('ended', () => {
        if (
          !live(row) ||
          row.heard.has(track.id) ||
          state.busy ||
          (row.clock && (document.hidden || row.conflict))
        )
          return;
        if (!listened(player)) {
          badge.textContent = '有跳过的片段，请完整重听';
          return;
        }
        row.heard.add(track.id);
        update();
        if (editable(row)) changed(row);
        sync(row);
      });
      jobs.push(buffer);
    }
    // Limit simultaneous downloads on large comparison panels.
    for (let n = 0; n < 3; n++) {
      (async () => {
        while (live(row) && jobs.length) await jobs.shift()();
      })();
    }
  }

  function play(row, id) {
    if (!live(row) || state.busy) return;
    if (row.tracks.find((t) => t.id === id)?.blocked) return;
    const player = row.players.get(id);
    if (!player?.src) return error('音频尚未就绪，请等待缓冲或重新加载。');
    pause(player);
    if (player.paused)
      player.play().catch(() => {
        if (live(row)) error('音频播放失败，请点击播放器重试。');
      });
    else player.pause();
  }

  function status(message, cls = '') {
    $('status').textContent = message;
    $('status').className = 'save-status ' + cls;
  }

  function error(message) {
    $('error').textContent = message;
    $('error').hidden = !message;
  }

  function snapshot(row, confirm = false) {
    return {
      ...row.clock?.snapshot(),
      version: row.view.version,
      revision: row.view.revision,
      heard: [...row.heard],
      values: clone(row.draft),
      confirm,
    };
  }

  function persist(row) {
    try {
      if (row.dirty) {
        sessionStorage.setItem(row.key, JSON.stringify({ ...snapshot(row), step: row.view.step_index }));
      } else sessionStorage.removeItem(row.key);
    } catch {
      // Browser storage may be unavailable. Navigation still waits for the server.
    }
  }

  function discard(row) {
    if (!live(row) || state.busy || row.writing) return;
    guarded(async () => {
      await load(row.project, row.view.number, true);
    });
  }

  function restore(row) {
    if (!writable()) return;
    let saved;
    try {
      saved = JSON.parse(sessionStorage.getItem(row.key));
    } catch {
      return;
    }
    if (!saved) return;
    if (saved.step !== row.view.step_index || saved.revision !== row.view.revision || row.view.done) {
      conflict(row, row.view, saved);
      return;
    }
    row.clock?.restore(saved);
    row.draft = saved.values;
    row.heard = new Set([...row.view.heard, ...saved.heard]);
    changed(row);
  }

  function conflict(row, remote, saved = { ...snapshot(row), step: row.view.step_index }) {
    row.conflict = true;
    clearTimeout(row.timer);
    const alert = $('alert');
    alert.hidden = false;
    const local = el('pre', JSON.stringify(saved.values, null, 2));
    const server = el('pre', JSON.stringify(remote.done ? remote.locked : remote.draft, null, 2));
    const compare = el('details');
    compare.append(
      el('summary', '对照本次编辑与服务器记录'),
      el('h3', '本次编辑'),
      local,
      el('h3', '服务器记录'),
      server
    );
    const useServer = button('采用服务器记录', () => discard(row));
    alert.replaceChildren('其他窗口已保存新内容。请核对记录后选择需要保留的版本。', compare, useServer);
    const compatible =
      !row.clock ||
      (Object.keys(saved.values).length &&
        remote.listen_ms === saved.listen_ms &&
        remote.elapsed_ms === saved.elapsed_ms &&
        same(remote.heard, saved.heard));
    if (!compatible) alert.prepend('两个窗口的记录无法合并。请先记下本次选择，再恢复服务器记录。');
    if (compatible && remote.version === saved.version && !remote.done && remote.step_index === saved.step) {
      alert.append(
        button('用本次编辑覆盖草稿', () => {
          if (!live(row) || state.busy) return;
          row.conflict = false;
          alert.hidden = true;
          row.clock?.restore(saved);
          row.view = remote;
          row.draft = saved.values;
          row.heard = new Set([...remote.heard, ...saved.heard]);
          changed(row);
          renderStep(row);
          flush(row);
        })
      );
    }
    status('版本冲突', 'error');
    sync(row);
  }

  function changed(row) {
    row.dirty = true;
    row.changed++;
    row.retry = 0;
    persist(row);
    status('尚未保存');
    error('');
    schedule(row, 600);
  }

  function schedule(row, delay) {
    clearTimeout(row.timer);
    row.timer = setTimeout(() => {
      if (live(row) && row.dirty && !row.conflict) flush(row);
    }, delay);
  }

  // Serialize snapshots. If a network acknowledgement is lost, a matching
  // revision plus the original data distinguishes success from a real conflict.
  function same(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b))
      return false;
    return (
      Object.keys(a).length === Object.keys(b).length &&
      Object.keys(a).every((k) => Object.hasOwn(b, k) && same(a[k], b[k]))
    );
  }

  async function send(row, confirm) {
    const action = snapshot(row, confirm),
      version = row.changed;
    status(confirm ? '正在提交…' : '正在保存…', 'saving');
    try {
      let result;
      try {
        result = await api(itemPath(row), { method: 'PUT', retries: 1, body: JSON.stringify(action) });
      } catch (e) {
        if (!live(row) || e.status !== 409 || !e.body?.current) throw e;
        const remote = e.body.current;
        const content = confirm ? { ...row.view.locked, ...action.values } : action.values;
        const accepted =
          remote.version === action.version &&
          remote.revision === action.revision + 1 &&
          remote.step_index === row.view.step_index + Number(confirm) &&
          (!row.clock ||
            (remote.listen_ms === action.listen_ms && remote.elapsed_ms === action.elapsed_ms)) &&
          same(content, confirm ? remote.locked : remote.draft) &&
          same([...remote.heard].sort(), [...action.heard].sort());
        if (!accepted) {
          conflict(row, remote);
          return false;
        }
        result = remote;
      }
      if (!live(row)) return false;
      row.view = result;
      row.retry = 0;
      if (confirm) row.draft = clone(result.draft);
      row.dirty = row.changed !== version;
      persist(row);
      status(
        row.dirty ? '尚未保存' : confirm ? (result.done ? '已提交' : '上一步已确认') : '草稿已保存',
        'saved'
      );
      error('');
      return true;
    } catch (e) {
      if (!live(row)) return false;
      status('尚未收到保存确认', 'error');
      error(e.message || '保存失败，请重试。');
      if (!confirm) {
        $('error').append(
          ' ',
          button('恢复服务器记录', () => {
            if (window.confirm('恢复后将丢弃本题尚未同步的修改，确定继续吗？')) discard(row);
          })
        );
      }
      if (!confirm && (!e.status || e.status >= 500 || e.status === 429)) {
        row.retry = Math.min(30000, (row.retry || 1500) * 2);
        schedule(row, row.retry);
      }
      return false;
    }
  }

  async function flush(row) {
    if (!row) return true;
    clearTimeout(row.timer);
    if (!live(row) || row.conflict) return false;
    if (!editable(row)) return true;
    if (!row.writing) {
      row.writing = (async () => {
        while (live(row) && row.dirty) {
          if (!(await send(row, false))) return false;
        }
        return live(row);
      })().finally(() => {
        row.writing = null;
      });
    }
    return row.writing;
  }

  async function beforeLeave() {
    if (!current) return true;
    pause();
    $('page').inert = true;
    try {
      const saved = await flush(current);
      if (!saved) notice('当前编辑尚未保存，请先处理保存提示。', 'warning');
      return saved;
    } finally {
      $('page').inert = state.sessionInvalid;
    }
  }

  function updateValue(row, id, value) {
    if (!canEdit(row) || !ready(row)) return;
    if (value === undefined) delete row.draft[id];
    else row.draft[id] = value;
    changed(row);
  }

  function options(box, field, values, checked, onChange, multiple = false) {
    const group = el('div', null, 'project-options');
    for (const [value, label] of values) {
      const outer = el('label'),
        input = el('input');
      input.type = multiple ? 'checkbox' : 'radio';
      input.name = 'answer-' + field.id;
      input.value = value;
      input.checked = multiple ? checked?.includes(value) : checked === value;
      input.onchange = () => {
        if (!multiple) return onChange(value);
        const choices = [...group.querySelectorAll(':checked')].map((x) => x.value);
        if (choices.length > field.max) {
          input.checked = false;
          return error('此题最多选择 ' + field.max + ' 项。');
        }
        onChange(choices.length ? choices : undefined);
      };
      outer.append(input, el('span', label));
      group.append(outer);
    }
    box.append(group);
  }

  function scale(box, field, label, current, onChange) {
    const line = el('div', null, 'project-scale');
    const marker = el('span', label),
      range = el('input'),
      value = el('output', current ?? '待评');
    range.type = 'range';
    range.setAttribute('aria-label', label);
    range.min = field.min;
    range.max = field.max;
    range.step = 1;
    range.value = current ?? Math.round((field.max + field.min) / 2);
    const rate = () => {
      value.textContent = range.value;
      line.classList.add('rated');
      onChange(range.valueAsNumber);
    };
    range.oninput = rate;
    range.onclick = () => {
      if (!line.classList.contains('rated')) rate();
    };
    range.onkeydown = (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        rate();
      }
    };
    if (current != null) line.classList.add('rated');
    line.append(marker, el('small', field.min), range, el('small', field.max), value);
    box.append(line);
  }

  function ranking(box, candidates, initial, onChange) {
    let order = initial || [];
    const controls = el('div', null, 'project-options');
    const chosen = el('ol', null, 'project-ranking');
    function draw() {
      chosen.replaceChildren();
      controls.replaceChildren();
      for (const t of candidates) {
        const add = button(t.label, () => {
          order = [...order, t.id];
          onChange(order);
          draw();
          (controls.querySelector('button:enabled') || chosen.querySelector('button:enabled'))?.focus();
        });
        add.disabled = order.includes(t.id);
        controls.append(add);
      }
      for (const [index, id] of order.entries()) {
        const label = candidates.find((t) => t.id === id).label;
        const li = el('li'),
          line = el('div');
        line.append(el('strong', label));
        for (const [action, delta] of [
          ['上移', -1],
          ['下移', 1],
          ['移除', 0],
        ]) {
          const control = button(action, () => {
            const next = order.slice();
            next.splice(index, 1);
            if (delta) next.splice(index + delta, 0, id);
            order = next;
            onChange(order.length ? order : undefined);
            draw();
            const pos = index + delta;
            (
              chosen.children[pos]?.querySelector('button:enabled') ||
              controls.querySelector('button:enabled')
            )?.focus();
          });
          control.setAttribute('aria-label', action + label);
          control.disabled = index + delta < 0 || index + delta >= order.length;
          line.append(control);
        }
        li.append(line);
        chosen.append(li);
      }
    }
    box.append(el('p', '按要求依次选择候选，首选项排在最前。', 'fine-print'), controls, chosen);
    draw();
  }

  function interval(box, tracks, initial, onChange) {
    const line = el('div', null, 'project-interval'),
      select = el('select');
    for (const track of tracks) {
      const option = el('option', track.label);
      option.value = track.id;
      select.append(option);
    }
    select.value = initial?.track ?? tracks[0].id;
    const fields = [select];
    for (const attr of ['start', 'end']) {
      const input = el('input');
      input.type = 'number';
      input.min = '0';
      input.step = 'any';
      input.value = initial?.[attr] ?? '';
      fields.push(input);
    }
    function syncInterval() {
      const track = tracks.find((t) => t.id === select.value);
      const [, left, right] = fields;
      left.max = right.max = track.duration;
      if (!left.value && !right.value) return onChange(undefined);
      onChange({ track: track.id, start: left.valueAsNumber, end: right.valueAsNumber });
    }
    fields.forEach((input, i) => {
      const label = el('label', ['所选音轨', '起点（秒）', '终点（秒）'][i]);
      input.oninput = syncInterval;
      label.append(input);
      line.append(label);
    });
    box.append(line);
  }

  function renderField(row, field, index) {
    const box = el('fieldset');
    box.dataset.field = field.id;
    const legend = el('legend', index + 1 + '. ' + field.label);
    if (field.optional) legend.append(el('small', '可选'));
    box.append(legend);
    const previous = Object.hasOwn(row.draft, field.id) ? row.draft[field.id] : undefined;
    const update = (value) => updateValue(row, field.id, value);
    const candidates = row.tracks.filter((t) => t.role === 'candidate');
    switch (field.kind) {
      case 'choice':
      case 'multiple_choice': {
        const multi = field.kind === 'multiple_choice';
        if (multi) {
          const min = field.min ?? (field.optional ? 0 : 1),
            max = field.max ?? field.options.length;
          box.append(
            el('p', min === max ? '请选择 ' + min + ' 项' : '可选择 ' + min + '–' + max + ' 项', 'fine-print')
          );
        }
        options(
          box,
          field,
          field.options.map((x) => [x, x]),
          previous,
          update,
          multi
        );
        break;
      }
      case 'pick': {
        const choices = candidates.map((t) => [t.id, t.label]);
        if (field.tie) choices.push(['tie', '无明显差异']);
        options(box, field, choices, previous, update);
        break;
      }
      case 'scale':
        if (field.max - field.min <= 10) {
          const values = Array.from({ length: field.max - field.min + 1 }, (_, i) => [
            field.min + i,
            field.min + i,
          ]);
          options(box, field, values, previous, update);
        } else scale(box, field, '评分', previous, update);
        break;
      case 'each_scale':
        for (const c of candidates) {
          scale(box, field, c.label, previous?.[c.id], (value) => {
            update({ ...row.draft[field.id], [c.id]: value });
          });
        }
        break;
      case 'rank':
        ranking(box, candidates, previous, update);
        break;
      case 'text': {
        const input = el('textarea');
        input.setAttribute('aria-label', field.label);
        input.rows = 3;
        input.value = previous ?? '';
        input.maxLength = field.limit ?? 2000;
        input.oninput = () => update(input.value);
        box.append(input);
        break;
      }
      case 'interval':
        interval(box, row.tracks, previous, update);
        break;
    }
    if (field.optional && !['text', 'multiple_choice'].includes(field.kind)) {
      box.append(
        button(
          '清空',
          () => {
            update(undefined);
            box.replaceWith(renderField(row, field, index));
          },
          'quiet'
        )
      );
    }
    return box;
  }

  function customView(row) {
    return clone({
      tracks: row.tracks.map(({ id, role, label, duration }) => ({ id, role, label, duration })),
      heard: [...row.heard],
      step: row.view.step,
      locked: row.view.locked,
      draft: row.draft,
      ready: editable(row) && !row.conflict && ready(row),
    });
  }

  function mount(row) {
    const container = $('fields');
    const save = (values) => {
      if (!canEdit(row) || !ready(row)) return;
      if (values && typeof values === 'object' && !Array.isArray(values)) {
        row.draft = clone(values);
        changed(row);
      }
    };
    row.custom = window.mountCustom({
      container,
      slug: row.project.id,
      view: customView(row),
      onDraft: save,
      onPlay: (id) => play(row, id),
      onSubmit: (values) => {
        if (!canEdit(row) || !ready(row)) return;
        if (values !== undefined) save(values);
        // A frame may request submission, but must not lock a participant's
        // answer without a deliberate action in the trusted host.
        status('请点击下方按钮确认提交');
      },
    });
  }

  function sync(row) {
    const { view } = row;
    const missing = required(row).filter((t) => !row.heard.has(t.id));
    const allowed = !row.conflict && editable(row) && !missing.length;
    if (row.clock) {
      for (const track of row.tracks) {
        track.blocked = editable(row) && track.role !== 'reference' && !row.heard.has(row.tracks[0].id);
        track.refresh?.();
      }
    }
    $('heard').textContent = '已听 ' + row.heard.size + ' / ' + row.tracks.length;
    $('gate').textContent = !writable()
      ? '当前为试听模式，可自由播放和切换题目。'
      : view.done
        ? '本题已完成，确认的答案已锁定。'
        : missing.length
          ? '请完整听完' + missing.map((t) => t.label).join('、') + '后再作答。'
          : view.step_index + 1 < view.step_count
            ? '确认后将锁定本步骤的答案，再展示下一步内容。'
            : '填写必答项后提交。已提交的答案将锁定。';
    for (const field of $('fields').querySelectorAll('fieldset')) field.disabled = !allowed;
    $('next').disabled = row.conflict || (editable(row) && !allowed);
    $('save').disabled = row.conflict;
    $('prev').disabled = row.conflict || view.number === 1;
    row.custom?.update(customView(row));
  }

  function answerLabel(row, value, kind) {
    const label = (id) => row.tracks.find((t) => t.id === id)?.label || id;
    if (kind === 'text' || kind === 'choice') return value || '未填写';
    if (Array.isArray(value)) return value.map(label).join(kind === 'rank' ? ' → ' : '、');
    if (value && typeof value === 'object') {
      if (value.track) return label(value.track) + ' · ' + value.start + '–' + value.end + ' 秒';
      return row.tracks
        .filter((t) => Object.hasOwn(value, t.id))
        .map((t) => t.label + ' ' + value[t.id])
        .join('，');
    }
    return value === 'tie' ? '无明显差异' : label(value);
  }

  function renderStep(row) {
    const { view, project } = row;
    const writing = editable(row),
      last = view.number === view.count;
    $('current').textContent = '第 ' + view.number + ' / ' + view.count + ' 题';
    $('progress').max = view.count;
    $('progress').value = writable() ? project.reviewed : view.number;
    $('progress').setAttribute('aria-label', writable() ? '我的完成进度' : '当前位置');
    $('count').textContent = writable() ? '已提交 ' + project.reviewed + ' 题' : '试听模式';
    $('help').textContent =
      row.tracks.length > 1
        ? '可随时重听。播放一段时其他音轨会自动暂停。'
        : '可重复播放。按空格键播放或暂停。';
    if (row.clock) $('help').textContent = '可重复收听。空格键可播放或暂停。';
    $('prompt').textContent = !writable()
      ? '试听导航'
      : view.done
        ? '已提交的回答'
        : view.step_count > 1
          ? '步骤 ' + (view.step_index + 1) + ' / ' + view.step_count
          : row.clock
            ? '听感评分'
            : '记录听感';
    $('save').hidden = !writing;
    $('next').textContent = !writing
      ? last
        ? '返回大厅'
        : '下一题 →'
      : view.step_index + 1 < view.step_count
        ? '确认，下一步 →'
        : last
          ? '提交本题'
          : '提交，下一题 →';
    const locked = $('locked');
    locked.replaceChildren();
    if (row.clock && writable() && view.done) {
      window.renderDialectFields({ box: locked, draft: view.locked, readOnly: true });
      if (project.reviewed === view.count) study.completed();
    } else if (writable() && Object.keys(view.locked).length) {
      const box = el('details', null, 'methodology');
      box.open = view.done;
      box.append(el('summary', '已确认的答案'));
      for (const [key, value] of Object.entries(view.locked)) {
        const spec = view.locked_fields?.find((f) => f.id === key);
        box.append(el('h3', spec?.label || key), el('p', answerLabel(row, value, spec?.kind)));
      }
      locked.append(box);
    }
    row.custom?.destroy();
    row.custom = null;
    $('fields').replaceChildren();
    if (writing) {
      if (row.clock) {
        window.renderDialectFields({
          box: $('fields'),
          draft: row.draft,
          readOnly: false,
          onChange(values) {
            if (!canEdit(row) || !ready(row)) return;
            row.clock.start();
            row.draft = values;
            changed(row);
          },
        });
      } else if (view.renderer === 'custom') mount(row);
      else view.step.fields.forEach((f, i) => $('fields').append(renderField(row, f, i)));
    }
    sync(row);
  }

  function validate(row) {
    const count = row.tracks.filter((t) => t.role === 'candidate').length;
    for (const field of row.view.step.fields) {
      const value = Object.hasOwn(row.draft, field.id) ? row.draft[field.id] : undefined;
      if (field.optional && value === undefined) continue;
      let valid = value !== undefined;
      if (valid) {
        switch (field.kind) {
          case 'rank':
            valid = value?.length === count;
            break;
          case 'each_scale':
            valid = value && Object.keys(value).length === count;
            break;
          case 'multiple_choice':
            valid = value?.length >= (field.min ?? (field.optional ? 0 : 1));
            break;
          case 'text':
            valid = field.optional || (typeof value === 'string' && !!value.trim());
            break;
          case 'interval':
            valid = Number.isFinite(value?.start) && Number.isFinite(value?.end) && value.start < value.end;
            break;
        }
      }
      if (!valid) {
        error('请完成「' + field.label + '」后再提交。');
        const box = [...$('fields').querySelectorAll('fieldset')].find((e) => e.dataset.field === field.id);
        box?.querySelector('input,textarea,select,button:enabled')?.focus();
        return false;
      }
    }
    return true;
  }

  async function guarded(action) {
    if (state.busy || state.sessionInvalid) return;
    state.busy = true;
    $('page').inert = true;
    pause();
    try {
      await action();
    } catch (e) {
      fail(e);
    } finally {
      $('page').inert = state.sessionInvalid;
      state.busy = false;
    }
  }

  function next() {
    const row = current;
    if (!live(row) || state.busy || row.conflict) return;
    const { number, count } = row.view;
    const writing = editable(row);
    if (writing && (!ready(row) || !validate(row))) return;
    guarded(async () => {
      if (!(await flush(row))) return;
      if (writing) {
        if (!(await send(row, true))) return;
        if (row.view.done) row.project.reviewed++;
        renderStep(row);
        if (!row.view.done || number === count) {
          if (row.view.done && count === row.project.reviewed) {
            notice('全部题目已提交，谢谢你的参与。');
          }
          window.scrollTo(0, 0);
          return;
        }
      } else if (number === count) return showHall();
      await load(row.project, number + 1);
    });
  }

  $('next').onclick = next;
  $('prev').onclick = () =>
    guarded(async () => {
      const row = current;
      if (row && row.view.number > 1 && (await flush(row))) await load(row.project, row.view.number - 1);
    });
  $('save').onclick = async () => {
    const row = current;
    if (row && (await flush(row)) && live(row)) status('已与服务器同步', 'saved');
  };
  document.addEventListener('keydown', (event) => {
    if (!live(current) || state.busy || event.isComposing || document.querySelector('dialog[open]')) return;
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      if (!event.repeat) next();
    } else if (
      event.code === 'Space' &&
      !event.target.closest('input,textarea,select,button,a,audio,summary')
    ) {
      event.preventDefault();
      if (event.repeat) return;
      const playing = current.tracks.find((t) => !current.players.get(t.id).paused);
      const pending = current.tracks.find((t) => !current.heard.has(t.id));
      play(current, (playing || pending || current.tracks[0]).id);
    }
  });
  window.addEventListener('online', () => {
    if (current?.dirty && !current.conflict) schedule(current, 0);
  });
  window.addEventListener('beforeunload', (event) => {
    if (current?.dirty || (current && state.busy)) {
      event.preventDefault();
      event.returnValue = '';
    }
  });
  return { refresh, available, categories, cards, dialectList, open, close, invalidate, beforeLeave, pause };
};
