<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.6v.2h-4v-.2a1.7 1.7 0 0 0-1-1.6 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.6-1H3v-4h.2a1.7 1.7 0 0 0 1.6-1 1.7 1.7 0 0 0-.3-1.9L4.4 7 7.2 4.2l.1.1a1.7 1.7 0 0 0 1.9.3 1.7 1.7 0 0 0 1-1.6V3h4v.2a1.7 1.7 0 0 0 1 1.6 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.6 1.6 0 0 0 1.6 1H22v4h-.2a1.7 1.7 0 0 0-1.4 1z"></path></svg>
      配置面板
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>

    <form @submit.prevent="save">
      <div class="grid-2 settings-grid">
        <div>
          <label>额度用尽策略</label>
          <AppSelect v-model="settings.on_quota_exhausted" :options="policies" />
        </div>
        <div>
          <label>每日远端对账</label>
          <AppSelect v-model="reconcileEnabled" :options="reconcileOptions" />
        </div>
        <div><label>短音频上限（秒）</label><input v-model.number="settings.short_max_seconds" type="number" min="1" step="1"></div>
        <div><label>长音频超时（秒）</label><input v-model.number="settings.file_timeout_seconds" type="number" min="1" step="1"></div>
        <div><label>实时空闲超时（秒）</label><input v-model.number="settings.stream_idle_timeout_seconds" type="number" min="1" step="1"></div>
        <div><label>实时流预占（秒）</label><input v-model.number="settings.stream_reserve_seconds" type="number" min="1" step="1"></div>
        <div><label>厂商调用超时（秒）</label><input v-model.number="settings.request_timeout_seconds" type="number" min="1" step="1"></div>
        <div><label>上传上限（MB）</label><input v-model.number="settings.max_upload_mb" type="number" min="1" step="1"></div>
        <div><label>对账间隔（小时）</label><input v-model.number="reconcileHours" type="number" min="1" step="1"></div>
      </div>

      <h3>令牌计价规则</h3>
      <div class="grid-2">
        <div><label>短音频（点/次）</label><input v-model.number="billing.short_per_call" type="number" min="0" step="0.1"></div>
        <div><label>实时流（点/分钟）</label><input v-model.number="billing.stream_per_minute" type="number" min="0" step="0.1"></div>
        <div><label>录音文件（点/分钟）</label><input v-model.number="billing.file_per_minute" type="number" min="0" step="0.1"></div>
      </div>

      <div class="actions"><button class="primary" type="submit" :disabled="busy">保存配置</button></div>
    </form>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, put } from '../api'
import { POLICIES } from '../labels'
import AppSelect from '../components/AppSelect.vue'

const emit = defineEmits(['flash'])
const settings = reactive({})
const billing = reactive({ short_per_call: 1, stream_per_minute: 1, file_per_minute: 1 })
const reconcileEnabled = ref('true')
const reconcileHours = ref(24)
const error = ref('')
const busy = ref(false)

const policies = Object.entries(POLICIES).map(([value, label]) => ({ value, label }))
const reconcileOptions = [{ value: 'true', label: '开启' }, { value: 'false', label: '关闭' }]

async function load() {
  try {
    const cfg = await get('/admin/api/config')
    Object.assign(settings, cfg.settings || {})
    if (settings.stream_reserve_seconds == null) settings.stream_reserve_seconds = 60
    const rec = (cfg.settings || {}).reconcile || {}
    reconcileEnabled.value = rec.enabled ? 'true' : 'false'
    reconcileHours.value = rec.interval_hours || 24
    const b = (cfg.settings || {}).token_billing || {}
    billing.short_per_call = b.short_per_call ?? 1
    billing.stream_per_minute = b.stream_per_minute ?? 1
    billing.file_per_minute = b.file_per_minute ?? 1
  } catch (err) { error.value = err.message }
}

async function save() {
  error.value = ''
  busy.value = true
  try {
    // 只改 settings；providers 由「提供商」页独立维护。
    const cfg = await get('/admin/api/config')
    const s = JSON.parse(JSON.stringify(settings))
    s.reconcile = s.reconcile || {}
    s.reconcile.enabled = reconcileEnabled.value === 'true'
    s.reconcile.interval_hours = Number(reconcileHours.value)
    s.token_billing = {
      short_per_call: Number(billing.short_per_call),
      stream_per_minute: Number(billing.stream_per_minute),
      file_per_minute: Number(billing.file_per_minute),
    }
    await put('/admin/api/config', { settings: s, providers: cfg.providers || [] })
    emit('flash', '配置已保存并生效')
    await load()
  } catch (err) { error.value = err.message }
  finally { busy.value = false }
}
onMounted(load)
</script>
