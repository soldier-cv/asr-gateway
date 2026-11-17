<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19V5"></path><path d="M4 19h16"></path><path d="M8 16v-5"></path><path d="M12 16V8"></path><path d="M16 16v-8"></path></svg>
      用量
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>

    <h3>厂商额度</h3>
    <div class="scroll"><table>
      <thead><tr><th>账号</th><th>能力</th><th>已用</th><th>额度</th><th>剩余</th><th>重置日</th></tr></thead>
      <tbody>
        <tr v-for="(q, biz) in providerQuotas" :key="q.name + biz">
          <td>{{ q.name }}</td><td>{{ biz }}</td>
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

    <h3>令牌</h3>
    <div class="scroll"><table>
      <thead><tr><th>名称</th><th>业务</th><th>已用</th><th>上限</th><th>剩余</th><th>重置日</th></tr></thead>
      <tbody>
        <tr v-for="row in tokens" :key="row.id">
          <td>{{ row.name }}</td><td>{{ row.business }}</td><td>{{ row.used }}</td>
          <td>{{ row.monthly_limit == null ? '不限' : row.monthly_limit }}</td>
          <td>{{ row.remaining == null ? '不限' : row.remaining }}</td><td>{{ row.reset_date }}</td>
        </tr>
        <tr v-if="!tokens.length"><td colspan="6">暂无令牌</td></tr>
      </tbody>
    </table></div>

    <h3>业务</h3>
    <div class="scroll"><table>
      <thead><tr><th>业务</th><th>令牌数</th><th>已用</th><th>上限</th><th>剩余</th><th>重置日</th></tr></thead>
      <tbody>
        <tr v-for="row in businesses" :key="row.business">
          <td>{{ row.business }}</td><td>{{ row.token_count }}</td><td>{{ row.used }}</td>
          <td>{{ row.limit == null ? '不限' : row.limit }}</td>
          <td>{{ row.remaining == null ? '不限' : row.remaining }}</td><td>{{ row.reset_date }}</td>
        </tr>
        <tr v-if="!businesses.length"><td colspan="6">暂无业务</td></tr>
      </tbody>
    </table></div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { get } from '../api'

const report = ref({})
const error = ref('')
const tokens = computed(() => report.value.tokens || [])
const businesses = computed(() => report.value.businesses || [])
const providerQuotas = computed(() => {
  const out = []
  for (const p of report.value.providers || []) {
    for (const [biz, q] of Object.entries(p.quotas || {})) out.push({ name: p.name, biz, ...q })
  }
  return out
})
function unit(u) { return u === 'count' ? '次' : '小时' }
function barWidth(q) {
  if (q.unlimited || q.limit == null || !q.limit) return 0
  return Math.max(0, Math.min(100, Math.round((q.used / q.limit) * 100)))
}
function barClass(q) { const p = barWidth(q); return p >= 100 ? 'full' : p >= 80 ? 'warn' : '' }

onMounted(async () => {
  try { report.value = await get('/usage') } catch (err) { error.value = err.message }
})
</script>
