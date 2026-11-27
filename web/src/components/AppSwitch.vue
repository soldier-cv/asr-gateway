<template>
  <label class="switch-label" :class="{ disabled }">
    <input
      type="checkbox"
      role="switch"
      class="m3-switch"
      :checked="modelValue"
      :disabled="disabled"
      :aria-label="ariaLabel || label || '开关'"
      @change="onChange"
    >
    <span v-if="label">{{ label }}</span>
  </label>
</template>

<script setup>
defineProps({
  modelValue: { type: Boolean, default: false },
  label: { type: String, default: '' },
  ariaLabel: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue', 'change'])

function onChange(e) {
  const next = !!e.target.checked
  emit('update:modelValue', next)
  emit('change', next)
}
</script>
