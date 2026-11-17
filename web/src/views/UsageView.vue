<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19V5"></path><path d="M4 19h16"></path><path d="M8 16v-5"></path><path d="M12 16V8"></path><path d="M16 16v-8"></path></svg>
      用量
    </h2>
    <p class="error-box" v-if="error">{{ error }}</p>

    <div class="tabs" role="tablist">
      <button type="button" role="tab" :aria-selected="tab === 'calls'" :class="{ active: tab === 'calls' }" @click="tab = 'calls'">调用用量</button>
      <button type="button" role="tab" :aria-selected="tab === 'quota'" :class="{ active: tab === 'quota' }" @click="tab = 'quota'">厂商额度</button>
    </div>

    <!-- 调用用量：按时间区间 + 维度查看 -->
    <div v-if="tab === 'calls'" class="usage-panel">
      <div class="filters">
        <label>时间区间
          <select v-model.number="days" @change="loadCalls"><option :value="7">近 7 天</option><option :value="30">近 30 天</option><option :value="90">近 90 天</option></select>
        </label>
        <label>统计维度
          <select v-model="dimension" @change="loadCalls"><option value="token">按令牌</option><option value="business">按业务</option></select>
        </label>
        <label>令牌
          <select v-model="tokenId" @change="loadCalls">
            <option value="">全部令牌</option>
            <option v-for="t in tokens" :key="t.id" :value="t.id">{{ t.name }}（{{ t.business }}）</option>
          </select>
        </label>
      </div>

      <p class="note">统计口径：成功调用次数（token_usage 流水），与「厂商额度」标签页展示的月度配额是两套独立数据。</p>

      <div class="summary-row">
        <div class="summary-card"><span>区间内总调用</span><b>{{ report.total ?? '—' }}</b><small>{{ report.from }} 至 {{ report.to }}</small></div>
        <div class="summary-card" v-for="cap in report.by_capability" :key="cap.key">
          <span>{{ capabilityLabel(cap.key) }}</span><b>{{ cap.value }}</b><small>{{ cap.key }}</small>
        </div>
      </div>

      <h3>每日趋势</h3>
      <div v-if="report.total" class="trend">
        <div class="trend-col" v-for="point in points" :key="point.date" :title="`${point.date}：${point.value} 次`">
          <div class="trend-bar" :style="{ height: point.pct + '%' }"></div>
        </div>
      </div>
      <div v-else class="empty">该时间区间内没有调用记录。</div>
      <div class="trend-axis" v-if="report.total"><span>{{ report.from }}</span><span>{{ report.to }}</span></div>

      <h3>明细（{{ dimension === 'token' ? '按令牌' : '按业务' }}）</h3>
      <div class="scroll"><table>
        <thead><tr><th>{{ dimension === 'token' ? '令牌' : '业务' }}</th><th>调用次数</th><th>占比</th></tr></thead>
        <tbody>
          <tr v-for="item in report.breakdown" :key="item.key">
            <td>{{ item.label }}</td>
            <td class="oc-num">{{ item.value }}</td>
            <td>
              <div class="share"><div class="bar"><span :style="{ width: Math.round(item.share * 100) + '%' }"></span></div><small>{{ Math.round(item.share * 100) }}%</small></div>
            </td>
          </tr>
          <tr v-if="!report.breakdown.length"><td colspan="3">暂无数据</td></tr>
        </tbody>
      </table></div>
    </div>

    <!-- 厂商额度：月度配额快照 -->
    <div v-else class="usage-panel">
      <p class="note">各厂商账号的当月额度快照。本地逐笔记账，每日与厂商远端对账取较大值；每月 1 日重置。</p>
      <div class="scroll"><table>
        <thead><tr><th>账号</th><th>能力</th><th>已用</th><th>额度</th><th>剩余</th><th>重置日</th></tr></thead>
        <tbody>
          <tr v-for="(q, biz) in providerQuotas" :key="q.name + biz">
            <td>{{ q.name }}</td><td>{{ capabilityLabel(biz) }}</td>
            <td>{{ q.used }}{{ unit(q.unit) }}</td>
            <td>{{ q.unlimited ? '不限' : q.limit + unit(q.unit) }}</td>
            <td>{{ q.unlimited ? '不限' : q.remaining + unit(q.unit) }}
              <div class="bar" :class="barClass(q)"><span :style="{ width: barWidth(q) + '%' }"></span></div>
            </td>
            <td>{{ q.reset_date }}</td>
          </tr>
          <tr v-if="!providerQuotas.length"><td colspan="6">暂无账号</td></tr>
        </tbody>
      </table></div>
    </div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { get } from '../api'
import { capabilityLabel } from '../labels'

const tab = ref('calls')
const days = ref(30)
const dimension = ref('token')
const tokenId = ref('')
const report = ref({})
const tokens = ref([])
const usage = ref({})
const error = ref('')
const loading = ref(false)

const providerQuotas = computed(() => {
  const out = []
  for (const p of usage.value.providers || []) {
    for (const [biz, q] of Object.entries(p.quotas || {})) out.push({ name: p.name, biz, ...q })
  }
  return out
})

const maxValue = computed(() => Math.max(1, ...(report.value.series || []).map((p) => p.value)))
const points = computed(() => (report.value.series || []).map((p) => ({
  ...p,
  pct: Math.max(2, Math.round((p.value / maxValue.value) * 100)),
})))

function unit(u) { return u === 'count' ? '次' : '小时' }
function barWidth(q) {
  if (q.unlimited || q.limit == null || !q.limit) return 0
  return Math.max(0, Math.min(100, Math.round((q.used / q.limit) * 100)))
}
function barClass(q) { const p = barWidth(q); return p >= 100 ? 'full' : p >= 80 ? 'warn' : '' }

async function loadCalls() {
  loading.value = true
  error.value = ''
  try {
    const params = new URLSearchParams({ days: String(days.value), dimension: dimension.value })
    if (tokenId.value) params.set('token_id', String(tokenId.value))
    report.value = await get(`/admin/api/usage/calls?${params}`)
  } catch (err) { error.value = err.message }
  finally { loading.value = false }
}

onMounted(async () => {
  try {
    const [tokenData, usageData] = await Promise.all([
      get('/admin/api/tokens?limit=500'),
      get('/usage'),
    ])
    tokens.value = tokenData.tokens || []
    usage.value = usageData || {}
  } catch (err) { error.value = err.message }
  await loadCalls()
})
</script>
