<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="8" cy="12" r="3"></circle><path d="M11 12h10l-2 2 2 2h-3"></path></svg>
      令牌
    </h2>
    <p class="error-box" v-if="error">{{ error }}</p>

    <form @submit.prevent="issue">
      <div class="grid">
        <div><label>名称</label><input v-model="form.name" type="text" required maxlength="64"></div>
        <div><label>业务</label><input v-model="form.business" type="text" required maxlength="64"></div>
        <div><label>月度上限（次）</label><input v-model="form.monthly_limit" type="number" min="0" step="1" placeholder="不限"></div>
        <div><label>实时并发</label><input v-model.number="form.max_concurrent_stream" type="number" min="0" step="1" required></div>
      </div>
      <div style="margin-top:12px">
        <label>范围</label>
        <div class="scopes">
          <label v-for="s in allScopes" :key="s"><input type="checkbox" :value="s" v-model="form.scopes"> {{ s }}</label>
        </div>
      </div>
      <div class="actions"><button class="primary" type="submit" :disabled="busy">发放</button></div>
    </form>

    <div class="scroll">
      <table>
        <thead><tr><th>名称</th><th>前缀</th><th>业务</th><th>范围</th><th>用量</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="row in rows" :key="row.id">
            <td>{{ row.name }}</td>
            <td><code>{{ row.key_prefix }}</code></td>
            <td>{{ row.business }}</td>
            <td>
              <label v-for="s in allScopes" :key="s" style="display:inline-flex;gap:4px;margin-right:8px">
                <input type="checkbox" :checked="(row.scopes || []).includes(s)" @change="toggleScope(row, s, $event)"> {{ s }}
              </label>
            </td>
            <td>
              {{ row.used }} / {{ limitText(row) }}<br>剩余 {{ remainText(row) }}
              <div class="bar" :class="barClass(row)"><span :style="{ width: barWidth(row) + '%' }"></span></div>
              <span class="note">重置日 {{ row.reset_date }}</span>
            </td>
            <td>{{ row.enabled ? '启用' : '停用' }}<br><span class="note">最近使用 {{ row.last_used_at || '无' }}</span></td>
            <td>
              <div class="row-actions">
                <input v-model.number="drafts[row.id].limit" type="number" min="0" step="1" placeholder="不限">
                <input v-model.number="drafts[row.id].concurrent" type="number" min="0" step="1">
                <button type="button" @click="save(row)">保存</button>
                <button type="button" @click="toggle(row)">{{ row.enabled ? '停用' : '启用' }}</button>
                <button type="button" class="danger" @click="revoke(row, $event)">{{ armed[row.id] ? '确认吊销' : '吊销' }}</button>
              </div>
            </td>
          </tr>
          <tr v-if="!rows.length"><td colspan="7">暂无令牌</td></tr>
        </tbody>
      </table>
    </div>

    <div v-if="secret" class="modal">
      <div class="dialog" role="dialog" aria-modal="true">
        <h2>请保存明文</h2>
        <p class="note">关闭后无法再次查看。</p>
        <code class="secret">{{ secret }}</code>
        <div class="actions">
          <button type="button" class="primary" @click="copySecret">{{ copied ? '已复制' : '复制' }}</button>
          <button type="button" @click="secret = ''">关闭</button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, post, patch, del } from '../api'

const emit = defineEmits(['flash'])
const allScopes = ['short', 'file', 'stream']
const rows = ref([])
const drafts = reactive({})
const armed = reactive({})
const error = ref('')
const busy = ref(false)
const secret = ref('')
const copied = ref(false)
const form = reactive({ name: '', business: '', monthly_limit: null, max_concurrent_stream: 1, scopes: [...allScopes] })

function limitText(r) { return r.unlimited || r.monthly_limit == null ? '不限' : String(r.monthly_limit) }
function remainText(r) { return r.unlimited || r.remaining == null ? '不限' : String(r.remaining) }
function barWidth(r) {
  if (r.unlimited || r.monthly_limit == null || !r.monthly_limit) return 0
  return Math.max(0, Math.min(100, Math.round((r.used / r.monthly_limit) * 100)))
}
function barClass(r) {
  const p = barWidth(r)
  return p >= 100 ? 'full' : p >= 80 ? 'warn' : ''
}
function toggleScope(row, scope, event) {
  const set = new Set(row.scopes || [])
  if (event.target.checked) set.add(scope); else set.delete(scope)
  row.scopes = [...set]
}

async function load() {
  try {
    const data = await get('/admin/api/tokens?limit=500')
    rows.value = data.tokens || []
    for (const r of rows.value) {
      drafts[r.id] = { limit: r.monthly_limit, concurrent: r.max_concurrent_stream }
    }
  } catch (err) { error.value = err.message }
}

async function issue() {
  error.value = ''
  busy.value = true
  try {
    const created = await post('/admin/api/tokens', {
      name: form.name,
      business: form.business,
      scopes: form.scopes,
      monthly_limit: form.monthly_limit === '' || form.monthly_limit == null ? null : Number(form.monthly_limit),
      max_concurrent_stream: Number(form.max_concurrent_stream),
    })
    secret.value = created.token || ''
    copied.value = false
    form.name = ''; form.business = ''; form.monthly_limit = null
    emit('flash', '令牌已发放')
    await load()
  } catch (err) { error.value = err.message }
  finally { busy.value = false }
}

async function save(row) {
  try {
    await patch(`/admin/api/tokens/${row.id}`, {
      scopes: row.scopes || [],
      monthly_limit: drafts[row.id].limit === '' || drafts[row.id].limit == null ? null : Number(drafts[row.id].limit),
      max_concurrent_stream: Number(drafts[row.id].concurrent),
    })
    emit('flash', '已保存')
    await load()
  } catch (err) { error.value = err.message }
}
async function toggle(row) {
  try {
    await patch(`/admin/api/tokens/${row.id}`, { enabled: !row.enabled })
    await load()
  } catch (err) { error.value = err.message }
}
async function revoke(row, event) {
  if (!armed[row.id]) { armed[row.id] = true; event.target.textContent = '确认吊销'; return }
  try {
    await del(`/admin/api/tokens/${row.id}`)
    emit('flash', '已吊销')
    await load()
  } catch (err) { error.value = err.message }
}
async function copySecret() {
  try { await navigator.clipboard.writeText(secret.value); copied.value = true } catch { /* 忽略 */ }
}

onMounted(load)
</script>
