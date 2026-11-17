<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4h16v16H4z"></path><path d="M8 9h8M8 13h8M8 17h5"></path></svg>
      日志审计
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>
    <div class="actions" style="margin-bottom:8px">
      <label style="margin:0">保留天数 <input v-model.number="days" type="number" min="1" style="width:80px"></label>
      <button type="button" @click="purge">清理过期日志</button>
      <button type="button" @click="load">刷新</button>
    </div>
    <div class="scroll"><table>
      <thead><tr><th>时间</th><th>操作者</th><th>事件</th><th>结果</th><th>对象</th></tr></thead>
      <tbody>
        <tr v-for="(row, i) in items" :key="i">
          <td>{{ formatTime(row.created_at) }}</td><td>{{ row.actor }}</td>
          <td>{{ row.action }}</td><td>{{ row.outcome }}</td><td>{{ row.target || '' }}</td>
        </tr>
        <tr v-if="!items.length"><td colspan="5">暂无记录</td></tr>
      </tbody>
    </table></div>
  </section>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { get, del } from '../api'

const emit = defineEmits(['flash'])
const items = ref([])
const days = ref(30)
const error = ref('')

function formatTime(ts) {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString('zh-CN')
}
async function load() {
  try {
    const data = await get('/admin/api/audit?limit=100')
    items.value = data.items || []
  } catch (err) { error.value = err.message }
}
async function purge() {
  try {
    const r = await del(`/admin/api/audit?retention_days=${days.value || 30}`)
    emit('flash', `已清理 ${r.removed} 条过期日志`)
    await load()
  } catch (err) { error.value = err.message }
}
onMounted(load)
</script>
