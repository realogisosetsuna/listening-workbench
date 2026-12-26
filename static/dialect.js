'use strict';

// All content comes from the authenticated project list or the current blind item.
window.createDialectStudy = function ({ el, button, writable, dev }) {
  const $ = (key) => document.getElementById('project-' + key);
  const single = 'm1_full_5dim';
  const turing = 'm2_turing_and_preference';
  const name = (p) => p.title.split(' · ')[0];
  const examples = {
    'dialect-shanghai': '“不知道”说成“勿晓得”',
    'dialect-tianjin': '“什么”说成“嘛”',
    'dialect-chuanyu': '“不知道”说成“不晓得”',
  };

  function welcome(title, subtitle) {
    $('page').hidden = false;
    $('page').classList.add('study-start');
    $('welcome').hidden = false;
    $('welcome').replaceChildren();
    $('title').textContent = title;
    $('intro').textContent = subtitle;
    document.getElementById('task-hall').hidden = true;
    document.getElementById('workspace-page').hidden = true;
    document.body.dataset.region = 'projects';
    window.scrollTo(0, 0);
    return $('welcome');
  }

  function choose(projects, enter) {
    const container = welcome('三地方言语音盲评', '请选择你最熟悉的方言。每套题独立保存，可分次完成。');
    const group = el('div', null, 'study-choices');
    for (const p of projects) {
      const option = button('', () => enter(p), 'study-choice');
      option.append(
        el('small', '方言听测'),
        el('strong', name(p)),
        el('span', (writable() ? '已提交 ' + p.reviewed + ' / ' : '试听 ') + p.count + ' 题 →')
      );
      group.append(option);
    }
    container.append(group);
  }

  function enroll(project, start, back) {
    const container = welcome(project.title, '开始前，请确认方言背景和收听环境。');
    const panel = el('div', null, 'study-entry');
    const form = el('form', null, 'card');
    const group = el('fieldset');
    group.append(el('legend', '你平时说' + name(project) + '吗？'));
    const choices = [
      ['native_daily_speaker', '这是我的母语，日常经常说'],
      ['native_listener_occasional_speaker', '我在当地长大，完全听得懂，偶尔说'],
      ['non_native_excluded', '我来自其他方言区，或听不太懂'],
    ];
    for (const [value, label] of choices) {
      const line = el('label');
      const input = el('input');
      input.name = 'native_proficiency';
      input.type = 'radio';
      input.value = value;
      input.required = true;
      line.append(input, label);
      group.append(line);
    }
    const headphones = el('input');
    headphones.type = 'checkbox';
    headphones.name = 'headphones_confirmed';
    headphones.required = true;
    const check = el('label', null, 'study-check');
    check.append(headphones, '已戴好耳机，周围环境安静');
    const tip = el('p', '感谢你的关注。为了保证听评质量，请换一个你熟悉的方言。', 'study-tip');
    tip.setAttribute('role', 'status');
    const submit = el('button', '开始听评 →', 'primary');
    submit.type = 'submit';
    submit.id = 'study-start';
    const actions = el('div', null, 'study-actions');
    actions.append(button('选择其他方言', back), submit);
    const error = el('p', null, 'error-text');
    error.setAttribute('role', 'alert');
    form.append(group, check, tip, actions, error);
    const update = () => {
      const level = form.elements.native_proficiency.value;
      const excluded = level === 'non_native_excluded';
      tip.hidden = !excluded;
      check.hidden = excluded;
      submit.disabled = !level || excluded || !headphones.checked;
    };
    form.onchange = update;
    update();
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (submit.disabled) return;
      submit.disabled = true;
      error.textContent = '';
      try {
        await start(form.elements.native_proficiency.value);
      } catch (e) {
        error.textContent = e.message;
      } finally {
        update();
      }
    };
    const aside = el('aside', null, 'card study-rules');
    const actual = project.count === 100;
    aside.append(
      el('div', actual ? '100 题 · 约 30–35 分钟' : '体验版 · 合成测试音', 'eyebrow'),
      el('h2', '先听原声，再作判断'),
      el(
        'p',
        actual
          ? '先完成 70 道单条评分，再比较 30 组语音。所有音频都听完后解锁评分。'
          : '用三道示例题体验不同的评分方式。'
      ),
      el('p', '可重复播放。请用同一代号继续作答。每题提交后锁定，未提交的选择会自动保存。')
    );
    const note = el('div', null, 'study-note');
    note.append(
      el('strong', '方言口语转化请选择 B'),
      el(
        'p',
        '例如' +
          examples[project.id] +
          '，只要意思一致就不算错字。真正读错、漏读、多读或内容不符时才选 C 或 D。'
      )
    );
    aside.append(note);
    panel.append(aside, form);
    container.append(panel);
  }

  function clear() {
    $('page').classList.remove('study-start', 'study-active');
    for (const key of ['welcome', 'stage', 'target']) {
      $(key).hidden = true;
      $(key).replaceChildren();
    }
  }

  function question(row, jump) {
    const { view } = row;
    const isSingle = view.question_template === single;
    const isTuring = view.question_template === turing;
    const phase = isSingle ? 0 : isTuring ? 1 : 2;
    const phases = ['单条评分', '真假与偏好', '双音对比'];
    const starts = view.count === 100 ? [1, 71, 89] : [1, 2, 3];
    $('page').classList.add('study-active');
    $('intro').textContent = isSingle
      ? '听辨方言、自然度与音色，再对照文字判断。'
      : isTuring
        ? 'A 与 B 中有一条是真人原声，另一条是 AI 合成，左右顺序已随机打乱。'
        : 'A 与 B 均由同一参考原声和目标文本生成，左右顺序已随机打乱。';
    const stage = $('stage');
    stage.hidden = false;
    phases.forEach((text, i) => {
      const label = i + 1 + '　' + text;
      const node = !writable() || dev() ? button(label, () => jump(starts[i])) : el('span', label);
      if (phase === i) node.setAttribute('aria-current', 'step');
      stage.append(node);
    });
    if (dev() || !writable()) {
      const form = el('form', null, 'study-jump');
      const input = el('input');
      input.setAttribute('aria-label', '跳至题号');
      input.type = 'number';
      input.min = 1;
      input.max = view.count;
      input.value = view.number;
      input.required = true;
      form.onsubmit = (event) => {
        event.preventDefault();
        jump(input.valueAsNumber);
      };
      form.append(input, el('button', '跳至'));
      stage.append(form);
    }
    const target = $('target');
    target.hidden = false;
    target.append(el('small', '目标文本'), el('p', view.target_text));
    if (
      writable() &&
      !dev() &&
      [26, 51, 76].includes(view.number) &&
      row.project.reviewed === view.number - 1
    ) {
      target.append(
        el('p', '已完成 ' + (view.number - 1) + ' 题，进度已保存。可以休息一下再继续。', 'study-rest')
      );
    }
  }

  function completed() {
    $('intro').textContent = '已完成全部听评，所有回答均已保存。感谢你的参与！';
  }

  // Track foreground engagement, capping idle gaps and excluding time away.
  // Listening time is actual media progression at normal speed, including replays.
  function clock(row, save) {
    let elapsed = row.view.elapsed_ms,
      listened = row.view.listen_ms;
    let last = performance.now(),
      active = false;
    let started = false;
    const options = { signal: row.abort.signal };
    function tick() {
      const now = performance.now();
      if (active) elapsed += Math.min(now - last, 60000);
      last = now;
    }
    document.addEventListener(
      'visibilitychange',
      () => {
        tick();
        active = started && !document.hidden;
      },
      options
    );
    return {
      start() {
        tick();
        started = true;
        active = !document.hidden;
      },
      add(ms) {
        tick();
        listened += ms;
        save();
      },
      restore(old) {
        elapsed = Math.max(elapsed, old.elapsed_ms || 0);
        listened = Math.max(listened, old.listen_ms || 0);
      },
      snapshot() {
        tick();
        const limit = 86400000;
        return {
          listen_ms: Math.min(limit, Math.round(listened)),
          elapsed_ms: Math.min(limit, Math.round(Math.max(listened, elapsed))),
        };
      },
    };
  }

  // Deliberately no seek bar. The host still checks played ranges on ended.
  function transport(row, track, player, box, toggle) {
    player.hidden = true;
    player.controls = false;
    player.addEventListener('playing', () => row.clock.start());
    const controls = el('div', null, 'study-transport');
    const btn = button('▶ 播放', toggle);
    const progress = el('progress');
    const time = el('span');
    progress.max = track.duration;
    progress.setAttribute('aria-label', track.label + '播放进度');
    controls.append(btn, progress, time);
    box.append(controls);
    let previous = 0;
    const update = (leaving = false) => {
      const now = player.currentTime;
      const delta = now - previous;
      previous = now;
      if (delta > 0 && !player.seeking && (!document.hidden || leaving === true) && !row.view.done) {
        row.clock.add(delta * 1000);
      }
      progress.value = now;
      btn.disabled = !player.src || track.blocked;
      btn.textContent = player.paused ? (player.ended ? '↻ 重听' : now ? '▶ 继续' : '▶ 播放') : 'Ⅱ 暂停';
      btn.setAttribute('aria-label', btn.textContent.slice(2) + track.label);
      time.textContent = now.toFixed(1) + ' / ' + track.duration.toFixed(1) + ' s';
    };
    function suspend() {
      player.pause();
      update(true);
    }
    const options = { signal: row.abort.signal };
    document.addEventListener(
      'visibilitychange',
      () => {
        if (document.hidden) suspend();
      },
      options
    );
    window.addEventListener('pagehide', suspend, options);
    player.addEventListener('seeking', () => {
      previous = player.currentTime;
    });
    for (const event of ['loadstart', 'loadedmetadata', 'play', 'pause', 'ended', 'timeupdate'])
      player.addEventListener(event, update);
    track.refresh = update;
    update();
  }
  return { choose, enroll, clear, question, completed, clock, transport };
};
