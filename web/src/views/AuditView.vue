<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4h16v16H4z"></path><path d="M8 9h8M8 13h8M8 17h5"></path></svg>
      日志审计
    </h2>
    <p class="error-box" v-if="error">{{ error }}</p>

    <div class="filters">
      <label>时间范围
        <AppSelect v-model="range" :options="rangeOptions" @change="load" />
      </label>
      <label>操作者<input v-model="actor" type="text" placeholder="用户名" @change="load"></label>
      <label>事件
        <AppSelect v-model="action" :options="actionSelectOptions" @change="load" />
      </label>
      <button type="button" class="ghost" @click="load">查询</button>
    </div>

    <div class="list-head">
      <h3>事件记录</h3>
      <span class="muted-count">显示最近 {{ items.length }} 条</span>
      <div class="retention">
        <label>保留天数 <input v-model.number="days" type="number" min="1" style="width:76px"></label>
        <button type="button" class="danger" @click="purge">{{ armed ? '确认清理' : '清理过期日志' }}</button>
        <button type="button" class="ghost" @click="armed = false" v-if="armed">取消</button>
      </div>
    </div>

    <div v-if="!items.length" class="empty">没有符合条件的日志。</div>
    <div class="scroll"><table>
      <thead><tr><th>时间</th><th>操作者</th><th>事件</th><th>结果</th><th>对象</th><th>来源 IP</th></tr></thead>
      <tbody>
        <tr v-for="item in items" :key="item.id">
          <td class="nowrap">{{ formatTime(item.created_at) }}</td>
          <td>{{ item.actor }}</td>
          <td>{{ actionLabel(item.action) }}<div class="note" v-if="item.action">{{ item.action }}</div></td>
          <td><span class="badge" :data-tone="tone(item.outcome)">{{ outcomeLabel(item.outcome) }}</span></td>
          <td>{{ item.target || '—' }}</td>
          <td class="nowrap">{{ item.ip || '—' }}</td>
        </tr>
      </tbody>
    </table></div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { get, del } from '../api'
import { AUDIT_ACTIONS, actionLabel, outcomeLabel, formatTime } from '../labels'
import AppSelect from '../components/AppSelect.vue'

const emit = defineEmits(['flash'])
const items = ref([])
const days = ref(30)
const range = ref(7)
const actor = ref('')
const action = ref('')
const armed = ref(false)
const error = ref('')

const rangeOptions = [
  { value: 1, label: '近 24 小时' }, { value: 7, label: '近 7 天' },
  { value: 30, label: '近 30 天' }, { value: 0, label: '全部' },
]
const actionOptions = computed(() => Object.entries(AUDIT_ACTIONS).map(([key, label]) => ({ key, label })))
const actionSelectOptions = computed(() => [{ value: '', label: '全部事件' }].concat(
  actionOptions.value.map((o) => ({ value: o.key, label: o.label }))
))

function tone(outcome) {
  return outcome === 'ok' ? 'success' : outcome === 'denied' ? 'warning' : 'error'
}

async function load() {
  error.value = ''
  try {
    const params = new URLSearchParams({ limit: '300' })
    if (range.value > 0) params.set('since', String(Math.floor(Date.now() / 1000) - range.value * 86400))
    if (actor.value.trim()) params.set('actor', actor.value.trim())
    if (action.value) params.set('action', action.value)
    const data = await get(`/admin/api/audit?${params}`)
    items.value = data.items || []
  } catch (err) { error.value = err.message }
}

async function purge() {
  if (!armed.value) { armed.value = true; return }
  try {
    const r = await del(`/admin/api/audit?retention_days=${days.value || 30}`)
    emit('flash', `已清理 ${r.removed} 条过期日志`)
    armed.value = false
    await load()
  } catch (err) {
    armed.value = false
    error.value = err.message
  }
}

onMounted(load)
</script>
