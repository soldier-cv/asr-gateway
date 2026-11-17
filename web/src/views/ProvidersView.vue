<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="6" rx="2"></rect><rect x="3" y="14" width="18" height="6" rx="2"></rect></svg>
      提供商
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>
    <div class="scroll"><table>
      <thead><tr><th>名称</th><th>类型</th><th>优先级</th><th>权重</th><th>能力</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>
        <tr v-for="p in rows" :key="p.name">
          <td>{{ p.name }}</td><td>{{ p.type }}</td><td>{{ p.priority }}</td><td>{{ p.weight }}</td>
          <td>
            <span v-for="cap in p.capabilities" :key="cap" class="scope-tag">{{ capabilityLabel(cap) }} <small>{{ cap }}</small></span>
          </td>
          <td><span class="badge" :data-tone="p.enabled ? 'success' : 'neutral'">{{ p.enabled ? '启用' : '停用' }}</span></td>
          <td><button type="button" :disabled="busy[p.name]" @click="probe(p)">测活</button></td>
        </tr>
        <tr v-if="!rows.length"><td colspan="7">暂无账号</td></tr>
      </tbody>
    </table></div>
    <div class="actions">
      <button type="button" @click="reload">重新加载配置</button>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, post } from '../api'
import { capabilityLabel } from '../labels'

const emit = defineEmits(['flash'])
const rows = ref([])
const busy = reactive({})
const error = ref('')

async function load() {
  try {
    const cfg = await get('/admin/api/config')
    rows.value = cfg.providers || []
  } catch (err) { error.value = err.message }
}
async function probe(p) {
  busy[p.name] = true
  try {
    const r = await post(`/admin/api/providers/${encodeURIComponent(p.name)}/probe`)
    emit('flash', `${p.name}：${r.ok ? '正常' : '异常 - ' + (r.detail || '')}`)
  } catch (err) { emit('flash', err.message) }
  finally { busy[p.name] = false }
}
async function reload() {
  try {
    await get('/health')
    emit('flash', '已重新加载（按 mtime/版本检测）')
    await load()
  } catch (err) { emit('flash', err.message) }
}
onMounted(load)
</script>
