/* Mini App M1 — клиент на чистом JS. Токен живёт только в памяти вкладки. */
(() => {
  'use strict';

  const API = '/api/miniapp/v1';
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const state = { token: null, prefs: null, me: null, draft: null, plan: null, opId: null, timer: null };

  const STYLES = [
    ['friendly', 'Дружелюбный', 'Тёплый тон, простые слова, без канцелярита'],
    ['business', 'Деловой', 'Коротко, по делу, с выводами и сроками'],
    ['mentor', 'Наставник', 'Объясняет шаг за шагом, подсказывает как сделать'],
    ['expert', 'Эксперт', 'Термины и цифры, ссылки на нормативы'],
    ['listener', 'Слушатель', 'Сначала уточняющие вопросы, потом ответ'],
  ];
  const DETAILS = [['auto', 'Авто'], ['brief', 'Кратко'], ['detailed', 'Подробно']];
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
    BUDGET_EXHAUSTED: 'Бюджет демонстрации исчерпан. Напишите администратору.',
    BUDGET_UNAVAILABLE: 'Учёт бюджета недоступен, попробуйте позже.',
    RATE_LIMITED: 'Слишком много запросов, подождите минуту.',
    ACTION_NOT_AVAILABLE: 'Действие недоступно для вашего аккаунта.',
    SERVICE_UNAVAILABLE: 'Сервис временно недоступен.',
  };

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function textError(err) {
    if (err && err.code && CODES[err.code]) return CODES[err.code];
    return (err && err.message) || 'Что-то пошло не так';
  }

  async function api(path, opts) {
    const o = opts || {};
    const headers = { 'Content-Type': 'application/json' };
    if (state.token) headers.Authorization = 'Bearer ' + state.token;
    if (o.idem) headers['Idempotency-Key'] = o.idem;
    const res = await fetch(API + path, {
      method: o.method || 'GET',
      headers,
      body: o.body ? JSON.stringify(o.body) : undefined,
      cache: 'no-store',
    });
    let data = {};
    try { data = await res.json(); } catch (e) { data = { code: 'INTERNAL_ERROR', message: 'Сервер не ответил' }; }
    if (!res.ok) {
      const err = new Error(data.message || 'Ошибка');
      err.code = data.code;
      err.status = res.status;
      err.retryable = data.retryable;
      throw err;
    }
    return data;
  }

  function showError(err) {
    $('screen-loading').hidden = true;
    $('screen-app').hidden = true;
    $('screen-error').hidden = false;
    $('error-text').textContent = textError(err);
  }

  function botHint() {
    const fromUrl = new URLSearchParams(location.search).get('bot');
    return fromUrl || 'agentnya_main';
  }

  function userName() {
    const u = tg && tg.initDataUnsafe && tg.initDataUnsafe.user;
    if (!u) return '';
    return [u.first_name, u.last_name].filter(Boolean).join(' ').slice(0, 80);
  }

  function showMsg(node, text, isError) {
    node.hidden = false;
    node.textContent = text;
    node.className = 'mp-msg' + (isError ? ' mp-msg--err' : '');
  }

  // --- отрисовка ---

  function renderStyles() {
    $('styles').innerHTML = STYLES.map(([id, name, desc]) =>
      `<div class="mp-style" role="radio" tabindex="0" data-style="${id}" ` +
      `aria-checked="${state.draft.style === id}">` +
      `<span class="mp-style__dot"></span><span><span class="mp-style__name">${esc(name)}</span>` +
      `<span class="mp-style__desc">${esc(desc)}</span></span></div>`).join('');
    $('styles').querySelectorAll('[data-style]').forEach((node) => {
      const pick = () => { state.draft.style = node.dataset.style; renderStyles(); };
      node.addEventListener('click', pick);
      node.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(); } });
    });
  }

  function renderDetails() {
    $('details').innerHTML = DETAILS.map(([id, label]) =>
      `<button type="button" data-detail="${id}" aria-pressed="${state.draft.detail === id}">${esc(label)}</button>`).join('');
    $('details').querySelectorAll('[data-detail]').forEach((btn) => {
      btn.addEventListener('click', () => { state.draft.detail = btn.dataset.detail; renderDetails(); });
    });
  }

  function renderPrefs() {
    state.draft = {
      style: state.prefs.style,
      detail: state.prefs.detail,
      custom_style: state.prefs.custom_style || '',
    };
    renderStyles();
    renderDetails();
    $('custom-style').value = state.draft.custom_style;
    $('prefs-note').textContent = `Версия настроек: ${state.prefs.version} · ${state.prefs.application_status === 'applied' ? 'применено' : state.prefs.application_status}`;
  }

  function renderMe() {
    $('agent-name').textContent = state.me.agent_name;
    const status = state.me.service_status;
    $('status-text').textContent = status === 'available' ? 'готов' : (status === 'degraded' ? 'ограничен' : 'недоступен');
    $('status-pill').style.opacity = status === 'available' ? '1' : '.7';
    const name = userName();
    $('user-line').textContent = name ? `${name} · агент ${state.me.agent_name}` : `агент ${state.me.agent_name}`;
    const canTest = state.me.capabilities && state.me.capabilities.style_test;
    $('btn-preview').disabled = !canTest;
  }

  // --- действия ---

  async function load() {
    const [me, prefs] = await Promise.all([api('/me'), api('/preferences')]);
    state.me = me;
    state.prefs = prefs;
    renderMe();
    renderPrefs();
    $('screen-loading').hidden = true;
    $('screen-error').hidden = true;
    $('screen-app').hidden = false;
  }

  async function save() {
    const btn = $('btn-save');
    btn.disabled = true;
    try {
      const payload = {
        expected_version: state.prefs.version,
        style: state.draft.style,
        detail: state.draft.detail,
        custom_style: state.draft.custom_style.trim(),
      };
      state.prefs = await api('/preferences', { method: 'PATCH', body: payload });
      renderPrefs();
      showMsg($('save-msg'), 'Стиль сохранён — применится к следующему ответу.', false);
    } catch (err) {
      if (err.code === 'VERSION_CONFLICT') {
        state.prefs = await api('/preferences');
        renderPrefs();
      }
      showMsg($('save-msg'), textError(err), true);
    } finally {
      btn.disabled = false;
    }
  }

  async function preview() {
    const btn = $('btn-preview');
    btn.disabled = true;
    try {
      const plan = await api('/actions/preview', {
        method: 'POST',
        body: { action_id: 'style_test', expected_preferences_version: state.prefs.version },
      });
      state.plan = plan;
      $('preview-prompt').textContent = plan.prompt;
      $('preview-requirements').innerHTML = plan.requirements.map((t) => `<li>${esc(t)}</li>`).join('');
      $('preview-consequences').innerHTML = plan.consequences.map((t) => `<li>${esc(t)}</li>`).join('');
      $('preview-msg').hidden = true;
      $('btn-confirm').disabled = false;
      $('sheet').hidden = false;
    } catch (err) {
      if (err.code === 'VERSION_CONFLICT') {
        state.prefs = await api('/preferences');
        renderPrefs();
      }
      showMsg($('save-msg'), textError(err), true);
    } finally {
      btn.disabled = false;
    }
  }

  function closeSheet() {
    $('sheet').hidden = true;
  }

  function newKey() {
    const bytes = new Uint8Array(16);
    (window.crypto || window.msCrypto).getRandomValues(bytes);
    return Array.from(bytes).map((b) => b.toString(16).padStart(2, '0')).join('');
  }

  async function confirm() {
    const btn = $('btn-confirm');
    btn.disabled = true;
    try {
      const op = await api('/actions/execute', {
        method: 'POST',
        body: { plan_id: state.plan.plan_id, confirmed: true },
        idem: state.idem || (state.idem = newKey()),
      });
      closeSheet();
      state.opId = op.operation_id;
      $('card-operation').hidden = false;
      $('btn-again').hidden = true;
      renderOperation(op);
      poll();
    } catch (err) {
      showMsg($('preview-msg'), textError(err), true);
      btn.disabled = false;
    }
  }

  const EXEC_RU = { accepted: 'принят', running: 'выполняется', succeeded: 'готов', failed: 'ошибка' };
  const DELIVERY_RU = { not_started: 'не начата', pending: 'отправляется', sent: 'доставлен', failed: 'не доставлен', unknown: 'статус неизвестен' };

  function renderOperation(op) {
    $('op-state').textContent = `Выполнение: ${EXEC_RU[op.execution_status] || op.execution_status} · доставка: ${DELIVERY_RU[op.delivery_status] || op.delivery_status}`;
    const steps = [
      ['Запрос принят', op.execution_status !== 'accepted'],
      ['Агент выполнил запрос', op.execution_status === 'succeeded'],
      ['Ответ доставлен в Telegram', op.delivery_status === 'sent'],
    ];
    $('op-steps').innerHTML = steps.map(([label, done]) =>
      `<li data-done="${done ? 1 : 0}">${esc(label)}</li>`).join('');
    if (op.error_code) {
      $('op-steps').innerHTML += `<li data-done="0">Код ошибки: ${esc(op.error_code)}</li>`;
    }
    const terminal = op.execution_status === 'succeeded' && ['sent', 'failed', 'unknown'].includes(op.delivery_status);
    if (terminal || op.execution_status === 'failed') {
      $('btn-again').hidden = false;
    }
  }

  async function poll() {
    clearTimeout(state.timer);
    if (!state.opId) return;
    try {
      const op = await api('/actions/' + encodeURIComponent(state.opId));
      renderOperation(op);
      const terminal = op.execution_status === 'failed' ||
        (op.execution_status === 'succeeded' && ['sent', 'failed', 'unknown'].includes(op.delivery_status));
      if (!terminal) state.timer = setTimeout(poll, 1200);
    } catch (err) {
      showMsg($('save-msg'), textError(err), true);
    }
  }

  // --- запуск ---

  async function boot() {
    $('btn-reload').addEventListener('click', () => { if (tg && tg.close) { tg.close(); } else { location.reload(); } });
    $('btn-save').addEventListener('click', save);
    $('btn-preview').addEventListener('click', preview);
    $('btn-confirm').addEventListener('click', confirm);
    $('btn-cancel').addEventListener('click', closeSheet);
    $('btn-again').addEventListener('click', () => {
      state.opId = null;
      state.idem = null;
      $('card-operation').hidden = true;
      preview();
    });
    $('custom-style').addEventListener('input', (ev) => { state.draft.custom_style = ev.target.value; });
    $('sheet').addEventListener('click', (ev) => { if (ev.target === $('sheet')) closeSheet(); });

    const initData = tg ? tg.initData : '';
    if (!initData) {
      showError({ message: 'Откройте приложение из Telegram — вход проверяется по данным бота.' });
      return;
    }
    try {
      tg.ready();
      tg.expand();
      if (tg.setHeaderColor) tg.setHeaderColor('#FFFFFF');
      const session = await api('/session', {
        method: 'POST',
        body: { init_data: initData, bot_hint: botHint() },
      });
      state.token = session.access_token;
      await load();
    } catch (err) {
      showError(err);
    }
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
