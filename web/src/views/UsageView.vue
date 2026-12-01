<template>
  <div class="page-container">
    <header class="page-header">
      <div class="page-header-main">
        <h1 class="page-title">用量报表</h1>
        <p class="page-sub">按时间区间查看令牌/业务消耗点数，以及各厂商账号本月免费额度余量</p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-outlined" :disabled="loading" @click="refreshAll">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="23 4 23 10 17 10" />
            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
          </svg>
          <span>刷新</span>
        </button>
        <button type="button" class="btn btn-danger" :disabled="purgeBusy" @click="purgeOpen = true">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="3 6 5 6 21 6" />
            <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
            <path d="M10 11v6M14 11v6" />
          </svg>
          <span>清理过期流水</span>
        </button>
      </div>
    </header>

    <div v-if="error" class="banner" data-tone="error">
      <div class="banner-content"><span>{{ error }}</span></div>
    </div>

    <div class="m3-tabs" role="tablist" aria-label="用量视图切换">
      <button
        type="button"
        role="tab"
        class="m3-tab"
        :class="{ active: tab === 'calls' }"
        :aria-selected="tab === 'calls'"
        @click="tab = 'calls'"
      >
        调用消耗（点数）
      </button>
      <button
        type="button"
        role="tab"
        class="m3-tab"
        :class="{ active: tab === 'quota' }"
        :aria-selected="tab === 'quota'"
        @click="tab = 'quota'"
      >
        厂商账号额度
      </button>
    </div>

    <!-- Tab 1：调用消耗报表 -->
    <div v-if="tab === 'calls'" class="stack-16">
      <section class="card">
        <div class="toolbar">
          <div class="toolbar-group">
            <div class="segmented" role="group" aria-label="时间区间">
              <button
                v-for="opt in dayOptions"
                :key="opt.value"
                type="button"
                class="segmented-btn"
                :class="{ active: days === opt.value }"
                @click="days = opt.value; loadCalls()"
              >
                {{ opt.label }}
              </button>
            </div>

            <div class="segmented" role="group" aria-label="统计维度">
              <button
                v-for="opt in dimensionOptions"
                :key="opt.value"
                type="button"
                class="segmented-btn"
                :class="{ active: dimension === opt.value }"
                @click="dimension = opt.value; loadCalls()"
              >
                {{ opt.label }}
              </button>
            </div>

            <div style="width: 220px">
              <AppSelect v-model="tokenId" :options="tokenOptions" @change="loadCalls" />
            </div>
          </div>

          <span class="field-hint num" style="margin: 0">
            {{ report.from || '-' }} 至 {{ report.to || '-' }}
          </span>
        </div>

        <div class="card-body">
          <div class="grid-4" style="margin-bottom: 20px">
            <div class="kpi-card">
              <div class="kpi-top"><span>区间消耗总点数</span></div>
              <div class="kpi-value tone-primary">{{ formatNumber(report.total ?? 0) }}</div>
              <div class="kpi-meta"><span>实际识别 {{ formatNumber(report.call_count ?? 0) }} 次</span></div>
            </div>
            <div v-for="cap in capabilityCards" :key="cap.key" class="kpi-card">
              <div class="kpi-top">
                <span>{{ cap.label }}</span>
                <span class="cap-chip">{{ cap.key }}</span>
              </div>
              <div class="kpi-value">{{ formatNumber(cap.value) }}</div>
              <div class="kpi-meta"><span>{{ formatNumber(cap.calls) }} 次调用</span></div>
            </div>
          </div>

          <h2 class="section-title" style="margin-bottom: 12px">每日点数消耗趋势</h2>
          <TrendChart
            v-if="report.total > 0"
            :series="report.series || []"
            :height="220"
            aria-label="每日点数消耗趋势图"
          />
          <div v-else class="empty-state" style="padding: 32px 16px; border: 1px dashed var(--md-outline-variant); border-radius: var(--radius-sm)">
            <h3>该时间区间内没有识别记录</h3>
            <p>可切换更长的时间范围或检查调用方令牌筛选条件。</p>
          </div>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <h2 class="section-title">明细（{{ dimension === 'token' ? '按令牌' : '按业务' }}）</h2>
          <span class="field-hint" style="margin: 0">按消耗点数降序排列</span>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="用量明细表">
          <table class="data-table">
            <thead>
              <tr>
                <th>{{ dimension === 'token' ? '令牌名称' : '业务名称' }}</th>
                <th class="col-num">调用次数</th>
                <th class="col-num">消耗点数</th>
                <th style="width: 240px">占比</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in report.breakdown || []" :key="item.key">
                <td class="cell-primary">{{ item.label }}</td>
                <td class="col-num">{{ formatNumber(item.calls ?? 0) }} 次</td>
                <td class="col-num"><strong>{{ formatNumber(item.value) }}</strong></td>
                <td>
                  <div class="share-cell">
                    <div class="progress-bar">
                      <span :style="{ width: Math.round((item.share || 0) * 100) + '%' }" />
                    </div>
                    <span>{{ Math.round((item.share || 0) * 100) }}%</span>
                  </div>
                </td>
              </tr>
              <tr v-if="!(report.breakdown || []).length">
                <td colspan="4">
                  <div class="empty-state" style="padding: 28px 16px">
                    <p style="margin: 0">暂无明细数据</p>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>

    <!-- Tab 2：厂商账号免费额度 -->
    <div v-else class="stack-16">
      <div class="banner" data-tone="info" style="margin-bottom: 0">
        <div class="banner-content">
          <span>
            当前计费月 <strong class="num">{{ usage.billing_month || '-' }}</strong>，下一次自然月重置日
            <strong class="num">{{ usage.reset_date || '-' }}。</strong>
          </span>
        </div>
      </div>

      <div v-if="(usage.providers || []).length" class="quota-grid">
        <article v-for="p in usage.providers" :key="p.name" class="quota-card">
          <div class="quota-card-head">
            <div>
              <strong class="cell-primary" style="font-size: 15px">{{ p.name }}</strong>
              <span class="cell-sub">{{ providerTypeLabel(p.type) }} · 优先级 {{ p.priority }} · 权重 {{ p.weight }}</span>
            </div>
            <span class="badge" :data-tone="p.enabled ? 'success' : 'neutral'">{{ p.enabled ? '启用中' : '已停用' }}</span>
          </div>

          <div v-for="(q, biz) in p.quotas" :key="biz" class="quota-row-item">
            <div class="quota-row-head">
              <div>
                <span class="cell-primary">{{ capabilityLabel(biz) }}</span>
                <span class="cap-chip" style="margin-left: 6px">{{ biz }}</span>
              </div>
              <span class="num" style="font-size: 12.5px; color: var(--md-ink-secondary)">
                已用 <strong style="color: var(--md-ink)">{{ formatNumber(q.used) }}{{ quotaUnitLabel(q.unit) }}</strong>
                · 剩余 <strong style="color: var(--md-ink)">{{ q.unlimited ? '不限' : formatNumber(q.remaining) + quotaUnitLabel(q.unit) }}</strong>
              </span>
            </div>
            <div class="progress-bar" :class="barClass(q)">
              <span :style="{ width: (q.unlimited ? 100 : barWidth(q)) + '%' }" />
            </div>
            <div style="display: flex; justify-content: space-between; margin-top: 5px; font-size: 12px; color: var(--md-ink-muted)" class="num">
              <span>总额度：{{ q.unlimited ? '不限' : formatNumber(q.limit) + quotaUnitLabel(q.unit) }}</span>
              <span v-if="q.inflight > 0" style="color: var(--md-warn)">预占中：{{ formatNumber(q.inflight) }}{{ quotaUnitLabel(q.unit) }}</span>
              <span v-else>{{ q.unlimited ? '无限量兜底' : `已用 ${barWidth(q)}%` }}</span>
            </div>
          </div>

          <div v-if="!Object.keys(p.quotas || {}).length" class="field-hint">无额度配置</div>
        </article>
      </div>

      <section v-else class="card">
        <div class="empty-state">
          <h3>暂无提供商账号</h3>
          <p>请先在提供商账号页面添加云厂商或本地自建账号。</p>
          <RouterLink to="/providers" class="btn btn-filled btn-sm">前往提供商管理</RouterLink>
        </div>
      </section>
    </div>

    <!-- 清理过期调用流水弹窗 -->
    <AppDialog v-model:open="purgeOpen" title="清理过期调用流水" size="sm" :dismissible="!purgeBusy">
      <div class="banner" data-tone="warning">
        <div class="banner-content">
          <span>该操作将永久删除超过保留天数的历史调用流水，且无法恢复。当前计费月的流水受保护，不会被删除。</span>
        </div>
      </div>
      <div class="field">
        <label class="field-label" for="usage-purge-days">保留最近天数 <span class="req">*</span></label>
        <input id="usage-purge-days" v-model.number="usageRetentionDays" type="number" min="1" step="1">
        <p class="field-hint">早于 {{ usageRetentionDays || 90 }} 天前的流水将被清除。</p>
      </div>

      <template #footer>
        <button type="button" class="btn btn-outlined" autofocus :disabled="purgeBusy" @click="purgeOpen = false">取消</button>
        <button type="button" class="btn btn-danger-filled" :disabled="purgeBusy" @click="confirmPurge">
          {{ purgeBusy ? '清理中…' : '确认清理' }}
        </button>
      </template>
    </AppDialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, inject } from 'vue'
import { get, del } from '../api'
import { CAPABILITIES, capabilityLabel, providerTypeLabel, quotaUnitLabel, formatNumber } from '../labels'
import AppDialog from '../components/AppDialog.vue'
import AppSelect from '../components/AppSelect.vue'
import TrendChart from '../components/TrendChart.vue'

const notify = inject('notify', () => {})

const purgeOpen = ref(false)
const purgeBusy = ref(false)
const usageRetentionDays = ref(90)

const tab = ref('calls')
const days = ref(30)
const dimension = ref('token')
const tokenId = ref('')
const report = ref({})
const tokens = ref([])
const usage = ref({ providers: [] })
const error = ref('')
const loading = ref(false)
let callsSeq = 0

const dayOptions = [
  { value: 7, label: '近 7 天' },
  { value: 30, label: '近 30 天' },
  { value: 90, label: '近 90 天' },
]
const dimensionOptions = [
  { value: 'token', label: '按令牌' },
  { value: 'business', label: '按业务' },
]

const tokenOptions = computed(() => [
  { value: '', label: '全部令牌' },
  ...(tokens.value || []).map((t) => ({ value: t.id, label: `${t.name}（${t.business}）` })),
])

const capabilityCards = computed(() => {
  const byKey = Object.fromEntries((report.value.by_capability || []).map((c) => [c.key, c]))
  return CAPABILITIES.map((c) => ({
    key: c.key,
    label: c.label,
    value: byKey[c.key] ? byKey[c.key].value : 0,
    calls: byKey[c.key] ? byKey[c.key].calls : 0,
  }))
})

function barWidth(q) {
  if (q.unlimited || q.limit == null || !q.limit) return 0
  return Math.max(0, Math.min(100, Math.round((q.used / q.limit) * 100)))
}

function barClass(q) {
  if (q.unlimited) return 'unlimited'
  const p = barWidth(q)
  return p >= 100 ? 'full' : p >= 80 ? 'warn' : ''
}

async function loadCalls() {
  const mine = ++callsSeq
  loading.value = true
  error.value = ''
  try {
    const params = new URLSearchParams({ days: String(days.value), dimension: dimension.value })
    if (tokenId.value !== '') params.set('token_id', String(tokenId.value))
    const data = await get(`/admin/api/usage/calls?${params}`)
    if (mine === callsSeq) report.value = data
  } catch (err) {
    if (mine === callsSeq) error.value = err.message
  } finally {
    if (mine === callsSeq) loading.value = false
  }
}

async function refreshAll() {
  loading.value = true
  error.value = ''
  try {
    const [tokenData, usageData] = await Promise.all([
      get('/admin/api/tokens?limit=500'),
      get('/admin/api/usage'),
    ])
    tokens.value = tokenData.tokens || []
    usage.value = usageData || { providers: [] }
  } catch (err) {
    error.value = err.message
  }
  await loadCalls()
}

async function confirmPurge() {
  purgeBusy.value = true
  try {
    const days = Math.max(1, Number(usageRetentionDays.value) || 90)
    const r = await del(`/admin/api/usage?retention_days=${days}`)
    purgeOpen.value = false
    notify(`已清理 ${r.removed} 条过期调用流水`, 'success')
    await refreshAll()
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    purgeBusy.value = false
  }
}

onMounted(refreshAll)
</script>
