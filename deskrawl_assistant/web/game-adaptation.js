'use strict';
(() => {
  const get = id => document.getElementById(id), dialog = get('adaptation-dialog');
  if (!get('game-adaptation')) return;
  let state = null, timer = null, request = false, switched = false, epoch = 0;
  function notice(value) {
    if (!value) return;
    const status = ['ready', 'update', 'warning', 'unavailable', 'loading'].includes(value.status) ? value.status : 'loading';
    get('adaptation-status').textContent = value.label;
    get('adaptation-open').dataset.status = status;
    get('adaptation-open').title = value.message;
    get('adaptation-notice').dataset.status = status;
    get('adaptation-notice').hidden = !['update', 'warning', 'unavailable'].includes(status);
    get('adaptation-notice-message').textContent = value.message;
  }
  window.GameAdaptationUI = {render: notice};
  function paint(value) {
    state = value;
    notice(value.notice);
    const active = value.active;
    get('adaptation-current').textContent = active.id ? `${active.game_version} · ${active.id} · 修订 ${active.revision}` : '尚未获取游戏适配';
    const selected = get('adaptation-select').value;
    const choices = value.items.map(item => {
      const node = document.createElement('option');
      node.value = item.id;
      const scope = item.distribution?.allow_future ? ' · 允许后续版本检测' : '';
      const checked = {pending: '待检测', verified: '接口检测通过', failed: '检测未通过'}[item.verification_status];
      node.textContent = `${item.game_version} / build ${item.game_build} · ${item.id}${item.recommended ? ' · 推荐' : ''}${scope}${checked ? ' · ' + checked : ''}${item.reason ? ' · ' + item.reason : ''}`;
      node.disabled = !item.compatible;
      return node;
    });
    if (!choices.length) { const empty = document.createElement('option'); empty.value = ''; empty.textContent = '暂无可获取的适配包'; choices.push(empty); }
    get('adaptation-select').replaceChildren(...choices);
    if (value.items.some(item => item.id === selected && item.compatible)) get('adaptation-select').value = selected;
    else get('adaptation-select').value = value.update?.id || value.items.find(item => item.compatible && item.recommended)?.id || value.items.find(item => item.compatible)?.id || '';
    const busy = request || value.phase !== 'idle';
    get('adaptation-select').disabled = busy;
    get('adaptation-check').disabled = busy;
    get('adaptation-switch').disabled = busy || !get('adaptation-select').value;
    get('adaptation-detect').disabled = busy || !get('adaptation-select').value;
    get('adaptation-previous').disabled = busy || !value.previous;
    get('adaptation-note').textContent = value.error || (busy ? '正在获取并核验适配数据…' : value.notice?.message || value.message);
    get('adaptation-official-download').hidden = value.official_download_required !== true;
    const selectedItem = value.items.find(item => item.id === get('adaptation-select').value);
    get('adaptation-verification').textContent = selectedItem?.verification_message || '版本号用于选择候选包；实际接口检测通过后才会加载。连接及各项操作仍会核验当前游戏状态。';
    get('adaptation-features').replaceChildren(...(value.detection?.features || []).map(feature => {
      const row = document.createElement('p');
      const label = {passed: '已检测', pending: '待检测', unavailable: '当前不可用', blocked: '需更新适配'}[feature.status] || '待检测';
      row.textContent = `${feature.label}：${label}${feature.reason ? ' · ' + feature.reason : ''}`;
      return row;
    }));
  }
  async function read() {
    const serial = epoch;
    try {
      const value = await api('adaptations');
      if (serial !== epoch || !dialog.open) return;
      paint(value);
      if (switched && value.phase === 'idle' && !value.error) { location.reload(); return; }
      if (value.phase === 'idle') switched = false;
      timer = setTimeout(read, value.phase !== 'idle' ? 1000 : 5000);
    } catch (e) {
      if (serial === epoch && dialog.open) { get('adaptation-note').textContent = e.message; timer = setTimeout(read, 5000); }
    }
  }
  async function run(action) {
    if (request || (state && state.phase !== 'idle')) return;
    const switching = !['check', 'detect'].includes(action);
    if (switching && ((typeof hasPendingDrafts === 'function' && hasPendingDrafts()) || window.AssistantSettingsUI?.isDirty())) {
      get('adaptation-note').textContent = '请先保存装备规则、托管和助手设置，再切换适配。'; return;
    }
    if (switching && await confirmAction('切换游戏适配？', '将断开当前助手与游戏的连接，并重载接口与容器适配。装备、道具等资料和玩家配置保持不变。切换后请重新连接核验。', '确认切换') !== true) return;
    request = true; if (state) paint(state);
    try {
      const body = {action}; if (action === 'switch' || action === 'detect') body.id = get('adaptation-select').value;
      const value = await api('adaptations', body);
      switched = switching; request = false; paint(value);
      clearTimeout(timer); timer = setTimeout(read, 300);
    } catch (e) { request = false; if (state) paint(state); get('adaptation-note').textContent = e.message; }
  }
  get('adaptation-select').addEventListener('change', () => { if (state) paint(state); });
  for (const [id, action] of [['check', 'check'], ['detect', 'detect'], ['switch', 'switch'], ['previous', 'previous']]) get('adaptation-' + id).addEventListener('click', () => run(action));
  function open() {
    if (!dialog.open) dialog.showModal();
    get('adaptation-open').setAttribute('aria-expanded', 'true');
  }
  get('adaptation-open').addEventListener('click', open);
  get('adaptation-notice-open').addEventListener('click', open);
  get('adaptation-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => get('adaptation-open').setAttribute('aria-expanded', 'false'));
  new MutationObserver(() => {
    epoch++; clearTimeout(timer);
    if (dialog.open) { void read(); }
  }).observe(dialog, {attributes: true, attributeFilter: ['open']});
})();
