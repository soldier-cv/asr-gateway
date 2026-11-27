<template>
  <div ref="root" class="app-select">
    <button
      ref="trigger"
      type="button"
      class="app-select-trigger"
      :class="{ open }"
      :disabled="disabled"
      :aria-expanded="open"
      aria-haspopup="listbox"
      @click="toggle"
      @keydown="onKeydown"
    >
      <span class="app-select-value">{{ selectedLabel || placeholder }}</span>
      <svg class="app-select-arrow" :class="{ open }" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M6 9l6 6 6-6" />
      </svg>
    </button>

    <Teleport to="body">
      <div
        v-if="open"
        ref="menu"
        class="app-select-portal"
        role="listbox"
        :style="menuStyle"
      >
        <button
          v-for="(o, idx) in options"
          :key="String(o.value)"
          type="button"
          role="option"
          class="app-select-option"
          :class="{ active: o.value === modelValue, highlighted: idx === highlightIdx }"
          :aria-selected="o.value === modelValue"
          @mouseenter="highlightIdx = idx"
          @click="choose(o.value)"
        >
          <span>{{ o.label }}</span>
          <svg v-if="o.value === modelValue" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M20 6L9 17l-5-5" />
          </svg>
        </button>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, computed, nextTick, onMounted, onUnmounted } from 'vue'

const props = defineProps({
  modelValue: { type: [String, Number], default: '' },
  options: { type: Array, default: () => [] },
  placeholder: { type: String, default: '请选择' },
  disabled: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue', 'change'])
const root = ref(null)
const trigger = ref(null)
const menu = ref(null)
const open = ref(false)
const highlightIdx = ref(-1)
const menuStyle = ref({})

const selectedIndex = computed(() => props.options.findIndex((o) => o.value === props.modelValue))
const selectedLabel = computed(() => {
  const hit = props.options[selectedIndex.value]
  return hit ? hit.label : ''
})

function updatePosition() {
  const el = trigger.value
  if (!el) return
  const r = el.getBoundingClientRect()
  const maxMenuHeight = 260
  const spaceBelow = window.innerHeight - r.bottom - 8
  const spaceAbove = r.top - 8
  const openUp = spaceBelow < 180 && spaceAbove > spaceBelow
  const top = openUp
    ? Math.max(8, r.top - Math.min(maxMenuHeight, props.options.length * 38 + 12) - 4)
    : r.bottom + 4
  menuStyle.value = {
    top: `${Math.round(top)}px`,
    left: `${Math.round(Math.max(8, Math.min(r.left, window.innerWidth - r.width - 8)))}px`,
    width: `${Math.round(r.width)}px`,
  }
}

async function openMenu() {
  if (props.disabled) return
  open.value = true
  highlightIdx.value = selectedIndex.value >= 0 ? selectedIndex.value : 0
  await nextTick()
  updatePosition()
}

function closeMenu() {
  open.value = false
  highlightIdx.value = -1
}

function toggle() {
  if (open.value) closeMenu()
  else openMenu()
}

function choose(value) {
  closeMenu()
  if (value === props.modelValue) return
  emit('update:modelValue', value)
  emit('change', value)
}

function onKeydown(e) {
  if (props.disabled) return
  if (e.key === 'Escape') {
    if (open.value) {
      e.preventDefault()
      closeMenu()
    }
    return
  }
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    if (!open.value) {
      openMenu()
      return
    }
    highlightIdx.value = (highlightIdx.value + 1) % Math.max(1, props.options.length)
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    if (!open.value) {
      openMenu()
      return
    }
    highlightIdx.value = (highlightIdx.value - 1 + props.options.length) % Math.max(1, props.options.length)
  } else if (e.key === 'Enter' || e.key === ' ') {
    if (open.value && highlightIdx.value >= 0 && props.options[highlightIdx.value]) {
      e.preventDefault()
      choose(props.options[highlightIdx.value].value)
    }
  }
}

function onDocClick(e) {
  if (!open.value) return
  if (root.value && root.value.contains(e.target)) return
  if (menu.value && menu.value.contains(e.target)) return
  closeMenu()
}

function onViewportChange() {
  if (open.value) updatePosition()
}

onMounted(() => {
  document.addEventListener('pointerdown', onDocClick)
  window.addEventListener('resize', onViewportChange)
  window.addEventListener('scroll', onViewportChange, true)
})

onUnmounted(() => {
  document.removeEventListener('pointerdown', onDocClick)
  window.removeEventListener('resize', onViewportChange)
  window.removeEventListener('scroll', onViewportChange, true)
})
</script>
