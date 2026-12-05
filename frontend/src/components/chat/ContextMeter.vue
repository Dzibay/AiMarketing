<template>
  <div v-if="visible" ref="root" class="ctxmeter" :class="`is-${level}`">
    <button
      type="button"
      class="ctxmeter__ring"
      :aria-expanded="open"
      :aria-label="tip"
      v-tip="open ? '' : tip"
      @mousedown.prevent
      @click="open = !open"
    >
      <svg viewBox="0 0 20 20" aria-hidden="true">
        <circle class="ctxmeter__track" cx="10" cy="10" r="8" />
        <circle class="ctxmeter__fill" cx="10" cy="10" r="8" :stroke-dasharray="`${dash} ${CIRCLE}`" />
      </svg>
    </button>
    <div v-if="open" class="ctxmeter__pop" role="dialog" aria-label="Память разговора">
      <div class="ctxmeter__head">
        <span class="ctxmeter__title">Память разговора</span>
        <span class="ctxmeter__pct">{{ pct }}%</span>
      </div>
      <p class="ctxmeter__state">{{ stateText }}</p>
      <p v-if="summary" class="ctxmeter__state">
        Начало разговора сжато в сводку · {{ formatDateTime(summary.at) }} ·
        <button type="button" class="ctxmeter__link" @click="showSummary">Посмотреть</button>
      </p>
      <div class="ctxmeter__bar" aria-hidden="true">
        <span v-for="p in parts" :key="p.key" :class="`is-${p.key}`" :style="{ width: `${p.pct}%` }" />
      </div>
      <ul class="ctxmeter__legend">
        <li v-for="p in parts" :key="p.key">
          <i :class="`is-${p.key}`" aria-hidden="true" />
          <span>{{ p.label }}</span>
          <b>{{ shown(p.pct) }}%</b>
        </li>
      </ul>
      <p v-if="pct >= 85" class="ctxmeter__note">
        Тема сменилась? Начните новый чат — ИИ возьмёт итоги этого и ответит точнее.
      </p>
      <div v-if="pct >= 85 || (expert && pct >= 40)" class="ctxmeter__actions">
        <button
          v-if="pct >= 85"
          type="button"
          class="btn btn--sm"
          :disabled="busy"
          @click="continueChat"
        >
          <span v-if="continuing" class="spinner" aria-hidden="true" />
          <MessageSquarePlus v-else aria-hidden="true" />
          {{ continuing ? 'Переношу итоги…' : 'Новый чат с итогами' }}
        </button>
        <button
          v-if="expert && pct >= 40"
          type="button"
          class="btn btn--ghost btn--sm"
          :disabled="busy"
          @click="compress"
        >
          <span v-if="compressing" class="spinner" aria-hidden="true" />
          <Archive v-else aria-hidden="true" />
          {{ compressing ? 'Сжимаю…' : 'Сжать сейчас' }}
        </button>
      </div>
    </div>
  </div>
</template>

<script setup>
import { Archive, MessageSquarePlus } from '@lucide/vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { aiApi, errorText } from '../../api/web'
import { useChat } from '../../composables/useChat'
import { useExpert } from '../../composables/useExpert'
import { pushToast } from '../../composables/useToasts'
import { formatDateTime } from '../../utils/format'

const props = defineProps({ context: { type: Object, default: null } })

const CIRCLE = 2 * Math.PI * 8
const LABELS = {
  base: 'Правила и инструменты',
  board: 'Сборка кампании',
  talk: 'Переписка',
  data: 'Данные из Директа',
  images: 'Картинки',
}

const { expert } = useExpert()
const { chat, chatId, status, loadChat, chats, chatsChanged, goChat } = useChat()
const open = ref(false)
const root = ref(null)
const compressing = ref(false)
const continuing = ref(false)
const busy = computed(() => compressing.value || continuing.value || status.value === 'running')
const summary = computed(() => chat.value?.summary || null)

async function compress() {
  const id = chatId.value
  compressing.value = true
  try {
    const res = await aiApi.compress(id)
    const facts = res.facts ? ` Указания маркетолога (${res.facts}) — в память проекта.` : ''
    pushToast(`Начало разговора сжато в сводку.${facts}`, 'success')
    await loadChat(id, true)
  } catch (err) {
    pushToast(errorText(err), 'error')
  } finally {
    compressing.value = false
  }
}

async function continueChat() {
  continuing.value = true
  try {
    const res = await aiApi.continueChat(chatId.value)
    const facts = res.facts ? ` Указания маркетолога (${res.facts}) — в память проекта.` : ''
    chats.value = [res.chat, ...chats.value.filter((c) => c.id !== res.chat.id)]
    chatsChanged()
    open.value = false
    await goChat(res.chat.id)
    pushToast(`Новый чат начат с итогами прошлого.${facts}`, 'success')
  } catch (err) {
    pushToast(errorText(err), 'error')
  } finally {
    continuing.value = false
  }
}

function showSummary() {
  open.value = false
  const el = document.querySelector('.chat-summary')
  if (!el) return
  el.open = true
  el.scrollIntoView({ behavior: 'smooth', block: 'center' })
}

const pct = computed(() => props.context?.pct ?? 0)
// В простом режиме кольцо не отвлекает, пока памяти больше половины; в экспертном видно всегда.
const visible = computed(() => !!props.context && (expert.value || pct.value >= 50))
const level = computed(() => (pct.value >= 90 ? 'danger' : pct.value >= 70 ? 'warn' : 'ok'))
const dash = computed(() => (CIRCLE * Math.min(100, Math.max(pct.value, 2))) / 100)
const tip = computed(() => `Память чата заполнена на ${pct.value}%`)
const parts = computed(() =>
  Object.entries(LABELS)
    .map(([key, label]) => ({ key, label, pct: props.context?.parts?.[key] || 0 }))
    .filter((p) => p.pct > 0),
)
const stateText = computed(() => {
  if (pct.value >= 90) return 'Память почти заполнена — после ответа ИИ сожмёт начало разговора в сводку'
  if (pct.value >= 70) return 'Разговор длинный — скоро ИИ сожмёт его начало в сводку'
  return summary.value ? 'Свежая часть разговора — целиком' : 'ИИ помнит весь разговор'
})

function shown(v) {
  return v < 1 ? '<1' : Math.round(v)
}

function onPointerDown(e) {
  if (root.value && !root.value.contains(e.target)) open.value = false
}

function onKey(e) {
  if (e.key === 'Escape') open.value = false
}

watch(open, (v) => {
  if (v) {
    document.addEventListener('pointerdown', onPointerDown, true)
    document.addEventListener('keydown', onKey)
  } else {
    document.removeEventListener('pointerdown', onPointerDown, true)
    document.removeEventListener('keydown', onKey)
  }
})
watch(visible, (v) => {
  if (!v) open.value = false
})

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onPointerDown, true)
  document.removeEventListener('keydown', onKey)
})
</script>
