/* Mini App M1 — клиент на чистом JS. Токен живёт только в памяти вкладки. */
(() => {
  'use strict';

  const API = '/api/miniapp/v1';
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const state = {
    token: null, demo: false, prefs: null, me: null,
    draft: null, dirty: false, plan: null, idem: null,
    opId: null, timer: null, polling: false, setup: null, setupBusy: false,
  };

  const CODES = {
    AUTH_INVALID: 'Вход не подтверждён. Откройте приложение из чата с ботом.',
    AUTH_EXPIRED: 'Данные входа устарели — закройте и откройте приложение заново.',
    AUTH_REPLAY: 'Этот вход уже использован — закройте и откройте приложение заново.',
    FORBIDDEN: 'Аккаунт не подключён к Агентне. Напишите администратору.',
    NOT_FOUND: 'Запрос не найден, обновите предпросмотр.',
    VERSION_CONFLICT: 'Настройки успели измениться — обновили, проверьте ещё раз.',
    IDEMPOTENCY_CONFLICT: 'Повтор с другими данными. Обновите предпросмотр.',
    PLAN_EXPIRED: 'Предпросмотр устарел (5 минут). Сделайте новый.',
    INVALID_INPUT: 'Проверьте поля формы.',
    BUDGET_EXHAUSTED: 'Бюджет агента исчерпан. Напишите администратору.',
    BUDGET_UNAVAILABLE: 'Учёт бюджета недоступен, попробуйте позже.',
    RATE_LIMITED: 'Слишком много запросов, подождите минуту.',
    ACTION_NOT_AVAILABLE: 'Действие недоступно для вашего аккаунта.',
    SERVICE_UNAVAILABLE: 'Сервис временно недоступен.',
    INTERNAL_ERROR: 'Внутренняя ошибка сервиса, попробуйте позже.',
    NETWORK: 'Нет связи с сервисом.',
  };
  const EXEC_TEXT = { accepted: 'принят', running: 'выполняется', succeeded: 'готов', failed: 'ошибка' };
  const DELIVERY_TEXT = {
    not_started: 'не начиналась', pending: 'в очереди', sent: 'доставлено',
    failed: 'не доставлено', unknown: 'результат неизвестен — проверьте чат',
  };
  const BUDGET_TEXT = {
    not_reserved: 'не расходовался', reserved: 'зарезервирован', settled: 'учтён',
    released: 'бронь снята', unknown: 'неизвестно',
  };

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  };

  function errorText(err) {
    if (err && err.code && CODES[err.code]) return CODES[err.code];
    return (err && err.message) || 'Что-то пошло не так';
  }

  async function call(method, path, body, headers) {
    const opts = { method, headers: Object.assign({}, headers || {}) };
    if (state.token) opts.headers.Authorization = 'Bearer ' + state.token;
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    let resp;
    try {
      resp = await fetch(API + path, opts);
    } catch (e) {
      return { ok: false, status: 0, data: { code: 'NETWORK', message: 'Нет связи с сервисом' } };
    }
    let data = {};
    try { data = await resp.json(); } catch (e) { data = {}; }
    return { ok: resp.ok, status: resp.status, data };
  }

  function showError(text) {
    $('screen-loading').hidden = true;
    $('screen-app').hidden = true;
    $('screen-error').hidden = false;
    $('error-text').textContent = text;
  }

  function message(id, text, isError) {
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    node.hidden = !text;
    node.classList.toggle('mp-msg--error', !!isError);
  }

  function newIdemKey() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, '');
    const bytes = new Uint8Array(16);
    if (window.crypto) crypto.getRandomValues(bytes);
    return Array.from(bytes).map((b) => b.toString(16).padStart(2, '0')).join('');
  }

  function botHint() {
    return new URLSearchParams(location.search).get('bot') || 'agentnya_main';
  }

  // --- выбор стиля --------------------------------------------------------

  function renderStyles() {
    const box = $('styles');
    box.textContent = '';
    const draft = state.draft || {};
    const cat = state.setup && state.setup.catalogue;
    if (!cat) return;
    const groups = [
      ['style', 'Стиль общения', cat.styles],
      ['detail', 'Подробность ответов', cat.details],
      ['emoji', 'Количество эмодзи', cat.emoji],
    ];
    groups.forEach(([kind, title, entries]) => {
      box.appendChild(el('h3', 'mp-label', title));
      const group = el('div', 'mp-styles');
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', title);
      entries.forEach(({id, label, description, example}) => {
        const current = kind === 'style' && draft.style === 'friendly' ? 'conversational' : draft[kind];
        const active = current === id;
        const card = el('button', 'mp-style');
        card.type = 'button';
        card.setAttribute('aria-pressed', String(active));
        card.appendChild(el('span', 'mp-style__dot'));
        const body = el('span', 'mp-style__body');
        body.appendChild(el('span', 'mp-style__name', label));
        if (description) body.appendChild(el('span', 'mp-style__desc', description));
        if (example) body.appendChild(el('span', 'mp-style__example', example));
        card.appendChild(body);
        card.addEventListener('click', () => selectStyle(id, kind));
        group.appendChild(card);
      });
      box.appendChild(group);
    });
    if (draft.style === 'listener') box.appendChild(el('p', 'mp-muted',
      'Сохранён прежний стиль. Выберите новый только если хотите изменить его.'));
  }

  function selectStyle(id, kind) {
    if (!state.draft) return;
    state.draft[kind] = id;
    renderStyles();
    renderPrefsNote();
    markDirty();
  }

  const SETUP_LABELS = {
    save_name: 'Сохранить имя', save_needs: 'Сохранить предпочтения',
    style_done: 'Продолжить', request_google: 'Хочу подключить Google',
    request_todoist: 'Хочу подключить Todoist', google_tasks: 'Предпочитаю Google Задачи',
    finish: 'Завершить знакомство', skip: 'Позже / пропустить',
  };

  function renderSetup() {
    const setup = state.setup;
    if (!setup) return;
    $('setup-card').hidden = false;
    $('setup-message').textContent = setup.message;
    const box = $('setup-actions');
    box.textContent = '';
    const isText = ['name', 'needs'].includes(setup.step);
    let input = null;
    if (isText) {
      input = el('input', 'mp-input');
      input.type = 'text';
      input.maxLength = setup.step === 'name' ? 80 : 400;
      input.placeholder = setup.step === 'name' ? 'Как к тебе обращаться?' : 'Чем тебе помочь?';
      input.setAttribute('aria-label', input.placeholder);
      box.appendChild(input);
    }
    if (setup.step === 'style') box.appendChild(el('p', 'mp-muted',
      'Выбери настройки в карточке ниже и сохрани их или пропусти этот шаг.'));
    if (['google','todoist','ready'].includes(setup.step)) {
      box.appendChild(el('p','mp-muted', 'Авторизация пока недоступна в этой версии. '
        + 'Выбор сервиса сохраняет пожелание, но не подключает аккаунт.'));
    }
    setup.actions.forEach(action => {
      const btn = el('button', 'btn btn-ghost', SETUP_LABELS[action] || action);
      btn.type = 'button';
      btn.disabled = state.setupBusy;
      btn.addEventListener('click', async () => {
        if (state.setupBusy) return;
        if (action === 'style_done' && state.dirty) {
          message('setup-error', 'Сначала сохрани настройки общения или пропусти шаг.', true);
          return;
        }
        const payload = {expected_version: setup.version, action};
        if (action === 'save_name' || action === 'save_needs') payload.value = input.value;
        state.setupBusy = true;
        box.querySelectorAll('button').forEach(b => b.disabled = true);
        try {
          const res = await call('POST', '/setup', payload);
          if (!res.ok) {
            message('setup-error', errorText(res.data), true);
            if (res.status === 409) {
              const fresh = await call('GET', '/setup');
              if (fresh.ok) state.setup = fresh.data;
            }
            return;
          }
          state.setup = res.data;
          message('setup-error', '');
        } finally {
          state.setupBusy = false;
          renderSetup();
        }
      });
      box.appendChild(btn);
    });
    if (setup.step === 'ready') {
      box.appendChild(el('p','mp-muted', 'Предпочтение Google: ' +
        (setup.google_choice === 'requested' ? 'подключить позже' : 'пропущено') +
        '; задачи: ' + ({todoist:'Todoist',google_tasks:'Google Задачи',none:'не выбран'}[setup.task_service] || 'не выбран')));
    }
  }

  function renderPrefsNote() {
    const prefs = state.prefs;
    const draft = state.draft;
    if (!prefs || !draft) return;
    const details = { auto: 'детализация авто', brief: 'кратко', detailed: 'подробно' };
    const status = prefs.application_status === 'applied'
      ? 'применено агентом' : 'применение агентом не подтверждено';
    $('prefs-note').textContent =
      `Версия ${prefs.version} · ${details[draft.detail] || draft.detail} · ${status}`;
  }

  function markDirty() {
    const saved = state.prefs || {};
    const draft = state.draft || {};
    state.dirty = draft.style !== saved.style
      || draft.detail !== saved.detail
      || draft.emoji !== saved.emoji
      || (draft.custom || '') !== (saved.custom_style || '');
    $('dirty-note').hidden = !state.dirty;
    $('btn-preview').disabled = state.dirty || !state.prefs;
  }

  function applyPrefs(prefs) {
    state.prefs = prefs;
    state.draft = { style: prefs.style, detail: prefs.detail, emoji: prefs.emoji || 'high', custom: prefs.custom_style || '' };
    $('custom-style').value = state.draft.custom;
    renderStyles();
    renderPrefsNote();
    markDirty();
  }

  // --- запуск -------------------------------------------------------------

  async function boot() {
    // /health живёт вне API-префикса: это служебная проба, а не ресурс кабинета.
    const health = await fetch('/health', { cache: 'no-store' })
      .then((r) => r.json()).catch(() => null);
    state.health = health || null;
    state.demo = !health || health.mode === 'demo';
    $('demo-note').hidden = !state.demo;
    if (health && health.mode === 'live' && health.ready !== true) {
      const failed = Object.entries(health.checks || {})
        .filter(([, ok]) => !ok).map(([name]) => name).join(', ');
      $('demo-note').hidden = false;
      $('demo-note').textContent = `Ограниченный режим: не готовы ${failed || 'зависимости'}. `
        + 'Платный запуск недоступен.';
    }

    const initData = tg && tg.initData ? tg.initData : '';

    if (!initData) {
      showError('Откройте приложение из Telegram — вход проверяется по данным бота.');
      return;
    }
    const session = await call('POST', '/session',
      { init_data: initData, bot_hint: botHint() });
    if (!session.ok) {
      showError(errorText(session.data));
      return;
    }
    state.token = session.data.access_token;

    const me = await call('GET', '/me');
    if (!me.ok) {
      showError(errorText(me.data));
      return;
    }
    state.me = me.data;
    $('agent-name').textContent = me.data.agent_name;
    const status = me.data.service_status;
    $('status-text').textContent = status === 'available' ? 'готов'
      : status === 'degraded' ? 'ограниченный режим' : 'недоступен';
    $('status-pill').classList.toggle('pill--warn', status !== 'available');

    const prefs = await call('GET', '/preferences');
    if (!prefs.ok) {
      showError(errorText(prefs.data));
      return;
    }
    const setup = await call('GET', '/setup');
    if (!setup.ok) { showError(errorText(setup.data)); return; }
    state.setup = setup.data;
    applyPrefs(prefs.data);
    renderSetup();

    const user = tg && tg.initDataUnsafe && tg.initDataUnsafe.user;
    $('user-line').textContent = user && user.first_name
      ? `${user.first_name} · агент ${me.data.agent_name}`
      : `Агент ${me.data.agent_name}`;
    if (!(me.data.capabilities && me.data.capabilities.style_test)) {
      $('btn-preview').disabled = true;
      message('preview-msg', 'Тестовый запрос недоступен для вашего аккаунта.', true);
    }

    $('screen-loading').hidden = true;
    $('screen-error').hidden = true;
    $('screen-app').hidden = false;
    await restoreOperation();
  }

  // --- восстановление операции (R10) --------------------------------------

  const OP_KEY = 'agentnya.operation';

  function rememberOperation(operationId) {
    try {
      if (operationId) localStorage.setItem(OP_KEY, operationId);
      else localStorage.removeItem(OP_KEY);
    } catch (err) { /* приватный режим — просто не запоминаем */ }
  }

  async function restoreOperation() {
    let operationId = null;
    try { operationId = localStorage.getItem(OP_KEY); } catch (err) { operationId = null; }
    if (!operationId) return;
    const res = await call('GET', '/actions/' + encodeURIComponent(operationId));
    if (!res.ok) { rememberOperation(null); return; }
    // Уже подтверждённую операцию не запускаем заново — только показываем.
    state.opId = operationId;
    $('card-operation').hidden = false;
    renderOperation(res.data);
    if (isTerminal(res.data)) return;
    startPolling();
  }

  // --- действия -----------------------------------------------------------

  async function save() {
    if (!state.prefs || !state.draft) return;
    const draft = state.draft;
    let payload;
    const unchanged = draft.style === state.prefs.style
      && draft.detail === state.prefs.detail
      && draft.emoji === state.prefs.emoji
      && (draft.custom || '') === (state.prefs.custom_style || '');
    if (unchanged) {
      message('save-msg', 'Изменений нет.');
      return;
    }
    payload = { expected_version: state.prefs.version };
    if (draft.style !== state.prefs.style) payload.style = draft.style;
    if (draft.detail !== state.prefs.detail) payload.detail = draft.detail;
    if (draft.emoji !== state.prefs.emoji) payload.emoji = draft.emoji;
    if ((draft.custom || '') !== (state.prefs.custom_style || '')) payload.custom_style = draft.custom || '';
    const res = await call('PATCH', '/preferences', payload);
    if (!res.ok) {
      message('save-msg', errorText(res.data), true);
      if (res.status === 409) await refreshPrefs();
      return;
    }
    applyPrefs(res.data);
    message('save-msg', state.demo
      ? 'Сохранено. В демо применение агентом не подтверждается.'
      : 'Сохранено. Применение подтвердит агент при следующем ответе.');
  }

  async function resetStyle() {
    if (!state.prefs) return;
    const confirmed = await new Promise(resolve => {
      const prompt = 'Сбросить настройки: Собеседник, Авто, среднее количество эмодзи?';
      if (tg && typeof tg.showConfirm === 'function') tg.showConfirm(prompt, resolve);
      else resolve(window.confirm(prompt));
    });
    if (!confirmed) return;
    const res = await call('PATCH', '/preferences',
      { expected_version: state.prefs.version, reset_style: true });
    if (!res.ok) {
      message('save-msg', errorText(res.data), true);
      if (res.status === 409) await refreshPrefs();
      return;
    }
    applyPrefs(res.data);
    message('save-msg', 'Стиль сброшен: «Дружелюбный», детализация авто, пожелания очищены.');
  }

  async function refreshPrefs() {
    const prefs = await call('GET', '/preferences');
    if (prefs.ok) applyPrefs(prefs.data);
  }

  // --- предпросмотр -------------------------------------------------------

  async function preview() {
    if (!state.prefs || state.dirty) {
      message('preview-msg', 'Сначала сохраните выбранный стиль.', true);
      return;
    }
    message('preview-msg', '');
    const res = await call('POST', '/actions/preview',
      { action_id: 'style_test', expected_preferences_version: state.prefs.version });
    if (!res.ok) {
      message('preview-msg', errorText(res.data), true);
      if (res.status === 409) await refreshPrefs();
      return;
    }
    state.plan = res.data;
    state.idem = newIdemKey();          // ключ привязан к конкретному плану
    $('prompt').textContent = res.data.prompt;
    fillList('requirements', res.data.requirements);
    fillList('consequences', res.data.consequences);
    message('sheet-msg', '');
    $('btn-confirm').disabled = false;
    $('sheet').hidden = false;
  }

  function fillList(id, items) {
    const box = $(id);
    box.textContent = '';
    (items || []).forEach((item) => box.appendChild(el('li', '', item)));
  }

  function closeSheet() {
    $('sheet').hidden = true;
  }

  async function confirmPlan() {
    if (!state.plan || !state.idem) return;
    $('btn-confirm').disabled = true;
    message('sheet-msg', 'Отправляем подтверждение…');
    const res = await call('POST', '/actions/execute',
      { plan_id: state.plan.plan_id, confirmed: true }, { 'Idempotency-Key': state.idem });
    if (!res.ok) {
      $('btn-confirm').disabled = false;
      message('sheet-msg', errorText(res.data), true);
      return;
    }
    closeSheet();
    state.opId = res.data.operation_id;
    rememberOperation(state.opId);
    $('card-operation').hidden = false;
    renderOperation(res.data);
    startPolling();
  }

  // --- операция -----------------------------------------------------------

  function renderOperation(op) {
    let line = `Выполнение: ${EXEC_TEXT[op.execution_status] || op.execution_status}`;
    let delivery = DELIVERY_TEXT[op.delivery_status] || op.delivery_status;
    if (op.delivery_status === 'not_started' && state.demo) delivery = 'не отправлялось (демо)';
    line += ` · доставка: ${delivery}`;
    const budget = BUDGET_TEXT[op.budget_status] || op.budget_status;
    line += ` · бюджет: ${budget}`;
    if (op.budget_status === 'unknown') {
      line += ' — расход не подтверждён, нужна сверка';
    }
    if (op.error_code === 'EXECUTION_UNKNOWN') {
      line = 'Выполнение: исход неизвестен — автоматически повторять нельзя';
    } else if (op.error_code) {
      line += ` · код ${op.error_code}`;
    }
    $('op-state').textContent = line;

    const steps = $('op-steps');
    steps.textContent = '';
    steps.appendChild(el('li', '', 'Запрос принят'));
    if (op.execution_status === 'running') steps.appendChild(el('li', '', 'Агент выполняет запрос'));
    if (op.execution_status === 'succeeded') steps.appendChild(el('li', '', 'Ответ получен'));
    if (op.execution_status === 'failed') steps.appendChild(el('li', '', 'Выполнение остановлено'));
    if (op.delivery_status === 'sent') steps.appendChild(el('li', '', 'Ответ доставлен в Telegram'));
    if (op.delivery_status === 'failed') steps.appendChild(el('li', '', 'Доставка не удалась'));
    if (op.delivery_status === 'unknown') steps.appendChild(el('li', '', 'Доставка: результат неизвестен'));
    if (op.delivery_status === 'not_started') {
      steps.appendChild(el('li', '', state.demo
        ? 'Демо: сообщение не отправлялось' : 'Доставка не начиналась'));
    }
    if (op.budget_status === 'not_reserved') steps.appendChild(el('li', '', 'Бюджет не расходовался'));
    if (op.budget_status === 'settled') steps.appendChild(el('li', '', 'Расход учтён'));
    if (op.budget_status === 'unknown') {
      steps.appendChild(el('li', '', 'Бюджет: результат неизвестен, будет сверен'));
    }
  }

  function isTerminal(op) {
    return op.execution_status === 'failed' ||
      (op.execution_status === 'succeeded' && op.delivery_status !== 'pending');
  }

  function startPolling() {
    if (state.polling) return;
    state.polling = true;
    const deadline = Date.now() + 60000;
    const tick = async () => {
      clearTimeout(state.timer);
      if (!state.opId) { state.polling = false; return; }
      const res = await call('GET', '/actions/' + encodeURIComponent(state.opId));
      if (res.ok) {
        renderOperation(res.data);
        if (isTerminal(res.data)) {
          state.polling = false;
          rememberOperation(null);
          await refreshPrefs();
          return;
        }
      } else if (res.status === 401) {
        state.polling = false;
        showError(errorText(res.data));
        return;
      }
      if (Date.now() > deadline) {
        state.polling = false;
        $('op-state').textContent += ' · проверка остановлена, откройте позже';
        return;
      }
      state.timer = setTimeout(tick, 1200);
    };
    tick();
  }

  // --- события ------------------------------------------------------------

  function wire() {
    $('btn-save').addEventListener('click', save);
    $('btn-reset').addEventListener('click', resetStyle);
    $('btn-preview').addEventListener('click', preview);
    $('btn-cancel').addEventListener('click', closeSheet);
    $('btn-confirm').addEventListener('click', confirmPlan);
    $('btn-reload').addEventListener('click', () => {
      if (tg && tg.close) { tg.close(); } else { location.reload(); }
    });
    $('sheet').addEventListener('click', (ev) => { if (ev.target === $('sheet')) closeSheet(); });
    $('custom-style').addEventListener('input', () => {
      if (!state.draft) return;
      state.draft.custom = $('custom-style').value;
      markDirty();
    });
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && !$('sheet').hidden) closeSheet();
    });
  }

  function init() {
    wire();
    if (tg) {
      if (tg.ready) tg.ready();
      if (tg.expand) tg.expand();
      if (tg.setHeaderColor) tg.setHeaderColor('#ffffff');
    }
    boot();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
