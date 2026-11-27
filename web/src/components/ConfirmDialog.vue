<template>
  <AppDialog
    :open="open"
    :title="title"
    size="sm"
    :dismissible="!busy"
    @update:open="(v) => emit('update:open', v)"
  >
    <p style="margin: 0; color: var(--md-ink-secondary); line-height: 1.6">{{ message }}</p>
    <slot />
    <template #footer>
      <button
        type="button"
        class="btn btn-outlined"
        autofocus
        :disabled="busy"
        @click="emit('update:open', false)"
      >
        {{ cancelText }}
      </button>
      <button
        type="button"
        class="btn"
        :class="danger ? 'btn-danger-filled' : 'btn-filled'"
        :disabled="busy"
        @click="emit('confirm')"
      >
        {{ busy ? '处理中…' : confirmText }}
      </button>
    </template>
  </AppDialog>
</template>

<script setup>
import AppDialog from './AppDialog.vue'

defineProps({
  open: { type: Boolean, default: false },
  title: { type: String, default: '确认操作' },
  message: { type: String, default: '' },
  confirmText: { type: String, default: '确认' },
  cancelText: { type: String, default: '取消' },
  danger: { type: Boolean, default: true },
  busy: { type: Boolean, default: false },
})

const emit = defineEmits(['update:open', 'confirm'])
</script>
