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
    get('adaptation-current').textContent = active.id ? `${active.game_version} · ${active.id} · 修订 ${active.revision}` : active.game_version ? `内置适配 · ${active.game_version}` : '尚未获取游戏适配';
    const selected = get('adaptation-select').value;
    const choices = value.items.map(item => {
      const node = document.createElement('option');
      node.value = item.id;
      node.textContent = `${item.game_version} / build ${item.game_build} · ${item.id}${item.recommended ? ' · 推荐' : ''}${item.reason ? ' · ' + item.reason : ''}`;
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
    get('adaptation-previous').disabled = busy || !value.previous;
    get('adaptation-builtin').hidden = value.builtin_available === false;
    get('adaptation-builtin').disabled = busy || !active.id || value.builtin_available === false;
    get('adaptation-note').textContent = value.error || (busy ? '正在获取并核验适配数据…' : value.notice?.message || value.message);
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
    if (action !== 'check' && ((typeof hasPendingDrafts === 'function' && hasPendingDrafts()) || window.AssistantSettingsUI?.isDirty())) {
      get('adaptation-note').textContent = '请先保存装备规则、托管和助手设置，再切换适配。'; return;
    }
    if (action !== 'check' && await confirmAction('切换游戏适配？', '将断开当前助手与游戏的连接，并重载接口与容器适配。装备、道具等资料和玩家配置保持不变。切换后请重新连接核验。', '确认切换') !== true) return;
    request = true; if (state) paint(state);
    try {
      const body = {action}; if (action === 'switch') body.id = get('adaptation-select').value;
      const value = await api('adaptations', body);
      switched = action !== 'check'; request = false; paint(value);
      clearTimeout(timer); timer = setTimeout(read, 300);
    } catch (e) { request = false; if (state) paint(state); get('adaptation-note').textContent = e.message; }
  }
  get('adaptation-select').addEventListener('change', () => { get('adaptation-switch').disabled = !get('adaptation-select').value || request; });
  for (const [id, action] of [['check', 'check'], ['switch', 'switch'], ['previous', 'previous'], ['builtin', 'builtin']]) get('adaptation-' + id).addEventListener('click', () => run(action));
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
