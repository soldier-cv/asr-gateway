<template>
  <div class="page-container narrow">
    <header class="page-header">
      <div class="page-header-main">
        <h1 class="page-title">全局配置</h1>
        <p class="page-sub">路由护栏、超时阈值、每日远端对账与令牌计价规则，保存后即时热生效</p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-outlined" :disabled="loading || busy" @click="onRefresh">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="23 4 23 10 17 10" />
            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
          </svg>
          <span>刷新</span>
        </button>
      </div>
    </header>

    <div v-if="error" class="banner" data-tone="error">
      <div class="banner-content"><span>{{ error }}</span></div>
    </div>

    <form id="global-config-form" class="stack-16" @submit.prevent="save">
      <!-- 1. 路由与额度策略 -->
      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="section-title">路由与额度策略</h2>
            <p class="field-hint" style="margin: 2px 0 0">决定首选提供商账号月度免费额度耗尽时的网关行为</p>
          </div>
        </div>
        <div class="card-body">
          <div class="grid-3">
            <div class="field">
              <span class="field-label">额度用尽策略</span>
              <AppSelect v-model="draft.on_quota_exhausted" :options="policyOptions" />
            </div>
            <div class="field">
              <label class="field-label" for="cfg-audit-days">审计日志自动保留天数</label>
              <input id="cfg-audit-days" v-model.number="draft.audit_retention_days" type="number" min="0" step="1">
              <p class="field-hint">0 表示不自动清理；保存后立即按此天数清理历史审计日志。</p>
            </div>
            <div class="field">
              <label class="field-label" for="cfg-usage-days">调用流水自动保留天数</label>
              <input id="cfg-usage-days" v-model.number="draft.usage_retention_days" type="number" min="0" step="1">
              <p class="field-hint">0 表示不自动清理；当前计费月流水受保护，不受清理影响。</p>
            </div>
          </div>
        </div>
      </section>

      <!-- 2. 识别通道限制与超时 -->
      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="section-title">识别通道限制与超时</h2>
            <p class="field-hint" style="margin: 2px 0 0">短音频硬护栏、录音文件轮询与单次厂商 HTTP 超时</p>
          </div>
        </div>
        <div class="card-body">
          <div class="grid-3">
            <div class="field">
              <label class="field-label" for="cfg-short-max">短音频上限（秒）</label>
              <input id="cfg-short-max" v-model.number="draft.short_max_seconds" type="number" min="1" step="1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-upload-mb">单次上传上限（MB）</label>
              <input id="cfg-upload-mb" v-model.number="draft.max_upload_mb" type="number" min="1" step="1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-req-to">厂商调用超时（秒）</label>
              <input id="cfg-req-to" v-model.number="draft.request_timeout_seconds" type="number" min="1" step="1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-file-to">长音频总超时（秒）</label>
              <input id="cfg-file-to" v-model.number="draft.file_timeout_seconds" type="number" min="1" step="1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-file-poll">长音频轮询间隔（秒）</label>
              <input id="cfg-file-poll" v-model.number="draft.file_poll_interval_seconds" type="number" min="0.5" step="0.5">
            </div>
          </div>
        </div>
      </section>

      <!-- 3. 实时流控制 -->
      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="section-title">实时流（WebSocket）控制</h2>
            <p class="field-hint" style="margin: 2px 0 0">控制流式连接空闲断开时间及并发预占的保守估算时长</p>
          </div>
        </div>
        <div class="card-body">
          <div class="grid-2">
            <div class="field">
              <label class="field-label" for="cfg-stream-idle">空闲超时（秒）</label>
              <input id="cfg-stream-idle" v-model.number="draft.stream_idle_timeout_seconds" type="number" min="1" step="1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-stream-res">并发预占估算时长（秒）</label>
              <input id="cfg-stream-res" v-model.number="draft.stream_reserve_seconds" type="number" min="1" step="1">
              <p class="field-hint">实时流会话的额度预占时长（秒）。</p>
            </div>
          </div>
        </div>
      </section>

      <!-- 4. 每日远端对账 -->
      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="section-title">每日远端对账</h2>
            <p class="field-hint" style="margin: 2px 0 0">定期拉取云厂商本月用量做高水位校准（只增不减），保存后立即启停后台任务</p>
          </div>
          <AppSwitch v-model="draft.reconcile_enabled" label="启用自动对账" />
        </div>
        <div class="card-body">
          <div class="grid-2">
            <div class="field">
              <label class="field-label" for="cfg-rec-hours">对账间隔（小时）</label>
              <input
                id="cfg-rec-hours"
                v-model.number="draft.reconcile_interval_hours"
                type="number"
                min="1"
                step="1"
                :disabled="!draft.reconcile_enabled"
              >
            </div>
          </div>
        </div>
      </section>

      <!-- 5. 令牌计价规则 -->
      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="section-title">令牌计价规则（点数换算）</h2>
            <p class="field-hint" style="margin: 2px 0 0">按能力设置令牌点数扣减规则。</p>
          </div>
        </div>
        <div class="card-body">
          <div class="grid-3">
            <div class="field">
              <label class="field-label" for="cfg-b-short">短音频（点 / 次）</label>
              <input id="cfg-b-short" v-model.number="draft.short_per_call" type="number" min="0" step="0.1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-b-stream">实时流（点 / 分钟）</label>
              <input id="cfg-b-stream" v-model.number="draft.stream_per_minute" type="number" min="0" step="0.1">
            </div>
            <div class="field">
              <label class="field-label" for="cfg-b-file">录音文件（点 / 分钟）</label>
              <input id="cfg-b-file" v-model.number="draft.file_per_minute" type="number" min="0" step="0.1">
            </div>
          </div>
        </div>
      </section>

      <!-- 底部未保存变更条 -->
      <div v-if="isDirty" class="dirty-bar">
        <span>当前有未保存的配置更改</span>
        <div style="display: flex; align-items: center; gap: 8px">
          <button type="button" class="btn btn-text" :disabled="busy" @click="resetDraft">放弃更改</button>
          <button type="submit" class="btn btn-filled" :disabled="busy">
            {{ busy ? '保存中…' : '保存并生效' }}
          </button>
        </div>
      </div>
    </form>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, inject } from 'vue'
import { get, patch } from '../api'
import { POLICIES } from '../labels'
import AppSelect from '../components/AppSelect.vue'
import AppSwitch from '../components/AppSwitch.vue'

const notify = inject('notify', () => {})
const refreshShellHealth = inject('refreshHealth', null)

const policyOptions = Object.entries(POLICIES).map(([value, label]) => ({ value, label }))
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const configVersion = ref(null)
const baseline = ref('')

const draft = reactive({
  on_quota_exhausted: 'failover',
  short_max_seconds: 60,
  file_timeout_seconds: 300,
  file_poll_interval_seconds: 2,
  stream_idle_timeout_seconds: 20,
  stream_reserve_seconds: 60,
  request_timeout_seconds: 60,
  max_upload_mb: 100,
  audit_retention_days: 30,
  usage_retention_days: 90,
  reconcile_enabled: true,
  reconcile_interval_hours: 24,
  short_per_call: 1,
  stream_per_minute: 1,
  file_per_minute: 1,
})

function snapshotDraft() {
  return JSON.stringify(draft)
}

const isDirty = computed(() => baseline.value !== '' && snapshotDraft() !== baseline.value)

function applyFromSettings(s) {
  const rec = s.reconcile || {}
  const b = s.token_billing || {}
  draft.on_quota_exhausted = s.on_quota_exhausted || 'failover'
  draft.short_max_seconds = s.short_max_seconds ?? 60
  draft.file_timeout_seconds = s.file_timeout_seconds ?? 300
  draft.file_poll_interval_seconds = s.file_poll_interval_seconds ?? 2
  draft.stream_idle_timeout_seconds = s.stream_idle_timeout_seconds ?? 20
  draft.stream_reserve_seconds = s.stream_reserve_seconds ?? 60
  draft.request_timeout_seconds = s.request_timeout_seconds ?? 60
  draft.max_upload_mb = s.max_upload_mb ?? 100
  draft.audit_retention_days = s.audit_retention_days ?? 30
  draft.usage_retention_days = s.usage_retention_days ?? 90
  draft.reconcile_enabled = rec.enabled !== false
  draft.reconcile_interval_hours = rec.interval_hours ?? 24
  draft.short_per_call = b.short_per_call ?? 1
  draft.stream_per_minute = b.stream_per_minute ?? 1
  draft.file_per_minute = b.file_per_minute ?? 1
  baseline.value = snapshotDraft()
}

function resetDraft() {
  if (!baseline.value) return
  Object.assign(draft, JSON.parse(baseline.value))
}

function onRefresh() {
  if (isDirty.value && !window.confirm('有未保存的配置更改，刷新会丢弃这些更改。继续吗？')) return
  load()
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const cfg = await get('/admin/api/config')
    configVersion.value = cfg.config_version
    applyFromSettings(cfg.settings || {})
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

async function save() {
  error.value = ''
  busy.value = true
  try {
    const payload = {
      expected_version: configVersion.value,
      settings: {
        on_quota_exhausted: draft.on_quota_exhausted,
        short_max_seconds: Number(draft.short_max_seconds),
        file_timeout_seconds: Number(draft.file_timeout_seconds),
        file_poll_interval_seconds: Number(draft.file_poll_interval_seconds),
        stream_idle_timeout_seconds: Number(draft.stream_idle_timeout_seconds),
        stream_reserve_seconds: Number(draft.stream_reserve_seconds),
        request_timeout_seconds: Number(draft.request_timeout_seconds),
        max_upload_mb: Number(draft.max_upload_mb),
        audit_retention_days: Number(draft.audit_retention_days),
        usage_retention_days: Number(draft.usage_retention_days),
        reconcile: {
          enabled: !!draft.reconcile_enabled,
          interval_hours: Number(draft.reconcile_interval_hours),
        },
        token_billing: {
          short_per_call: Number(draft.short_per_call),
          stream_per_minute: Number(draft.stream_per_minute),
          file_per_minute: Number(draft.file_per_minute),
        },
      },
    }
    const res = await patch('/admin/api/settings', payload)
    configVersion.value = res.config_version
    applyFromSettings(res.settings || {})
    notify('全局配置已保存并热生效', 'success')
    if (refreshShellHealth) refreshShellHealth()
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>
