(() => {
  'use strict';
  const $ = (id) => document.getElementById(id),
    audio = $('audio-player');
  const names = { tianjin: '天津话', shanghai: '上海话', southwest: '汉地川渝方言', emotion: '情感语音听审' },
    roles = { developer: '开发者', annotator: '标注者', listener: '试听者' };
  const fallbackProfiles = {
    tianjin: {
      id: 'tianjin',
      target_label: '天津话',
      decision_options: ['', '天津话', '非天津话', '不确定'],
      accent_options: ['', '天津口音', '其他北方口音', '普通话', '其他口音', '无法细分'],
    },
    shanghai: {
      id: 'shanghai',
      target_label: '上海话',
      decision_options: ['', '上海话', '非上海话', '不确定'],
      accent_options: ['', '市区上海话', '上海郊区口音', '其他吴语', '普通话', '其他口音', '无法细分'],
    },
    southwest: {
      id: 'southwest',
      target_label: '川渝方言',
      decision_options: ['', '川渝方言', '非川渝方言', '不确定'],
      accent_options: [
        '',
        '四川口音',
        '重庆口音',
        '云南口音',
        '武汉或湖北相关口音',
        '其他西南官话口音',
        '普通话',
        '其他口音',
        '无法细分',
      ],
    },
  };
  const defaults = () => ({
    decision: '',
    accent: '',
    language_mix: '',
    confidence: '',
    quality: '',
    quality_issues: [],
    asr_preference: '',
    punctuation: '',
    transcript_correct: null,
    corrected_text: '',
    dialect_words: '',
    notes: '',
    model_evidence_seen: false,
  });
  const state = {
    session: null,
    sessionInvalid: false,
    profiles: fallbackProfiles,
    tasks: [],
    region: '',
    task: null,
    profile: null,
    items: [],
    item: null,
    total: 0,
    page: 1,
    limit: 30,
    filters: { scene: '', reviewed: 'all' },
    revision: 0,
    payload: defaults(),
    dirty: false,
    version: 0,
    saveTimer: null,
    saveTask: null,
    conflict: null,
    busy: false,
    generation: 0,
    timer: { active_ms: 0, listen_ms: 0, running: false },
    timerAt: performance.now(),
    timerContext: null,
    timerQueue: [],
    timerSending: null,
    timerView: 0,
    manualPaused: false,
    lastActivity: Date.now(),
    timerReason: '尚未开始',
    stats: null,
    legacyPage: 1,
    catalog: null,
  };
  const dev = () => state.session?.role === 'developer',
    writable = () => ['developer', 'annotator'].includes(state.session?.role),
    isListener = () => state.session?.role === 'listener';
  const canSeeScenes = () => !emotion.active() && (dev() || state.task?.mode === 'showcase');
  const auditTask = () => dev() && !!state.task?.developer_only && !!state.task?.audit_summary;
  const asrAudit = () => auditTask() && state.task.audit_summary.kind === 'asr';
  const reviewReasonLabels = {
    negative_or_uncertain: '方言否／不确定',
    gold: '原质检题',
    asr_feedback: 'ASR 问题／修订',
    positive_sample: '方言正例抽查',
    asr_control: 'ASR 正确样本抽查',
  };
  const hasASRReview = (p) =>
    typeof p.transcript_correct === 'boolean' ||
    !!p.punctuation ||
    !!p.asr_preference ||
    !!p.corrected_text?.trim() ||
    !!p.dialect_words?.trim();
  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };
  const clear = (e) => e.replaceChildren();
  const numberFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
  const fmt = (n) => (Number.isFinite(Number(n)) ? numberFormat.format(Number(n)) : '—');
  const clock = (ms) => {
    const s = Math.max(0, Math.floor((Number(ms) || 0) / 1000)),
      m = Math.floor(s / 60);
    return m >= 60
      ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
      : `${String(m).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
  };
  const humanTime = (ms) => (Number(ms) > 0 ? clock(ms) : '00:00');
  const when = (s) => {
    try {
      return new Date(s).toLocaleString('zh-CN', { hour12: false });
    } catch {
      return s || '—';
    }
  };
  const base = () =>
    `/api/tasks/${encodeURIComponent(state.task.id)}/items/${encodeURIComponent(state.item.id)}`;
  const button = (text, fn, cls = '') => {
    const b = el('button', text, cls);
    b.type = 'button';
    b.addEventListener('click', fn);
    return b;
  };
  const emotion = window.createEmotionForm({
    state,
    api,
    el,
    button,
    transition,
    move,
    markChanged,
    flushSave,
    openTask,
    resume: resumeEmotion,
    notice,
    fail,
    canWrite: writable,
    onPlay: () => {
      activity();
      if (!writable() || emotion.locked() || state.sessionInvalid || state.busy) return;
      if (!state.timer.running && !state.manualPaused) startTimer().catch(() => {});
      else if (state.timer.running) timerEvent('heartbeat', true).catch(() => {});
    },
    onPause: (listening) => {
      if (writable() && state.timer.running) timerEvent('heartbeat', listening).catch(() => {});
    },
  });
  const projects = window.createProjects({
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
  });
  const reviewDefaults = () => (emotion.active() ? emotion.emptyPayload() : defaults());
  const listening = () => (emotion.active() ? emotion.isPlaying() : !audio.paused && !audio.ended);
  function pausePlayers() {
    audio.pause();
    emotion.pause();
    projects.pause();
  }
  function entryRegion(data) {
    const regions = data.regions || [];
    if (!regions.length || projects.available()) return '';
    if (regions.length === 1) return regions[0];
    return !regions.includes('emotion') && regions.includes(data.default_region) ? data.default_region : '';
  }
  function notice(message, type = '') {
    const e = $('global-notice');
    e.hidden = !message;
    e.textContent = message;
    e.className = `notice ${type}`;
  }
  function saveStatus(message, cls = '') {
    const ids = emotion.active() ? ['emotion-save-status'] : ['save-status', 'asr-save-status'];
    for (const id of ids) {
      const e = $(id);
      if (e.textContent !== message) e.textContent = message;
      e.className = `save-status ${cls}`;
    }
  }
  function fail(error) {
    notice(error.message || '暂时无法完成请求，请稍后重试。', 'error');
  }
  async function api(path, options = {}) {
    const method = options.method || 'GET',
      retries = options.retries ?? (method === 'GET' ? 2 : 0);
    let last;
    const mutating = method !== 'GET' && path !== '/api/login';
    if (mutating && state.sessionInvalid) {
      const e = new Error('会话已切换，请保留草稿后刷新页面重新登录。');
      e.status = 409;
      e.body = { error: 'session_changed' };
      throw e;
    }
    for (let attempt = 0; attempt <= retries; attempt++) {
      const controller = new AbortController(),
        timeout = setTimeout(() => controller.abort(), options.timeoutMs ?? 20000);
      try {
        const response = await fetch(path, {
          credentials: 'same-origin',
          cache: 'no-store',
          ...options,
          headers: {
            'Content-Type': 'application/json',
            ...(mutating && state.session?.client_session_token
              ? { 'X-Workbench-Session': state.session.client_session_token }
              : {}),
            ...(options.headers || {}),
          },
          signal: controller.signal,
        });
        let data;
        try {
          data = await response.json();
        } catch {
          if (response.ok) throw new Error('服务器确认信息不完整');
          data = { message: `服务暂时返回异常（${response.status}），请重试。` };
        }
        if (!response.ok) {
          const e = new Error(data.message || data.error || `请求失败（${response.status}）`);
          e.status = response.status;
          e.body = data;
          if (data.error === 'session_changed') {
            if (!options.sessionToken || options.sessionToken === state.session?.client_session_token)
              invalidateSession();
            throw e;
          }
          if (response.status >= 500 && attempt < retries) {
            last = e;
            await new Promise((r) => setTimeout(r, 500 * (attempt + 1)));
            continue;
          }
          throw e;
        }
        return data;
      } catch (e) {
        last = e;
        if (e.status || attempt >= retries) throw e;
        if (e.name === 'AbortError') last = new Error('请求超时，当前编辑已保留，请重试。');
        await new Promise((r) => setTimeout(r, 450 * (attempt + 1)));
      } finally {
        clearTimeout(timeout);
      }
    }
    throw last;
  }
  function invalidateSession() {
    if (state.sessionInvalid) return;
    persistDraft();
    state.sessionInvalid = true;
    projects.invalidate();
    resetTimerTracking();
    clearSourceReview();
    clearTimeout(state.saveTimer);
    state.timer.running = false;
    state.timerReason = '会话已切换';
    renderTimer();
    pausePlayers();
    emotion.clearTracks();
    clear($('stats-content'));
    if ($('stats-dialog').open) $('stats-dialog').close();
    notice(
      '登录身份已在其他窗口切换。当前草稿保留在本机，已停止保存；请刷新后按正确身份重新进入。',
      'warning'
    );
    $('global-notice').append(
      button('保留草稿并刷新', () => {
        persistDraft();
        state.dirty = false;
        location.reload();
      })
    );
  }
  function normalizeProfiles(value) {
    const rows = Array.isArray(value) ? value : Object.values(value || {}),
      out = { ...fallbackProfiles };
    for (const p of rows) if (p && p.id) out[p.id] = { ...out[p.id], ...p };
    return out;
  }
  function setTheme(region) {
    document.body.dataset.region = region || '';
  }
  function setRoles() {
    document.body.dataset.role = state.session.role;
    $('role-badge').textContent = roles[state.session.role] || state.session.role;
    $('reviewer-name').textContent = state.session.reviewer || '';
    document.querySelectorAll('.developer-only').forEach((e) => (e.hidden = !dev()));
    $('timer-panel').hidden = true;
    clearSourceReview();
    state.stats = null;
    clear($('stats-content'));
    if ($('stats-dialog').open) $('stats-dialog').close();
    $('hall-description').textContent = dev()
      ? '按地区和场景准备新批次，发布任务，审核标准答案，并查看标注质量与用时。'
      : isListener()
        ? '这里展示向试听者开放的任务。可以按场景欣赏和比较不同声音，无需填写标注。'
        : '选择一项任务，从音频本身作出判断。草稿自动保存，完成题目后可随时退出、下次继续。';
  }
  async function boot() {
    try {
      const data = await api('/api/session');
      state.profiles = normalizeProfiles(data.profiles);
      state.region = entryRegion(data);
      setTheme(state.region);
      if (data.authenticated) {
        state.session = data;
        await enterApp();
      }
    } catch (e) {
      $('login-error').textContent = e.message || '连接失败，请刷新页面重试。';
    }
  }
  async function enterApp() {
    state.generation++;
    state.sessionInvalid = false;
    resetTimerTracking();
    setRoles();
    notice('');
    $('task-search').value = '';
    clear($('task-grid'));
    $('hall-count').textContent = '正在加载任务…';
    await projects.refresh();
    state.region = entryRegion(state.session);
    const hasDialects = state.session.regions.some((region) => region !== 'emotion');
    for (const id of ['gold-admin', 'legacy-open']) $(id).hidden = !dev() || !hasDialects;
    document.querySelector('.top-actions a.developer-only').hidden = !dev() || !hasDialects;
    if (!state.session.regions.length)
      $('hall-description').textContent = isListener()
        ? '选择任务试听音频。本次访问不会提交答案。'
        : '选择一项实验，按提示试听并作答。草稿会自动保存。';
    $('login-screen').hidden = true;
    $('app').hidden = false;
    $('login-error').textContent = '';
    const params = new URLSearchParams(location.hash.slice(1));
    const taskId = params.get('task'),
      projectId = params.get('project');
    const dialectStudy = params.get('study') === 'dialect';
    await showHall(!!(taskId || projectId || dialectStudy), false);
    if (projectId || dialectStudy) {
      try {
        if (projectId) await projects.open(projectId);
        else projects.dialectList();
      } catch (e) {
        history.replaceState(null, '', location.pathname + location.search);
        fail(e);
      }
      return;
    }
    const requestedAnswers = new URLSearchParams(location.search).get('answers');
    if (requestedAnswers) {
      if (!dev()) {
        notice('标准答案由开发者维护。请点右上角退出，使用开发者访问码重新登录。', 'warning');
        return;
      }
      const target = state.tasks.find((t) => t.region === 'emotion' && t.id === requestedAnswers);
      if (target) {
        await openAnswerEditor(target);
        return;
      }
      notice('当前访问码没有该情感任务的维护权限，或链接中的任务不存在。', 'warning');
      return;
    }
    if (taskId) {
      try {
        await openTask(taskId);
      } catch (e) {
        history.replaceState(null, '', location.pathname + location.search);
        notice('此任务暂不可访问，请确认访问码权限，或从大厅选择其他任务。', 'warning');
      }
    }
  }
  async function login(event) {
    event.preventDefault();
    $('login-button').disabled = true;
    $('login-error').textContent = '';
    try {
      await api('/api/login', {
        method: 'POST',
        body: JSON.stringify({ reviewer: $('reviewer').value.trim(), passcode: $('passcode').value }),
      });
      $('passcode').value = '';
      const data = await api('/api/session');
      state.session = data;
      state.profiles = normalizeProfiles(data.profiles);
      state.region = entryRegion(data);
      await enterApp();
    } catch (e) {
      $('login-error').textContent = e.message;
    } finally {
      $('login-button').disabled = false;
    }
  }
  async function logout() {
    await transition(async () => {
      await api('/api/logout', { method: 'POST', body: '{}' });
      state.generation++;
      projects.close(true);
      state.session = null;
      emotion.clearTracks();
      state.task = null;
      state.item = null;
      clearSourceReview();
      clearTimeout(state.saveTimer);
      audio.pause();
      audio.removeAttribute('src');
      $('app').hidden = true;
      $('login-screen').hidden = false;
      document.body.removeAttribute('data-role');
      notice('');
    });
  }
  async function showHall(preserveHash = false, refresh = true) {
    projects.close();
    if (refresh) {
      notice('');
      await projects.refresh();
    }
    const categories = projects.categories();
    for (const region of state.session.regions) categories.add(region);
    document
      .querySelectorAll('.region-tabs [data-region]')
      .forEach((b) => (b.hidden = !!b.dataset.region && !categories.has(b.dataset.region)));
    if (!categories.has(state.region)) state.region = '';
    retireTimerContext('已离开题目');
    if (!preserveHash) history.replaceState(null, '', location.pathname + location.search);
    pausePlayers();
    emotion.clearTracks();
    state.task = null;
    state.item = null;
    clearSourceReview();
    state.dirty = false;
    $('task-hall').hidden = false;
    $('workspace-page').hidden = true;
    setTheme(state.region);
    await loadTasks();
  }
  let listRequest = 0;
  async function loadTasks() {
    const generation = state.generation,
      seq = ++listRequest;
    const data =
      !state.session.regions.length || (state.region && !state.session.regions.includes(state.region))
        ? { tasks: [] }
        : await api('/api/tasks' + (state.region ? '?region=' + encodeURIComponent(state.region) : ''));
    if (generation !== state.generation || seq !== listRequest) return;
    state.tasks = data.tasks || [];
    const emotionTasks = state.tasks
      .filter((t) => t.region === 'emotion')
      .sort((a, b) => a.emotion_part - b.emotion_part);
    let i = 0;
    state.tasks = state.tasks.map((t) => (t.region === 'emotion' ? emotionTasks[i++] : t));
    renderTasks();
  }
  function taskDescription(task) {
    const description = task.description || '';
    return dev() && task.region === 'emotion' && Number(task.emotion_part) === 2
      ? description.replace(/^完成第一部分后，/, '')
      : description;
  }
  function renderTasks() {
    const dialectRegions = state.session.regions.filter((region) => region !== 'emotion');
    $('create-task').hidden =
      !dev() || !dialectRegions.length || (state.region && !dialectRegions.includes(state.region));
    document.querySelectorAll('[data-region]').forEach((b) => {
      if (b.tagName === 'BUTTON') b.classList.toggle('active', b.dataset.region === state.region);
    });
    const q = $('task-search').value.trim().toLowerCase(),
      tasks = state.tasks.filter((t) => !q || `${t.title} ${t.description || ''}`.toLowerCase().includes(q));
    clear($('task-grid'));
    const projectCount = projects.cards(q, $('task-grid'));
    $('hall-count').textContent = `${tasks.length + projectCount} 项${isListener() ? '开放' : ''}任务`;
    $('hall-empty').hidden = tasks.length + projectCount > 0;
    for (const t of tasks) {
      const card = el('article', null, 'task-card'),
        head = el('div', null, 'task-card-head');
      head.append(
        el('span', names[t.region] || t.region, 'eyebrow'),
        el(
          'span',
          t.status === 'published' ? '已发布' : t.status === 'archived' ? '已归档' : '草稿',
          `tag ${t.status === 'published' ? 'active' : 'draft'}`
        )
      );
      card.append(
        head,
        el('h2', t.title),
        el('p', taskDescription(t) || '独立试听本批音频，记录实际听感。', 'task-card-description')
      );
      const chips = el('div', null, 'scene-chips');
      if (dev() && t.developer_only)
        chips.append(
          el(
            'span',
            t.audit_summary?.kind === 'asr' ? '仅开发者 · ASR 审核任务' : '仅开发者 · 方言审核任务',
            'tag audit-tag'
          )
        );
      if (t.region === 'emotion') {
        chips.append(
          el('span', Number(t.emotion_part) === 1 ? '参考与候选 A/B' : '类别 · 强度 · 描述评分', 'scene-chip')
        );
        if (state.session.role === 'annotator' && Number(t.emotion_part) === 2 && !t.part2_started)
          chips.append(el('span', t.part2_available ? '可开始第二部分' : '完成第一部分后开放', 'scene-chip'));
        if (state.session.role === 'annotator' && Number(t.emotion_part) === 1 && t.part1_locked)
          chips.append(el('span', '答卷已锁定', 'scene-chip'));
      } else if (dev() || t.mode === 'showcase') {
        for (const [scene, count] of Object.entries(t.scene_counts || {}).slice(0, 12))
          chips.append(el('span', `${scene} ${count}`, 'scene-chip'));
      } else chips.append(el('span', t.show_asr ? '听辨与转写评测' : '独立听辨评测', 'scene-chip'));
      if (t.listener_visible && dev()) chips.append(el('span', '向试听者开放', 'scene-chip'));
      card.append(chips);
      const footer = el('div', null, 'task-card-footer'),
        metrics = el('div');
      metrics.append(el('strong', fmt(t.count)), el('small', t.region === 'emotion' ? '道题' : '段音频'));
      if (!isListener())
        metrics.append(
          el('p', `已完成 ${fmt(t.reviewed || 0)} ${t.region === 'emotion' ? '题' : '段'}`, 'fine-print')
        );
      footer.append(
        metrics,
        button(
          isListener()
            ? '开始试听 →'
            : t.status === 'draft'
              ? '预览草稿 →'
              : t.developer_only
                ? t.reviewed
                  ? '继续审核 →'
                  : '开始审核 →'
                : t.reviewed
                  ? '继续任务 →'
                  : '进入任务 →',
          () => transition(() => openTask(t.id)),
          'primary'
        )
      );
      card.append(footer);
      if (t.retired_count)
        card.append(
          el('p', `已撤下 ${fmt(t.retired_count)} 条不再使用的素材；当前数量已扣除。`, 'fine-print')
        );
      if (dev()) {
        const admin = el('div', null, 'task-card-admin');
        if (t.region !== 'emotion') admin.append(button('编辑设置', () => openEditor(t), 'quiet'));
        if (t.status === 'draft') admin.append(button('发布任务', () => publishTask(t, card), 'quiet'));
        if (t.region !== 'emotion' && t.status === 'published')
          admin.append(button('归档任务', () => archiveTask(t, card), 'quiet'));
        if (t.region === 'emotion') {
          const visibility = button(
            t.listener_visible ? '关闭试听者访问' : '向试听者开放',
            async () => {
              visibility.disabled = true;
              try {
                await api('/api/tasks/' + encodeURIComponent(t.id), {
                  method: 'PATCH',
                  body: JSON.stringify({ listener_visible: !t.listener_visible }),
                });
                await loadTasks();
              } catch (error) {
                fail(error);
                visibility.disabled = false;
              }
            },
            'quiet'
          );
          admin.append(
            button('维护标准答案', () => openAnswerEditor(t), 'primary'),
            visibility
          );
        }
        admin.append(button('任务统计', () => openStats(t.id), 'quiet'));
        if (t.retired_count) admin.append(button('撤下记录', () => openRetired(t.id), 'quiet'));
        card.append(admin);
      }
      $('task-grid').append(card);
    }
  }
  async function publishTask(t, card) {
    try {
      await api(`/api/tasks/${encodeURIComponent(t.id)}/publish`, { method: 'POST', body: '{}' });
      notice('任务已发布，可按对应访问码进入。');
      await loadTasks();
    } catch (e) {
      let p = card.querySelector('.task-admin-error');
      if (!p) {
        p = el('p', null, 'task-admin-error');
        card.append(p);
      }
      p.textContent = e.message;
    }
  }
  async function archiveTask(t, card) {
    if (!confirm(`归档“${t.title}”？已保存的标注会保留，任务将退出日常列表。`)) return;
    try {
      await api(`/api/tasks/${encodeURIComponent(t.id)}/archive`, { method: 'POST', body: '{}' });
      notice('任务已归档，评测记录保留。');
      await loadTasks();
    } catch (e) {
      fail(e);
    }
  }
  async function openTask(id) {
    const data = await api(`/api/tasks/${encodeURIComponent(id)}`);
    emotion.clearTracks();
    state.task = data.task || data;
    history.replaceState(
      null,
      '',
      location.pathname + location.search + '#task=' + encodeURIComponent(state.task.id)
    );
    state.profile = data.profile || state.profiles[state.task.region] || fallbackProfiles.tianjin;
    state.page = 1;
    state.filters = { scene: '', reviewed: 'all' };
    state.item = null;
    state.stats = null;
    setTheme(state.task.region);
    $('task-hall').hidden = true;
    $('workspace-page').hidden = false;
    $('task-title').textContent = state.task.title;
    $('task-description').textContent = taskDescription(state.task);
    $('task-region').textContent =
      `${names[state.task.region] || state.task.region} / ${auditTask() ? (asrAudit() ? 'ASR 审核任务 · 仅开发者' : '方言审核任务 · 仅开发者') : state.task.mode === 'showcase' ? '场景试听任务' : '标注评测任务'}`;
    $('task-scope').textContent = state.profile.scope_note || '';
    $('task-stats').hidden = isListener();
    $('task-progress-label').textContent = isListener()
      ? '本批声音'
      : auditTask()
        ? '我的审核进度'
        : '我的完成进度';
    updateProgress();
    clearSourceReview();
    configureAuditLayout();
    renderTaskMethod();
    renderProfile();
    populateScenes();
    $('reviewed-filter').value = 'all';
    $('reviewed-filter-box').hidden = isListener();
    $('review-form').hidden = !writable() || state.task.status !== 'published';
    $('timer-panel').hidden = !dev() || state.task.status !== 'published';
    $('developer-evidence').hidden = !dev();
    $('listening-badge').textContent = isListener() ? '场景试听' : auditTask() ? '开发者审核' : '独立听辨';
    $('emotion-form').hidden = !emotion.active();
    $('task-answers').hidden = !dev() || !emotion.active();
    const switchPart = $('emotion-switch-part');
    switchPart.hidden = !dev() || !emotion.active();
    if (!switchPart.hidden) switchPart.textContent = emotion.part() === 1 ? '前往第二部分' : '返回第一部分';
    $('dialect-listening-card').hidden = emotion.active();
    $('emotion-gate').hidden = true;
    $('work-layout').hidden = false;
    const timerAnchor = emotion.active() ? $('emotion-audio-hint') : $('audio-error');
    timerAnchor.after($('timer-panel'));
    if (emotion.active()) {
      $('task-region').textContent = '情感语音听审 / 第' + (emotion.part() === 1 ? '一' : '二') + '部分';
      $('review-form').hidden = true;
      $('asr-section').hidden = true;
      $('developer-evidence').hidden = true;
      $('task-methodology').open = false;
      if (dev()) $('task-scope').textContent = '开发者可按任意顺序标注两部分，进度分别保存。';
      if (isListener()) {
        $('task-description').textContent = '使用播放器试听本部分，可按题切换。';
        await loadList();
      } else if (!dev() && emotion.part() === 2 && !state.task.part2_started) showEmotionGate();
      else await resumeEmotion();
    } else {
      await loadList();
    }
    window.scrollTo({ top: 0, behavior: 'instant' });
  }
  function showEmotionGate() {
    $('work-layout').hidden = true;
    const gate = $('emotion-gate'),
      task = state.task;
    gate.hidden = false;
    clear(gate);
    gate.append(el('h2', task.part2_available ? '开始情感判断与描述打分' : '请先完成第一部分'));
    gate.append(
      el(
        'p',
        task.part2_available
          ? '进入本部分将锁定你在第一部分的全部答案。每段先确认类别、强度和音频问题，再为四条描述打分。'
          : '请先完成本人的全部情感比较题，之后可在此开始第二部分。'
      )
    );
    const review = button('返回第一部分', () =>
      transition(() => openTask('emotion-listening-comparison-202611'))
    );
    gate.append(review);
    if (task.part2_available)
      gate.append(
        button(
          '锁定第一部分并开始第二部分',
          () =>
            transition(async () => {
              await api('/api/tasks/' + encodeURIComponent(task.id) + '/begin', {
                method: 'POST',
                body: '{}',
              });
              await openTask(task.id);
            }),
          'primary'
        )
      );
  }
  async function resumeEmotion() {
    const task = state.task;
    state.filters.reviewed = 'all';
    $('reviewed-filter').value = 'all';
    state.page = 1;
    const unfinished = await api('/api/tasks/' + encodeURIComponent(task.id) + '/items?reviewed=no&limit=1');
    if (state.task !== task) return;
    const first = unfinished.items?.[0];
    if (first) state.page = Math.ceil(first.ordinal / state.limit);
    await loadList(first?.id || 'first');
  }

  function updateProgress() {
    if (!state.task) return;
    $('task-progress-value').textContent = isListener()
      ? `${fmt(state.task.count)} 段`
      : `${fmt(state.task.reviewed || 0)} / ${fmt(state.task.count)}`;
  }
  function renderTaskMethod() {
    const box = $('task-method-content');
    clear(box);
    if (emotion.active()) {
      if (isListener()) {
        box.append(el('p', '两部分均可直接进入。使用播放器试听，或在题目列表中选择下一段。'));
        return;
      }
      const counts = new Map(
        state.tasks.filter((t) => t.region === 'emotion').map((t) => [t.emotion_part, t.count])
      );
      counts.set(state.task.emotion_part, state.task.count);
      const comparisons = counts.has(1) ? `共 ${fmt(counts.get(1))} 题，` : '';
      const ratings = counts.has(2) ? `共 ${fmt(counts.get(2))} 段，` : '';
      box.append(
        el(
          'p',
          '全程约 6–8 小时，建议分 3–4 次完成。请戴耳机在安静环境中独立听辨，保持音量一致，不与他人讨论或使用翻译、语音识别工具。连续听 40–45 分钟后请休息。'
        )
      );
      const editNote = dev() ? '可随时返回修改比较题。' : '进入第二部分前可以修改。';
      box.append(
        el(
          'p',
          `第一部分 · 情感比较，${comparisons}约 2–3 小时。完整听过三段后，选择更接近参考的一方，或选「难以区分」。${editNote}`
        )
      );
      box.append(
        el(
          'p',
          `第二部分 · 情感判断与描述打分，${ratings}约 4–5 小时。每段先确认主要情感、强度和音频问题，再给四条匿名描述分别打分。下次使用同一固定代号登录即可续做。`
        )
      );
      return;
    }
    if (auditTask()) {
      renderAuditMethod(box);
      return;
    }
    if (state.task.retired_count)
      box.append(
        el(
          'p',
          state.task.retirement_notice ||
            `本任务已撤下 ${state.task.retired_count} 条素材，旧记录保留，当前统计已排除。`,
          'scope-note'
        )
      );
    box.append(
      el(
        'p',
        state.task.mode === 'showcase'
          ? '这是一项场景多样性任务。每个标签只代表来源粗分类，不证明每段都属于目标方言；当前片段与完整节目之间也可能存在场景差异。'
          : '先按声音独立判断；“不确定”是有效选择。草稿自动保存，点击完成按钮才计入完成进度。'
      )
    );
    if (dev())
      box.append(
        el(
          'p',
          '任务记录每次提交、有效标注用时及计时中的播放用时，可能含随机质检音频。切到后台或闲置后会暂停计时，可随时手动暂停、继续。'
        )
      );
    else if (writable()) box.append(el('p', '任务可能包含随机质检音频，请按实际听到的内容独立判断。'));
    if (dev())
      box.append(
        el(
          'p',
          '普通题与质检题的统计分开；质检成绩只衡量本批已知题的表现，不能单凭较短用时认定不认真。已发布任务的样本和音频版本保持固定。'
        )
      );
    if (canSeeScenes() && state.task.scene_counts)
      box.append(table(['场景粗标签', '片段数'], Object.entries(state.task.scene_counts)));
  }
  function populateScenes() {
    const s = $('scene-filter');
    clear(s);
    s.append(option('', '全部场景'));
    for (const [scene, count] of Object.entries(state.task.scene_counts || {}))
      s.append(option(scene, `${scene} · ${count}`));
    s.hidden = !canSeeScenes();
    document.querySelector('label[for=scene-filter]').hidden = !canSeeScenes();
    s.nextElementSibling.hidden = !canSeeScenes();
  }
  function configureAuditLayout() {
    const isASR = asrAudit(),
      audit = auditTask(),
      form = $('review-form'),
      asr = $('asr-section');
    if (isASR) $('source-review-panel').after(asr);
    else form.after(asr);
    $('review-stage-label').textContent = isASR
      ? '可选 / 方言与音质补充'
      : audit
        ? '01 / 我的审核结论'
        : '01 / 独立听辨';
    const action = isASR ? '完成转写复核，下一条 →' : audit ? '完成审核，下一条 →' : '完成此题，下一条 →';
    $('complete-next').textContent = action;
    $('asr-complete-next').textContent = action;
    $('asr-required-hint').textContent = isASR
      ? '本任务以转写和标点复核为主。请在上方填写转写评价或修订文本；这里的方言与音质字段可补充填写。'
      : audit
        ? '请结合原标注反馈，核对下方转写并填写你的审核结论。'
        : '本任务包含转写评测。请先完成独立听辨，再展开下方转写对照并核对文字，最后完成此题。';
    $('toggle-asr').querySelector('strong').textContent = isASR ? '转写对照与我的审核' : '展开转写对照与修订';
    $('toggle-asr').querySelector('small').textContent = audit
      ? '对照模型正文与原标注者修订，记录本次复核结果。'
      : '先独立听音，再对照已有转写。';
  }
  function renderAuditMethod(box) {
    const s = state.task.audit_summary,
      kind = asrAudit() ? 'ASR' : '方言';
    box.append(
      el(
        'p',
        `这是仅开发者可见的${kind}审核任务。每题保留原音频、原题号及标注者已完成版本，审核结果按当前开发者身份独立保存。`
      )
    );
    box.append(
      el(
        'p',
        asrAudit()
          ? '收录有转写问题或修订的题目，并抽取其余明确正确或均可的题目作对照。完成时填写转写评价或修订内容即可，方言判断可选。'
          : '收录全部方言否／不确定、原质检题，并从普通题中判是的样本抽查。重叠条件合并为同一道题。'
      )
    );
    const rows = [
      ['原任务', s.source_task_title || s.source_task_id],
      ['原标注者', s.source_reviewer],
      ['原已完成题数', s.source_completed],
      ['审核题数', s.total ?? state.task.count],
    ];
    for (const [reason, count] of Object.entries(s.reason_counts || {}))
      if (count) rows.push([reviewReasonLabels[reason] || reason, count]);
    box.append(table(['任务构成', '内容'], rows));
    if (s.asr_control_shortfall)
      box.append(
        el(
          'p',
          `可用正确对照不足：原计划抽取 ${s.asr_control_requested} 条，本批实际纳入 ${s.asr_control_count} 条。`,
          'fine-print'
        )
      );
    box.append(
      el(
        'p',
        '入选依据可能重叠，分项相加不代表总题数。原标注及质检答案只作复核依据；本任务的提交不改写原任务或题库答案。',
        'fine-print'
      )
    );
    if (state.task.retired_count) box.append(el('p', state.task.retirement_notice, 'scope-note'));
  }
  function clearSourceReview() {
    $('source-review-panel').hidden = true;
    for (const id of [
      'source-review-meta',
      'source-review-reasons',
      'source-review-fields',
      'source-review-corrected-text',
      'source-review-dialect-words',
      'source-review-notes',
    ])
      clear($(id));
  }
  function renderSourceReview() {
    clearSourceReview();
    const source = state.item?.source_review;
    if (!auditTask() || !source) return;
    const p = source.payload || {},
      shown = (value) => (value === undefined || value === null || value === '' ? '未填写' : value);
    $('source-review-panel').hidden = false;
    $('source-review-heading').textContent = asrAudit() ? '原标注与 ASR 反馈' : '原标注与修订记录';
    $('source-review-meta').textContent =
      `${source.reviewer || '原标注者'} · ${source.task_title || source.task_id} · 原题 ${source.ordinal} · 第 ${source.revision} 版${source.updated_at ? ' · 保存于 ' + when(source.updated_at) : ''}`;
    for (const reason of source.selection_reasons || [])
      $('source-review-reasons').append(el('span', reviewReasonLabels[reason] || reason, 'scene-chip'));
    const fields = [
      ['原方言判断', shown(p.decision)],
      ['具体口音', shown(p.accent)],
      ['片段内语言构成', shown(p.language_mix)],
      ['判断把握', shown(p.confidence)],
      ['音频质量', shown(p.quality)],
      ['音质问题标签', (p.quality_issues || []).join('、') || '未填写'],
      ['ASR 偏好', shown(p.asr_preference)],
      [
        '最终正文是否正确',
        typeof p.transcript_correct === 'boolean' ? (p.transcript_correct ? '正确' : '有错误') : '未填写',
      ],
      ['标点评价', shown(p.punctuation)],
      ['原题类型', source.is_gold ? '质检题' : '普通题'],
    ];
    if (source.is_gold) fields.push(['原质检答案', source.gold_truth?.decision || '未提供']);
    for (const [label, value] of fields) {
      const field = el('div', null, 'source-review-field');
      field.append(el('dt', label), el('dd', value));
      $('source-review-fields').append(field);
    }
    $('source-review-corrected-text').textContent = shown(p.corrected_text);
    $('source-review-dialect-words').textContent = shown(p.dialect_words);
    $('source-review-notes').textContent = shown(p.notes);
  }
  function option(value, text) {
    const o = el('option', text);
    o.value = value;
    return o;
  }
  function radios(container, name, values, form = true) {
    clear($(container));
    for (const [i, value] of values.entries()) {
      const label = el('label'),
        input = el('input');
      input.type = 'radio';
      input.name = name;
      input.value = value;
      if (form) input.setAttribute('form', 'review-form');
      if (container === 'decision-options') {
        const span = el('span', value);
        span.append(el('small', `快捷键 ${i + 1}`));
        label.append(input, span);
      } else label.append(input, document.createTextNode(value || '未判'));
      $(container).append(label);
    }
  }
  function renderProfile() {
    const p = state.profile;
    $('decision-question').textContent = `这段是${p.target_label}吗？`;
    radios(
      'decision-options',
      'decision',
      (p.decision_options || ['', p.target_label, '非' + p.target_label, '不确定']).filter(Boolean)
    );
    radios('confidence-options', 'confidence', ['高', '中', '低', '']);
    radios('quality-options', 'quality', ['可用', '有瑕疵', '不可用', '']);
    radios('asr-preference-options', 'asr_preference', ['FireRed', 'Qwen', '均可', '均有错误', '']);
    radios('punctuation-options', 'punctuation', ['正确', '需修改', '不确定', '']);
    radios('transcript-correct-options', 'transcript_correct', ['true', 'false', '']);
    [...$('transcript-correct-options').querySelectorAll('label')].forEach(
      (l, i) => (l.lastChild.textContent = ['正确', '有错误', '未判'][i])
    );
    clear($('accent'));
    for (const v of p.accent_options || ['', '无法细分']) $('accent').append(option(v, v || '未判'));
    clear($('language-mix'));
    for (const v of p.language_mix_options || [
      '',
      '主要为目标方言',
      '目标方言与普通话混合',
      '主要为非目标语言',
      '不确定',
    ])
      $('language-mix').append(option(v, v || '未判'));
    clear($('quality-issues'));
    for (const issue of [
      '背景音乐',
      '噪声',
      '人声损伤 / 分离残留',
      '静音过多',
      '句子截断',
      '喷麦',
      '循环重复',
      '多人重叠',
      '音量过小',
    ]) {
      const l = el('label'),
        i = el('input');
      i.type = 'checkbox';
      i.name = 'quality_issues';
      i.value = issue;
      l.append(i, document.createTextNode(issue));
      $('quality-issues').append(l);
    }
  }
  function rowSubtitle(row) {
    return `${emotion.active() ? (emotion.part() === 1 ? '情感比较' : '情感判断') : fmt(row.duration) + ' 秒'}${canSeeScenes() && row.scene ? ' · ' + row.scene : ''}${writable() ? ' · ' + (row.completed || row.reviewed ? '已完成' : '待完成') : ''}`;
  }
  function renderList() {
    clear($('sample-list'));
    $('list-count').textContent = fmt(state.total);
    $('page-label').textContent = `${state.page} / ${Math.max(1, Math.ceil(state.total / state.limit))}`;
    $('prev-page').disabled = state.page <= 1;
    $('next-page').disabled = state.page * state.limit >= state.total;
    for (const row of state.items) {
      const b = button(
          '',
          () => transition(() => loadItem(row.id)),
          `sample-row ${state.item?.id === row.id ? 'selected' : ''}`
        ),
        top = el('span', null, 'row-top');
      top.append(
        el('strong', `${emotion.active() ? '题目' : '音频'} ${String(row.ordinal || '').padStart(3, '0')}`)
      );
      if (writable()) top.append(el('span', row.completed || row.reviewed ? '●' : '○', 'review-dot'));
      b.append(top, el('span', rowSubtitle(row), 'row-sub'));
      b.dataset.itemId = row.id;
      if (state.item?.id === row.id) b.setAttribute('aria-current', 'true');
      $('sample-list').append(b);
    }
  }
  function highlightItem() {
    for (const node of $('sample-list').children) {
      const selected = node.dataset.itemId === state.item?.id;
      node.classList.toggle('selected', selected);
      if (selected) node.setAttribute('aria-current', 'true');
      else node.removeAttribute('aria-current');
    }
  }
  function updateRowCompletion(row) {
    const node = Array.from($('sample-list').children).find((n) => n.dataset.itemId === row.id);
    if (!node) return;
    const dot = node.querySelector('.review-dot');
    if (dot) dot.textContent = row.completed ? '●' : '○';
    node.querySelector('.row-sub').textContent = rowSubtitle(row);
  }
  async function loadList(select = 'first') {
    const generation = state.generation,
      taskId = state.task.id,
      params = new URLSearchParams({ page: state.page, limit: state.limit, ...state.filters }),
      data = await api(`/api/tasks/${encodeURIComponent(taskId)}/items?${params}`);
    if (generation !== state.generation || state.task?.id !== taskId) return;
    state.items = data.items || [];
    state.total = data.total || 0;
    state.page = data.page || state.page;
    renderList();
    if (!state.items.length) {
      emotion.clearTracks();
      state.item = null;
      state.dirty = false;
      $('sample-workspace').hidden = true;
      $('empty-state').hidden = false;
      audio.pause();
      audio.removeAttribute('src');
      return;
    }
    const row =
      select === 'last'
        ? state.items.at(-1)
        : select === 'current'
          ? state.items.find((x) => x.id === state.item?.id) || state.items[0]
          : state.items.find((x) => x.id === select) || state.items[0];
    await loadItem(row.id);
  }
  async function loadItem(id) {
    const generation = state.generation,
      taskId = state.task.id,
      item = await api(`/api/tasks/${encodeURIComponent(taskId)}/items/${encodeURIComponent(id)}`);
    if (generation !== state.generation || state.task?.id !== taskId) return;
    retireTimerContext('已切换题目');
    pausePlayers();
    state.item = item;
    state.revision = item.review?.revision || 0;
    state.payload = { ...reviewDefaults(), ...(item.review?.payload || {}) };
    state.dirty = false;
    state.version = 0;
    state.conflict = null;
    state.manualPaused = false;
    state.timer = { active_ms: 0, listen_ms: 0, running: false, ...(item.timer || {}) };
    state.timerAt = performance.now();
    state.timerContext = newTimerContext();
    if (state.timer.running) pauseTimer('已暂停').catch(() => {});
    state.timerReason = state.timer.running
      ? '计时中'
      : item.review?.legacy_import && !item.timer?.measured
        ? '历史无计时'
        : state.timer.active_ms
          ? '已暂停'
          : '尚未开始';
    state.lastActivity = Date.now();
    clearTimeout(state.saveTimer);
    $('sample-workspace').hidden = false;
    $('empty-state').hidden = true;
    $('draft-warning').hidden = true;
    $('sample-position').textContent = state.task.retired_count
      ? `原题号 ${item.ordinal} · 当前有效 ${state.task.count} 条`
      : `题目 ${item.ordinal} / ${state.task.count}`;
    $('sample-title').textContent = `音频 ${String(item.ordinal || '').padStart(3, '0')}`;
    $('sample-meta').textContent =
      `${fmt(item.duration)} 秒${canSeeScenes() && item.scene ? ' · ' + item.scene : ''}${isListener() ? '' : auditTask() ? ' · 核对原标注，填写审核结论' : ' · 先独立听辨，再记录判断'}`;
    for (const [id, target] of [
      ['toggle-asr', 'asr-evidence'],
      ['toggle-evidence', 'evidence-content'],
    ]) {
      $(id).setAttribute('aria-expanded', 'false');
      $(id).querySelector('.disclosure-icon').textContent = '＋';
      $(target).hidden = true;
    }
    if (!emotion.active()) fillPayload();
    saveStatus(
      item.review?.completed ? '已完成 · 可继续修订' : state.revision ? '草稿已保存' : '尚未修改',
      state.revision ? 'saved' : ''
    );
    if (emotion.active()) {
      emotion.mount();
    } else {
      renderAudio();
      renderSourceReview();
      renderASR();
      renderEvidence();
    }
    highlightItem();
    renderTimer();
    restoreDraft();
  }
  function fillPayload() {
    if (emotion.active()) {
      emotion.refresh();
      return;
    }
    for (const input of document.querySelectorAll(
      '#review-form input,#review-form select,#review-form textarea,[form=review-form]'
    )) {
      const n = input.name;
      if (!n || !(n in state.payload)) continue;
      const v = state.payload[n];
      if (input.type === 'radio') input.checked = String(v ?? '') === input.value;
      else if (input.type === 'checkbox')
        input.checked = Array.isArray(v) ? v.includes(input.value) : Boolean(v);
      else input.value = v ?? '';
    }
  }
  function readPayload() {
    if (emotion.active()) return { ...state.payload };
    const p = { ...state.payload, ...defaults(), model_evidence_seen: !!state.payload.model_evidence_seen },
      data = new FormData($('review-form'));
    for (const key of Object.keys(p)) {
      if (key === 'quality_issues') p[key] = data.getAll(key);
      else if (key === 'transcript_correct') {
        const value = data.get(key);
        p[key] = value === 'true' ? true : value === 'false' ? false : null;
      } else if (key !== 'model_evidence_seen') p[key] = data.get(key) || '';
    }
    return p;
  }
  function draftKey() {
    return state.item && state.task
      ? `listening-task-draft-v1:${state.session.role}:${state.session.reviewer}:${state.task.id}:${state.item.id}`
      : null;
  }
  function persistDraft() {
    if (!state.item || (!state.dirty && !state.item.wantComplete && !state.item.pendingSave)) return;
    try {
      localStorage.setItem(
        draftKey(),
        JSON.stringify({
          revision: state.revision,
          payload: state.payload,
          sent: state.item.pendingSave,
          wantComplete: !!state.item.wantComplete,
          updated_at: new Date().toISOString(),
        })
      );
    } catch {
      notice('浏览器暂不能保存本地草稿，请确认服务器显示“已保存”后再关闭页面。', 'warning');
    }
  }
  function clearDraft() {
    try {
      localStorage.removeItem(draftKey());
    } catch {}
  }
  function equalPayload(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
    const keys = Object.keys(a);
    return (
      keys.length === Object.keys(b).length &&
      keys.every((k) => Object.hasOwn(b, k) && equalPayload(a[k], b[k]))
    );
  }
  function acknowledged(sent, review) {
    return (
      sent &&
      review?.revision === sent.revision + 1 &&
      equalPayload(sent.payload, review.payload) &&
      (!sent.complete || review.completed)
    );
  }
  function restoreDraft() {
    if (!writable()) return;
    let draft;
    try {
      draft = JSON.parse(localStorage.getItem(draftKey()) || 'null');
    } catch {}
    if (!draft?.payload) return;
    const saved = acknowledged(draft.sent, state.item.review);
    if (
      saved &&
      equalPayload(draft.payload, state.item.review.payload) &&
      (!draft.wantComplete || state.item.review.completed)
    ) {
      clearDraft();
      return;
    }
    if (draft.revision === state.revision || saved) {
      state.payload = { ...reviewDefaults(), ...draft.payload };
      state.item.wantComplete = !!draft.wantComplete;
      if (!saved && draft.sent?.revision === state.revision)
        state.item.pendingSave = { ...draft.sent, uncertain: true };
      fillPayload();
      state.dirty = true;
      state.version++;
      saveStatus('本机草稿待同步', 'saving');
      scheduleSave(700);
    } else if (!equalPayload(draft.payload, state.payload)) {
      state.conflict = { local: draft.payload, server: state.item.review, fromDraft: true };
      showConflict();
    } else clearDraft();
  }
  function scheduleSave(delay) {
    clearTimeout(state.saveTimer);
    state.saveTimer = setTimeout(() => flushSave().catch(fail), delay);
  }
  function markChanged() {
    if (
      !state.item ||
      !writable() ||
      state.busy ||
      state.sessionInvalid ||
      state.task?.status !== 'published'
    )
      return;
    state.payload = readPayload();
    state.version++;
    state.dirty = true;
    persistDraft();
    if (!state.manualPaused && !state.timer.running) startTimer().catch(() => {});
    saveStatus(state.saveTask ? '正在同步，后续编辑已排队' : '正在准备自动保存', 'saving');
    scheduleSave(700);
    activity();
  }
  function retryable(error) {
    return !error.status || error.status >= 500 || [408, 429].includes(error.status);
  }
  async function writeSnapshot(path, sent) {
    try {
      const result = await api(path, {
        method: 'PUT',
        timeoutMs: 12000,
        body: JSON.stringify({
          revision: sent.revision,
          payload: sent.payload,
          complete: sent.complete,
        }),
      });
      if (!Number.isInteger(result?.revision) || !result.payload || typeof result.completed !== 'boolean')
        throw new Error('保存确认信息不完整');
      return result;
    } catch (error) {
      const current = error.body?.current;
      if (sent.uncertain && error.body?.error === 'revision_conflict' && acknowledged(sent, current))
        return current;
      throw error;
    }
  }
  async function drainReviews(item) {
    while (state.item === item && (item.pendingSave || state.dirty || item.wantComplete)) {
      const sent = item.pendingSave || {
        revision: state.revision,
        payload: structuredCloneSafe(state.payload),
        complete: !!item.wantComplete,
        uncertain: false,
      };
      item.pendingSave = sent;
      persistDraft();
      saveStatus(sent.complete ? '正在提交此题…' : '正在保存…', 'saving');
      let result;
      try {
        result = await writeSnapshot(base() + '/review', sent);
      } catch (error) {
        if (state.item !== item) return false;
        if (retryable(error)) {
          sent.uncertain = true;
          persistDraft();
          if (!sent.retried) {
            sent.retried = true;
            saveStatus('确认响应中断，正在重试…', 'saving');
            await new Promise((resolve) => setTimeout(resolve, 450));
            continue;
          }
          saveStatus('尚未收到保存确认 · 已保留本机草稿，将自动重试', 'error');
          item.backoff = Math.min(30000, Math.max(3000, (item.backoff || 0) * 2));
          scheduleSave(item.backoff);
          return false;
        }
        item.pendingSave = null;
        item.wantComplete = false;
        if (error.body?.error === 'session_changed') {
          saveStatus('会话已切换 · 草稿保留', 'error');
          return false;
        }
        if (error.body?.error === 'emotion_part1_locked') {
          state.task.part1_locked = true;
          state.dirty = false;
          clearDraft();
          await loadItem(item.id);
          notice('第一部分已在其他窗口锁定。当前显示已保存的答卷。', 'warning');
          return false;
        }
        if (error.status === 409) {
          const current = error.body.current || (await api(base())).review;
          state.conflict = { local: state.payload, server: current };
          showConflict();
          saveStatus('有更新冲突 · 编辑已保留', 'error');
          persistDraft();
          return false;
        }
        saveStatus('保存未完成 · 本机草稿已保留', 'error');
        persistDraft();
        throw error;
      }
      if (state.item !== item) return false;
      item.pendingSave = null;
      item.backoff = 0;
      const wasCompleted = !!item.review?.completed;
      if (sent.complete) item.wantComplete = false;
      state.revision = result.revision;
      item.review = { ...item.review, ...result };
      if (result.emotion) item.emotion = result.emotion;
      if (wasCompleted !== result.completed) {
        state.task.reviewed = Math.max(0, (state.task.reviewed || 0) + (result.completed ? 1 : -1));
        updateProgress();
        const row = state.items.find((r) => r.id === item.id);
        if (row) {
          row.completed = result.completed;
          row.reviewed = result.completed;
          updateRowCompletion(row);
        }
      }
      if (result.timer) {
        state.timer = {
          ...state.timer,
          ...result.timer,
          running: sent.complete ? false : state.timer.running,
        };
        state.timerAt = performance.now();
      }
      if (sent.complete) state.timer.running = false;
      else retryTimerAfterSave();
      renderTimer();
      state.dirty = !equalPayload(state.payload, sent.payload);
      if (state.dirty || item.wantComplete) {
        persistDraft();
        continue;
      }
      clearDraft();
      saveStatus(
        result.completed
          ? '已完成 · 已保存'
          : '草稿已保存 · ' + new Date().toLocaleTimeString('zh-CN', { hour12: false }),
        'saved'
      );
      if (emotion.active() && emotion.part() === 2 && result.payload.confirmed) {
        if (!item.emotion.descs?.length) await emotion.reloadDescriptions();
        emotion.refresh();
      }
    }
    return true;
  }
  function structuredCloneSafe(payload) {
    // Review payloads are JSON data and the workbench also supports HTTP LAN origins.
    return JSON.parse(JSON.stringify(payload));
  }
  async function flushSave(complete = false) {
    if (!writable() || !state.item) return true;
    clearTimeout(state.saveTimer);
    if (state.sessionInvalid) return false;
    if (state.conflict) {
      showConflict();
      return false;
    }
    if (complete) {
      state.item.wantComplete = true;
      persistDraft();
    }
    if (state.saveTask) return state.saveTask;
    if (!state.dirty && !state.item.wantComplete && !state.item.pendingSave) return true;
    const item = state.item;
    state.saveTask = drainReviews(item).finally(() => {
      state.saveTask = null;
    });
    return state.saveTask;
  }
  window.addEventListener('online', () => {
    if (state.dirty || state.item?.pendingSave) scheduleSave(0);
  });
  function showConflict() {
    const c = state.conflict;
    if (!c) return;
    $('conflict-local').textContent = JSON.stringify(c.local, null, 2);
    $('conflict-server').textContent = JSON.stringify(c.server?.payload || {}, null, 2);
    if (!$('conflict-dialog').open) $('conflict-dialog').showModal();
  }
  async function resolveConflict(local) {
    const c = state.conflict;
    if (!c) return;
    state.revision = c.server?.revision || 0;
    state.payload = { ...reviewDefaults(), ...(local ? c.local : c.server?.payload || {}) };
    state.conflict = null;
    state.dirty = local;
    state.version++;
    if (emotion.active()) {
      state.item.review = c.server;
      if (local && c.server?.payload) {
        const last = c.server.payload;
        if (emotion.part() === 1) {
          for (const [k, v] of Object.entries(last.heard || {})) if (v) state.payload.heard[k] = true;
        } else {
          state.payload.heard = !!(last.heard || state.payload.heard);
          if (last.confirmed) {
            for (const key of ['confirmed', 'category', 'intensity', 'issue']) state.payload[key] = last[key];
            if (!c.local.confirmed) {
              state.payload.desc = last.desc;
              state.payload.comment = last.comment;
            }
            notice('已保留服务器上锁定的初判。需要更正时请在备注中说明。');
          }
        }
      }
    }
    fillPayload();
    $('conflict-dialog').close();
    if (local) {
      persistDraft();
      await flushSave();
    } else {
      clearDraft();
      saveStatus('已采用服务器记录', 'saved');
      if (emotion.active()) await emotion.reloadDescriptions();
    }
    $('draft-warning').hidden = true;
  }
  async function transition(action) {
    if (state.busy) return;
    state.busy = true;
    const workspace = $('work-layout');
    workspace.inert = true;
    workspace.setAttribute('aria-busy', 'true');
    try {
      if (!(await projects.beforeLeave()) || !(await flushSave())) return;
      pauseTimer('已暂停').catch(() => {});
      pausePlayers();
      await action();
    } catch (e) {
      fail(e);
    } finally {
      workspace.inert = false;
      workspace.removeAttribute('aria-busy');
      state.busy = false;
    }
  }
  async function move(direction) {
    if (!state.item) return;
    const at = state.items.findIndex((x) => x.id === state.item.id),
      target = state.items[at + direction];
    if (target) {
      await loadItem(target.id);
      return;
    }
    if (direction > 0 && state.page * state.limit < state.total) {
      state.page++;
      await loadList();
    } else if (direction < 0 && state.page > 1) {
      state.page--;
      await loadList('last');
    } else
      notice(direction > 0 ? '当前筛选已到最后一条。可以返回任务大厅，或调整筛选继续。' : '当前已是第一条。');
  }
  async function completeNext() {
    if (asrAudit() && !hasASRReview(state.payload)) {
      notice('请填写至少一项转写或标点评价，或提交修订文本／方言词，再完成此题。', 'warning');
      $('asr-section').scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }
    if (!asrAudit() && !state.payload.decision) {
      notice('请先选择方言判断；无法确定时可以选择“不确定”。', 'warning');
      $('decision-options').scrollIntoView({ behavior: 'smooth', block: 'center' });
      return;
    }
    if (state.busy) return;
    state.busy = true;
    $('complete-next').disabled = true;
    $('asr-complete-next').disabled = true;
    try {
      pauseTimer('此题已完成').catch(() => {});
      audio.pause();
      if (!(await flushSave(true))) return;
      await move(1);
    } catch (e) {
      fail(e);
    } finally {
      state.busy = false;
      $('complete-next').disabled = false;
      $('asr-complete-next').disabled = false;
    }
  }
  function renderAudio() {
    clear($('audio-variant'));
    for (const v of state.item.audio_variants || []) $('audio-variant').append(option(v.id, v.label || v.id));
    $('variant-box').hidden = !dev() || (state.item.audio_variants || []).length < 2;
    const final =
      (state.item.audio_variants || []).find((v) => v.id === 'final') || state.item.audio_variants?.[0];
    if (final) $('audio-variant').value = final.id;
    setAudio();
  }
  function setAudio() {
    audio.pause();
    const v = state.item?.audio_variants?.find((x) => x.id === $('audio-variant').value);
    $('audio-error').hidden = true;
    if (!v) {
      audio.removeAttribute('src');
      audio.load();
      $('audio-error').textContent = '当前题目没有可播放音频，请联系任务负责人。';
      $('audio-error').hidden = false;
      return;
    }
    try {
      const u = new URL(v.url, location.origin);
      if (u.origin !== location.origin || !u.pathname.startsWith('/api/')) throw new Error();
      audio.src = u.href;
      audio.load();
      audio.playbackRate = Number($('playback-speed').value);
    } catch {
      $('audio-error').textContent = '音频地址不可用，请联系任务负责人。';
      $('audio-error').hidden = false;
    }
  }
  async function toggleAudio(restart = false) {
    if (!audio.src) return;
    if (restart) audio.currentTime = 0;
    if (audio.paused || restart) {
      try {
        await audio.play();
      } catch (e) {
        notice('音频播放未成功，请点击播放器重试。', 'warning');
      }
    } else audio.pause();
  }
  function renderTimer() {
    const visible = dev() && !state.sessionInvalid && !!state.item && state.task?.status === 'published';
    $('timer-panel').hidden = !visible;
    if (!visible) return;
    const t = state.timer,
      delta = t.running ? Math.min(15000, Math.max(0, performance.now() - state.timerAt)) : 0;
    const unmeasured = state.item.review?.legacy_import && t.measured === false;
    $('active-time').textContent = unmeasured ? '未记录' : clock((t.active_ms || 0) + delta);
    $('listen-time').textContent = unmeasured
      ? '未记录'
      : clock((t.listen_ms || 0) + (t.running && listening() ? delta : 0));
    $('timer-status').textContent = t.running ? '计时中' : state.timerReason;
    $('timer-status').className = 'timer-status' + (t.running ? ' running' : '');
    $('timer-toggle').textContent = t.running ? '暂停计时' : t.active_ms ? '继续计时' : '开始计时';
  }
  // Timing has its own bounded, serial queue. Saving and changing items never
  // wait for it; the review PUT remains the authoritative completion barrier.
  function newTimerContext() {
    return {
      view: ++state.timerView,
      itemId: state.item.id,
      path: base() + '/timer',
      generation: state.generation,
      token: state.session?.client_session_token,
      intent: !!state.timer.running,
      intentVersion: 0,
      sent: !!state.timer.running,
      closed: false,
    };
  }
  function sameTimerSession(ctx) {
    return (
      !state.sessionInvalid &&
      ctx.generation === state.generation &&
      ctx.token === state.session?.client_session_token
    );
  }
  function currentTimerContext(ctx) {
    return sameTimerSession(ctx) && state.timerContext === ctx && !ctx.closed;
  }
  function discardTimerEntries(predicate) {
    state.timerQueue = state.timerQueue.filter((entry) => {
      if (!predicate(entry)) return true;
      entry.resolve();
      return false;
    });
  }
  function resetTimerTracking() {
    if (state.timerContext) state.timerContext.closed = true;
    state.timerContext = null;
    discardTimerEntries(() => true);
    state.timer.running = false;
  }
  function retireTimerContext(reason = '已暂停') {
    const ctx = state.timerContext;
    if (!ctx) return;
    pauseTimer(reason).catch(() => {});
    ctx.closed = true;
    discardTimerEntries((entry) => entry.ctx === ctx && entry.body.action !== 'pause');
    state.timerContext = null;
  }
  function queueTimer(ctx, action, listening) {
    const queued = state.timerQueue.find((entry) => entry.ctx === ctx);
    // One unsent update per view: a fresh heartbeat replaces an old heartbeat,
    // but must not turn an unsent start into a heartbeat (which cannot resume).
    if (queued && action === 'heartbeat' && queued.body.action === 'start') {
      queued.body.listening = !!listening;
      return queued.promise;
    }
    if (action === 'pause') {
      discardTimerEntries((entry) => entry.ctx === ctx && entry.body.action !== 'pause');
      const sameTarget = (entry) =>
          entry.ctx.path === ctx.path && entry.ctx.token === ctx.token && entry.body.action === 'pause',
        pending = state.timerQueue.find(sameTarget);
      if (pending) return pending.promise;
      if (state.timerSending && sameTarget(state.timerSending)) return state.timerSending.promise;
    }
    discardTimerEntries((entry) => entry.ctx === ctx);
    // getRandomValues also works when the workbench is opened on its HTTP LAN address.
    const eventId = Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
      n.toString(16).padStart(2, '0')
    ).join('');
    const entry = {
      ctx,
      version: ctx.intentVersion,
      body: { event_id: eventId, action, listening: !!listening },
    };
    if (action === 'start') entry.body.review_revision = state.revision;
    entry.promise = new Promise((resolve) => {
      entry.resolve = resolve;
    });
    state.timerQueue.push(entry);
    drainTimerQueue();
    return entry.promise;
  }
  async function drainTimerQueue() {
    if (state.timerSending) return;
    while (state.timerQueue.length) {
      const entry = state.timerQueue.shift(),
        ctx = entry.ctx,
        action = entry.body.action;
      if (
        !sameTimerSession(ctx) ||
        (ctx.closed && action !== 'pause') ||
        (action !== 'pause' && (!ctx.intent || entry.version !== ctx.intentVersion))
      ) {
        entry.resolve();
        continue;
      }
      state.timerSending = entry;
      if (action === 'start') ctx.sent = true;
      try {
        const result = await api(ctx.path, {
          method: 'POST',
          retries: 1,
          timeoutMs: 5000,
          sessionToken: ctx.token,
          headers: { 'X-Workbench-Session': ctx.token },
          body: JSON.stringify(entry.body),
        });
        if (action === 'pause') ctx.sent = false;
        if (currentTimerContext(ctx) && entry.version === ctx.intentVersion) {
          state.timer = { ...state.timer, ...result };
          state.timerAt = performance.now();
          if (action === 'start' && !result.running && ctx.intent) {
            ctx.retryStartOnSave = entry.body.review_revision;
            retryTimerAfterSave();
          } else {
            ctx.intent = !!result.running;
            delete ctx.retryStartOnSave;
          }
          if (action === 'start' && result.running) state.timerReason = '计时中';
          renderTimer();
        }
      } catch (e) {
        if (currentTimerContext(ctx) && entry.version === ctx.intentVersion) {
          ctx.intent = false;
          state.timer.running = false;
          state.timerReason = '连接中断';
          renderTimer();
          if (dev() && !state.sessionInvalid)
            notice('计时同步失败，已暂停本地计时。网络恢复后可继续，已有记录保留。', 'warning');
        }
      } finally {
        entry.resolve();
        state.timerSending = null;
      }
    }
  }
  function retryTimerAfterSave() {
    const ctx = state.timerContext;
    if (
      ctx &&
      currentTimerContext(ctx) &&
      ctx.intent &&
      ctx.retryStartOnSave !== undefined &&
      state.revision > ctx.retryStartOnSave &&
      !document.hidden
    ) {
      delete ctx.retryStartOnSave;
      state.timer.running = true;
      queueTimer(ctx, 'start', listening());
    }
  }
  function timerEvent(action, playing = listening()) {
    if (
      !writable() ||
      !state.item ||
      !state.task ||
      state.sessionInvalid ||
      state.task.status !== 'published'
    )
      return Promise.resolve();
    const ctx = state.timerContext;
    if (!ctx || ctx.closed || (action === 'heartbeat' && !ctx.intent)) return Promise.resolve();
    return queueTimer(ctx, action, playing);
  }
  function startTimer() {
    if (
      !writable() ||
      !state.item ||
      state.timer.running ||
      document.hidden ||
      state.sessionInvalid ||
      state.task.status !== 'published'
    )
      return Promise.resolve();
    const ctx = state.timerContext;
    if (!ctx || ctx.closed) return Promise.resolve();
    state.lastActivity = Date.now();
    state.manualPaused = false;
    ctx.intent = true;
    ctx.intentVersion++;
    state.timer.running = true;
    state.timerAt = performance.now();
    state.timerReason = '计时中';
    renderTimer();
    return timerEvent('start');
  }
  function pauseTimer(reason = '已暂停') {
    if (!writable() || !state.item) return Promise.resolve();
    const ctx = state.timerContext;
    state.timerReason = reason;
    state.timer.running = false;
    renderTimer();
    if (!ctx) return Promise.resolve();
    if (ctx.intent) {
      ctx.intent = false;
      ctx.intentVersion++;
    }
    if (ctx.sent || state.timerSending?.ctx === ctx) return queueTimer(ctx, 'pause', false);
    discardTimerEntries((entry) => entry.ctx === ctx);
    return Promise.resolve();
  }
  function activity() {
    state.lastActivity = Date.now();
  }
  function timerTick() {
    if (!writable() || !state.item || state.sessionInvalid || state.task.status !== 'published') return;
    if (state.timer.running) {
      if (document.hidden) {
        pauseTimer('后台暂停').catch(() => {});
        pausePlayers();
        return;
      }
      if (!listening() && Date.now() - state.lastActivity > 60000) {
        pauseTimer('闲置暂停').catch(() => {});
        return;
      }
      timerEvent('heartbeat').catch(() => {});
    }
  }
  function renderASR() {
    const visible =
      writable() &&
      (dev() || state.task.show_asr !== false) &&
      state.item.show_asr !== false &&
      state.item.texts !== undefined;
    $('asr-section').hidden = !visible;
    $('asr-required-hint').hidden = !visible;
    if (!visible) return;
    const texts = state.item.texts || {};
    clear($('transcript-grid'));
    $('transcript-grid').classList.toggle('audit-transcripts', auditTask());
    for (const [key, name] of [
      ['firered', 'FireRed'],
      ['qwen', 'Qwen'],
      ['final', '最终正文'],
    ]) {
      const card = el('div', null, 'transcript-card');
      card.append(el('h3', name), el('p', texts[key] || '此版本未生成转写'));
      $('transcript-grid').append(card);
    }
    if (auditTask()) {
      const card = el('div', null, 'transcript-card');
      card.append(
        el('h3', '原标注者修订（只读）'),
        el('p', state.item.source_review?.payload?.corrected_text || '未填写修订文本')
      );
      $('transcript-grid').append(card);
    }
    if (asrAudit()) {
      $('asr-evidence').hidden = false;
      $('toggle-asr').setAttribute('aria-expanded', 'true');
      $('toggle-asr').querySelector('.disclosure-icon').textContent = '−';
    }
    renderDiff();
  }
  function alignedDifferences(left, right, ignore) {
    const keep = (c) => !ignore || !/[\p{P}\s]/u.test(c),
      a = left.map((char, index) => ({ char, index })).filter((x) => keep(x.char)),
      b = right.map((char, index) => ({ char, index })).filter((x) => keep(x.char)),
      ma = new Set(),
      mb = new Set();
    let fallback = false;
    if (a.length * b.length > 1000000 || a.length > 2000 || b.length > 2000) {
      fallback = true;
      let n = 0;
      while (n < Math.min(a.length, b.length) && a[n].char === b[n].char) {
        ma.add(a[n].index);
        mb.add(b[n].index);
        n++;
      }
    } else {
      const width = b.length + 1,
        dp = new Uint16Array((a.length + 1) * width);
      for (let i = a.length - 1; i >= 0; i--)
        for (let j = b.length - 1; j >= 0; j--)
          dp[i * width + j] =
            a[i].char === b[j].char
              ? 1 + dp[(i + 1) * width + j + 1]
              : Math.max(dp[(i + 1) * width + j], dp[i * width + j + 1]);
      let i = 0,
        j = 0;
      while (i < a.length && j < b.length) {
        if (a[i].char === b[j].char) {
          ma.add(a[i].index);
          mb.add(b[j].index);
          i++;
          j++;
        } else if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) i++;
        else j++;
      }
    }
    return {
      a: new Set(a.filter((x) => !ma.has(x.index)).map((x) => x.index)),
      b: new Set(b.filter((x) => !mb.has(x.index)).map((x) => x.index)),
      fallback,
    };
  }
  function renderDiff() {
    if (!state.item) return;
    const keys = {
        firered_qwen: ['firered', 'qwen'],
        firered_final: ['firered', 'final'],
        qwen_final: ['qwen', 'final'],
      },
      [ka, kb] = keys[$('diff-pair').value],
      texts = state.item.texts || {},
      a = Array.from(texts[ka] || ''),
      b = Array.from(texts[kb] || ''),
      diff = alignedDifferences(a, b, $('diff-ignore-punctuation').checked);
    clear($('text-diff'));
    for (const [key, chars, changed] of [
      [ka, a, diff.a],
      [kb, b, diff.b],
    ]) {
      const row = el('div', null, 'diff-line');
      row.append(el('b', { firered: 'FireRed', qwen: 'Qwen', final: '最终正文' }[key]));
      if (!chars.length) row.append(el('span', '暂无此版本转写'));
      let run = '',
        last = null;
      const flush = () => {
        if (run) row.append(last ? el('mark', run, 'diff-changed') : document.createTextNode(run));
        run = '';
      };
      chars.forEach((c, i) => {
        const mark = changed.has(i);
        if (last !== null && last !== mark) flush();
        last = mark;
        run += c;
      });
      flush();
      $('text-diff').append(row);
    }
    if (diff.fallback)
      $('text-diff').append(el('p', '长文本使用简化高亮，请结合完整正文核对。', 'fine-print'));
  }
  function table(headers, rows) {
    const wrap = el('div', null, 'table-wrap'),
      t = el('table'),
      head = el('thead'),
      tr = el('tr');
    headers.forEach((x) => tr.append(el('th', x)));
    head.append(tr);
    t.append(head);
    const body = el('tbody');
    for (const row of rows) {
      const r = el('tr');
      row.forEach((x) =>
        r.append(
          el('td', x === null || x === undefined ? '—' : typeof x === 'object' ? JSON.stringify(x) : x)
        )
      );
      body.append(r);
    }
    t.append(body);
    wrap.append(t);
    return wrap;
  }
  function details(title, value) {
    const d = el('details', null, 'data-details');
    d.append(
      el('summary', title),
      el('pre', typeof value === 'string' ? value : JSON.stringify(value, null, 2))
    );
    return d;
  }
  function renderEvidence() {
    const box = $('evidence-content');
    clear(box);
    if (!dev()) return;
    const e = state.item.evidence || {};
    box.append(el('p', '来源、模型与自动场景标签仅用于诊断，不能代替实际听辨。', 'fine-print'));
    const sources = [
        'source_title',
        'album_title',
        'platform',
        'source_id',
        'source_group',
        'start',
        'end',
        'candidate',
        'first_package',
        'declared_accent_label',
      ],
      labels = {
        source_title: '来源标题',
        album_title: '专辑',
        platform: '平台',
        source_id: '来源编号',
        source_group: '来源组',
        start: '起点（秒）',
        end: '终点（秒）',
        candidate: '机器候选',
        first_package: '原首包',
        declared_accent_label: '来源口音线索',
      };
    const rows = sources.filter((k) => e[k] !== undefined).map((k) => [labels[k], e[k]]);
    if (rows.length) box.append(table(['来源信息', '内容'], rows));
    for (const [key, label] of [
      ['models', '模型输出（未经校准）'],
      ['dnsmos', 'DNSMOS 音质分数'],
      ['texts', '全部转写版本'],
      ['quality', '质量处理'],
      ['regional_decision', '机器方言决策'],
      ['scope_source_hints', '口音来源线索'],
      ['diagnostics', '诊断记录'],
      ['gold', '质检答案与依据'],
    ])
      if (e[key] !== undefined) box.append(details(label, e[key]));
    if (state.item.gold_truth) box.append(details('本题质检答案快照', state.item.gold_truth));
    if (state.item.other_reviews?.length) box.append(details('本题所有评测记录', state.item.other_reviews));
    box.append(details('完整题目证据', e));
  }
  function toggleDisclosure(buttonId, contentId) {
    const b = $(buttonId),
      box = $(contentId),
      open = box.hidden;
    box.hidden = !open;
    b.setAttribute('aria-expanded', String(open));
    b.querySelector('.disclosure-icon').textContent = open ? '−' : '＋';
    if (
      open &&
      buttonId === 'toggle-evidence' &&
      dev() &&
      state.task.status === 'published' &&
      !state.payload.model_evidence_seen
    ) {
      state.payload.model_evidence_seen = true;
      state.dirty = true;
      state.version++;
      persistDraft();
      clearTimeout(state.saveTimer);
      state.saveTimer = setTimeout(() => flushSave().catch(fail), 700);
    }
  }
  async function openRetired(taskId) {
    if (!dev()) return;
    const box = $('retired-content');
    box.textContent = '正在读取撤下记录…';
    $('retired-dialog').showModal();
    try {
      const data = await api(`/api/tasks/${encodeURIComponent(taskId)}/retired?limit=200`);
      clear(box);
      box.append(
        el('p', `共撤下 ${fmt(data.total)} 条。历史题目和标注继续保留，当前试听、产出和评分不包含这些条目。`)
      );
      for (const row of data.items || []) {
        const entry = el('section', null, 'gold-entry');
        entry.append(
          el('h3', row.source_title || row.original_id),
          el('p', `${row.source_id || ''} · 历史标注 ${row.review_count || 0} 条`, 'fine-print'),
          details('撤下依据与审计记录', row)
        );
        box.append(entry);
      }
      if (data.total > 200)
        box.append(el('p', '当前显示前200条；完整记录可通过分页审计接口查看。', 'fine-print'));
    } catch (e) {
      box.textContent = e.message;
    }
  }
  const emotionLabels = {
    A: '候选 A',
    B: '候选 B',
    tie: '难以区分',
    Neutral: '中性',
    Happy: '开心',
    Sad: '悲伤',
    Angry: '生气',
    Surprise: '惊讶',
    Fear: '恐惧',
    Disgust: '厌恶',
    Unsure: '无法判断',
  };
  const intensityRanges = {
    'low:low': '低',
    'mid:mid': '中',
    'high:high': '高',
    'low:mid': '低～中',
    'mid:high': '中～高',
    'low:high': '低～高',
  };
  function scoreRatio(hits, total) {
    return total ? `${hits}/${total}（${fmt((hits * 100) / total)}%）` : '—（0 项可统计）';
  }
  async function showEmotionKeys(container, taskId, selectedId, feedback = '') {
    if (!dev()) return;
    const dialog = $('stats-dialog');
    const path = '/api/tasks/' + encodeURIComponent(taskId) + '/emotion-keys';
    container.textContent = '正在读取人工表演题…';
    let data;
    try {
      data = await api(path);
    } catch (error) {
      container.textContent = error.message;
      return;
    }
    if (!container.isConnected || !$('stats-dialog').open || !dev()) return;
    clear(container);
    const items = data.items || [];
    if (!items.length) {
      container.textContent = '本部分没有人工表演题。';
      return;
    }
    const partTwo = data.part === 2;
    const picker = el('select'),
      detail = el('div', null, 'emotion-key-entry');
    for (const row of items) {
      let summary = row.expected ? '已登记' : '待登记';
      if (partTwo) {
        const category = emotionLabels[row.expected] || '未设',
          range = intensityRanges[row.intensity_min + ':' + row.intensity_max] || '未设';
        summary =
          '类别 ' + category + ' · 强度 ' + range + ' · 描述' + (row.description_key ? '已登记' : '未设');
      }
      picker.append(option(row.item_id, row.original_id + ' · ' + summary));
    }
    picker.value =
      selectedId ||
      items.find((row) => !row.expected && !row.intensity_min && !row.description_key)?.item_id ||
      items[0].item_id;
    const pickLabel = el('label', '选择人工表演题');
    pickLabel.append(picker);
    container.append(pickLabel, detail);
    function render() {
      const row = items.find((item) => item.item_id === picker.value);
      clear(detail);
      const players = el('div', null, 'emotion-key-players');
      for (const [variant, url] of Object.entries(row.audio_urls || {})) {
        const player = el('audio');
        player.controls = true;
        player.preload = 'none';
        player.src = url;
        const name = variant === 'final' ? (data.part === 1 ? '参考' : '评测音频') : '候选 ' + variant;
        player.setAttribute('aria-label', name);
        player.addEventListener('play', () =>
          players.querySelectorAll('audio').forEach((other) => {
            if (other !== player) other.pause();
          })
        );
        const track = el('div');
        track.append(el('span', name), player);
        players.append(track);
      }
      const select = el('select'),
        evidence = el('textarea'),
        form = el('form'),
        status = el('p', feedback, 'fine-print');
      status.setAttribute('role', 'status');
      feedback = '';
      select.required = !partTwo;
      select.append(option('', partTwo ? '不评类别' : '请选择'));
      for (const key of data.options) select.append(option(key, emotionLabels[key] || key));
      select.value = row.expected || '';
      evidence.required = true;
      evidence.rows = 2;
      evidence.value = row.evidence || '';
      const keyLabel = el('label', partTwo ? '标准情感类别' : '比较标准答案');
      select.setAttribute('aria-label', keyLabel.textContent);
      keyLabel.append(select);
      form.append(keyLabel);
      const rangeSelect = el('select'),
        descriptionMode = el('select'),
        descriptionFields = new Map();
      if (partTwo) {
        rangeSelect.append(option('', '不评强度'));
        for (const [value, label] of Object.entries(intensityRanges))
          rangeSelect.append(option(value, label));
        rangeSelect.value =
          row.intensity_min && row.intensity_max ? row.intensity_min + ':' + row.intensity_max : '';
        const rangeLabel = el('label', '标准强度范围');
        rangeSelect.setAttribute('aria-label', rangeLabel.textContent);
        rangeLabel.append(rangeSelect);
        form.append(rangeLabel);
        form.append(el('p', '强度可选单档或区间，区间包含两端。', 'fine-print'));
        const modeLabel = el('label', '描述标准答案');
        descriptionMode.setAttribute('aria-label', '描述标准答案');
        descriptionMode.append(option('', '不评描述'), option('score', '按描述相符性评分'));
        descriptionMode.value = row.description_key ? 'score' : '';
        modeLabel.append(descriptionMode);
        const descriptionBox = el('fieldset', null, 'emotion-key-descriptions');
        descriptionBox.append(
          el('legend', '原始描述 A–D'),
          el('p', '标注者看到的顺序因人而异。核对时请按下列原始编号和文本判断。', 'fine-print')
        );
        for (const description of [...row.descriptions].sort((a, b) => a.id.localeCompare(b.id))) {
          const title = '描述 ' + description.id.toUpperCase(),
            label = el('label'),
            field = el('select');
          field.setAttribute('aria-label', title + '相符性');
          field.required = true;
          field.append(
            option('', '请选择'),
            option('yes', '相符，应给高分'),
            option('no', '不相符，应给低分')
          );
          if (row.description_key) field.value = row.description_key[description.id] ? 'yes' : 'no';
          label.append(el('strong', title), el('span', description.text), field);
          descriptionBox.append(label);
          descriptionFields.set(description.id, field);
        }
        function toggleDescriptions() {
          descriptionBox.hidden = descriptionBox.disabled = !descriptionMode.value;
        }
        descriptionMode.addEventListener('change', toggleDescriptions);
        toggleDescriptions();
        form.append(modeLabel, descriptionBox);
      }
      const proofLabel = el('label', '标答依据（来源或人工核验记录）');
      proofLabel.append(evidence);
      const actions = el('div', null, 'dialog-actions'),
        save = el('button', '保存标准答案', 'primary');
      save.type = 'submit';
      const revoke = button(partTwo ? '撤销标准答案（全部）' : '撤销标准答案', () => update(true), 'quiet');
      revoke.hidden = !row.expected && !row.intensity_min && !row.description_key;
      actions.append(save, revoke);
      form.append(proofLabel, actions, status);
      async function update(revokeAll) {
        const expected = revokeAll ? null : select.value || null,
          range = revokeAll ? '' : rangeSelect.value;
        const scoreDescriptions = !revokeAll && descriptionMode.value === 'score';
        if (!revokeAll && partTwo && !expected && !range && !scoreDescriptions) {
          status.textContent = revoke.hidden
            ? '请至少登记类别、强度范围或描述相符性中的一项。'
            : '要清除本题的全部答案，请点击“撤销标准答案（全部）”。';
          return;
        }
        const reason = evidence.value.trim();
        if (!reason) {
          evidence.setCustomValidity('请填写可核实的依据或撤销原因');
          evidence.reportValidity();
          return;
        }
        const changes = { revision: row.revision, expected, evidence: reason };
        if (partTwo) {
          const [min, max] = range ? range.split(':') : [null, null];
          changes.intensity_min = min;
          changes.intensity_max = max;
          changes.description_key = scoreDescriptions
            ? Object.fromEntries(Array.from(descriptionFields, ([id, field]) => [id, field.value === 'yes']))
            : null;
        }
        save.disabled = revoke.disabled = picker.disabled = true;
        try {
          await api(path + '/' + encodeURIComponent(row.item_id), {
            method: 'PUT',
            body: JSON.stringify(changes),
          });
          if (container.isConnected && dialog.open) {
            const message = revokeAll
              ? '标准答案已撤销，成绩已重新统计。'
              : '标准答案已保存，成绩已重新统计。';
            if (dialog.dataset.view === 'answers')
              await showEmotionKeys(container, taskId, row.item_id, message);
            else await openStats(taskId, row.item_id, message);
          }
        } catch (error) {
          status.textContent =
            error.status === 409 ? '标准答案已被更新。请保留依据，刷新统计后重新核对。' : error.message;
        } finally {
          save.disabled = revoke.disabled = picker.disabled = false;
        }
      }
      evidence.addEventListener('input', () => evidence.setCustomValidity(''));
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        update(false);
      });
      if (row.updated_at)
        detail.append(el('p', `最近更新 ${when(row.updated_at)} · 版本 ${row.revision}`, 'fine-print'));
      detail.append(players, form);
    }
    picker.addEventListener('change', render);
    render();
  }
  function renderEmotionStats(box, stats, taskId, selectedId, feedback) {
    if (!dev()) return;
    const comparison = stats.emotion_part === 1,
      rows = stats.reviewers || [],
      qc = stats.emotion_qc;
    if (rows.length) {
      box.append(
        table(
          [
            '标注者',
            '角色',
            '全部完成',
            '普通题完成',
            comparison ? '普通题比较选择' : '普通题主要情感',
            '有效用时',
            '播放用时',
          ],
          rows.map((r) => [
            r.reviewer,
            roles[r.role],
            r.completed_count ?? r.ordinary_completed,
            r.ordinary_completed,
            Object.entries(r.answer_counts || {})
              .map(([k, v]) => (emotionLabels[k] || k) + ' ' + v)
              .join('，') || '—',
            humanTime(r.active_ms),
            humanTime(r.listen_ms),
          ])
        )
      );
    }
    if (!qc) return;
    const keySummary = comparison
      ? `共 ${qc.acted_count} 题，${qc.keyed_count} 题已登记标准答案，${qc.acted_count - qc.keyed_count} 题待登记。正确率按本人已完成且有标准答案的题计算。`
      : `共 ${qc.acted_count} 题，${qc.keyed_count} 题已登记类别，${qc.intensity_keyed_count} 题已登记强度范围，${qc.description_keyed_count} 题已登记描述相符性。每项只计入本人已完成且有对应标准答案的题。`;
    box.append(el('h3', '人工表演题 · 标准答案'), el('p', keySummary));
    const editor = el('div', null, 'emotion-keys');
    const openButton = button('核对与维护标准答案', () => showEmotionKeys(editor, taskId), 'quiet');
    editor.append(openButton);
    box.append(editor);
    if (selectedId) showEmotionKeys(editor, taskId, selectedId, feedback);
    if (rows.length) {
      const columns = [
        '标注者',
        '角色',
        '表演题完成',
        comparison ? '比较选择命中 / 可评分题' : '主要情感命中 / 可评分题',
      ];
      if (!comparison) columns.push('强度命中 / 可评分题');
      box.append(
        table(
          columns,
          rows.map((r) => {
            const c = r.emotion_qc,
              values = [r.reviewer, roles[r.role], c.acted_completed, scoreRatio(c.correct, c.scored)];
            if (!comparison) values.push(scoreRatio(c.intensity_correct, c.intensity_scored));
            return values;
          })
        )
      );
    }
    if (!comparison) {
      box.append(
        el('h3', '埋点题 · 描述评分'),
        el(
          'p',
          '每条描述单独核对。相符描述得 4–5 分、不相符描述得 1–2 分，计为吻合。3 分计为部分相符。相符描述得 1–2 分、不相符描述得 4–5 分，计为反向。'
        )
      );
      if (rows.length)
        box.append(
          table(
            ['标注者', '角色', '已核对描述数', '吻合', '部分相符', '反向'],
            rows.map((r) => {
              const c = r.emotion_qc;
              return [
                r.reviewer,
                roles[r.role],
                c.description_scored,
                c.description_aligned,
                c.description_partial,
                c.description_opposed,
              ];
            })
          )
        );
    }
    box.append(
      el('h3', '重复题 · 本人作答一致性'),
      el(
        'p',
        `共 ${qc.repeat_count} 对，本人两次都完成后计入统计。` +
          (comparison
            ? '按两次的比较选择是否相同判定一致。'
            : '按两次的主要情感类别是否相同判定一致。附列强度和同一条描述的评分，供复核时参考。')
      )
    );
    if (rows.length) {
      const columns = ['标注者', '角色', comparison ? '比较选择一致 / 已配对' : '主要情感一致 / 已配对'];
      if (!comparison) columns.push('附加 · 强度一致 / 已配对', '附加 · 同一描述同分 / 已配对评分');
      box.append(
        table(
          columns,
          rows.map((r) => {
            const c = r.emotion_qc,
              values = [r.reviewer, roles[r.role], scoreRatio(c.repeat_agree, c.repeat_pairs)];
            if (!comparison)
              values.push(
                scoreRatio(c.intensity_agree, c.repeat_pairs),
                scoreRatio(c.description_agree, c.description_pairs)
              );
            return values;
          })
        )
      );
    }
  }
  async function openAnswerEditor(task) {
    if (!dev() || task?.region !== 'emotion') return;
    const dialog = $('stats-dialog'),
      editor = el('div', null, 'emotion-keys');
    dialog.dataset.view = 'answers';
    dialog.dataset.taskId = task.id;
    $('stats-title').textContent = task.title + ' · 维护标准答案';
    $('stats-content').replaceChildren(editor);
    $('refresh-stats').parentElement.hidden = true;
    if (!dialog.open) dialog.showModal();
    await showEmotionKeys(editor, task.id);
  }
  async function openStats(taskId = state.task?.id, selectedId, feedback) {
    if (!taskId || isListener()) return;
    const dialog = $('stats-dialog'),
      token = state.session?.client_session_token;
    dialog.dataset.view = 'stats';
    $('stats-title').textContent = '任务进度与质量';
    $('refresh-stats').parentElement.hidden = false;
    $('stats-content').textContent = '正在读取任务统计…';
    dialog.dataset.taskId = taskId;
    if (!dialog.open) dialog.showModal();
    try {
      const data = await api('/api/tasks/' + encodeURIComponent(taskId) + '/stats');
      if (
        !dialog.open ||
        dialog.dataset.view !== 'stats' ||
        dialog.dataset.taskId !== taskId ||
        state.session?.client_session_token !== token
      )
        return;
      state.stats = data;
      renderStats(data, taskId, selectedId, feedback);
    } catch (error) {
      if (dialog.open && dialog.dataset.taskId === taskId) $('stats-content').textContent = error.message;
    }
  }
  function renderStats(s, taskId, selectedId, feedback) {
    const box = $('stats-content');
    clear(box);
    const cards = el('div', null, 'stat-cards'),
      metrics = [
        ['任务题数', fmt(s.count)],
        ['我的完成', fmt(s.reviewed)],
      ];
    if (dev())
      metrics.push(['累计有效用时', humanTime(s.active_ms)], ['累计播放用时', humanTime(s.listen_ms)]);
    for (const [label, value] of metrics) {
      const c = el('div', null, 'stat-card');
      c.append(el('span', label), el('strong', value));
      cards.append(c);
    }
    box.append(
      cards,
      el(
        'p',
        dev()
          ? s.scope_note ||
              '草稿与完成提交分开统计。用时受音频长度、任务要求和个人习惯影响，不能单独作为认真程度判据。'
          : '草稿与完成提交分开统计。完成题目后计入个人进度。',
        'stats-note'
      )
    );
    if (s.emotion_part) {
      renderEmotionStats(box, s, taskId, selectedId, feedback);
      return;
    }
    if (dev() && Array.isArray(s.reviewers)) {
      if (s.audit_kind === 'asr') {
        box.append(
          el('h3', '逐人转写复核与时间统计'),
          table(
            ['审核者', '角色', '完成转写复核', '其中原质检题', '有效用时', '播放用时', '提交次数'],
            s.reviewers.map((r) => [
              r.reviewer,
              roles[r.role] || r.role,
              r.asr_completed,
              r.source_gold_completed,
              r.timing_measured_count ? humanTime(r.active_ms) : '未记录',
              r.timing_measured_count ? humanTime(r.listen_ms) : '未记录',
              r.submissions,
            ])
          )
        );
        box.append(
          el(
            'p',
            '本任务按转写复核统计完成量。原题的质检身份仅用于追溯，不计算方言质检正确率。',
            'fine-print'
          )
        );
      } else {
        box.append(
          el('h3', '逐人质检与时间统计'),
          table(
            [
              '标注者',
              '角色',
              '普通题完成',
              '有效质检',
              '已撤回题',
              '首次质检正确率',
              '当前质检正确率',
              '有效用时',
              '播放用时',
              '未计时旧标注',
              '提交次数',
            ],
            s.reviewers.map((r) => [
              r.reviewer,
              roles[r.role] || r.role,
              r.ordinary_completed,
              r.gold_completed,
              r.gold_invalidated || 0,
              r.gold_first_accuracy === null || r.gold_first_accuracy === undefined
                ? '尚无可评分题'
                : `${fmt(Number(r.gold_first_accuracy) * 100)}%`,
              r.gold_accuracy === null || r.gold_accuracy === undefined
                ? '尚无可评分题'
                : `${fmt(Number(r.gold_accuracy) * 100)}%`,
              r.timing_measured_count ? humanTime(r.active_ms) : '未记录',
              r.timing_measured_count ? humanTime(r.listen_ms) : '未记录',
              r.unmeasured_legacy_count || 0,
              r.submissions,
            ])
          )
        );
        box.append(
          el(
            'p',
            '质检正确率仅在有标准答案且已完成的题目上计算；未完成题、普通音频和不确定真值不能混入分母。',
            'fine-print'
          )
        );
      }
    }
    if (dev() && s.unmeasured_legacy_count)
      box.append(
        el(
          'p',
          `本任务包含 ${s.unmeasured_legacy_count} 条迁移前的标注，历史用时未记录，不按零秒完成统计。`,
          'stats-note'
        )
      );
    if (s.decisions) box.append(table(['方言判断', '条数'], Object.entries(s.decisions)));
    if (dev()) box.append(details('完整统计记录', s));
  }
  async function exportTask() {
    if (!dev()) return;
    try {
      const id = $('stats-dialog').dataset.taskId,
        data = await api(`/api/tasks/${encodeURIComponent(id)}/export`),
        blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }),
        url = URL.createObjectURL(blob),
        a = el('a');
      a.href = url;
      a.download = `task-${id}-reviews.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      fail(e);
    }
  }
  async function catalogOptions(region) {
    const data = await api('/api/catalog?region=' + encodeURIComponent(region) + '&limit=1');
    state.catalog = data;
    const qs = Array.isArray(data.queues)
        ? data.queues
        : Object.entries(data.queues || {}).map(([id, count]) => ({ id, count })),
      scenes = Array.isArray(data.scenes)
        ? data.scenes
        : Object.entries(data.scenes || {}).map(([id, count]) => ({ id, count }));
    clear($('new-queue'));
    $('new-queue').append(option('all_candidates', '全部机器候选'));
    for (const q of qs) {
      const id = typeof q === 'string' ? q : q.id;
      if (!id || id === 'all_candidates') continue;
      $('new-queue').append(
        option(
          id,
          typeof q === 'string' ? q : (q.title || id) + (q.count !== undefined ? ` · ${q.count}` : '')
        )
      );
    }
    clear($('new-scene'));
    $('new-scene').append(option('', '全部场景'));
    for (const s of scenes) {
      const id = typeof s === 'string' ? s : s.id || s.scene || s.label;
      if (id) $('new-scene').append(option(id, `${id}${s.count !== undefined ? ' · ' + s.count : ''}`));
    }
    $('selection-summary').textContent =
      `当前地区可用片段 ${fmt(data.total)} 条。普通题与质检题分开选样；100 + 10 形成 110 条任务，质检题仅从已审核题库加入。`;
  }
  async function openEditor(task = null) {
    if (!dev()) return;
    $('task-editor-form').reset();
    $('edit-task-id').value = task?.id || '';
    $('task-editor-title').textContent = task ? '调整任务说明与开放范围' : '准备一批新的听辨任务';
    $('new-region').value = task?.region || state.region || 'tianjin';
    $('new-mode').value = task?.mode || 'annotation';
    $('new-title').value = task?.title || '';
    $('new-description').value = task?.description || '';
    $('new-listener-visible').checked = !!task?.listener_visible;
    $('new-listener-visible').disabled = !!task?.developer_only;
    $('new-show-asr').checked = task ? task.show_asr !== false : true;
    $('new-region').disabled = !!task;
    $('new-mode').disabled = !!task;
    $('task-selection').hidden = !!task;
    $('save-task').textContent = task ? '保存任务设置' : '保存任务草稿';
    $('task-editor-error').textContent = '';
    $('task-editor').showModal();
    if (!task)
      try {
        await catalogOptions($('new-region').value);
      } catch (e) {
        $('task-editor-error').textContent = e.message;
      }
  }
  async function saveTask(event) {
    event.preventDefault();
    const id = $('edit-task-id').value,
      body = {
        title: $('new-title').value.trim(),
        description: $('new-description').value.trim(),
        listener_visible: $('new-listener-visible').checked,
        show_asr: $('new-show-asr').checked,
      };
    if (!id)
      Object.assign(body, {
        region: $('new-region').value,
        mode: $('new-mode').value,
        selection: {
          queue: $('new-queue').value,
          scene: $('new-scene').value,
          limit: Number($('new-limit').value),
        },
        gold_count: Number($('new-gold-count').value),
      });
    $('save-task').disabled = true;
    $('task-editor-error').textContent = '';
    try {
      await api(id ? `/api/tasks/${encodeURIComponent(id)}` : '/api/tasks', {
        method: id ? 'PATCH' : 'POST',
        body: JSON.stringify(body),
      });
      $('task-editor').close();
      notice(id ? '任务设置已保存。' : '任务草稿已建立。核对任务构成后，点击“发布任务”。');
      await loadTasks();
    } catch (e) {
      $('task-editor-error').textContent = e.message;
    } finally {
      $('save-task').disabled = false;
    }
  }
  function adminDialect() {
    return [state.task?.region, state.region, ...state.session.regions].find(
      (region) => fallbackProfiles[region] && state.session.regions.includes(region)
    );
  }
  async function openGold() {
    if (!dev()) return;
    pausePlayers();
    $('gold-region').value = adminDialect();
    $('gold-dialog').showModal();
    await loadGold();
  }
  async function loadGold() {
    const region = $('gold-region').value;
    clear($('gold-content'));
    $('gold-content').append(el('p', '正在读取质检音频…', 'loading'));
    try {
      const data = await api('/api/gold?region=' + encodeURIComponent(region));
      clear($('gold-content'));
      const items = data.items || [];
      $('gold-content').append(
        el(
          'p',
          `${items.length} 条质检音频 · 已审核 ${items.filter((x) => x.status === 'approved').length} 条`,
          'fine-print'
        )
      );
      for (const g of items) {
        const entry = el('section', null, 'gold-entry'),
          head = el('div', null, 'section-heading');
        head.append(
          el('h3', g.id),
          el(
            'span',
            g.status === 'approved' ? '已审核' : g.status === 'revoked' ? '已撤回' : '待审核',
            `tag ${g.status === 'approved' ? 'active' : 'draft'}`
          )
        );
        entry.append(head, el('p', `${fmt(g.duration)} 秒 · 当前标签 ${g.decision || '待定'}`, 'fine-print'));
        const p = el(
          'p',
          typeof g.provenance === 'string' ? g.provenance : JSON.stringify(g.provenance || {}, null, 2),
          'gold-provenance'
        );
        entry.append(p);
        if (g.audio_url) {
          const a = el('audio');
          a.controls = true;
          a.preload = 'none';
          a.src = g.audio_url;
          entry.append(a);
        }
        const controls = el('div', null, 'approve-controls'),
          select = el('select'),
          provenance = el('input');
        for (const v of (
          state.profiles[region]?.decision_options || fallbackProfiles[region].decision_options
        ).filter((x) => x && x !== '不确定'))
          select.append(option(v, v));
        select.value = g.decision || select.options[0]?.value;
        select.setAttribute('aria-label', '标准方言标签');
        provenance.placeholder = '审核依据、审核人及必要说明';
        provenance.setAttribute('aria-label', '人工审核依据');
        const approve = button(
          g.status === 'approved' ? '更新审核结论' : '确认标签并通过',
          async () => {
            if (!provenance.value.trim()) {
              provenance.focus();
              provenance.setCustomValidity('请填写本次审核依据');
              provenance.reportValidity();
              return;
            }
            approve.disabled = true;
            try {
              await api(`/api/gold/${encodeURIComponent(g.id)}/approve`, {
                method: 'POST',
                body: JSON.stringify({ decision: select.value, provenance: provenance.value.trim() }),
              });
              await loadGold();
            } catch (e) {
              entry.append(el('p', e.message, 'error-text'));
              approve.disabled = false;
            }
          },
          'primary'
        );
        provenance.addEventListener('input', () => provenance.setCustomValidity(''));
        controls.append(select, provenance, approve);
        entry.append(controls);
        if (g.status === 'approved')
          entry.append(
            button(
              '撤回此题的质检资格',
              async () => {
                const reason = prompt('请填写撤回原因。该题会从评分分母排除，已有题目和答案快照仍保留。');
                if (!reason?.trim()) return;
                try {
                  await api(`/api/gold/${encodeURIComponent(g.id)}/revoke`, {
                    method: 'POST',
                    body: JSON.stringify({ reason: reason.trim() }),
                  });
                  await loadGold();
                } catch (e) {
                  entry.append(el('p', e.message, 'error-text'));
                }
              },
              'quiet'
            )
          );
        $('gold-content').append(entry);
      }
      if (!items.length)
        $('gold-content').append(
          el('p', '当前范围尚无质检题。请先准备来源明确、标签可靠的音频。', 'empty-state')
        );
    } catch (e) {
      $('gold-content').textContent = e.message;
    }
  }
  async function openLegacy() {
    if (!dev()) return;
    pausePlayers();
    state.legacyPage = 1;
    $('legacy-region').value = adminDialect();
    $('legacy-dialog').showModal();
    await loadLegacy();
  }
  async function loadLegacy() {
    const region = $('legacy-region').value;
    try {
      const data = await api(
        `/api/legacy?region=${encodeURIComponent(region)}&page=${state.legacyPage}&limit=25`
      );
      clear($('legacy-content'));
      $('legacy-content').append(el('p', `共 ${fmt(data.total)} 条历史记录`, 'fine-print'));
      const rows = data.items || [];
      for (const r of rows) {
        const entry = el('section', null, 'gold-entry'),
          payload = typeof r.payload === 'string' ? JSON.parse(r.payload) : r.payload || {};
        entry.append(
          el('h3', `${r.reviewer || '评测者'} · ${r.item_id || r.id || ''}`),
          el(
            'p',
            `判断：${payload.decision || r.decision || '未判'} · 更新：${when(r.updated_at)}`,
            'fine-print'
          ),
          details('完整历史记录', r)
        );
        $('legacy-content').append(entry);
      }
      $('legacy-page').textContent = `${state.legacyPage} / ${Math.max(1, Math.ceil(data.total / 25))}`;
      $('legacy-prev').disabled = state.legacyPage <= 1;
      $('legacy-next').disabled = state.legacyPage * 25 >= data.total;
    } catch (e) {
      $('legacy-content').textContent = e.message;
    }
  }
  $('login-form').addEventListener('submit', login);
  $('logout').addEventListener('click', logout);
  $('brand-home').addEventListener('click', () => transition(showHall));
  $('back-hall').addEventListener('click', () => transition(showHall));
  $('task-search').addEventListener('input', renderTasks);
  document.querySelectorAll('button[data-region]').forEach((b) =>
    b.addEventListener('click', () => {
      state.region = b.dataset.region;
      setTheme(state.region);
      loadTasks().catch(fail);
    })
  );
  $('scene-filter').addEventListener('change', () =>
    transition(async () => {
      state.filters.scene = $('scene-filter').value;
      state.page = 1;
      await loadList();
    })
  );
  $('reviewed-filter').addEventListener('change', () =>
    transition(async () => {
      state.filters.reviewed = $('reviewed-filter').value;
      state.page = 1;
      await loadList();
    })
  );
  $('prev-page').addEventListener('click', () =>
    transition(async () => {
      state.page--;
      await loadList();
    })
  );
  $('next-page').addEventListener('click', () =>
    transition(async () => {
      state.page++;
      await loadList();
    })
  );
  $('previous-item').addEventListener('click', () => transition(() => move(-1)));
  $('next-item').addEventListener('click', () => transition(() => move(1)));
  $('review-form').addEventListener('submit', (e) => e.preventDefault());
  document.addEventListener('change', (e) => {
    if (e.target.form === $('review-form')) markChanged();
  });
  document.addEventListener('input', (e) => {
    if (e.target.form === $('review-form') && e.target.tagName === 'TEXTAREA') markChanged();
  });
  $('save-now').addEventListener('click', () => flushSave().catch(fail));
  $('complete-next').addEventListener('click', completeNext);
  $('asr-save-now').addEventListener('click', () => flushSave().catch(fail));
  $('asr-complete-next').addEventListener('click', completeNext);
  $('conflict-server-use').addEventListener('click', () => resolveConflict(false).catch(fail));
  $('conflict-local-use').addEventListener('click', () => resolveConflict(true).catch(fail));
  $('audio-variant').addEventListener('change', setAudio);
  $('playback-speed').addEventListener('change', () => {
    audio.playbackRate = Number($('playback-speed').value);
    activity();
  });
  $('replay-audio').addEventListener('click', () => toggleAudio(true));
  $('asr-play-restart').addEventListener('click', () => toggleAudio(true));
  $('asr-play-toggle').addEventListener('click', () => toggleAudio());
  audio.addEventListener('error', () => {
    if (audio.getAttribute('src')) {
      $('audio-error').textContent = '音频未能加载，请重新选择当前题目或稍后重试。';
      $('audio-error').hidden = false;
    }
  });
  audio.addEventListener('play', () => {
    activity();
    if (writable() && !state.busy) {
      if (!state.timer.running && !state.manualPaused) startTimer().catch(() => {});
      else if (state.timer.running) timerEvent('heartbeat', true).catch(() => {});
    }
  });
  audio.addEventListener('pause', () => {
    if (writable() && state.item && state.timer.running) timerEvent('heartbeat', false).catch(() => {});
  });
  audio.addEventListener('ended', () => {
    if (writable() && state.timer.running) timerEvent('heartbeat', false).catch(() => {});
  });
  $('timer-toggle').addEventListener('click', async () => {
    if (!dev()) return;
    try {
      if (state.timer.running) {
        state.manualPaused = true;
        await pauseTimer('手动暂停');
      } else await startTimer();
    } catch (e) {
      fail(e);
    }
  });
  $('toggle-asr').addEventListener('click', () => toggleDisclosure('toggle-asr', 'asr-evidence'));
  $('toggle-evidence').addEventListener('click', () =>
    toggleDisclosure('toggle-evidence', 'evidence-content')
  );
  $('diff-pair').addEventListener('change', renderDiff);
  $('diff-ignore-punctuation').addEventListener('change', renderDiff);
  $('copy-final').addEventListener('click', () => {
    const t = state.item?.texts?.final;
    if (t) {
      $('corrected-text').value = t;
      markChanged();
    }
  });
  $('stats-dialog').addEventListener('close', () => {
    clear($('stats-content'));
    const url = new URL(location.href);
    if (url.searchParams.has('answers')) {
      url.searchParams.delete('answers');
      history.replaceState(null, '', url);
    }
  });
  $('task-answers').addEventListener('click', () => openAnswerEditor(state.task));
  $('emotion-switch-part').addEventListener('click', () =>
    transition(() =>
      openTask(
        emotion.part() === 1 ? 'emotion-listening-rating-202611' : 'emotion-listening-comparison-202611'
      )
    )
  );
  $('task-stats').addEventListener('click', () => openStats());
  $('copy-task-link').addEventListener('click', async () => {
    if (!state.task) return;
    const link = location.origin + location.pathname + '#task=' + encodeURIComponent(state.task.id);
    try {
      await navigator.clipboard.writeText(link);
      notice('任务链接已复制。请另行提供对应权限的访问码；链接本身不会授予访问权限。');
    } catch {
      prompt('复制此任务链接（仍需要对应权限访问码）', link);
    }
  });
  $('refresh-stats').addEventListener('click', () => openStats($('stats-dialog').dataset.taskId));
  $('export-task').addEventListener('click', exportTask);
  $('create-task').addEventListener('click', () => openEditor());
  $('task-editor-form').addEventListener('submit', saveTask);
  $('new-region').addEventListener('change', () =>
    catalogOptions($('new-region').value).catch((e) => ($('task-editor-error').textContent = e.message))
  );
  $('new-mode').addEventListener('change', () => {
    if ($('new-mode').value === 'showcase') {
      $('new-gold-count').value = '0';
      $('new-listener-visible').checked = true;
      $('new-show-asr').checked = false;
    } else {
      $('new-gold-count').value = '10';
      $('new-listener-visible').checked = false;
      $('new-show-asr').checked = true;
    }
  });
  $('new-gold-count').addEventListener('input', () => {
    if (Number($('new-gold-count').value) > 0) {
      $('new-listener-visible').checked = false;
    }
  });
  $('gold-admin').addEventListener('click', () => openGold().catch(fail));
  $('gold-region').addEventListener('change', loadGold);
  $('gold-refresh').addEventListener('click', loadGold);
  $('legacy-open').addEventListener('click', () => openLegacy().catch(fail));
  $('legacy-region').addEventListener('change', () => {
    state.legacyPage = 1;
    loadLegacy();
  });
  $('legacy-prev').addEventListener('click', () => {
    state.legacyPage--;
    loadLegacy();
  });
  $('legacy-next').addEventListener('click', () => {
    state.legacyPage++;
    loadLegacy();
  });
  document
    .querySelectorAll('[data-close]')
    .forEach((b) => b.addEventListener('click', () => $(b.dataset.close).close()));
  document.addEventListener('keydown', (e) => {
    activity();
    if (!state.item || document.querySelector('dialog[open]')) return;
    if (emotion.active()) {
      emotion.keydown(e);
      return;
    }
    if (writable() && e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      completeNext();
      return;
    }
    if (['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON'].includes(e.target.tagName)) return;
    if (e.code === 'Space') {
      e.preventDefault();
      toggleAudio();
    }
    if (writable() && ['1', '2', '3'].includes(e.key)) {
      const i = $('decision-options').querySelectorAll('input')[Number(e.key) - 1];
      if (i) {
        i.checked = true;
        markChanged();
      }
    }
    if (writable() && e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      completeNext();
    }
  });
  document.addEventListener('pointerdown', activity);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      pauseTimer('后台暂停').catch(() => {});
      pausePlayers();
    } else activity();
  });
  window.addEventListener('blur', () => {
    if (state.timer.running) {
      pauseTimer('失焦暂停').catch(() => {});
      pausePlayers();
    }
  });
  window.addEventListener('beforeunload', (e) => {
    persistDraft();
    if (state.dirty) {
      e.preventDefault();
      e.returnValue = '';
    }
  });
  setInterval(() => {
    if (dev() && state.item && state.timer.running) renderTimer();
  }, 1000);
  setInterval(timerTick, 10000);
  boot();
})();
