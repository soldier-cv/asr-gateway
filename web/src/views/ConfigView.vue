<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.6v.2h-4v-.2a1.7 1.7 0 0 0-1-1.6 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.6-1H3v-4h.2a1.7 1.7 0 0 0 1.6-1 1.7 1.7 0 0 0-.3-1.9L4.4 7 7.2 4.2l.1.1a1.7 1.7 0 0 0 1.9.3 1.7 1.7 0 0 0 1-1.6V3h4v.2a1.7 1.7 0 0 0 1 1.6 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.6 1.6 0 0 0 1.6 1H22v4h-.2a1.7 1.7 0 0 0-1.4 1z"></path></svg>
      配置面板
    </h2>
    <p class="note">修改后立即生效并写入数据库。云厂商密钥仍从环境变量读取，不在页面展示。</p>
    <p v-if="error" class="error-box">{{ error }}</p>

    <form @submit.prevent="save">
      <div class="grid-2 settings-grid">
        <div>
          <label>额度用尽策略</label>
          <select v-model="settings.on_quota_exhausted">
            <option value="failover">failover（自动切换账号）</option>
            <option value="strict">strict（首选账号报错）</option>
          </select>
        </div>
        <div>
          <label>每日远端对账</label>
          <select v-model="reconcileEnabled">
            <option value="true">开启</option>
            <option value="false">关闭</option>
          </select>
        </div>
        <div><label>短音频上限（秒）</label><input v-model.number="settings.short_max_seconds" type="number" min="1" step="1"></div>
        <div><label>长音频超时（秒）</label><input v-model.number="settings.file_timeout_seconds" type="number" min="1" step="1"></div>
        <div><label>实时空闲超时（秒）</label><input v-model.number="settings.stream_idle_timeout_seconds" type="number" min="1" step="1"></div>
        <div><label>厂商调用超时（秒）</label><input v-model.number="settings.request_timeout_seconds" type="number" min="1" step="1"></div>
        <div><label>上传上限（MB）</label><input v-model.number="settings.max_upload_mb" type="number" min="1" step="1"></div>
        <div><label>对账间隔（小时）</label><input v-model.number="reconcileHours" type="number" min="1" step="1"></div>
      </div>

      <h3>供应商</h3>
      <div>
        <div v-for="(p, i) in providers" :key="i" class="provider-card">
          <div class="grid-2">
            <div><label>名称</label><input v-model="p.name" type="text"></div>
            <div>
              <label>类型</label>
              <select v-model="p.type"><option value="tencent">tencent</option><option value="local">local</option></select>
            </div>
            <div><label>优先级</label><input v-model.number="p.priority" type="number"></div>
            <div><label>权重</label><input v-model.number="p.weight" type="number" step="0.1"></div>
            <div>
              <label>可用能力（逗号分隔）</label>
              <input v-model="p.capabilitiesText" type="text" placeholder="short,file,stream">
              <div class="meta-hint">可选：短音频 short、长音频 file、实时流 stream</div>
            </div>
            <div><label>密钥引用</label><input v-model="p.secrets" type="text" placeholder="env / env:TENCENT_2"></div>
          </div>
          <div style="margin-top:8px"><label>额度（业务:月额度/单位，空格分隔）</label><input v-model="p.quotaText" type="text"></div>
          <label style="margin-top:8px"><input v-model="p.enabled" type="checkbox" style="width:auto"> 启用</label>
          <div class="actions"><button type="button" class="danger" @click="providers.splice(i, 1)">删除</button></div>
        </div>
      </div>
      <div class="actions"><button class="primary" type="submit" :disabled="busy">保存配置</button></div>
    </form>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, put } from '../api'

const emit = defineEmits(['flash'])
const settings = reactive({})
const providers = ref([])
const reconcileEnabled = ref('true')
const reconcileHours = ref(24)
const error = ref('')
const busy = ref(false)
let originalProviders = []

function toText(p) {
  return {
    ...p,
    capabilitiesText: (p.capabilities || []).join(','),
    quotaText: Object.entries(p.quota || {}).map(([biz, q]) =>
      `${biz}:${q.unlimited ? 'unlimited' : q.monthly}/${q.unit}`).join(' '),
  }
}

async function load() {
  try {
    const cfg = await get('/admin/api/config')
    Object.assign(settings, cfg.settings || {})
    originalProviders = cfg.providers || []
    providers.value = originalProviders.map(toText)
    const rec = (cfg.settings || {}).reconcile || {}
    reconcileEnabled.value = rec.enabled ? 'true' : 'false'
    reconcileHours.value = rec.interval_hours || 24
  } catch (err) { error.value = err.message }
}

function collect() {
  const s = JSON.parse(JSON.stringify(settings))
  s.reconcile = s.reconcile || {}
  s.reconcile.enabled = reconcileEnabled.value === 'true'
  s.reconcile.interval_hours = Number(reconcileHours.value)
  const list = providers.value.map((p, i) => {
    const quota = {}
    String(p.quotaText || '').split(/\s+/).filter(Boolean).forEach((chunk) => {
      const parts = chunk.split(':')
      if (parts.length < 2) return
      const mu = parts[1].split('/')
      quota[parts[0]] = mu[0] === 'unlimited'
        ? { unit: mu[1] || 'count', unlimited: true }
        : { unit: mu[1] || 'count', monthly: Number(mu[0]) }
    })
    return {
      name: p.name,
      type: p.type,
      enabled: !!p.enabled,
      priority: Number(p.priority),
      weight: Number(p.weight),
      capabilities: String(p.capabilitiesText || '').split(',').map((x) => x.trim()).filter(Boolean),
      secrets: p.secrets || null,
      quota,
      options: (originalProviders[i] || {}).options || {},
    }
  })
  return { settings: s, providers: list }
}

async function save() {
  error.value = ''
  busy.value = true
  try {
    await put('/admin/api/config', collect())
    emit('flash', '配置已保存并生效')
    await load()
  } catch (err) { error.value = err.message }
  finally { busy.value = false }
}
onMounted(load)
</script>
