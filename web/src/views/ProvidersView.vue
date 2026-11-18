<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="6" rx="2"></rect><rect x="3" y="14" width="18" height="6" rx="2"></rect></svg>
      提供商
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>

    <div class="actions" style="justify-content:flex-end">
      <button type="button" @click="reload">重新加载配置</button>
      <button type="button" class="primary" @click="openNew">+ 新增账号</button>
    </div>

    <div class="scroll"><table>
      <thead><tr>
        <th>名称</th><th>类型</th><th>优先级</th><th>权重</th><th>能力</th><th>状态</th><th>操作</th>
      </tr></thead>
      <tbody>
        <tr v-for="p in rows" :key="p.name">
          <td><b>{{ p.name }}</b></td>
          <td>{{ p.type }}</td>
          <td>{{ p.priority }}</td>
          <td>{{ p.weight }}</td>
          <td>
            <span v-for="cap in p.capabilities" :key="cap" class="scope-tag">{{ capabilityLabel(cap) }} <small>{{ cap }}</small></span>
          </td>
          <td><span class="badge" :data-tone="p.enabled ? 'success' : 'neutral'">{{ p.enabled ? '启用' : '停用' }}</span></td>
          <td>
            <div class="row-actions">
              <button type="button" @click="toggle(p)">{{ p.enabled ? '停用' : '启用' }}</button>
              <button type="button" @click="openEdit(p)">编辑</button>
              <button type="button" :disabled="busy[p.name]" @click="probe(p)">测活</button>
              <button type="button" class="danger" @click="remove(p, $event)">{{ armed[p.name] ? '确认删除' : '删除' }}</button>
            </div>
          </td>
        </tr>
        <tr v-if="!rows.length"><td colspan="7">暂无账号</td></tr>
      </tbody>
    </table></div>

    <div v-if="dialogOpen" class="modal">
      <div class="dialog" role="dialog" aria-modal="true" :aria-label="editing ? '编辑账号' : '新增账号'">
        <h2>{{ editing ? '编辑账号' : '新增账号' }}</h2>
        <p class="error-box" v-if="dialogError">{{ dialogError }}</p>
        <div class="grid-2">
          <div><label>名称</label><input v-model="form.name" type="text" placeholder="例如 tencent-acc1"></div>
          <div>
            <label>类型</label>
            <select v-model="form.type"><option value="tencent">tencent</option><option value="local">local</option></select>
          </div>
          <div><label>优先级（小者优先）</label><input v-model.number="form.priority" type="number"></div>
          <div><label>权重</label><input v-model.number="form.weight" type="number" step="0.1"></div>
        </div>

        <h3>可用能力</h3>
        <div class="scopes">
          <label v-for="cap in caps" :key="cap" class="cap-check">
            <input type="checkbox" v-model="form.caps[cap]"> {{ capabilityLabel(cap) }} <small>{{ cap }}</small>
          </label>
        </div>

        <h3>密钥引用</h3>
        <input v-model="form.secrets" type="text" placeholder="env / env:TENCENT_2 / secrets/xxx.env">

        <h3>额度（按业务）</h3>
        <div class="quota-rows">
          <div v-for="cap in caps" :key="cap" class="quota-row">
            <span class="quota-name">{{ capabilityLabel(cap) }} <small>{{ cap }}</small></span>
            <select v-model="form.quota[cap].unit"><option value="count">次</option><option value="hour">小时</option></select>
            <input v-model.number="form.quota[cap].monthly" type="number" min="0" step="1" :disabled="form.quota[cap].unlimited">
            <label class="inline"><input type="checkbox" v-model="form.quota[cap].unlimited"> 不限</label>
          </div>
        </div>

        <label class="inline" style="margin-top:14px"><input type="checkbox" v-model="form.enabled"> 启用该账号</label>

        <div class="actions">
          <button type="button" class="primary" :disabled="saving" @click="commit">保存</button>
          <button type="button" @click="dialogOpen = false">取消</button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, put, post } from '../api'
import { capabilityLabel, CAPABILITIES } from '../labels'

const emit = defineEmits(['flash'])
const caps = CAPABILITIES.map((c) => c.key)
const rows = ref([])
const busy = reactive({})
const armed = reactive({})
const error = ref('')
const dialogOpen = ref(false)
const dialogError = ref('')
const editing = ref(null)      // 原始 provider 对象（保留 options/index）
const saving = ref(false)
const form = reactive(emptyForm())

function emptyForm() {
  const q = {}
  for (const c of caps) q[c] = { unit: c === 'short' ? 'count' : 'hour', monthly: c === 'short' ? 5000 : 5, unlimited: false }
  return { name: '', type: 'tencent', enabled: true, priority: 10, weight: 1, secrets: '',
           caps: { short: false, file: false, stream: false }, quota: q }
}

function toForm(p) {
  const f = emptyForm()
  f.name = p.name || ''
  f.type = p.type || 'tencent'
  f.enabled = p.enabled !== false
  f.priority = p.priority ?? 10
  f.weight = p.weight ?? 1
  f.secrets = p.secrets || ''
  for (const c of caps) {
    f.caps[c] = (p.capabilities || []).includes(c)
    const q = (p.quota || {})[c]
    if (q) {
      f.quota[c] = { unit: q.unit || 'count', monthly: q.monthly ?? 0, unlimited: !!q.unlimited }
    }
  }
  return f
}

function fromForm(base) {
  const quota = {}
  const capabilities = []
  for (const c of caps) {
    if (form.caps[c]) capabilities.push(c)
    quota[c] = form.quota[c].unlimited
      ? { unit: form.quota[c].unit, unlimited: true }
      : { unit: form.quota[c].unit, monthly: Number(form.quota[c].monthly) }
  }
  return {
    ...(base || {}),
    name: form.name.trim(),
    type: form.type,
    enabled: !!form.enabled,
    priority: Number(form.priority),
    weight: Number(form.weight),
    secrets: form.secrets.trim() || null,
    capabilities,
    quota,
  }
}

async function load() {
  try {
    const cfg = await get('/admin/api/config')
    rows.value = cfg.providers || []
  } catch (err) { error.value = err.message }
}

// 整体保存：保留 settings，只替换 providers 列表
async function saveAll(next) {
  const cfg = await get('/admin/api/config')
  await put('/admin/api/config', { settings: cfg.settings, providers: next })
  await load()
}

function openNew() {
  editing.value = null
  Object.assign(form, emptyForm())
  for (const c of caps) form.quota[c] = { unit: c === 'short' ? 'count' : 'hour', monthly: c === 'short' ? 5000 : 5, unlimited: false }
  dialogError.value = ''
  dialogOpen.value = true
}
function openEdit(p) {
  editing.value = p
  const f = toForm(p)
  Object.assign(form, f)
  dialogError.value = ''
  dialogOpen.value = true
}
async function commit() {
  dialogError.value = ''
  if (!form.name.trim()) { dialogError.value = '请填写名称'; return }
  if (!caps.some((c) => form.caps[c])) { dialogError.value = '至少选择一种能力'; return }
  if (rows.value.some((p) => p.name === form.name.trim() && (!editing.value || p.name !== editing.value.name))) {
    dialogError.value = '该名称已存在'; return
  }
  saving.value = true
  try {
    const next = rows.value.map((p) => (editing.value && p.name === editing.value.name ? fromForm(p) : p))
    if (!editing.value) next.push(fromForm(null))
    await saveAll(next)
    emit('flash', editing.value ? '账号已更新' : '账号已新增')
    dialogOpen.value = false
  } catch (err) { dialogError.value = err.message }
  finally { saving.value = false }
}
async function toggle(p) {
  try {
    await saveAll(rows.value.map((x) => (x.name === p.name ? { ...x, enabled: !x.enabled } : x)))
    emit('flash', `${p.name} 已${p.enabled ? '停用' : '启用'}`)
  } catch (err) { error.value = err.message }
}
async function remove(p, event) {
  if (!armed[p.name]) { armed[p.name] = true; event.target.textContent = '确认删除'; return }
  try {
    await saveAll(rows.value.filter((x) => x.name !== p.name))
    emit('flash', `${p.name} 已删除`)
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
