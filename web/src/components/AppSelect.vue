<template>
  <div ref="root" class="app-select">
    <button type="button" class="app-select-trigger" :aria-expanded="open" @click="open = !open">
      <span class="app-select-value">{{ selectedLabel }}</span>
      <svg class="app-select-arrow" :class="{ open }" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" /></svg>
    </button>
    <div v-if="open" class="app-select-menu" role="listbox">
      <button v-for="o in options" :key="String(o.value)" type="button" role="option"
        :aria-selected="o.value === modelValue" :class="{ active: o.value === modelValue }"
        @click="choose(o.value)">{{ o.label }}</button>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'

const props = defineProps({
  modelValue: { type: [String, Number], default: '' },
  options: { type: Array, default: () => [] },   // [{ value, label }]
})
const emit = defineEmits(['update:modelValue', 'change'])
const root = ref(null)
const open = ref(false)
const selectedLabel = computed(() => {
  const hit = props.options.find((o) => o.value === props.modelValue)
  return hit ? hit.label : ''
})
function choose(value) {
  open.value = false
  if (value === props.modelValue) return
  emit('update:modelValue', value)
  emit('change', value)
}
function onDocClick(e) {
  if (root.value && !root.value.contains(e.target)) open.value = false
}
onMounted(() => document.addEventListener('click', onDocClick))
onUnmounted(() => document.removeEventListener('click', onDocClick))
</script>
