<template>
  <div
    ref="root"
    class="chat"
    :class="[build ? ['chat--board', chatOpen ? 'is-chat-open' : 'is-chat-closed'] : 'chat--solo', { 'chat--hello': showIntro }]"
  >
    <!-- h1 — название чата, раздел «ИИ-помощник» — строкой над ним; у нового чата h1 остаётся названием раздела. -->
    <PageHeader :title="chat?.title || ''">
      <template v-if="chat?.title" #back>
        <span class="chat__crumb">ИИ-помощник</span>
      </template>
      <template #actions>
        <UiSelect
          v-if="!general && expert"
          class="chat__rights"
          size="sm"
          :model-value="accessMode"
          :options="accessOptions"
          :disabled="accessBusy"
          aria-label="Права ИИ в этом проекте"
          v-tip="'Права ИИ в этом проекте'"
          @change="setAccessMode"
        />
        <button v-if="chats.length || chatsError || archivedCount" class="btn btn--ghost btn--sm" type="button" @click="chatsOpen = true">
          <History aria-hidden="true" />
          Все чаты
        </button>
        <UiMenu v-if="chat" size="sm" label="Действия с чатом">
          <UiMenuItem
            v-if="!general && !isFirst"
            :icon="ScanSearch"
            :disabled="!canReview"
            hint="в новом чате"
            @click="startReview()"
          >
            Разбор проекта
          </UiMenuItem>
          <UiMenuItem :icon="Pencil" @click="renameChat">Переименовать</UiMenuItem>
          <UiMenuItem v-if="!chat.archived" :icon="chat.pinned ? PinOff : Pin" @click="togglePin">
            {{ chat.pinned ? 'Открепить' : 'Закрепить' }}
          </UiMenuItem>
          <UiMenuItem v-if="chat.archived" :icon="ArchiveRestore" @click="restoreChat()">Вернуть из архива</UiMenuItem>
          <UiMenuItem v-else :icon="Archive" :disabled="status === 'running'" @click="toArchive">В архив</UiMenuItem>
          <UiMenuItem :icon="Trash2" danger @click="deleteChat">Удалить чат</UiMenuItem>
        </UiMenu>
      </template>
    </PageHeader>

    <!-- Все чаты: выезжают слева по кнопке в шапке или по ссылке «Все чаты» в меню. -->
    <ChatList :open="chatsOpen" @close="chatsOpen = false" @new="newChat" />

    <section class="chat__main">
      <!-- Со сборкой главное — доска, чат — панель сбоку (на узком экране — снизу), свёрнутая по умолчанию.
           Свёрнутая показывает последнюю строку разговора: что ИИ делает или что сделал. -->
      <button
        v-if="build"
        class="chat__dock"
        :class="{ 'is-alert': dockAlert, 'is-running': status === 'running' }"
        type="button"
        :aria-expanded="chatOpen"
        v-tip="chatOpen ? '' : dockLine"
        @click="chatOpen = !chatOpen"
      >
        <MessageSquare class="chat__dock-icon" aria-hidden="true" />
        <span class="chat__dock-name">Чат</span>
        <span v-if="dockLine" class="chat__dock-line">{{ dockLine }}</span>
        <span v-if="dockAlert" class="chat__dock-dot" aria-hidden="true" />
        <component :is="chatOpen ? ChevronDown : ChevronUp" class="chat__dock-chev" aria-hidden="true" />
      </button>

      <UiNotice v-if="!aiConfigured" tone="warn" class="chat__wide">
        ИИ временно недоступен: администратор ещё не подключил модель. Напишите в поддержку — подключим.
      </UiNotice>

      <div v-if="showIntro" class="chat__hello">
        <EmptyArt name="chat" class="chat__art" />
        <h2>{{ helloTitle }}</h2>
        <p>{{ helloText }}</p>
      </div>

      <ChatThread v-else @to-board="toBoard" />

      <div ref="foot" class="chat__foot">
        <div v-if="activeWrites.length > 1" class="chat__pending">
          <span>
            Ждут решения: {{ activeWrites.length }}<template v-if="laterCount">, отложено: {{ laterCount }}</template>
          </span>
          <button class="btn btn--accent btn--sm" type="button" :disabled="deciding" @click="decideAll(true)">Выполнить все</button>
          <button class="btn btn--ghost btn--sm" type="button" :disabled="deciding" @click="decideAll(false)">Отклонить все</button>
        </div>

        <div v-if="chat?.archived" class="chat__pending chat__pending--quiet" role="status">
          <span>Чат в архиве — новое сообщение вернёт его в список.</span>
          <button class="btn btn--ghost btn--sm" type="button" @click="restoreChat()">Вернуть из архива</button>
        </div>
        <ChatComposer ref="composer" />
        <p class="chat__access">
          {{ accessText }}
          <RouterLink v-if="!general && expert" :to="{ path: `/w/${ws.id}/settings`, hash: '#access' }">Настроить права</RouterLink>
        </p>
      </div>

      <div v-if="showIntro" class="chat__intro">
        <div v-if="!general" class="starters">
          <button
            v-if="isFirst"
            class="starter starter--main"
            type="button"
            :disabled="!canSendStarter || !newCampaignText"
            v-tip="'ИИ задаст вопросы по продукту, гео, бюджету и цели, изучит спрос в Вордстате и предложит направления'"
            @click="send(newCampaignText)"
          >
            <Sparkles aria-hidden="true" />
            Собрать первую кампанию
          </button>
          <button
            v-else
            class="starter starter--main"
            type="button"
            :disabled="!canReview"
            v-tip="'Что работает, что затухает и почему, что стоит повторить. Сигналы за 30 дней считает код — ИИ получает короткую выжимку'"
            @click="startReview()"
          >
            <ScanSearch aria-hidden="true" />
            {{ reviewing ? 'Запускаем…' : 'Разбор проекта' }}
          </button>
        </div>

        <!-- Готовые задачи по категориям: видно, что сервис умеет. Нажатие отправляет задачу сообщением. -->
        <div v-if="taskGroups.length" class="task-groups">
          <div v-for="g in taskGroups" :key="g.key" class="task-group">
            <h3 class="task-group__h">{{ g.label }}</h3>
            <div class="task-group__items">
              <button
                v-for="s in g.items"
                :key="s.key"
                class="starter"
                type="button"
                v-tip="s.text"
                :disabled="!canSendStarter"
                @click="send(s.text)"
              >
                {{ s.title }}
              </button>
            </div>
          </div>
        </div>
        <p class="hint task-groups__hint">
          Все задачи — кнопкой «Задачи» в поле ввода или «/» в начале строки. Своё сообщение можно сохранить как задачу в
          его меню «⋯».
        </p>

        <p v-if="signalsError" class="hint">Сигналы не посчитались: {{ signalsError }}</p>
        <template v-else-if="signals?.suggestions.length">
          <h3 class="chat__subhead">Заметил в данных</h3>
          <div class="chat__signals">
            <template v-for="s in signals.suggestions" :key="`${s.kind}${s.account_id || ''}${s.experiment_id || ''}`">
              <RouterLink v-if="!s.prompt" class="quick-action quick-action--warn" to="/cabinet/connections">
                <strong>{{ s.title }}</strong>
                <small>{{ s.detail }}</small>
              </RouterLink>
              <button v-else type="button" class="quick-action" :disabled="!canReview" @click="startReview(s)">
                <strong>{{ s.title }}</strong>
                <small>{{ s.detail }}</small>
                <small v-if="s.campaigns.length" class="quick-action__more">{{ campaignsText(s) }}</small>
              </button>
            </template>
          </div>
        </template>
        <details v-if="signals?.notes.length" class="chat__notes">
          <summary>Заметки о данных: {{ signals.notes.length }}</summary>
          <ul>
            <li v-for="n in signals.notes" :key="n">{{ n }}</li>
          </ul>
        </details>
      </div>
    </section>

    <div v-if="build && chatOpen" class="chat__scrim" aria-hidden="true" @click="chatOpen = false" />

    <CampaignBoard
      v-if="build"
      ref="board"
      class="chat__board"
      :build="build"
      :actions="actions"
      :site="ws.site || ''"
      :ws-id="ws.id"
      :image-gen="caps.image_gen"
      :disabled="deciding || status === 'running'"
      :running="status === 'running'"
      :edit="editBoard"
      :regenerate="regenerateBoard"
      :save-brief="saveBrief"
      :fill-brief="fillBrief"
      @decide="(id, payload) => respond(() => aiApi.items(id, payload))"
      @board="(payload) => respond(() => aiApi.boardDecide(chatId, payload))"
      @draft="(approve) => decide({ id: build.draft.action_id }, approve)"
      @ask="(text) => send(text)"
      @write="respond(() => aiApi.boardWrite(chatId))"
      @skip-stage="(stage) => respond(() => aiApi.boardSkip(chatId, stage))"
      @reset="respond(() => aiApi.boardReset(chatId))"
      @pull="(keep) => respond(() => aiApi.boardPull(chatId, keep))"
      @moderate="moderateDraft"
    />
  </div>
</template>

<script setup>
import { askConfirm, askText } from '../../composables/useConfirm'
import {
  Archive,
  ArchiveRestore,
  ChevronDown,
  ChevronUp,
  History,
  MessageSquare,
  Pencil,
  Pin,
  PinOff,
  ScanSearch,
  Sparkles,
  Trash2,
} from '@lucide/vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { aiApi, errorText, wsApi } from '../../api/web'
import { provideChat } from '../../composables/useChat'
import { takeHomeQuestion } from '../../composables/useHomeAsk'
import { promptByKey, usePrompts } from '../../composables/usePrompts'
import { pushToast } from '../../composables/useToasts'
import { niceQuotes, pct } from '../../utils/format'
import CampaignBoard from './CampaignBoard.vue'
import { useWs } from './context'
import { useExpert } from '../../composables/useExpert'
import { useViewport } from '../../composables/useViewport'
import ChatComposer from '../../components/chat/ChatComposer.vue'
import ChatList from '../../components/chat/ChatList.vue'
import EmptyArt from '../../components/ui/EmptyArt.vue'
import ChatThread from '../../components/chat/ChatThread.vue'
import PageHeader from '../../components/ui/PageHeader.vue'
import UiMenu from '../../components/ui/UiMenu.vue'
import UiMenuItem from '../../components/ui/UiMenuItem.vue'
import UiNotice from '../../components/ui/UiNotice.vue'
import UiSelect from '../../components/ui/UiSelect.vue'

/**
 * Страница чата с ИИ: шапка, приветствие с подсказками и сигналами, права ИИ и доска кампании.
 * Сам разговор — в composables/useChat.js; список чатов, лента и поле ввода — в components/chat.
 */
const FULL_ACCESS_CONFIRM =
  'Включить полный доступ? ИИ сможет менять бюджеты и ставки, создавать, копировать и удалять кампании без подтверждения.'
// Общий чат живёт вне проекта: заглушка вместо проекта, чтобы шаблон не ветвился на каждом шаге.
const GENERAL_WS = {
  id: null,
  name: 'Все проекты',
  site: '',
  ai_access: { full_access: false, categories: {}, max_change_pct: 30 },
  ai_categories: [],
  campaigns_count: 1,
}

const props = defineProps({
  // Общий чат по всем проектам (раздел «ИИ-помощник» при «Все проекты»).
  general: { type: Boolean, default: false },
})

const route = useRoute()
const router = useRouter()
const wsCtx = props.general ? null : useWs()
const ws = props.general ? ref(GENERAL_WS) : wsCtx.ws
const patch = (fields) => wsCtx?.patch(fields)
const reloadWs = () => wsCtx?.reload()
const basePath = computed(() => (props.general ? '/cabinet/chat' : `/w/${ws.value.id}/chat`))

const chatCtx = provideChat({ general: props.general, ws, basePath, reloadWs })
const {
  chats,
  chatsError,
  archivedCount,
  chatId,
  chat,
  status,
  showIntro,
  actions,
  activeWrites,
  laterCount,
  build,
  caps,
  items,
  pendingActions,
  onBoard,
  errorInFeed,
  thinkingText,
  deciding,
  decide,
  decideAll,
  respond,
  editBoard,
  regenerateBoard,
  saveBrief,
  fillBrief,
  draft,
  aiConfigured,
  reviewing,
  canReview,
  canSendStarter,
  fillModels,
  send,
  startReview,
  loadChats,
  loadChat,
} = chatCtx
const { expert } = useExpert()

const signals = ref(null)
const signalsError = ref('')
const accessBusy = ref(false)
const root = ref(null)
const foot = ref(null)
const composer = ref(null)
const board = ref(null)
// Список чатов выезжает слева по кнопке «Все чаты».
const chatsOpen = ref(false)

const access = computed(() => ws.value.ai_access || { full_access: false, categories: {}, max_change_pct: 30 })
const accessText = computed(() => {
  const a = access.value
  if (a.full_access) return 'Полный доступ: ИИ выполняет действия без согласования.'
  const allowed = (ws.value.ai_categories || []).filter((c) => a.categories?.[c.key]).map((c) => c.label.toLowerCase())
  if (!allowed.length) return 'Каждое изменение в Директе — только после вашего подтверждения.'
  return `Без согласования (до ${pct(a.max_change_pct, 0)}): ${allowed.join('; ')}. Остальное — после подтверждения.`
})

// Права ИИ в шапке (эксперт): «с согласованием» или «полный доступ»; категории без согласования — в настройках.
const autoCategories = computed(() => (ws.value.ai_categories || []).filter((c) => access.value.categories?.[c.key]))
const accessMode = computed(() => (access.value.full_access ? 'full' : 'ask'))
const accessOptions = computed(() => {
  const auto = autoCategories.value.map((c) => c.label.toLowerCase())
  return [
    auto.length
      ? { value: 'ask', label: 'ИИ: частично сам', hint: `Сам: ${auto.join(', ')}. Остальное — после подтверждения` }
      : { value: 'ask', label: 'ИИ: с согласованием', hint: 'Каждое изменение — после вашего подтверждения' },
    { value: 'full', label: 'ИИ: полный доступ', hint: 'Выполняет любые действия без подтверждения' },
  ]
})

async function setAccessMode(mode) {
  const on = mode === 'full'
  if (on === !!access.value.full_access || accessBusy.value) return
  if (on && !(await askConfirm(FULL_ACCESS_CONFIRM, { danger: true }))) return
  accessBusy.value = true
  try {
    const updated = await wsApi.update(ws.value.id, { ai_access: { full_access: on } })
    patch(updated)
    pushToast(on ? 'Полный доступ включён' : 'Полный доступ выключен', on ? 'warn' : 'ok')
  } catch (err) {
    pushToast(errorText(err), 'error')
  } finally {
    accessBusy.value = false
  }
}

// Первая кампания: «Разбор» и сигналы без данных пусты, вместо них — сборка по этапам.
const isFirst = computed(() => !ws.value.campaigns_count)
// Готовые задачи места (backend/app/ai_prompts.py): общий чат, проект с кампаниями или без них.
const place = computed(() => (props.general ? 'general' : isFirst.value ? 'first' : 'project'))
const { groups: promptGroups, builtin: placePrompts, own: ownPrompts } = usePrompts(place)
const newCampaignText = computed(() => placePrompts.value.find((p) => p.key === 'new_campaign')?.text || '')
// Свои задачи — первыми (не больше 6, остальные — в «Задачах»). «Собрать первую кампанию» — главная кнопка
// перед задачами, среди задач её не повторяем.
const taskGroups = computed(() => {
  const own = ownPrompts.value.slice(-6).map((p) => ({ ...p, key: `own-${p.id}` }))
  return [
    ...(own.length ? [{ key: 'own', label: 'Мои задачи', items: own }] : []),
    ...promptGroups.value
      .map((g) => ({ ...g, items: isFirst.value ? g.items.filter((p) => p.key !== 'new_campaign') : g.items }))
      .filter((g) => g.items.length),
  ]
})
const helloTitle = computed(() => (props.general ? 'Чем помочь по всем проектам?' : `Чем помочь с «${niceQuotes(ws.value.name)}»?`))
const helloText = computed(() => {
  if (props.general) {
    return 'Сравню проекты, найду, где сливается бюджет, и предложу правки. Новую кампанию удобнее собирать в чате проекта.'
  }
  if (isFirst.value) {
    return 'Кампаний пока нет — соберу первую по этапам: цели, спрос, группы и фразы, объявления, настройки. Каждый этап согласуете на доске рядом с чатом.'
  }
  // Что ИИ может менять сам, говорит строка прав под полем ввода — здесь не повторяем (и не обещаем лишнего при полном доступе).
  return 'Вижу статистику, кампании, фразы, объявления и поисковые запросы проекта — отвечу и предложу, что поправить.'
})

/** «Отправить на модерацию» с доски: только после явного «да» — дальше Директ может запустить показы. */
async function moderateDraft() {
  const name = build.value?.campaign?.name
  const ok = await askConfirm(
    `Отправить черновик${name ? ` «${name}»` : ''} на модерацию? Когда Директ его примет, начнутся показы и расход бюджета.`,
    { title: 'Отправить на модерацию', confirmText: 'Отправить' },
  )
  if (ok) respond(() => aiApi.boardModerate(chatId.value))
}

// Сверка черновика с Директом (docs/board-plan.md, пункт 4): при открытии доски и раз в 3 минуты, пока она открыта.
const CHECK_EVERY = 3 * 60 * 1000
let checkTimer = 0
const checkable = computed(
  () => !!build.value?.direct?.campaign_row_id && !build.value.direct.moderated && status.value !== 'running',
)

async function checkDirect() {
  const id = chatId.value
  if (!id || !checkable.value || deciding.value || document.hidden) return
  try {
    const res = await aiApi.boardCheck(id)
    if (res.changed && chatId.value === id && !deciding.value) loadChat(id, true)
  } catch {
    // Сверка фоновая: ошибка Директа не мешает работать с доской.
  }
}

watch(
  [chatId, checkable],
  ([id, ok], [oldId, wasOk] = []) => {
    clearInterval(checkTimer)
    checkTimer = 0
    if (!id || !ok) return
    if (id !== oldId || !wasOk) checkDirect()
    checkTimer = setInterval(checkDirect, CHECK_EVERY)
  },
  { immediate: true },
)

// --- Чат рядом с доской (docs/board-plan.md, пункт 7) ------------------------------------------

// Развёрнут ли чат рядом с доской: выбор помним, по умолчанию свёрнут — главное на экране доска.
const CHAT_OPEN_KEY = 'aimk.boardChat'
const chatOpen = ref(readChatOpen())
function readChatOpen() {
  try {
    return localStorage.getItem(CHAT_OPEN_KEY) === '1'
  } catch {
    return false
  }
}
watch(chatOpen, (open) => {
  try {
    localStorage.setItem(CHAT_OPEN_KEY, open ? '1' : '0')
  } catch {
    // Приватный режим: выбор живёт до перезагрузки.
  }
})

/** Последняя строка разговора — на свёрнутом чате: ИИ работает, итог шага или начало ответа. */
const dockLine = computed(() => {
  if (status.value === 'running') return thinkingText.value || 'ИИ работает…'
  if (errorInFeed.value) return 'Ошибка — откройте чат'
  const last = items.value[items.value.length - 1]
  if (!last) return ''
  if (last.role === 'assistant') {
    const plaque = [...last.writes, ...last.asks].reverse().find((a) => a.plaque)?.plaque
    if (plaque) return plaque
    if (last.content) return firstLine(last.content)
    return last.reads.length ? `ИИ смотрел: ${last.reads.length}` : ''
  }
  return firstLine(last.content || '')
})

function firstLine(text) {
  const lines = text.replace(/[*_`#>]/g, '').split('\n')
  return lines.find((l) => l.trim())?.trim() || ''
}

// Что решается только в чате (вопросы ИИ, выбор ссылки, карточки вне доски) — точка на свёрнутом чате.
const chatWaiting = computed(() => pendingActions.value.filter((a) => !onBoard.value.has(a.id)).length)
const dockAlert = computed(() => !chatOpen.value && (chatWaiting.value > 0 || !!errorInFeed.value))

// Новый вопрос в чате или ошибка — разворачиваем чат сами: иначе сборка молча стоит.
watch(chatWaiting, (n, old) => {
  if (build.value && n > (old || 0)) chatOpen.value = true
})
watch(
  () => !!errorInFeed.value,
  (on) => {
    if (build.value && on) chatOpen.value = true
  },
)

const narrow = () => window.matchMedia('(max-width: 1099.98px)').matches

/** Из строки в чате — к шагу на доске; на узком экране чат-шторка при этом сворачивается. */
async function toBoard(actionId) {
  if (narrow()) chatOpen.value = false
  await nextTick()
  board.value?.showAction(actionId)
}

function campaignsText(card) {
  const names = card.campaigns.map((c) => `«${c.name}»`).join(', ')
  return card.campaigns_total > card.campaigns.length ? `${names} и др.` : names
}

// Сигналы нужны только пустому чату: карточки «чем помочь» вместо догадок.
async function loadSignals() {
  signalsError.value = ''
  try {
    if (props.general) return
    signals.value = await aiApi.signals(ws.value.id)
  } catch (err) {
    signalsError.value = errorText(err)
  }
}

// Чат занимает окно от своей верхней границы до низа: поле ввода внизу и в коротком разговоре.
let topObserver = null
let topFrame = 0
function measureTop() {
  const el = root.value
  if (!el) return
  const top = `${Math.max(0, Math.ceil(el.getBoundingClientRect().top + window.scrollY))}px`
  if (el.style.getPropertyValue('--chat-top') !== top) el.style.setProperty('--chat-top', top)
}
// Замер меняет высоту страницы — из колбэка ResizeObserver переносим его на следующий кадр, иначе браузер ругается на цикл.
function measureTopLater() {
  cancelAnimationFrame(topFrame)
  topFrame = requestAnimationFrame(measureTop)
}

function onResize() {
  measureTop()
  composer.value?.autosize()
}

// Высота поля ввода — кнопкам карточек: на телефоне они прилипают к низу экрана сразу над ним.
let footObserver = null
function measureFoot() {
  const height = `${foot.value?.offsetHeight || 0}px`
  if (root.value && root.value.style.getPropertyValue('--chat-foot-h') !== height) {
    root.value.style.setProperty('--chat-foot-h', height)
  }
}

// Открылась клавиатура над полем ввода — лента встаёт к последнему сообщению: оно видно над полем.
// Второй раз — когда клавиатура доедет: окно (или его видимая часть) к этому времени станет ниже.
const { typing } = useViewport()
let typingTimer = 0
watch(typing, (on) => {
  clearTimeout(typingTimer)
  if (!on || !foot.value?.contains(document.activeElement)) return
  chatCtx.scrollDown(true)
  typingTimer = setTimeout(() => chatCtx.scrollDown(true), 350)
})

// --- Действия с чатом -------------------------------------------------------------------------

function newChat() {
  chatsOpen.value = false
  chatCtx.newChat()
}

async function renameChat() {
  const title = await askText('Название чата', { title: 'Переименовать чат', value: chat.value.title, required: true })
  if (title == null || !title.trim() || title.trim() === chat.value.title) return
  try {
    await chatCtx.renameChat(title.trim())
  } catch (err) {
    pushToast(errorText(err), 'error')
  }
}

async function togglePin() {
  try {
    await chatCtx.pinChat(!chat.value.pinned)
  } catch (err) {
    pushToast(errorText(err), 'error')
  }
}

/** В архив. Ждущие решения предложения не бросаем молча: спрашиваем, отклонить их или оставить ждать. */
async function toArchive() {
  const waiting = chat.value.pending_actions
  let pending = ''
  if (waiting) {
    const answer = await askConfirm(
      `В чате ждут решения предложения: ${waiting}. Если их не отклонить, они останутся в «Ждёт решения», ` +
        'и чат будет открываться оттуда.',
      {
        title: `Убрать «${chat.value.title}» в архив?`,
        confirmText: 'В архив',
        danger: false,
        check: {
          label: 'Отклонить ждущие предложения',
          hint: 'В Директе ничего не изменится, ИИ узнает об отказе.',
          confirmText: 'Отклонить и в архив',
          value: true,
        },
      },
    )
    if (!answer) return
    pending = answer.checked ? 'reject' : 'keep'
  }
  const id = chat.value.id
  try {
    await chatCtx.archiveChat(true, pending)
    pushToast('Чат в архиве', 'info', { action: { label: 'Вернуть', run: () => restoreChat(id) } })
  } catch (err) {
    pushToast(errorText(err), 'error')
  }
}

async function restoreChat(id = chat.value?.id) {
  try {
    await chatCtx.archiveChat(false, '', id)
  } catch (err) {
    pushToast(errorText(err), 'error')
  }
}

async function deleteChat() {
  if (!await askConfirm(`Удалить чат «${chat.value.title}»? Действия, уже выполненные в Директе, останутся в журнале.`)) return
  try {
    await chatCtx.deleteChat()
    newChat()
  } catch (err) {
    pushToast(errorText(err), 'error')
  }
}

// --- Запрос из других вкладок (?ask=…) --------------------------------------------------------

/** Запросы с подставленными данными раздела (период, кампания). Остальные ключи — готовые задачи (usePrompts). */
function askPrompt(q) {
  switch (q.ask) {
    case 'analytics':
      return `Проанализируй аналитику за период ${q.from || ''} — ${q.to || ''}: динамика расхода, конверсий и CPA, что изменилось и почему, какие кампании тянут результат вниз. Дай рекомендации.`
    case 'campaign':
      return `Разбери кампанию${q.name ? ` «${q.name}»` : ''} (campaign_row_id ${q.cid}): настройки и стратегия, структура, ключевые фразы, объявления, поисковые запросы и статистика. Найди проблемы и предложи правки.`
    case 'improve':
      return `Что улучшить в кампании${q.name ? ` «${q.name}»` : ''} (campaign_row_id ${q.cid})? Посмотри статистику за последние недели, поисковые запросы, ключевые фразы и объявления и предложи 2–3 самые полезные правки. Согласуй каждую.`
    case 'query':
      return `Разбери поисковый запрос «${q.q || ''}»${q.cid ? ` (campaign_row_id ${q.cid})` : ''}: на него уходят деньги, а заявок нет. Посмотри, по какой ключевой фразе он показывается и чем отличается от целевых, и предложи: отминусовать, вынести в отдельную группу или оставить. Согласуй правки.`
    case 'headlines':
      return `Масштабируй выгодные заголовки${q.name ? ` кампании «${q.name}»` : ''}${q.cid ? ` (campaign_row_id ${q.cid})` : ''}: разбери статистику заголовков и конверсии по ключевой цели, покажи лучшие и предложи тест с похожими заголовками. Согласуй каждый шаг.`
    case 'moderation':
      return `Исправь отказ модерации в кампании${q.name ? ` «${q.name}»` : ''}${q.cid ? ` (campaign_row_id ${q.cid})` : ''}: посмотри get_campaign — что отклонено (кампания, объявления, быстрые ссылки, картинки, визитка) и причины отказа. Перескажи причины простыми словами и пришли исправление карточкой «было → станет» на согласование.`
    default:
      return ''
  }
}

async function handleAsk() {
  const q = route.query
  let prompt = q.ask === 'text' ? takeHomeQuestion() : props.general ? '' : askPrompt(q)
  if (!prompt && q.ask !== 'text') {
    // Ключ готовой задачи этого места: «Что горит» со сводки, «С чего начать» из мастера и т. п.
    const places = props.general ? ['general'] : ['project', 'first']
    prompt = (await promptByKey(String(q.ask), places).catch(() => null))?.text || ''
  }
  if (!prompt) {
    await router.replace({ path: basePath.value })
    return
  }
  await router.replace({ path: basePath.value })
  try {
    fillModels(await aiApi.models())
  } catch {
    // Узнаем при отправке.
  }
  if (aiConfigured.value) await send(prompt)
  else draft.value = prompt
}

// Пустой открытый чат или новый: тогда и считаем сигналы — один раз за визит.
watch(
  showIntro,
  (show) => {
    if (show && !props.general && !isFirst.value && !signals.value && !signalsError.value) loadSignals()
  },
  { immediate: true },
)

watch(chatId, () => {
  chatsOpen.value = false
})

// «Все чаты» в боковом меню ведут сюда с ?chats=1: открываем список и убираем метку из адреса.
// Стоит после слежения за chatId — оно закрывает список при смене чата.
watch(
  () => route.query.chats,
  (open) => {
    if (!open) return
    chatsOpen.value = true
    const { chats: _chats, ...query } = route.query
    router.replace({ query })
  },
  { immediate: true },
)

onMounted(async () => {
  window.addEventListener('resize', onResize)
  const page = root.value?.closest('.dpage')
  if (page && typeof ResizeObserver !== 'undefined') {
    topObserver = new ResizeObserver(measureTopLater)
    topObserver.observe(page)
    // Шапка страницы дорастает после загрузки чата (строка «ИИ-помощник», название), а высота страницы
    // при этом может не меняться — следим и за ней: доска с чатом рядом считают высоту от верха чата.
    const head = page.querySelector(':scope > .dhead')
    if (head) topObserver.observe(head)
  }
  if (foot.value && typeof ResizeObserver !== 'undefined') {
    footObserver = new ResizeObserver(measureFoot)
    footObserver.observe(foot.value)
  }
  measureTop()
  measureFoot()
  // Поле ввода меряем после высоты страницы — как при изменении окна.
  composer.value?.autosize()
  loadChats()
  if (route.query.ask) {
    await handleAsk()
    return
  }
  if (chatId.value) loadChat(chatId.value)
  else
    aiApi
      .models()
      .then(fillModels)
      .catch(() => {})
})

onBeforeUnmount(() => {
  clearInterval(checkTimer)
  clearTimeout(typingTimer)
  topObserver?.disconnect()
  footObserver?.disconnect()
  cancelAnimationFrame(topFrame)
  window.removeEventListener('resize', onResize)
})
</script>
