'use strict';

// Only the blind question template determines the questions shown. The host
// owns the playback gate, the answer revision and the final confirmation.
(() => {
  const fields = {
    dialect_authenticity: {
      title: '方言地道度',
      hint: '口音、声调和连读变调像本地人吗？',
      options: [
        [1, '不地道', '完全不地道，纯普通话或完全不同地区的方言。'],
        [2, '偏普通话', '只有个别字带本地口音，整体更像普通话或外地口音。'],
        [3, '半普半方', '有方言特征，但普通话读音较多，或腔调不稳。'],
        [4, '较地道', '口音纯正，只有个别字带普通话腔或略生硬。'],
        [5, '母语级', '像本地人日常说话，声调和连读都很自然。'],
      ],
    },
    naturalness: {
      title: '语音自然度与音质',
      hint: '语气、停顿和节奏是否自然，音质是否清晰？',
      options: [
        [1, '极差', '严重卡顿、吞字、杂音刺耳，或无法听清。'],
        [2, '较不自然', '明显电音、闷响、混响，或语速和断句异常。'],
        [3, '一般', '能听清，但有明显朗读感、机械感或局部停顿别扭。'],
        [4, '较自然', '整体流畅清晰，略显平淡或有极轻微的合成痕迹。'],
        [5, '极自然', '像真人随口说话，呼吸、停顿和节奏自然，音质干净。'],
      ],
    },
    speaker_similarity: {
      title: '音色相似度',
      hint: '和参考原声相比，像同一个人说的吗？',
      options: [
        [1, '完全不像', '声线截然不同，甚至性别或年龄都变了。'],
        [2, '不太像', '音色差异明显，像另一位同性别的人。'],
        [3, '有点像', '性别和大致声线接近，但不能确定是同一个人。'],
        [4, '非常像', '核心嗓音一致，只因方言或语气变化略有差别。'],
        [5, '同一人', '音色、共鸣、年龄和性别特征几乎完全一样。'],
      ],
    },
    word_accuracy: {
      title: '字词准确度',
      note: '普通话换成地道方言说法，意思不变就选 B，不算错字。',
      options: [
        ['A_exact', 'A. 完全准确', '与目标文本逐字一致'],
        ['B_dialect_equiv', 'B. 语义一致', '有合理的方言口语转化'],
        ['C_minor_error', 'C. 轻微错漏', '读错、漏读或重复 1～2 处'],
        ['D_major_error', 'D. 明显错漏', '错漏至少 3 处或内容不符'],
      ],
    },
    real_vs_ai_guess: {
      title: '真假直觉判断',
      hint: '凭第一直觉判断待评语音的来源。',
      options: [
        ['human', '真人实录'],
        ['ai', 'AI 合成'],
        ['unsure', '真假难辨'],
      ],
    },
    defect_tags: {
      title: '问题标签',
      hint: '选填，可多选',
      options: [
        ['mandarin_leak', '夹杂普通话字音'],
        ['wrong_tone_sandhi', '方言声调或连读变调不对'],
        ['robotic_prosody', '语调机械或停顿生硬'],
        ['timbre_drift', '音色漂移或不像参考人'],
        ['audio_artifact', '电音、混响或底噪'],
        ['word_misread_or_skip', '错读、漏字或重复'],
      ],
    },
    turing_guess: {
      title: '哪一条是真人实录？',
      options: [
        ['A_is_human', 'A 是真人', 'B 是 AI 合成'],
        ['B_is_human', 'B 是真人', 'A 是 AI 合成'],
        ['indistinguishable', '分不出来', '两条都像真人或难以分辨'],
      ],
    },
    cmos_preference: {
      title: '自然地道综合偏好',
      hint: '只考虑方言地道度和自然流畅度，你更喜欢哪一条？',
      options: [
        [-2, '明显偏 A'],
        [-1, '略偏 A'],
        [0, '差不多'],
        [1, '略偏 B'],
        [2, '明显偏 B'],
      ],
    },
    timbre_preference: {
      title: '哪一条的音色更像参考原声？',
      options: [
        ['A_closer', 'A 更像'],
        ['tie', '差不多'],
        ['B_closer', 'B 更像'],
      ],
    },
    error_comparison: {
      title: '字词准确度对比',
      note: '合理的方言口语转化不算错字。',
      options: [
        ['neither_error', '两条都准确'],
        ['A_has_error', 'A 有错漏，B 准确'],
        ['B_has_error', 'B 有错漏，A 准确'],
        ['both_have_error', '两条都有错漏'],
      ],
    },
  };
  const templates = {
    m1_full_5dim: [
      'dialect_authenticity',
      'naturalness',
      'speaker_similarity',
      'word_accuracy',
      'real_vs_ai_guess',
      'defect_tags',
    ],
    m2_turing_and_preference: ['turing_guess', 'cmos_preference', 'timbre_preference'],
    m2_mode_head_to_head: ['cmos_preference', 'timbre_preference', 'error_comparison'],
  };

  function showTags(answers) {
    return (
      ['dialect_authenticity', 'naturalness', 'speaker_similarity'].some((key) => answers[key] <= 3) ||
      ['C_minor_error', 'D_major_error'].includes(answers.word_accuracy)
    );
  }

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function scoreLabel(value) {
    return value > 0 ? '+' + value : String(value);
  }

  function rubric(options) {
    const panel = el('details', undefined, 'df-rubric');
    panel.append(el('summary', '评分标准'));
    for (const [value, title, detail] of options) {
      const row = el('div');
      row.append(el('strong', value + ' 分 · ' + title), el('span', detail));
      panel.append(row);
    }
    return panel;
  }

  window.renderDialectFields = function ({ box, view, draft, onChange, readOnly }) {
    const answers = { ...draft };
    const keys = templates[view.question_template];
    const container = el('div', undefined, 'dialect-fields');
    box.replaceChildren(container);
    let tags;

    function updateTags() {
      if (!tags) return;
      tags.hidden = !showTags(answers);
      if (tags.hidden) {
        delete answers.defect_tags;
        for (const input of tags.querySelectorAll('input')) input.checked = false;
      }
    }

    keys.forEach((key, index) => {
      const { title, hint, note, options } = fields[key];
      const multi = key === 'defect_tags';
      const scale = typeof options[0][0] === 'number';
      const cmos = key === 'cmos_preference';
      const checked = (v) => (multi ? answers[key]?.includes(v) : answers[key] === v);
      const number = (v) => (cmos ? scoreLabel(v) : String(v));

      if (readOnly) {
        if (multi && !showTags(answers)) return;
        const labels = options
          .filter(([v]) => checked(v))
          .map(([v, label]) => (scale ? number(v) + ' · ' + label : label));
        const row = el('div', undefined, 'df-locked');
        row.append(el('span', title), el('strong', labels.join('、') || '未选择'));
        container.append(row);
        return;
      }

      const group = el('fieldset');
      group.dataset.field = key;
      if (multi) tags = group;
      const legend = el('legend');
      if (!multi) legend.append(el('span', String(index + 1), 'df-index'));
      legend.append(title);
      if (hint) legend.append(el('small', hint));
      group.append(legend);
      if (note) group.append(el('p', note, 'df-note'));
      const grid = el('div', undefined, 'df-options df-cols-' + options.length);
      group.append(grid);
      if (scale && !cmos) group.append(rubric(options));

      for (const [value, label, detail] of options) {
        const tile = el('label');
        const input = el('input');
        input.type = multi ? 'checkbox' : 'radio';
        input.name = 'answer-' + key;
        input.value = String(value);
        input.checked = !!checked(value);
        const body = el('span');
        if (scale) body.append(el('strong', number(value)));
        body.append(el('span', label));
        if (!scale && detail) body.append(el('small', detail));
        tile.append(input, body);
        grid.append(tile);
        input.addEventListener('change', () => {
          if (group.disabled) return;
          if (multi) answers[key] = Array.from(grid.querySelectorAll('input:checked'), (item) => item.value);
          else answers[key] = value;
          updateTags();
          onChange({ ...answers });
        });
      }
      container.append(group);
    });
    updateTags();
  };
})();
