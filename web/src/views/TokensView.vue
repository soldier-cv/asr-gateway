<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="8" cy="12" r="3"></circle><path d="M11 12h10l-2 2 2 2h-3"></path></svg>
      令牌
    </h2>
    <p class="error-box" v-if="error">{{ error }}</p>

    <form class="issue-form" @submit.prevent="issue">
      <div class="issue-form-title">发放新令牌</div>
      <div class="grid">
        <div><label>令牌名称</label><input v-model="form.name" type="text" required maxlength="64" placeholder="例如：采数盒"></div>
        <div><label>所属业务</label><input v-model="form.business" type="text" required maxlength="64" placeholder="用于归类与统计"></div>
        <div><label>月度额度（点，留空不限）</label><input v-model="form.monthly_limit" type="number" min="0" step="1" placeholder="不限"></div>
        <div><label>实时并发上限</label><input v-model.number="form.max_concurrent_stream" type="number" min="0" step="1" required></div>
      </div>
      <div class="scope-picker">
        <label class="scope-picker-title">可用能力</label>
        <div class="scopes">
          <label v-for="cap in CAPABILITIES" :key="cap.key" class="scope-check">
            <input type="checkbox" :value="cap.key" v-model="form.scopes">
            <span>{{ cap.label }}</span><small>{{ cap.key }}</small>
          </label>
        </div>
      </div>
      <div class="actions"><button class="primary" type="submit" :disabled="busy">发放令牌</button></div>
    </form>

    <div class="list-head">
      <h3>已发放令牌</h3>
      <span class="muted-count">共 {{ rows.length }} 枚</span>
      <button type="button" class="ghost" @click="load">刷新</button>
    </div>

    <div v-if="!rows.length" class="empty">还没有令牌。用上面的表单发放第一枚。</div>

    <div class="token-list">
      <article v-for="row in rows" :key="row.id" class="token-card">
        <div class="token-head">
          <div class="token-title">
            <strong>{{ row.name }}</strong>
            <span class="badge" :data-tone="row.enabled ? 'success' : 'neutral'">
              {{ row.enabled ? '启用中' : '已停用' }}
            </span>
          </div>
          <div class="token-actions">
            <button type="button" class="ghost" @click="toggleEdit(row)">
              {{ editing === row.id ? '收起' : '编辑' }}
            </button>
            <button type="button" class="ghost" @click="toggle(row)">
              {{ row.enabled ? '停用' : '启用' }}
            </button>
            <button type="button" class="danger" @click="revoke(row)">
              {{ armed[row.id] ? '确认吊销' : '吊销' }}
            </button>
          </div>
        </div>

        <div class="token-meta">
          <div><span class="meta-label">业务</span><span class="meta-value">{{ row.business }}</span></div>
          <div>
            <span class="meta-label">密钥前缀</span>
            <code class="prefix">{{ row.key_prefix }}…</code>
            <span class="meta-hint">仅前 8 位，完整密钥只在发放时显示一次</span>
          </div>
        </div>

        <div class="token-scopes">
          <span class="meta-label">可用能力</span>
          <span v-for="cap in row.scopes" :key="cap" class="scope-tag">{{ capabilityLabel(cap) }} <small>{{ cap }}</small></span>
          <span v-if="!row.scopes.length" class="meta-hint">无</span>
        </div>

        <div class="token-usage">
          <div class="usage-line">
            <span class="meta-label">本月用量</span>
            <strong>{{ row.used }}</strong> / <span>{{ row.unlimited ? '不限' : row.monthly_limit + ' 点' }}</span>
            <span v-if="row.inflight" class="inflight">进行中 {{ row.inflight }}</span>
          </div>
          <div class="bar" :class="barClass(row)"><span :style="{ width: barWidth(row) + '%' }"></span></div>
          <div class="usage-foot">
            <span>重置日 {{ row.reset_date }}</span>
            <span>最近使用 {{ formatTime(row.last_used_at) }}</span>
            <span v-if="row.active_streams">实时会话 {{ row.active_streams }}</span>
          </div>
        </div>

        <div v-if="editing === row.id" class="editor">
          <div class="editor-title">编辑令牌设置</div>
          <div class="grid">
            <div>
              <label>月度额度（点，留空为不限）</label>
              <input v-model="drafts[row.id].limit" type="number" min="0" step="1" placeholder="不限">
            </div>
            <div>
              <label>实时并发上限</label>
              <input v-model.number="drafts[row.id].concurrent" type="number" min="0" step="1">
            </div>
          </div>
          <div class="scope-picker">
            <label class="scope-picker-title">可用能力</label>
            <div class="scopes">
              <label v-for="cap in CAPABILITIES" :key="cap.key" class="scope-check">
                <input type="checkbox" :value="cap.key" v-model="drafts[row.id].scopes">
                <span>{{ cap.label }}</span><small>{{ cap.key }}</small>
              </label>
            </div>
          </div>
          <label class="enable-check">
            <input v-model="drafts[row.id].enabled" type="checkbox"> 启用这枚令牌
          </label>
          <div class="actions">
            <button type="button" class="primary" @click="save(row)">保存修改</button>
            <button type="button" class="ghost" @click="editing = ''">取消</button>
          </div>
        </div>
      </article>
    </div>

    <div v-if="secret" class="modal">
      <div class="dialog" role="dialog" aria-modal="true">
        <h2>请保存明文密钥</h2>
        <p class="note">关闭后无法再次查看。点击密钥或下方按钮即可复制。</p>
        <code id="secret-text" class="secret secret-copyable" title="点击复制" @click="copySecret">{{ secret }}</code>
        <div class="actions">
          <button type="button" class="primary" @click="copySecret">{{ copied ? '已复制 ✓' : '复制密钥' }}</button>
          <button type="button" @click="secret = ''">我已保存，关闭</button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, post, patch, del } from '../api'
import { CAPABILITIES, capabilityLabel, formatTime } from '../labels'

const emit = defineEmits(['flash'])
const allScopes = CAPABILITIES.map((c) => c.key)
const rows = ref([])
const drafts = reactive({})
const armed = reactive({})
const editing = ref('')
const error = ref('')
const busy = ref(false)
const secret = ref('')
const copied = ref(false)
const form = reactive({ name: '', business: '', monthly_limit: null, max_concurrent_stream: 1, scopes: [...allScopes] })

function barWidth(r) {
  if (r.unlimited || r.monthly_limit == null || !r.monthly_limit) return 0
  return Math.max(0, Math.min(100, Math.round((r.used / r.monthly_limit) * 100)))
}
function barClass(r) {
  const p = barWidth(r)
  return p >= 100 ? 'full' : p >= 80 ? 'warn' : ''
}

function toggleEdit(row) {
  if (editing.value === row.id) { editing.value = ''; return }
  editing.value = row.id
  drafts[row.id] = {
    limit: row.monthly_limit,
    concurrent: row.max_concurrent_stream,
    scopes: [...(row.scopes || [])],
    enabled: row.enabled,
  }
}

async function load() {
  try {
    const data = await get('/admin/api/tokens?limit=500')
    rows.value = data.tokens || []
    editing.value = ''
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
    const d = drafts[row.id]
    const updated = await patch(`/admin/api/tokens/${row.id}`, {
      scopes: d.scopes,
      monthly_limit: d.limit === '' || d.limit == null ? null : Number(d.limit),
      max_concurrent_stream: Number(d.concurrent),
      enabled: !!d.enabled,
    })
    Object.assign(row, updated)
    editing.value = ''
    emit('flash', '令牌设置已保存')
  } catch (err) { error.value = err.message }
}

async function toggle(row) {
  try {
    const updated = await patch(`/admin/api/tokens/${row.id}`, { enabled: !row.enabled })
    Object.assign(row, updated)
    emit('flash', row.enabled ? '令牌已启用' : '令牌已停用')
  } catch (err) { error.value = err.message }
}

function disarmAll() {
  for (const key of Object.keys(armed)) delete armed[key]
}
async function revoke(row) {
  if (!armed[row.id]) {
    disarmAll()  // 切换目标时复位其它按钮
    armed[row.id] = true
    return
  }
  try {
    await del(`/admin/api/tokens/${row.id}`)
    emit('flash', '令牌已吊销')
    disarmAll()
    await load()
  } catch (err) {
    armed[row.id] = false
    error.value = err.message
  }
}

async function copySecret() {
  const text = secret.value
  if (!text) return
  try {
    // 安全上下文（localhost / https）优先用异步 API
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
    } else {
      legacyCopy(text)
    }
    copied.value = true
  } catch {
    // 失败则回退到选中文本，让用户手动 Ctrl+C
    selectSecret()
    copied.value = false
    emit('flash', '自动复制被浏览器拦截，已为你选中密钥，请按 Ctrl+C')
  }
}

function legacyCopy(text) {
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  const ok = document.execCommand('copy')
  document.body.removeChild(ta)
  if (!ok) throw new Error('copy failed')
}

function selectSecret() {
  const el = document.getElementById('secret-text')
  if (!el) return
  const range = document.createRange()
  range.selectNodeContents(el)
  const sel = window.getSelection()
  sel.removeAllRanges()
  sel.addRange(range)
}

onMounted(load)
</script>
