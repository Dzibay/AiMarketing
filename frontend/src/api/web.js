import { clearSession, getSession } from '../composables/useSession'

export class ApiError extends Error {
  constructor(code, status, message = '') {
    super(message || code)
    this.code = typeof code === 'string' ? code : 'error'
    this.status = status
    this.messageDetail = message || ''
  }
}

/** Событие окна: доступ закрыт (подписка, почта) или нужен тариф выше (лимит, функция, проекты). */
export const ACCESS_EVENT = 'aim:access'
// Чат переименовали, закрепили, убрали в архив или удалили — боковое меню перечитывает список.
export const CHATS_EVENT = 'aim:chats'
const ACCESS_CODES = new Set([
  'subscription-expired',
  'email-unverified',
  'units-exhausted',
  'feature-locked',
  'projects-limit',
])

function notifyAccess(err) {
  if (!ACCESS_CODES.has(err.code) || typeof window === 'undefined') return
  window.dispatchEvent(new CustomEvent(ACCESS_EVENT, { detail: { code: err.code, message: err.messageDetail } }))
}

/** options.token — свой токен вместо сессии кабинета (админка): её 401 сессию кабинета не сбрасывает. */
export async function request(path, { token, ...options } = {}) {
  const headers = { ...(options.headers || {}) }
  if (!headers['Content-Type'] && options.body) headers['Content-Type'] = 'application/json'
  const ownSession = token === undefined
  const session = ownSession ? getSession() : token
  if (session && headers.Authorization !== '') headers.Authorization = `Bearer ${session}`
  if (headers.Authorization === '') delete headers.Authorization
  const response = await fetch(path, { cache: 'no-store', ...options, headers })
  const body = await response.json().catch(() => ({}))
  if (response.status === 401 && ownSession && session && headers.Authorization && !path.endsWith('/login')) {
    clearSession()
  }
  if (!response.ok) {
    const detail = body.detail
    const err =
      detail && typeof detail === 'object'
        ? new ApiError(detail.code || 'error', response.status, detail.message || '')
        : new ApiError(detail || 'error', response.status)
    if (ownSession) notifyAccess(err)
    throw err
  }
  // Действие оставило одну запись журнала с откатом — кабинет предложит «Отменить» (useUndo.undoAction).
  const undoLog = Number(response.headers.get('X-Undo-Log'))
  if (undoLog && body && typeof body === 'object' && !Array.isArray(body)) body.undo_log_id = undoLog
  return body
}

const JOB_POLL_MS = 1500
const JOB_TIMEOUT_MS = 20 * 60 * 1000
const JOB_ACTIVE = new Set(['queued', 'running'])

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/** Ждёт фоновую задачу: возвращает job.result или бросает ApiError с её кодом ошибки. */
export async function waitJob(job, onProgress) {
  const started = Date.now()
  let current = job
  while (JOB_ACTIVE.has(current.status)) {
    if (onProgress) onProgress(current)
    if (Date.now() - started > JOB_TIMEOUT_MS) throw new ApiError('job-timeout', 0)
    await sleep(JOB_POLL_MS)
    current = await request(`/api/web/jobs/${current.id}`)
  }
  if (current.status === 'error') {
    const code = current.error_code || 'error'
    // Текст внутренних исключений пользователю не показываем.
    const err = new ApiError(code, 400, code === 'internal' ? '' : current.error || '')
    notifyAccess(err)
    throw err
  }
  return current.result || {}
}

async function runJob(path, body, onProgress) {
  const options = { method: 'POST' }
  if (body !== undefined) options.body = JSON.stringify(body)
  const { job } = await request(path, options)
  return waitJob(job, onProgress)
}

/** ?a=1&b=2 из объекта; пустые значения пропускаются. */
function query(params = {}) {
  const q = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '' || value === false) continue
    q.set(key, value === true ? 'true' : String(value))
  }
  const qs = q.toString()
  return qs ? `?${qs}` : ''
}

const post = (path, body) =>
  request(path, { method: 'POST', ...(body === undefined ? {} : { body: JSON.stringify(body) }) })
const patch = (path, body) => request(path, { method: 'PATCH', body: JSON.stringify(body) })
const put = (path, body) => request(path, { method: 'PUT', body: JSON.stringify(body) })
const del = (path) => request(path, { method: 'DELETE' })

const WS = (id) => `/api/web/workspaces/${id}`

/** Проекты: проект = счётчик Метрики + кампании из любых кабинетов Директа. */
export const wsApi = {
  list: (archived = false) => request(`/api/web/workspaces${query({ archived })}`),
  refresh: () => post('/api/web/workspaces/refresh'),
  /** Счётчики для выбора проектов по тарифу: { items: [{ counter_id, name, site, login, state, workspace_id, note }], hidden: [{ counter_id, name, site, had_project, hidden_at, workspace_id }], projects_limit, projects_used }. */
  counters: () => request('/api/web/workspaces/counters'),
  /** Сделать счётчик проектом (или вернуть его архивный проект) → проект. */
  fromCounter: (counterId) => post('/api/web/workspaces/from-counter', { counter_id: counterId }),
  /** Удалить сайт из Толка: проект в архив; purge — вместе с проектом и статистикой Метрики. */
  hideSite: (counterId, purge = false) => post(`/api/web/workspaces/sites/${counterId}/hide`, { purge }),
  /** Вернуть удалённый сайт → { counter_id, workspace, note }. */
  restoreSite: (counterId) => post(`/api/web/workspaces/sites/${counterId}/restore`),
  get: (id) => request(WS(id)),
  load: (id) => request(`${WS(id)}/load`),
  update: (id, payload) => patch(WS(id), payload),
  summary: (id) => request(`${WS(id)}/summary`),
  /** Строка «как дела» и три числа проекта за 7 или 30 дней. */
  headline: (id, period = 7) => request(`${WS(id)}/headline${query({ period })}`),
  analytics: (id, params = {}) => request(`${WS(id)}/analytics${query(params)}`),
  syncStats: (id, days, onProgress) => runJob(`${WS(id)}/analytics/sync`, { days }, onProgress),
  accounts: (id) => request(`${WS(id)}/accounts`),
  accountCandidates: (id) => request(`${WS(id)}/accounts/candidates`),
  addAccount: (id, accountId, campaigns = 'matching') =>
    post(`${WS(id)}/accounts`, { account_id: accountId, campaigns }),
  removeAccount: (id, accountId) => del(`${WS(id)}/accounts/${accountId}`),
  campaignCandidates: (id) => request(`${WS(id)}/campaigns/candidates`),
  setCampaigns: (id, add = [], remove = []) => post(`${WS(id)}/campaigns/set`, { add, remove }),
  /**
   * «Обновить из Директа»: ждём синк списка кампаний; stats — по кабинету, будет ли перечитана статистика
   * (её грузит обычная загрузка кабинета в фоне — не ждём, цифры обновятся по её окончании).
   */
  syncCampaigns: async (id, onProgress) => {
    const { jobs, stats } = await post(`${WS(id)}/campaigns/sync`)
    const results = []
    for (const job of jobs || []) results.push(await waitJob(job, onProgress))
    return { results, stats: stats || [] }
  },
  campaigns: (id, params = {}) => request(`${WS(id)}/campaigns${query(params)}`),
  campaignOptions: (id) => request(`${WS(id)}/campaign-options`),
  createCampaign: (id, accountId, spec) => post(`${WS(id)}/campaigns`, { account_id: accountId, spec }),
  bulk: (id, payload) => post(`${WS(id)}/campaigns/actions`, payload),
  /** Недельный/дневной бюджет и цена цели — задачей: на кампанию несколько вызовов Директа. */
  bulkBudget: (id, payload, onProgress) => runJob(`${WS(id)}/campaigns/budget`, payload, onProgress),
  slice: (id, payload, onProgress) => runJob(`${WS(id)}/slices`, payload, onProgress),
  sliceAdjust: (id, payload, onProgress) => runJob(`${WS(id)}/slices/adjust`, payload, onProgress),
  placementsExclude: (id, payload, onProgress) => runJob(`${WS(id)}/placements/exclude`, payload, onProgress),
  placementsAi: (id, payload, onProgress) => runJob(`${WS(id)}/placements/ai`, payload, onProgress),
  adReport: (id, payload, onProgress) => runJob(`${WS(id)}/ads/report`, payload, onProgress),
  adsAi: (id, payload, onProgress) => runJob(`${WS(id)}/ads/ai`, payload, onProgress),
  adsAb: (id, payload, onProgress) => runJob(`${WS(id)}/ads/ab`, payload, onProgress),
  /** Ссылки не по шаблону сайта и их исправление (метки кампании + адреса объявлений). */
  linkIssues: (id) => request(`${WS(id)}/links`),
  fixLinks: (id, campaignIds, onProgress) => runJob(`${WS(id)}/links/fix`, { campaign_ids: campaignIds }, onProgress),
  /** Таблицы заголовков из Мастера отчётов. */
  headlineReports: (id) => request(`${WS(id)}/headline-reports`),
  uploadHeadlineReport: (id, payload) => post(`${WS(id)}/headline-reports`, payload),
  deleteHeadlineReport: (id, reportId) => del(`${WS(id)}/headline-reports/${reportId}`),
  /** Файлы контекста для ИИ: .txt, .md и zip с ними. */
  contextFiles: (id) => request(`${WS(id)}/context-files`),
  uploadContextFile: (id, payload) => post(`${WS(id)}/context-files`, payload),
  setContextFile: (id, fileId, enabled) => patch(`${WS(id)}/context-files/${fileId}`, { enabled }),
  deleteContextFile: (id, fileId) => del(`${WS(id)}/context-files/${fileId}`),
  clearContextFiles: (id) => del(`${WS(id)}/context-files`),
  setContextFilesLimit: (id, limit) => put(`${WS(id)}/context-files/limit`, { limit }),
  campaign: (id, cid) => request(`${WS(id)}/campaigns/${cid}`),
  campaignSettings: (id, cid) => request(`${WS(id)}/campaigns/${cid}/settings`),
  updateCampaignSettings: (id, cid, changes) => patch(`${WS(id)}/campaigns/${cid}/settings`, { changes }),
  // Бюджет одной кампании: сумма в неделю/день и расход; правка одним числом (в «Истории» — с откатом).
  campaignBudget: (id, cid) => request(`${WS(id)}/campaigns/${cid}/budget`),
  setCampaignBudget: (id, cid, payload) => post(`${WS(id)}/campaigns/${cid}/budget`, payload),
  duplicate: (id, cid, payload, onProgress) => runJob(`${WS(id)}/campaigns/${cid}/duplicate`, payload, onProgress),
  // Окно «Копия», шаг «Замены»: старый город и сайт в текстах, корректировки ставок, наборы минус-фраз.
  duplicatePreview: (id, cid, payload) => post(`${WS(id)}/campaigns/${cid}/duplicate/preview`, payload),
  moderate: (id, cid) => post(`${WS(id)}/campaigns/${cid}/moderate`),
  actions: (id, params = {}) => request(`${WS(id)}/actions${query(params)}`),
  rules: (id) => request(`${WS(id)}/rules`),
  // Чистка поисковых запросов: очередь, разметка ИИ, решения и память.
  queries: (id, params = {}) => request(`${WS(id)}/queries${query(params)}`),
  /** Простой режим: дорогие запросы без заявок и минус-фразы за 30 дней. */
  queriesHighlights: (id) => request(`${WS(id)}/queries/highlights`),
  queriesSync: (id, days, onProgress) => runJob(`${WS(id)}/queries/sync`, { days }, onProgress),
  queriesClassify: (id, payload = {}, onProgress) => runJob(`${WS(id)}/queries/classify`, payload, onProgress),
  /** Без вызова ИИ: сколько закроют правила, сколько уйдёт в модель, токены, ₽ и остаток лимита. */
  queriesClassifyEstimate: (id, payload = {}) => post(`${WS(id)}/queries/classify/estimate`, payload),
  /** Только «целевые» без новых ключей сохраняются сразу, остальное — задачей (вызовы Директа). */
  queriesApply: async (id, payload, onProgress) => {
    const res = await post(`${WS(id)}/queries/apply`, payload)
    return res.job ? waitJob(res.job, onProgress) : res.result
  },
  queriesCheck: (id, items) => post(`${WS(id)}/queries/check`, { items }),
  /** Минус-фраза задевает ключи: готовые выходы с тем, что получится (ничего не меняет). */
  queriesResolveOptions: (id, payload) => post(`${WS(id)}/queries/resolve/options`, payload),
  /** Применить выбранный выход — минус-фраза или ключи в кавычки; запись в историю с откатом. */
  queriesResolve: (id, payload) => post(`${WS(id)}/queries/resolve`, payload),
  queriesMemory: (id, params = {}) => request(`${WS(id)}/queries/memory${query(params)}`),
  queriesForget: (id, queryNorms) => post(`${WS(id)}/queries/forget`, { query_norms: queryNorms }),
  briefDraft: (id, site, onProgress) => runJob(`${WS(id)}/brief/draft`, { site }, onProgress),
}

/** Колокольчик: лента уведомлений, счётчики шапки одним запросом и настройки «событие × куда». */
export const notifyApi = {
  /**
   * { pending, notifications, support, projects } — решения, непрочитанные уведомления, ответы поддержки;
   * projects: [{ id, pending, urgent: ['деньги на исходе', …] }] — отметки проектов в меню и переключателе.
   */
  badges: () => request('/api/web/me/badges'),
  /** { items: [{ id, kind, severity, title, body, link, created_at, read }], unread }. */
  list: (limit = 50) => request(`/api/web/notifications${query({ limit })}`),
  /** Отметить прочитанными: { ids } | { link } | { all: true } → { marked, unread }. */
  read: (payload) => request('/api/web/notifications/read', { method: 'POST', body: JSON.stringify(payload) }),
  /** «Повторить для оставшихся» / «Повторить» у записи о сбое операции → { job }. */
  retry: (id) => request(`/api/web/notifications/${id}/retry`, { method: 'POST' }),
  /** { events: [{ kind, label, cabinet, telegram }], telegram_available, telegram_linked, telegram_decide }. */
  settings: () => request('/api/web/notifications/settings'),
  /** { kind: { cabinet?, telegram? } } и/или { telegram_decide: bool } → те же настройки. */
  saveSettings: (changes) =>
    request('/api/web/notifications/settings', { method: 'PATCH', body: JSON.stringify(changes) }),
}

/**
 * Картинка с авторизацией (скриншоты поддержки): ссылка blob: для <img>. Освобождать — URL.revokeObjectURL.
 * token — как в request: свой токен вместо сессии кабинета (админка).
 */
export async function blobUrl(path, { token } = {}) {
  const session = token === undefined ? getSession() : token
  const response = await fetch(path, { headers: session ? { Authorization: `Bearer ${session}` } : {} })
  if (!response.ok) throw new ApiError('not-found', response.status)
  return URL.createObjectURL(await response.blob())
}

/** Поддержка: одна переписка пользователя с командой; доступна и без действующего тарифа. */
export const supportApi = {
  /** { messages: [{ id, author: 'user'|'admin', body, has_image, created_at }], unread, telegram }. */
  thread: () => request('/api/web/support/thread'),
  /** { text, image (data URL, уже уменьшенный), context { page, workspace_id, browser } } → переписка. */
  send: (payload) => request('/api/web/support/messages', { method: 'POST', body: JSON.stringify(payload) }),
  read: () => request('/api/web/support/read', { method: 'POST' }),
  imageUrl: (id) => blobUrl(`/api/web/support/images/${id}`),
}

/** Откат действия из журнала: предпросмотр шагов и запуск задачей. */
export const undoApi = {
  preview: (logId) => request(`/api/web/actions/${logId}/undo`),
  run: (logId, onProgress) => runJob(`/api/web/actions/${logId}/undo`, undefined, onProgress),
  // Несколько записей разом — «Отменить» у задачи, оставившей несколько записей с откатом.
  groupPreview: (ids) => request(`/api/web/actions/undo-group?ids=${ids.map(Number).join(',')}`),
  groupRun: (ids, onProgress) => runJob('/api/web/actions/undo-group', { ids }, onProgress),
  // «Вернуть как было» у выполненного предложения ИИ: все записи журнала этого решения.
  aiPreview: (actionId) => request(`/api/web/ai/actions/${actionId}/undo`),
  aiRun: (actionId, onProgress) => runJob(`/api/web/ai/actions/${actionId}/undo`, undefined, onProgress),
}

/** «Защита бюджета»: переключатели проекта и «Включить у всех клиентов» на главной. */
export const protectApi = {
  /** { workspace_id, target_cpa_rub, allowed, items: [{ key, title, caption, enabled, threshold_kind, value, threshold_text, needs_target, money }] } */
  get: (wsId) => request(`${WS(wsId)}/budget-protection`),
  /** payload: { enabled, threshold_kind?, value? } → то же, что get. */
  set: (wsId, key, payload) => put(`${WS(wsId)}/budget-protection/${key}`, payload),
  /** { items: [{ workspace_id, name, client_name, target_cpa_rub, checks }], protected, total, allowed } */
  plan: () => request('/api/web/budget-protection/all'),
  applyAll: (workspaceIds) => post('/api/web/budget-protection/all', { workspace_ids: workspaceIds }),
}

/** Разбор недели по расписанию (Настройки → ИИ). */
export const aiScheduleApi = {
  /** { enabled, weekday, hour, scope, workspace_ids, next_run_at, last_run_at, projects, ai_ready, unlimited, per_project_percent } */
  get: () => request('/api/web/ai-schedule'),
  /** payload: { enabled, weekday?, hour?, scope?, workspace_ids? } → то же, что get. */
  set: (payload) => put('/api/web/ai-schedule', payload),
}

/** «Для новых проектов» (общие настройки) и «Взять из проекта…» (настройки проекта). */
export const defaultsApi = {
  /** { defaults: { url_template, model_class, ai_access, kpi, budget_protection }, ai_categories, default_ai_access, protection, protection_allowed } */
  get: () => request('/api/web/me/project-defaults'),
  /** Меняется только присланное; null — «не задавать». */
  save: (patch) => put('/api/web/me/project-defaults', patch),
  /** «Сделать так по умолчанию?»: kinds — url_template | model_class | ai_access | kpi | budget_protection. */
  asDefaults: (wsId, kinds) => post(`${WS(wsId)}/as-defaults`, { kinds }),
  /** { source: { id, name }, items: [{ kind, label, available, note, before, after, same }] } */
  copyPreview: (wsId, sourceId) => request(`${WS(wsId)}/copy-from/${sourceId}`),
  /** { workspace, applied: [{ kind, label }], skipped: [{ kind, label, reason }] } */
  copyApply: (wsId, sourceId, kinds) => post(`${WS(wsId)}/copy-from`, { source_id: sourceId, kinds }),
}

/** «Отчёт клиенту» за месяц: данные, план и комментарий, «готово», оформление (логотип, контакты). */
export const reportApi = {
  /** { month, month_label, prev_label, totals, by_day, prev_by_day, campaigns, done, plan, comment, sections, section_list, done_at, brand } */
  get: (wsId, month = '') => request(`${WS(wsId)}/report${query({ month })}`),
  /** payload: { month, plan?, comment?, sections? } */
  save: (wsId, payload) => put(`${WS(wsId)}/report`, payload),
  done: (wsId, month, done = true) => post(`${WS(wsId)}/report/done`, { month, done }),
  /** Черновик комментария ИИ задачей → { comment, usage }. Тратит лимит, ничего не сохраняет. */
  aiComment: (wsId, month, onProgress) => runJob(`${WS(wsId)}/report/ai-comment`, { month }, onProgress),
  /** «Отчёты за октябрь: готово 3 из 9» → { month, month_name, done, total, items: [{ workspace_id, name, done }] } */
  status: (month = '') => request(`/api/web/reports/status${query({ month })}`),
  saveBrand: (payload) => put('/api/web/report-brand', payload),
  setLogo: (data) => put('/api/web/report-brand/logo', { data }),
  dropLogo: () => del('/api/web/report-brand/logo'),
}

/** ИИ-ассистент: общие модели сервиса, шкала лимита, чаты проекта, согласование действий. */
export const aiApi = {
  /** Классы моделей для выбора в чате: { configured, default, items: [{ id, name, dots }] }. */
  models: () => request('/api/web/ai/models'),
  /** Шкала лимита за текущий период в процентах: всего, по моделям / Вордстату / картинкам и по проектам. */
  usage: () => request('/api/web/ai/usage'),
  /** Класс модели чата (fast | standard | thinking) → { chat, ai }. */
  setChatModel: (id, modelClass) => put(`/api/web/ai/chats/${id}/model`, { model_class: modelClass }),
  /** Чаты проекта { items, archived_count }; archived — архив вместо обычного списка. */
  chats: (workspaceId, archived = false) => request(`${WS(workspaceId)}/chats${archived ? '?archived=true' : ''}`),
  createChat: (workspaceId, title = '', modelClass = '') =>
    post(`${WS(workspaceId)}/chats`, { title, model_class: modelClass }),
  /** Общие чаты по всем проектам: ИИ читает любой проект, правки — только после подтверждения. */
  generalChats: (archived = false) => request(`/api/web/ai/chats${archived ? '?archived=true' : ''}`),
  /** Поиск по чатам раздела (null — общие): у каждого match { message_id, role, snippet }. */
  searchChats: (workspaceId, q, archived = false) =>
    request(
      `${workspaceId ? `${WS(workspaceId)}/chats` : '/api/web/ai/chats'}?q=${encodeURIComponent(q)}${archived ? '&archived=true' : ''}`,
    ),
  createGeneralChat: (title = '', modelClass = '') => post('/api/web/ai/chats', { title, model_class: modelClass }),
  /** Проверка сайта с лендинга → чат с полным результатом: { status, chat_id, workspace_id }. */
  claimSiteCheck: (id) => post('/api/web/ai/site-check/claim', { id }),
  chat: (id) => request(`/api/web/ai/chats/${id}`),
  renameChat: (id, title) => patch(`/api/web/ai/chats/${id}`, { title }),
  pinChat: (id, pinned) => patch(`/api/web/ai/chats/${id}`, { pinned }),
  /** В архив / из архива. pending — что делать с ждущими предложениями: reject | keep (иначе ошибка chat-pending). */
  archiveChat: (id, archived, pending = '') => patch(`/api/web/ai/chats/${id}`, { archived, pending }),
  deleteChat: (id) => del(`/api/web/ai/chats/${id}`),
  // refs — id других проектов, упомянутых через @: ИИ читает их, но не меняет.
  // pending: что делать с ждущими предложениями ИИ — 'reject' отклонить, 'keep' оставить ждать решения.
  /** context — что открыто в кабинете, когда пишут из панели ИИ (usePageContext); null — без него. */
  /** attachments — id картинок из uploadAttachment, до четырёх. */
  send: (id, text, refs = [], pending = 'reject', context = null, attachments = []) =>
    post(`/api/web/ai/chats/${id}/messages`, { text, refs, pending, attachments, ...(context ? { context } : {}) }),
  /** Картинка из поля ввода: { data (data URL), name, purpose: 'ai' | 'ads' } → { id, purpose, name, width, height, url, direct_problem }. */
  uploadAttachment: (payload) => post('/api/web/ai/attachments', payload),
  /** «Показать ИИ» ↔ «В объявления», пока сообщение не отправлено → то же, что uploadAttachment. */
  setAttachmentPurpose: (id, purpose) => patch(`/api/web/ai/attachments/${id}`, { purpose }),
  /** Оценка ответа ИИ: { rating: 1 | -1 | 0, reasons, comment } → { feedback } (null — снята). */
  rate: (messageId, payload) => post(`/api/web/ai/messages/${messageId}/feedback`, payload),
  /** Повтор оборвавшегося хода ИИ: модель продолжит с места сбоя, без нового сообщения. */
  retry: (id) => post(`/api/web/ai/chats/${id}/retry`, {}),
  /** «Новый чат с итогами»: сводка разговора — в новый чат (задачей) → { chat, facts }. */
  continueChat: (id, onProgress) => runJob(`/api/web/ai/chats/${id}/continue`, {}, onProgress),
  /** «Сжать сейчас»: начало разговора — в сводку (задачей) → { compressed, messages, facts }. */
  compress: (id, onProgress) => runJob(`/api/web/ai/chats/${id}/compress`, {}, onProgress),
  /** exclude — id строк, с которых сняли галочки: их в действии не будет. */
  decide: (actionId, approve, remember = false, exclude = []) =>
    post(`/api/web/ai/actions/${actionId}/decide`, { approve, remember, exclude }),
  // «Сделать иначе»: отказ с причиной (быстрая причина и/или «Как надо») — ИИ сразу переделает.
  decline: (actionId, reason = '', comment = '') =>
    post(`/api/web/ai/actions/${actionId}/decide`, { approve: false, reason, comment }),
  /** «Позже» (on) или «Решить сейчас» → { action }. */
  snooze: (actionId, on = true) => post(`/api/web/ai/actions/${actionId}/${on ? 'snooze' : 'unsnooze'}`, {}),
  /** Перенос «Позже», сохранённых раньше в браузере → { ids }. */
  snoozeMany: (ids) => post('/api/web/ai/actions/snooze', { ids }),
  /** Готовые задачи → { categories, builtin: [{ key, category, title, text, places, home, icon }], own: [{ id, title, text }] }. */
  prompts: () => request('/api/web/ai/prompts'),
  /** Своя задача → { prompt }; тот же текст — уже сохранённая. */
  createPrompt: (title, text) => post('/api/web/ai/prompts', { title, text }),
  updatePrompt: (id, fields) => patch(`/api/web/ai/prompts/${id}`, fields),
  deletePrompt: (id) => del(`/api/web/ai/prompts/${id}`),
  /** exclude — { id действия: [id снятых строк] }. */
  decideAll: (chatId, approve, exclude = {}) => post(`/api/web/ai/chats/${chatId}/decide-all`, { approve, exclude }),
  /** Ответы в карточке вопросов ИИ: { answers: [{ n, selected, text }], comment } или { skip: true }. */
  answer: (actionId, payload) => post(`/api/web/ai/actions/${actionId}/answer`, payload),
  /** Решение по плану ИИ: { approve, steps: [номера шагов], comment }. */
  plan: (actionId, payload) => post(`/api/web/ai/actions/${actionId}/plan`, payload),
  /** Решение по таблице ИИ: { approve, rows: [номера отмеченных строк], comment }. */
  items: (actionId, payload) => post(`/api/web/ai/actions/${actionId}/items`, payload),
  /** Правки на доске сборки: [{ op, kind, group, text, to, to_group }] → чат целиком. */
  board: (chatId, ops) => post(`/api/web/ai/chats/${chatId}/board`, { ops }),
  /** Одно решение на всю доску: { approve, rows: { id таблицы: [номера отмеченных строк] }, comment }. */
  boardDecide: (chatId, payload) => post(`/api/web/ai/chats/${chatId}/board/decide`, payload),
  /** «Применить в Директ»: записать очередь правок и незаписанные шаги в черновик → чат целиком. */
  boardWrite: (chatId) => post(`/api/web/ai/chats/${chatId}/board/write`, {}),
  /** Сбросить правки доски, которых нет в Директе → чат целиком. */
  boardReset: (chatId) => post(`/api/web/ai/chats/${chatId}/board/reset`, {}),
  /** Лёгкая сверка черновика с Директом: { changed, chat? }. */
  boardCheck: (chatId) => post(`/api/web/ai/chats/${chatId}/board/check`, {}),
  /** «В Директе изменилось»: keep=false — подтянуть на доску, true — оставить правки доски → чат целиком. */
  boardPull: (chatId, keep = false) => post(`/api/web/ai/chats/${chatId}/board/pull`, { keep }),
  /** ↻ на доске: { kind, group, text, comment } → { variants, dropped, usage }; доску не меняет. */
  boardRegenerate: (chatId, body) => post(`/api/web/ai/chats/${chatId}/board/regenerate`, body),
  /** Форма брифа на доске → таблица брифа → чат целиком. */
  boardBrief: (chatId, form) => put(`/api/web/ai/chats/${chatId}/board/brief`, { form }),
  /** «ИИ заполнит по сайту»: { site } → { form, regions, usage }; форму не сохраняет. */
  boardBriefFill: (chatId, site) => post(`/api/web/ai/chats/${chatId}/board/brief/fill`, { site }),
  /** «Пропустить» необязательный шаг, который ИИ ещё не подготовил → чат целиком. */
  boardSkip: (chatId, stage) => post(`/api/web/ai/chats/${chatId}/board/skip`, { stage }),
  /** Черновик, собранный по шагам, — на модерацию → чат целиком. */
  boardModerate: (chatId) => post(`/api/web/ai/chats/${chatId}/board/moderate`, {}),
  /** Доска готовой кампании из Директа: { campaign, groups, negatives }. */
  campaignBoard: (campaignRowId) => request(`/api/web/ai/campaigns/${campaignRowId}/board`),
  /** Картинки из объявлений кампаний проекта: { items: [{ hash, account_id, preview_url, campaigns, ads }], more }. */
  wsImages: (workspaceId, accountId = null) => request(`${WS(workspaceId)}/ad-images${query({ account_id: accountId })}`),
  /** Картинки по описанию → библиотека кабинета: { images: [{ hash, preview_url, account_id }], errors }. */
  generateImages: (workspaceId, payload) => post(`${WS(workspaceId)}/ad-images/generate`, payload),
  /** Чем ИИ может помочь: сигналы считает код без ИИ, бесплатно. */
  signals: (workspaceId) => request(`${WS(workspaceId)}/signals`),
  /** «Разбор»: { prompt?, title?, chat_id? } → { chat, message, job }; без chat_id — новый чат. */
  review: (workspaceId, payload = {}) => post(`${WS(workspaceId)}/review`, payload),
  /** Эксперименты ИИ с прогрессом: { items, today }; прогресс считает код, без ИИ. */
  experiments: (workspaceId) => request(`${WS(workspaceId)}/experiments`),
  /** Разбор итогов эксперимента ИИ: { chat_id? } → { chat, message, job }. */
  reviewExperiment: (workspaceId, id, payload = {}) =>
    post(`${WS(workspaceId)}/experiments/${id}/review`, payload),
  /** Итог вручную: { verdict, conclusion } или { cancel: true } → обновлённый список. */
  finishExperiment: (workspaceId, id, payload) => post(`${WS(workspaceId)}/experiments/${id}/finish`, payload),
  /**
   * Забыть ответ маркетолога, который ИИ запомнил; scope: 'site' — у проекта, 'client' — у всего клиента.
   * Возвращает проект.
   */
  forgetFact: (workspaceId, key, scope = 'site') => post(`${WS(workspaceId)}/ai-facts/forget`, { key, scope }),
  /** Перенести запомненный ответ: scope 'client' — для всего клиента, 'site' — только для этого сайта. */
  moveFact: (workspaceId, key, scope) => post(`${WS(workspaceId)}/ai-facts/move`, { key, scope }),
  /** Сколько предложений ИИ ждут решения во всех проектах: { count }. */
  pendingCount: () => request('/api/web/ai/pending/count'),
  /**
   * Неподтверждённые предложения ИИ по всем проектам: { items, total, snoozed, snoozed_total } —
   * snoozed — отложенные «Позже»; workspaceId — только одного проекта.
   */
  pending: (workspaceId = null) => request(`/api/web/ai/pending${query({ workspace_id: workspaceId })}`),
  /** Кампании и группы для @ в поле ввода: проекта (null — всех проектов) → { campaigns, groups }. */
  mentions: (workspaceId = null) => request(`/api/web/ai/mentions${query({ workspace_id: workspaceId })}`),
}

export const webApi = {
  config: () => request('/api/web/config'),
  register: (payload) => request('/api/web/register', { method: 'POST', body: JSON.stringify(payload) }),
  login: (payload) => request('/api/web/login', { method: 'POST', body: JSON.stringify(payload) }),
  me: () => request('/api/web/me'),
  updateProfile: (payload) => request('/api/web/me', { method: 'PATCH', body: JSON.stringify(payload) }),
  /**
   * Настройки интерфейса в аккаунте: { role: 'owner' | 'pro', expert, hints_seen: [...], whats_new_seen }.
   * Шлём только меняемые ключи, null сбрасывает ключ; hints_seen дополняет сохранённый список. Ответ — { user }.
   */
  updateUi: (patch) => request('/api/web/me/ui', { method: 'PATCH', body: JSON.stringify(patch) }),
  /** «Мои правила для ИИ» и тон по умолчанию для всех чатов: { rules, tone, tones }. */
  aiPrefs: () => request('/api/web/me/ai'),
  /** { rules?, tone? } — тон '' значит «не задан»; ответ — { rules, tone, tones }. */
  saveAiPrefs: (patch) => request('/api/web/me/ai', { method: 'PATCH', body: JSON.stringify(patch) }),
  /**
   * Тариф, расход лимита за период, тарифы для перехода (цены со скидкой), история,
   * payments_enabled / payments_test и платежи [{ id, plan_name, amount_rub, status, status_label, applied,
   * last_day, cancel_reason, confirmation_url, refunded_rub, test, created_at }].
   */
  plan: () => request('/api/web/plan'),
  /**
   * Сколько заплатить за тариф на months (1, 3, 12) месяцев: { plan_name, months, days, kind: renew | change,
   * price_rub (за месяц, со скидкой за переход), full_rub, change_discount_pct, term_discount_pct, amount_rub, extends }.
   */
  paymentQuote: (planId, months = 1) =>
    request(`/api/web/payments/quote?plan_id=${encodeURIComponent(planId)}&months=${encodeURIComponent(months)}`),
  /** Платёж в ЮKassa: { payment, confirmation_url } — туда уводим пользователя. */
  createPayment: (planId, months = 1) => post('/api/web/payments', { plan_id: planId, months }),
  /**
   * «Ссылка для друзей»: { code, url, active, registrations, payers, earned_days, bonus: { referrer_days, invitee_days } }.
   * Пока пользователь не открыл блок, ссылки нет: code и url — null.
   */
  referral: () => request('/api/web/referral'),
  /** Открыли блок «Ссылка для друзей» — создать личную ссылку (или вернуть уже созданную); ответ как у referral. */
  openReferral: () => post('/api/web/referral'),
  /** Перепроверка платежа после возврата с ЮKassa: { payment }. */
  checkPayment: (id) => post(`/api/web/payments/${id}/check`),
  /** Промокод в кабинете: { kind, message, last_day }. */
  redeemPromo: (code) => post('/api/web/promo', { code }),
  /** Ссылка из письма открывается и без входа — сессию не отправляем. */
  verifyEmail: (token) => request('/api/web/verify-email', { method: 'POST', body: JSON.stringify({ token }), token: '' }),
  resendVerify: () => post('/api/web/verify-email/resend'),
  // purpose=audience — второе приложение (Яндекс Аудитории) логину connectionId.
  // ref — реф-код для входа через Яндекс: сохранится, если это регистрация.
  // visitor — идентификатор посетителя сайта: первый источник нового пользователя.
  yandexStart: (purpose = 'login', mode = '', connectionId = null, ref = '', visitor = '') =>
    request(
      `/api/web/yandex/start?purpose=${encodeURIComponent(purpose)}${mode ? `&mode=${encodeURIComponent(mode)}` : ''}${
        connectionId ? `&connection_id=${encodeURIComponent(connectionId)}` : ''
      }${ref ? `&ref=${encodeURIComponent(ref)}` : ''}${visitor ? `&visitor=${encodeURIComponent(visitor)}` : ''}`,
    ),
  syncConnection: (id, onProgress) => runJob(`/api/web/connections/${id}/sync`, undefined, onProgress),
  patchConnection: (id, payload) =>
    request(`/api/web/connections/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteConnection: (id) => request(`/api/web/connections/${id}`, { method: 'DELETE' }),
  patchMetrika: (id, enabled) =>
    request(`/api/web/metrika/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) }),
  patchDirect: (id, enabled) =>
    request(`/api/web/direct/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) }),
  // Загрузки кабинетов и счётчиков идут минутами: ставим задачу и не ждём — прогресс в шапке и на карточке.
  refreshAccount: (accountId) => post(`/api/web/direct/${accountId}/sync`),
  reloadAccount: (accountId) => post(`/api/web/direct/${accountId}/load`),
  loadCounter: (counterRowId) => post(`/api/web/metrika/${counterRowId}/load`),
  loads: () => request('/api/web/loads'),
  clients: () => request('/api/web/clients'),
  createClient: (payload) => request('/api/web/clients', { method: 'POST', body: JSON.stringify(payload) }),
  patchClient: (id, payload) =>
    request(`/api/web/clients/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteClient: (id) => request(`/api/web/clients/${id}`, { method: 'DELETE' }),
  /** Забыть ответ, который ИИ запомнил для всего клиента; возвращает клиента. */
  forgetClientFact: (id, key) => post(`/api/web/clients/${id}/ai-facts/forget`, { key }),
  /** Файлы клиента для ИИ: видны во всех проектах клиента. */
  clientFiles: (id) => request(`/api/web/clients/${id}/context-files`),
  uploadClientFile: (id, payload) => post(`/api/web/clients/${id}/context-files`, payload),
  setClientFile: (id, fileId, enabled) => patch(`/api/web/clients/${id}/context-files/${fileId}`, { enabled }),
  deleteClientFile: (id, fileId) => del(`/api/web/clients/${id}/context-files/${fileId}`),
  clearClientFiles: (id) => del(`/api/web/clients/${id}/context-files`),
  assignDirectClient: (accountId, clientId) =>
    request(`/api/web/direct/${accountId}/client`, {
      method: 'PUT',
      body: JSON.stringify({ client_id: clientId || null }),
    }),
  assignMetrikaClient: (counterRowId, clientId) =>
    request(`/api/web/metrika/${counterRowId}/client`, {
      method: 'PUT',
      body: JSON.stringify({ client_id: clientId || null }),
    }),
  jobs: (params = {}) => {
    const q = new URLSearchParams()
    if (params.active) q.set('active', 'true')
    if (params.limit != null) q.set('limit', params.limit)
    const qs = q.toString()
    return request(`/api/web/jobs${qs ? `?${qs}` : ''}`)
  },
  campaigns: (params = {}) => {
    const q = new URLSearchParams()
    if (params.account_id) q.set('account_id', params.account_id)
    if (params.state) q.set('state', params.state)
    if (params.search) q.set('search', params.search)
    if (params.limit != null) q.set('limit', params.limit)
    if (params.offset != null) q.set('offset', params.offset)
    const qs = q.toString()
    return request(`/api/web/direct/campaigns${qs ? `?${qs}` : ''}`)
  },
  changePassword: (payload) =>
    request('/api/web/change-password', { method: 'POST', body: JSON.stringify(payload) }),
  /** «Все проекты»: итоги, динамика, строка на проект и все кампании с проектом. */
  portfolio: (params = {}) => request(`/api/web/portfolio${query(params)}`),
  /** «Все проекты»: общая очередь разбора поисковых запросов, у строки — её проект. */
  queries: (params = {}) => request(`/api/web/queries${query(params)}`),
  queriesHighlights: () => request('/api/web/queries/highlights'),
  queriesClassifyEstimate: () => post('/api/web/queries/classify/estimate'),
  queriesClassify: (onProgress) => runJob('/api/web/queries/classify', undefined, onProgress),
  bulkAction: (payload) =>
    request('/api/web/direct/campaigns/actions', { method: 'POST', body: JSON.stringify(payload) }),
  createCampaign: (payload) =>
    request('/api/web/direct/campaigns', { method: 'POST', body: JSON.stringify(payload) }),
  updateCampaign: (id, payload) =>
    request(`/api/web/direct/campaigns/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  campaignDetail: (id) => request(`/api/web/direct/campaigns/${id}`),
  syncCampaignStructure: (id, onProgress) =>
    runJob(`/api/web/direct/campaigns/${id}/sync-structure`, undefined, onProgress),
  createAdGroup: (campaignRowId, payload) =>
    request(`/api/web/direct/campaigns/${campaignRowId}/adgroups`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  patchAdGroup: (id, payload) =>
    request(`/api/web/direct/adgroups/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteAdGroups: (ids) =>
    request('/api/web/direct/adgroups/delete', {
      method: 'POST',
      body: JSON.stringify({ adgroup_ids: ids }),
    }),
  // Регионы показа: подсказки по названию, регионы кампании и смена (dryRun — только «было → станет»).
  searchRegions: (q) => request(`/api/web/direct/regions/search?q=${encodeURIComponent(q)}`),
  campaignRegions: (id) => request(`/api/web/direct/campaigns/${id}/regions`),
  setCampaignRegions: (id, regionIds, dryRun = false) =>
    request(`/api/web/direct/campaigns/${id}/regions`, {
      method: 'POST',
      body: JSON.stringify({ region_ids: regionIds, dry_run: dryRun }),
    }),
  setAdGroupRegions: (id, regionIds, dryRun = false) =>
    request(`/api/web/direct/adgroups/${id}/regions`, {
      method: 'POST',
      body: JSON.stringify({ region_ids: regionIds, dry_run: dryRun }),
    }),
  createAd: (payload) =>
    request('/api/web/direct/ads', { method: 'POST', body: JSON.stringify(payload) }),
  patchAd: (id, payload) =>
    request(`/api/web/direct/ads/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  adExtras: (id) => request(`/api/web/direct/ads/${id}/extras`),
  uploadAdImage: (accountId, payload) =>
    request(`/api/web/direct/accounts/${accountId}/ad-images`, { method: 'POST', body: JSON.stringify(payload) }),
  adActions: (payload) =>
    request('/api/web/direct/ads/actions', { method: 'POST', body: JSON.stringify(payload) }),
  createKeywords: (payload) =>
    request('/api/web/direct/keywords', { method: 'POST', body: JSON.stringify(payload) }),
  patchKeyword: (id, payload) =>
    request(`/api/web/direct/keywords/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  keywordActions: (payload) =>
    request('/api/web/direct/keywords/actions', { method: 'POST', body: JSON.stringify(payload) }),
  searchQueries: (campaignId, params = {}) => {
    const q = new URLSearchParams()
    if (params.limit != null) q.set('limit', params.limit)
    if (params.offset != null) q.set('offset', params.offset)
    if (params.search) q.set('search', params.search)
    if (params.min_clicks != null && params.min_clicks !== '') q.set('min_clicks', params.min_clicks)
    if (params.min_cost_rub != null && params.min_cost_rub !== '') q.set('min_cost_rub', params.min_cost_rub)
    if (params.no_conversions) q.set('no_conversions', 'true')
    const qs = q.toString()
    return request(`/api/web/direct/campaigns/${campaignId}/search-queries${qs ? `?${qs}` : ''}`)
  },
  syncSearchQueries: (campaignId, payload = {}, onProgress) =>
    runJob(`/api/web/direct/campaigns/${campaignId}/search-queries/sync`, payload, onProgress),
  searchQueryAddKeyword: (id, payload = {}) =>
    request(`/api/web/direct/search-queries/${id}/add-keyword`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  searchQueryAddNegative: (id, payload = {}) =>
    request(`/api/web/direct/search-queries/${id}/add-negative`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  searchQueryActions: (payload) =>
    request('/api/web/direct/search-queries/actions', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  actionLogs: (params = {}) => request(`/api/web/actions${query(params)}`),
  analyticsSync: (opts = {}, onProgress) => {
    const payload = typeof opts === 'string' ? { day: opts } : opts || {}
    return runJob('/api/web/analytics/sync', payload, onProgress)
  },
  oauthExchange: (code) =>
    request('/api/web/oauth/exchange', { method: 'POST', body: JSON.stringify({ code }) }),
  syncRuns: () => request('/api/web/sync-runs'),
  telegramStatus: () => request('/api/web/telegram'),
  telegramLink: () => request('/api/web/telegram/link', { method: 'POST' }),
  telegramUnlink: () => request('/api/web/telegram/unlink', { method: 'POST' }),
  telegramTest: () => request('/api/web/telegram/test', { method: 'POST' }),
  forgotPassword: (email) =>
    request('/api/web/forgot-password', { method: 'POST', body: JSON.stringify({ email }) }),
  resetPassword: (payload) =>
    request('/api/web/reset-password', { method: 'POST', body: JSON.stringify(payload) }),
  rules: () => request('/api/web/rules'),
  createRule: (payload) => request('/api/web/rules', { method: 'POST', body: JSON.stringify(payload) }),
  patchRule: (id, payload) =>
    request(`/api/web/rules/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteRule: (id) => request(`/api/web/rules/${id}`, { method: 'DELETE' }),
  runRule: (id, dryRun) => {
    const q = dryRun === undefined ? '' : `?dry_run=${dryRun ? 'true' : 'false'}`
    return request(`/api/web/rules/${id}/run${q}`, { method: 'POST' })
  },
  ruleRuns: () => request('/api/web/rules/runs'),
  goals: (counterRowId) =>
    request(`/api/web/metrika/goals${counterRowId ? `?counter_row_id=${counterRowId}` : ''}`),
  syncGoals: (counterRowId, onProgress) =>
    runJob(`/api/web/metrika/${counterRowId}/goals/sync`, undefined, onProgress),
  overview: () => request('/api/web/overview'),
  /** Строка «как дела» и три числа по всем проектам за 7 или 30 дней. */
  headline: (period = 7) => request(`/api/web/overview/headline${query({ period })}`),
  overviewRefresh: (onProgress) => runJob('/api/web/overview/refresh', undefined, onProgress),
  /** «⋯» у сигнала: mode — days (на 7 дней), intended («так задумано»), type (весь тип для клиента/проекта). */
  snoozeProblem: (key, mode) => post('/api/web/overview/snoozes', { key, mode }),
  /** «Показать снова» в строке «Скрыто». */
  unsnoozeProblem: (id) => del(`/api/web/overview/snoozes/${id}`),
  digestSettings: () => request('/api/web/digest'),
  updateDigest: (payload) => request('/api/web/digest', { method: 'PUT', body: JSON.stringify(payload) }),
  digestPreview: () => request('/api/web/digest/preview'),
  digestSend: () => request('/api/web/digest/send', { method: 'POST' }),
  onboarding: () => request('/api/web/onboarding'),
  dismissOnboarding: () => request('/api/web/onboarding/dismiss', { method: 'POST' }),
  restoreOnboarding: () => request('/api/web/onboarding/dismiss', { method: 'DELETE' }),
  negativeLists: () => request('/api/web/negative-lists'),
  negativeList: (id) => request(`/api/web/negative-lists/${id}`),
  createNegativeList: (payload) =>
    request('/api/web/negative-lists', { method: 'POST', body: JSON.stringify(payload) }),
  updateNegativeList: (id, payload) =>
    request(`/api/web/negative-lists/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteNegativeList: (id) => request(`/api/web/negative-lists/${id}`, { method: 'DELETE' }),
  negativeTargets: () => request('/api/web/negative-lists/targets'),
  negativePreview: (id, campaignRowIds) =>
    request(`/api/web/negative-lists/${id}/preview`, {
      method: 'POST',
      body: JSON.stringify({ campaign_row_ids: campaignRowIds }),
    }),
  negativeApply: (id, campaignRowIds, onProgress) =>
    runJob(`/api/web/negative-lists/${id}/apply`, { campaign_row_ids: campaignRowIds }, onProgress),
  /** «Догнать N кампаний»: только отставшие кампании списка, остальные привязки не трогаем. */
  negativeCatchUpPreview: (id) => post(`/api/web/negative-lists/${id}/catch-up/preview`),
  negativeCatchUp: (id, campaignRowIds, onProgress) =>
    runJob(`/api/web/negative-lists/${id}/catch-up`, { campaign_row_ids: campaignRowIds }, onProgress),
  /** Чистка «В общий список …»: что будет (ничего не меняет) и отправка — фразы в список, затем «догнать». */
  negativeFromQueriesPreview: (id, payload) => post(`/api/web/negative-lists/${id}/from-queries/preview`, payload),
  negativeFromQueries: async (id, payload, onProgress) => {
    const res = await post(`/api/web/negative-lists/${id}/from-queries`, payload)
    const applied = res.job ? await waitJob(res.job, onProgress) : null
    return { ...res.result, applied }
  },
  /** Память чистки «для всех проектов». */
  cleaningMemory: () => request('/api/web/cleaning-memory'),
  addCleaningMemory: (payload) => post('/api/web/cleaning-memory', payload),
  removeCleaningMemory: (ids) => post('/api/web/cleaning-memory/remove', { ids }),
}

export const ERRORS = {
  email: 'Введите корректную почту.',
  password: 'Пароль от 8 символов.',
  credentials: 'Неверная почта или пароль.',
  exists: 'Такой аккаунт уже есть. Войдите или войдите через Яндекс.',
  blocked: 'Доступ заблокирован.',
  unauthorized: 'Нужно войти заново.',
  'yandex-config': 'Подключение Яндекса ещё не настроено на сервере.',
  'audience-config': 'Яндекс Аудитории не подключены на сервере.',
  'audience-login': 'Войдите тем же логином Яндекса, что и у подключения, — Аудитории привязываются к нему.',
  'base-url': 'Не задан адрес сайта для OAuth.',
  yandex: 'Яндекс не подтвердил доступ. Попробуйте снова.',
  state: 'Сессия или ссылка устарела. Попробуйте ещё раз.',
  code: 'Код Яндекса не получен.',
  'yandex-taken': 'Этот логин Яндекса уже подключён в другом аккаунте — напишите в поддержку.',
  'counter-taken': 'Этот счётчик уже подключён в другом аккаунте — напишите в поддержку.',
  taken: 'Уже подключён в другом аккаунте — напишите в поддержку.',
  'subscription-expired': 'Подписка закончилась — продлите тариф, чтобы продолжить.',
  'email-unverified': 'Подтвердите почту — ссылка в письме.',
  'feature-locked': 'Эта функция не входит в ваш тариф.',
  'project-locked': 'Проект не входит в ваш тариф.',
  'projects-limit': 'На вашем тарифе больше проектов не добавить.',
  'name-too-long': 'Имя — не длиннее 120 символов.',
  'ai-rules-too-long': 'Правила для ИИ — не длиннее 1000 символов.',
  'ai-tone': 'Такого тона нет — выберите из списка.',
  'no-client': 'Проект не входит в папку клиента.',
  'facts-full': 'Запомненных ответов уже 30 — сначала забудьте лишний.',
  'ui-unknown': 'Не получилось сохранить настройку интерфейса.',
  'ui-value': 'Не получилось сохранить настройку интерфейса.',
  'too-soon': 'Письмо уже отправлено — повторить можно через минуту.',
  'plan-in-use': 'На этом тарифе есть пользователи.',
  'payments-off': 'Онлайн-оплата пока не подключена — напишите в поддержку, подключим тариф вручную.',
  'payments-remote': 'ЮKassa не ответила — попробуйте ещё раз через минуту.',
  'payments-auth': 'ЮKassa отклонила ключ магазина.',
  'payments-field': 'Проверьте настройки ЮKassa.',
  promo: 'Промокод не найден.',
  'promo-field': 'Проверьте поля промокода.',
  'ref-field': 'Проверьте код ссылки.',
  'not-found': 'Не найдено.',
  purpose: 'Некорректный режим подключения.',
  'token-expired': 'Токен Яндекса истёк. Подключите аккаунт заново.',
  'oauth-unavailable': 'Сервер авторизации Яндекса не ответил — повторим автоматически.',
  metrika: 'Не удалось получить данные Метрики.',
  direct: 'Не удалось обратиться к API Директа.',
  'direct-denied': 'Нет доступа к API Директа. Проверьте заявку и права приложения.',
  disabled: 'Аккаунт выключен.',
  empty: 'Ничего не выбрано.',
  limit: 'Слишком много кампаний за раз (макс. 100).',
  action: 'Неизвестное действие.',
  budget: 'Укажите корректный дневной бюджет.',
  'rule-type': 'Неизвестный тип правила.',
  date: 'Некорректный период.',
  telegram: 'Telegram не подключён или бот не настроен.',
  'client-name': 'Укажите название клиента.',
  'kpi-type': 'KPI — CPA или ДРР.',
  'kpi-target': 'Целевое значение KPI — положительное число.',
  payload: 'Некорректные параметры задачи.',
  'unknown-kind': 'Неизвестный вид задачи.',
  internal: 'Внутренняя ошибка задачи. Попробуйте позже.',
  stale: 'Задача прервалась — воркер перестал отвечать.',
  'job-timeout': 'Задача выполняется слишком долго. Проверьте результат позже.',
  'digest-hour': 'Час отправки — от 0 до 23.',
  phrase: 'Проверьте минус-фразы: до 7 слов, слово до 35 символов.',
  'negatives-limit': 'Минус-фраз больше 20 000 символов — это лимит Директа на кампанию.',
  'in-use': 'Список применён к кампаниям. Сначала снимите его со всех кампаний.',
  busy: 'Идёт другое применение списка — задача повторится автоматически.',
  archived: 'Кампания в архиве.',
  unsupported: 'Медийные кампании не поддерживают минус-фразы.',
  mode: 'Некорректный режим подключения Яндекса.',
  scope: 'Это действие не входит в проект.',
  decided: 'Решение по действию уже принято.',
  forbidden: 'Нет доступа.',
  'ai-not-configured': 'ИИ временно недоступен: администратор ещё не подключил модель.',
  'units-exhausted': 'Лимит на этот период исчерпан.',
  'model-class': 'Эта модель сейчас недоступна.',
  'units-limit': 'Лимит — число единиц от 0.',
  'wordstat-not-configured': 'Вордстат временно недоступен.',
  'image-not-configured': 'Генерация картинок временно недоступна.',
  'ai-url': 'Адрес API ИИ должен быть публичным https-адресом.',
  'ai-provider': 'Неизвестный провайдер ИИ.',
  'ai-folder': 'Для YandexGPT укажите каталог Yandex Cloud.',
  // Сервер в кабинете присылает понятный текст сам; эти — на случай ответа без него.
  'ai-auth': 'ИИ временно недоступен — сбой на нашей стороне. Повторите через несколько минут.',
  'ai-balance': 'ИИ временно недоступен — сбой на нашей стороне. Повторите через несколько минут.',
  'ai-limit': 'ИИ сейчас перегружен — повторите через минуту.',
  'ai-timeout': 'ИИ долго не отвечал — повторите через минуту.',
  'ai-network': 'ИИ сейчас перегружен — повторите через минуту.',
  'ai-error': 'ИИ сейчас перегружен — повторите через минуту.',
  'ai-busy': 'ИИ ещё отвечает на прошлое сообщение.',
  'ai-json': 'ИИ ответил не по формату. Попробуйте ещё раз.',
  site: 'Не удалось прочитать сайт.',
  undo: 'Это действие нельзя откатить.',
  units: 'Закончились баллы API Директа — загрузка продолжится автоматически, когда они восстановятся.',
  stopped: 'Загрузка остановлена: кабинет выключен.',
}

export const JOB_LABELS = {
  sync_connection: 'Синк аккаунта Яндекса',
  sync_account_campaigns: 'Синк кампаний',
  load_account: 'Загрузка кабинета Директа',
  load_counter: 'Загрузка счётчика Метрики',
  sync_campaign_structure: 'Синк структуры кампании',
  sync_search_queries: 'Синк поисковых запросов',
  sync_goals: 'Синк целей Метрики',
  stats_day: 'Статистика за день',
  stats_range: 'Загрузка статистики',
  run_rules: 'Прогон правил',
  stats_today: 'Расход за сегодня и балансы',
  send_digest: 'Утренний дайджест',
  apply_negative_list: 'Применение списка минус-фраз',
  ai_chat: 'Ответ ИИ-ассистента',
  ai_chat_summary: 'Сводка длинного чата',
  ai_chat_continue: 'Новый чат с итогами',
  duplicate_campaign: 'Копирование кампании',
  sync_workspace_queries: 'Синк поисковых запросов проекта',
  classify_queries: 'Разметка запросов ИИ',
  classify_all_queries: 'Разметка запросов всех проектов',
  apply_query_decisions: 'Применение решений по запросам',
  brief_draft: 'Черновик брифа по сайту',
  report_comment: 'Комментарий к отчёту',
  undo_action: 'Откат действия',
  bulk_budget: 'Бюджеты и цена цели',
  slice_report: 'Отчёт по срезу',
  slice_adjust: 'Корректировки ставок',
  exclude_placements: 'Запрет площадок',
  placements_ai: 'Разбор площадок ИИ',
  ad_report: 'Статистика объявлений',
  ads_ai: 'Тексты объявлений ИИ',
  ads_ab: 'Новые варианты объявлений',
  fix_links: 'Ссылки по шаблону сайта',
  set_campaign_ref: 'Свой ref в ссылках кампании',
  // Служебные: в список задач кабинета не попадают (jobs.SYSTEM_KINDS), подписи — на всякий случай.
  urgent_check: 'Проверка срочного',
  notify_signals: 'Уведомления о сигналах',
  plan_reminder: 'Напоминание о тарифе',
}

export function jobProgressText(job) {
  if (!job) return ''
  if (job.status === 'queued') return job.error_code ? 'повтор после ошибки…' : 'в очереди…'
  const p = job.progress || {}
  if (p.total) return `${p.done}/${p.total}${p.text ? ` · ${p.text}` : ''}`
  return p.text || 'выполняется…'
}

export function errorText(err) {
  if (err instanceof ApiError) {
    if (err.messageDetail) return err.messageDetail
    return ERRORS[err.code] || 'Что-то пошло не так. Попробуйте позже.'
  }
  return 'Что-то пошло не так. Попробуйте позже.'
}

const ERROR_SOURCES = { metrika: 'Метрика', direct: 'Директ' }

/**
 * Код ошибки из БД или составная строка синка «metrika:код;direct:код|ответ Директа» → текст для человека.
 * Есть ответ Директа — показываем его: в нём причина точнее нашего общего текста.
 */
export function errorDetail(text) {
  if (!text) return ''
  if (ERRORS[text]) return ERRORS[text]
  return String(text)
    .split(';')
    .map((part) => {
      const piece = part.trim()
      const m = /^(metrika|direct):([^|]+)(?:\|(.+))?$/.exec(piece)
      if (!m) return ERRORS[piece] || piece
      return `${ERROR_SOURCES[m[1]]}: ${(m[3] || ERRORS[m[2]] || m[2]).replace(/\.$/, '')}`
    })
    .join('; ')
}

export function formatMoneyKopecks(kopecks) {
  if (kopecks === null || kopecks === undefined) return '—'
  return `${(Number(kopecks) / 100).toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`
}
