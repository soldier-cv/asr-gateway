<template>
  <dialog
    ref="dlg"
    class="md-dialog"
    :class="[`variant-${variant}`, `size-${size}`]"
    :aria-labelledby="titleId"
    :closedby="dismissible ? 'any' : 'none'"
    @cancel="onCancel"
    @close="onNativeClose"
    @pointerdown="onPointerDown"
    @pointerup="onPointerUp"
  >
    <div class="md-dialog-surface">
      <header class="md-dialog-head">
        <h2 :id="titleId" class="md-dialog-title">{{ title }}</h2>
        <button
          v-if="dismissible"
          type="button"
          class="btn-icon"
          aria-label="关闭"
          @click="requestClose"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M18 6L6 18M6 6l12 12" />
          </svg>
        </button>
      </header>
      <div class="md-dialog-body">
        <slot />
      </div>
      <footer v-if="$slots.footer" class="md-dialog-foot">
        <slot name="footer" />
      </footer>
    </div>
  </dialog>
</template>

<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'

let seq = 0
const titleId = `md-dlg-title-${++seq}`

const props = defineProps({
  open: { type: Boolean, default: false },
  title: { type: String, default: '' },
  variant: { type: String, default: 'modal' }, // modal | drawer
  size: { type: String, default: 'md' },       // sm | md | lg
  dismissible: { type: Boolean, default: true },
})

const emit = defineEmits(['update:open', 'close'])
const dlg = ref(null)
let pressedOutside = false

function syncOpen(val) {
  const el = dlg.value
  if (!el) return
  if (val && !el.open) {
    el.showModal()
  } else if (!val && el.open) {
    el.close()
  }
}

watch(() => props.open, async (val) => {
  await nextTick()
  syncOpen(val)
})

onMounted(() => {
  if (props.open) syncOpen(true)
})

onBeforeUnmount(() => {
  if (dlg.value && dlg.value.open) dlg.value.close()
})

function requestClose() {
  if (!props.dismissible) return
  emit('update:open', false)
  emit('close')
}

function onCancel(e) {
  if (!props.dismissible) {
    e.preventDefault()
    return
  }
  e.preventDefault()
  requestClose()
}

function onNativeClose() {
  if (dlg.value) dlg.value.returnValue = ''
  if (props.open) {
    emit('update:open', false)
    emit('close')
  }
}

function isOutside(e) {
  const el = dlg.value
  if (!el) return false
  const surface = el.querySelector('.md-dialog-surface')
  if (!surface) return false
  const r = surface.getBoundingClientRect()
  return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
}

// 兼容不支持 closedby="any" 的浏览器（如 Safari），仅当按下与抬起均在面板外时关闭
function onPointerDown(e) {
  pressedOutside = props.dismissible && isOutside(e)
}

function onPointerUp(e) {
  if (pressedOutside && props.dismissible && isOutside(e)) {
    requestClose()
  }
  pressedOutside = false
}
</script>
