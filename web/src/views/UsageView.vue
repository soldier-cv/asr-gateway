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
          <AppSelect v-model="days" :options="dayOptions" @change="loadCalls" />
        </label>
        <label>统计维度
          <AppSelect v-model="dimension" :options="dimensionOptions" @change="loadCalls" />
        </label>
        <label>令牌
          <AppSelect v-model="tokenId" :options="tokenOptions" @change="loadCalls" />
        </label>
      </div>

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
          <tr v-if="!(report.breakdown || []).length"><td colspan="3">暂无数据</td></tr>
        </tbody>
      </table></div>
    </div>

    <!-- 厂商额度：一个厂商一张卡片，卡内按能力分多行 -->
    <div v-else class="usage-panel">
      <div class="quota-grid">
        <div v-for="p in usage.providers" :key="p.name" class="quota-card">
          <div class="quota-card-head">
            <b>{{ p.name }}</b>
            <span class="quota-card-type">{{ p.type }}</span>
            <span class="badge" :data-tone="p.enabled ? 'success' : 'neutral'">{{ p.enabled ? '启用' : '停用' }}</span>
          </div>
          <div class="quota-line" v-for="(q, biz) in p.quotas" :key="biz">
            <div class="quota-line-top">
              <span class="quota-biz">{{ capabilityLabel(biz) }} <small>{{ biz }}</small></span>
              <span class="quota-figures">
                <span>已用 <b>{{ q.used }}{{ unit(q.unit) }}</b></span>
                <span>额度 <b>{{ q.unlimited ? '不限' : q.limit + unit(q.unit) }}</b></span>
                <span>剩余 <b>{{ q.unlimited ? '不限' : q.remaining + unit(q.unit) }}</b></span>
              </span>
            </div>
            <div class="bar" :class="barClass(q)"><span :style="{ width: barWidth(q) + '%' }"></span></div>
          </div>
          <div v-if="!Object.keys(p.quotas || {}).length" class="quota-empty">无额度配置</div>
        </div>
        <div v-if="!usage.providers || !usage.providers.length" class="quota-empty">暂无账号</div>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { get } from '../api'
import { capabilityLabel } from '../labels'
import AppSelect from '../components/AppSelect.vue'

const tab = ref('calls')
const days = ref(30)
const dimension = ref('token')
const tokenId = ref('')
const report = ref({})
const tokens = ref([])
const usage = ref({})
const error = ref('')
const loading = ref(false)

const dayOptions = [{ value: 7, label: '近 7 天' }, { value: 30, label: '近 30 天' }, { value: 90, label: '近 90 天' }]
const dimensionOptions = [{ value: 'token', label: '按令牌' }, { value: 'business', label: '按业务' }]
const tokenOptions = computed(() => [{ value: '', label: '全部令牌' }].concat(
  (tokens.value || []).map((t) => ({ value: t.id, label: `${t.name}（${t.business}）` }))
))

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
