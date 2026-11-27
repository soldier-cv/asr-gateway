<template>
  <div class="page-container">
    <header class="page-header">
      <div class="page-header-main">
        <h1 class="page-title">调用令牌</h1>
        <p class="page-sub">供业务系统、Agent 与 MCP 客户端调用语音识别接口，与管理员会话完全隔离</p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-outlined" :disabled="loading" @click="load">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="23 4 23 10 17 10" />
            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
          </svg>
          <span>刷新</span>
        </button>
        <button type="button" class="btn btn-filled" @click="openCreate">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
          <span>发放令牌</span>
        </button>
      </div>
    </header>

    <div v-if="error" class="banner" data-tone="error">
      <div class="banner-content"><span>{{ error }}</span></div>
    </div>

    <section class="card">
      <!-- 搜索与筛选工具栏 -->
      <div class="toolbar">
        <div class="toolbar-group" style="flex: 1">
          <div class="search-wrap" style="width: min(280px, 100%)">
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" />
            </svg>
            <input v-model="keyword" type="search" placeholder="搜索令牌名称、业务或前缀">
          </div>
          <div style="width: 156px">
            <AppSelect v-model="businessFilter" :options="businessOptions" />
          </div>
          <div class="segmented" role="group" aria-label="状态筛选">
            <button
              v-for="opt in statusFilters"
              :key="opt.value"
              type="button"
              class="segmented-btn"
              :class="{ active: statusFilter === opt.value }"
              @click="statusFilter = opt.value"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <span class="field-hint" style="margin: 0">
          显示 <strong class="num">{{ filteredRows.length }}</strong> / {{ rows.length }} 枚令牌
        </span>
      </div>

      <!-- 数据表格 -->
      <div class="table-wrapper" tabindex="0" role="region" aria-label="调用令牌列表">
        <table class="data-table">
          <thead>
            <tr>
              <th>令牌名称 / 前缀</th>
              <th>所属业务</th>
              <th>可用能力</th>
              <th style="min-width: 170px">本月点数用量</th>
              <th class="col-num">实时并发</th>
              <th>最近使用</th>
              <th>状态</th>
              <th class="col-actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in filteredRows" :key="row.id">
              <td>
                <div class="cell-primary">{{ row.name }}</div>
                <span class="cell-sub"><code class="prefix-code mono">{{ row.key_prefix }}…</code></span>
              </td>
              <td>{{ row.business }}</td>
              <td>
                <div class="cap-list">
                  <span
                    v-for="cap in row.scopes"
                    :key="cap"
                    class="cap-chip"
                    :title="cap"
                  >{{ capabilityLabel(cap) }}</span>
                  <span v-if="!row.scopes.length" class="field-hint" style="margin: 0">无</span>
                </div>
              </td>
              <td>
                <div style="display: flex; justify-content: space-between; font-size: 12.5px; margin-bottom: 5px" class="num">
                  <span>
                    <strong>{{ formatNumber(row.used) }}</strong>
                    <span style="color: var(--md-ink-secondary)"> / {{ row.unlimited ? '不限' : formatNumber(row.monthly_limit) + ' 点' }}</span>
                  </span>
                  <span v-if="row.inflight" style="color: var(--md-warn)">进行中 {{ formatNumber(row.inflight) }}</span>
                </div>
                <div class="progress-bar" :class="barClass(row)">
                  <span :style="{ width: (row.unlimited ? 0 : barWidth(row)) + '%' }" />
                </div>
              </td>
              <td class="col-num">
                <span>{{ row.active_streams || 0 }} / {{ row.max_concurrent_stream }}</span>
              </td>
              <td class="num" style="white-space: nowrap; color: var(--md-ink-secondary)">
                {{ formatTime(row.last_used_at) }}
              </td>
              <td>
                <AppSwitch
                  :model-value="row.enabled"
                  :disabled="!!toggling[row.id]"
                  :aria-label="`切换令牌 ${row.name} 启用状态`"
                  @change="(val) => toggleEnabled(row, val)"
                />
              </td>
              <td class="col-actions">
                <div class="row-actions">
                  <button type="button" class="btn btn-text-primary btn-sm" @click="openEdit(row)">编辑</button>
                  <button type="button" class="btn btn-danger-text btn-sm" @click="askRevoke(row)">吊销</button>
                </div>
              </td>
            </tr>

            <tr v-if="!loading && !filteredRows.length">
              <td colspan="8">
                <div class="empty-state">
                  <div class="empty-icon">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <circle cx="7.5" cy="15.5" r="4.5" /><path d="M11 12l9-9" />
                    </svg>
                  </div>
                  <h3>{{ rows.length ? '没有匹配的令牌' : '还没有发放调用令牌' }}</h3>
                  <p>{{ rows.length ? '请调整搜索关键词或状态筛选条件。' : '为每个业务或 Agent 发放独立令牌，支持按能力授权与月度点数上限。' }}</p>
                  <button v-if="!rows.length" type="button" class="btn btn-filled" @click="openCreate">
                    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
                    <span>发放第一枚令牌</span>
                  </button>
                  <button v-else type="button" class="btn btn-outlined btn-sm" @click="resetFilters">重置筛选</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 发放新令牌弹窗 -->
    <AppDialog v-model:open="createOpen" title="发放新令牌" size="md">
      <div v-if="createError" class="banner" data-tone="error">
        <div class="banner-content"><span>{{ createError }}</span></div>
      </div>

      <form id="create-token-form" class="stack-16" @submit.prevent="submitCreate">
        <div class="grid-2">
          <div class="field">
            <label class="field-label" for="tk-name">令牌名称 <span class="req">*</span></label>
            <input id="tk-name" v-model="createForm.name" type="text" maxlength="64" placeholder="例如：采数盒语音" autofocus required>
          </div>
          <div class="field">
            <label class="field-label" for="tk-biz">所属业务 <span class="req">*</span></label>
            <input id="tk-biz" v-model="createForm.business" type="text" maxlength="64" placeholder="用于归类统计" required>
          </div>
          <div class="field">
            <label class="field-label" for="tk-limit">月度点数上限 <span class="opt">留空不限</span></label>
            <input id="tk-limit" v-model="createForm.monthly_limit" type="number" min="0" step="1" placeholder="不限">
          </div>
          <div class="field">
            <label class="field-label" for="tk-conc">实时流并发上限 <span class="req">*</span></label>
            <input id="tk-conc" v-model.number="createForm.max_concurrent_stream" type="number" min="0" step="1" required>
          </div>
        </div>

        <div class="field">
          <span class="field-label">授权能力 <span class="req">*</span></span>
          <div class="chip-group">
            <label
              v-for="cap in CAPABILITIES"
              :key="cap.key"
              class="filter-chip"
              :class="{ checked: createForm.scopes.includes(cap.key) }"
              :title="cap.hint"
            >
              <input type="checkbox" :value="cap.key" v-model="createForm.scopes">
              <svg v-if="createForm.scopes.includes(cap.key)" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 6L9 17l-5-5" /></svg>
              <span>{{ cap.label }}</span>
            </label>
          </div>
        </div>
      </form>

      <template #footer>
        <button type="button" class="btn btn-outlined" :disabled="createBusy" @click="createOpen = false">取消</button>
        <button type="submit" form="create-token-form" class="btn btn-filled" :disabled="createBusy">
          {{ createBusy ? '发放中…' : '确认发放' }}
        </button>
      </template>
    </AppDialog>

    <!-- 编辑令牌右侧抽屉 -->
    <AppDialog v-model:open="editOpen" :title="editTarget ? `编辑令牌 · ${editTarget.name}` : '编辑令牌'" variant="drawer" size="sm">
      <div v-if="editError" class="banner" data-tone="error">
        <div class="banner-content"><span>{{ editError }}</span></div>
      </div>

      <form v-if="editTarget" id="edit-token-form" class="stack-16" @submit.prevent="submitEdit">
        <div class="drawer-section">
          <h3 class="drawer-section-title">基本信息</h3>
          <div class="kv-list">
            <div class="kv-item"><span>所属业务</span><strong>{{ editTarget.business }}</strong></div>
            <div class="kv-item"><span>密钥前缀</span><strong class="mono">{{ editTarget.key_prefix }}…</strong></div>
            <div class="kv-item"><span>本月已用</span><strong class="num">{{ formatNumber(editTarget.used) }} 点</strong></div>
            <div class="kv-item"><span>下月重置日</span><strong class="num">{{ editTarget.reset_date }}</strong></div>
          </div>
        </div>

        <div class="drawer-section stack-16">
          <h3 class="drawer-section-title" style="margin-bottom: 0">额度与权限</h3>
          <div class="field">
            <label class="field-label" for="ed-limit">月度点数上限 <span class="opt">留空不限</span></label>
            <input id="ed-limit" v-model="editForm.monthly_limit" type="number" min="0" step="1" placeholder="不限">
          </div>
          <div class="field">
            <label class="field-label" for="ed-conc">实时流并发上限</label>
            <input id="ed-conc" v-model.number="editForm.max_concurrent_stream" type="number" min="0" step="1" required>
          </div>
          <div class="field">
            <span class="field-label">授权能力</span>
            <div class="chip-group">
              <label
                v-for="cap in CAPABILITIES"
                :key="cap.key"
                class="filter-chip"
                :class="{ checked: editForm.scopes.includes(cap.key) }"
                :title="cap.hint"
              >
                <input type="checkbox" :value="cap.key" v-model="editForm.scopes">
                <svg v-if="editForm.scopes.includes(cap.key)" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 6L9 17l-5-5" /></svg>
                <span>{{ cap.label }}</span>
              </label>
            </div>
          </div>
          <AppSwitch v-model="editForm.enabled" label="启用此令牌" />
        </div>
      </form>

      <template #footer>
        <button type="button" class="btn btn-outlined" :disabled="editBusy" @click="editOpen = false">取消</button>
        <button type="submit" form="edit-token-form" class="btn btn-filled" :disabled="editBusy">
          {{ editBusy ? '保存中…' : '保存修改' }}
        </button>
      </template>
    </AppDialog>

    <!-- 明文密钥一次性展示弹窗 -->
    <AppDialog
      :open="!!secret"
      title="请妥善保存明文密钥"
      size="md"
      :dismissible="false"
    >
      <div class="banner" data-tone="warning" style="margin-bottom: 8px">
        <div class="banner-content">
          <span>完整密钥仅在此处显示一次，关闭后无法再次查看。请立即复制到调用方配置中（通过 <code>X-API-Key</code> 或 <code>Authorization: Bearer</code> 传入）。</span>
        </div>
      </div>
      <code id="secret-text" class="secret-box mono" title="点击复制" @click="copySecret">{{ secret }}</code>

      <template #footer>
        <button type="button" class="btn btn-tonal" @click="copySecret">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <rect x="9" y="9" width="13" height="13" rx="2" /><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
          </svg>
          <span>{{ copied ? '已复制' : '复制密钥' }}</span>
        </button>
        <button type="button" class="btn btn-filled" @click="secret = ''">我已保存，关闭</button>
      </template>
    </AppDialog>

    <!-- 吊销确认弹窗 -->
    <ConfirmDialog
      v-model:open="revokeOpen"
      title="吊销调用令牌"
      :message="revokeTarget ? `确认永久吊销令牌「${revokeTarget.name}」（业务：${revokeTarget.business}）？使用该密钥的客户端和 MCP 工具将立即返回 401，且关联用量记录会一并清除。` : ''"
      confirm-text="永久吊销"
      :busy="revokeBusy"
      @confirm="confirmRevoke"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, inject } from 'vue'
import { get, post, patch, del } from '../api'
import { CAPABILITIES, capabilityLabel, formatTime, formatNumber } from '../labels'
import AppDialog from '../components/AppDialog.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import AppSelect from '../components/AppSelect.vue'
import AppSwitch from '../components/AppSwitch.vue'

const notify = inject('notify', () => {})
const allScopes = CAPABILITIES.map((c) => c.key)
const statusFilters = [
  { value: 'all', label: '全部' },
  { value: 'enabled', label: '启用中' },
  { value: 'disabled', label: '已停用' },
]

const rows = ref([])
const loading = ref(false)
const error = ref('')
const keyword = ref('')
const businessFilter = ref('')
const statusFilter = ref('all')
const toggling = reactive({})

const businessOptions = computed(() => {
  const uniq = [...new Set(rows.value.map((r) => r.business).filter(Boolean))].sort()
  return [{ value: '', label: '全部业务' }, ...uniq.map((b) => ({ value: b, label: b }))]
})

const filteredRows = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return rows.value.filter((r) => {
    if (statusFilter.value === 'enabled' && !r.enabled) return false
    if (statusFilter.value === 'disabled' && r.enabled) return false
    if (businessFilter.value && r.business !== businessFilter.value) return false
    if (kw) {
      const hay = `${r.name} ${r.business} ${r.key_prefix}`.toLowerCase()
      if (!hay.includes(kw)) return false
    }
    return true
  })
})

function resetFilters() {
  keyword.value = ''
  businessFilter.value = ''
  statusFilter.value = 'all'
}

function barWidth(r) {
  if (r.unlimited || r.monthly_limit == null || !r.monthly_limit) return 0
  return Math.max(0, Math.min(100, Math.round((r.used / r.monthly_limit) * 100)))
}

function barClass(r) {
  if (r.unlimited) return 'unlimited'
  const p = barWidth(r)
  return p >= 100 ? 'full' : p >= 80 ? 'warn' : ''
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await get('/admin/api/tokens?limit=500')
    rows.value = data.tokens || []
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

// 发放新令牌
const createOpen = ref(false)
const createBusy = ref(false)
const createError = ref('')
const createForm = reactive({ name: '', business: '', monthly_limit: '', max_concurrent_stream: 1, scopes: [...allScopes] })
const secret = ref('')
const copied = ref(false)

function openCreate() {
  createError.value = ''
  createForm.name = ''
  createForm.business = ''
  createForm.monthly_limit = ''
  createForm.max_concurrent_stream = 1
  createForm.scopes = [...allScopes]
  createOpen.value = true
}

async function submitCreate() {
  createError.value = ''
  if (!createForm.scopes.length) { createError.value = '请至少选择一种授权能力'; return }
  createBusy.value = true
  try {
    const created = await post('/admin/api/tokens', {
      name: createForm.name.trim(),
      business: createForm.business.trim(),
      scopes: createForm.scopes,
      monthly_limit: createForm.monthly_limit === '' || createForm.monthly_limit == null ? null : Number(createForm.monthly_limit),
      max_concurrent_stream: Number(createForm.max_concurrent_stream),
    })
    createOpen.value = false
    secret.value = created.token || ''
    copied.value = false
    notify(`令牌「${created.name}」已发放`, 'success')
    await load()
  } catch (err) {
    createError.value = err.message
  } finally {
    createBusy.value = false
  }
}

// 编辑令牌
const editOpen = ref(false)
const editBusy = ref(false)
const editError = ref('')
const editTarget = ref(null)
const editForm = reactive({ monthly_limit: '', max_concurrent_stream: 1, scopes: [], enabled: true })

function openEdit(row) {
  editTarget.value = row
  editError.value = ''
  editForm.monthly_limit = row.monthly_limit == null ? '' : row.monthly_limit
  editForm.max_concurrent_stream = row.max_concurrent_stream
  editForm.scopes = [...(row.scopes || [])]
  editForm.enabled = !!row.enabled
  editOpen.value = true
}

async function submitEdit() {
  if (!editTarget.value) return
  editError.value = ''
  if (!editForm.scopes.length) { editError.value = '请至少选择一种授权能力'; return }
  editBusy.value = true
  try {
    const updated = await patch(`/admin/api/tokens/${editTarget.value.id}`, {
      scopes: editForm.scopes,
      monthly_limit: editForm.monthly_limit === '' || editForm.monthly_limit == null ? null : Number(editForm.monthly_limit),
      max_concurrent_stream: Number(editForm.max_concurrent_stream),
      enabled: !!editForm.enabled,
    })
    Object.assign(editTarget.value, updated)
    editOpen.value = false
    notify(`令牌「${editTarget.value.name}」设置已保存`, 'success')
  } catch (err) {
    editError.value = err.message
  } finally {
    editBusy.value = false
  }
}

async function toggleEnabled(row, nextVal) {
  toggling[row.id] = true
  try {
    const updated = await patch(`/admin/api/tokens/${row.id}`, { enabled: nextVal })
    Object.assign(row, updated)
    notify(`令牌「${row.name}」已${nextVal ? '启用' : '停用'}`, 'success')
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    toggling[row.id] = false
  }
}

// 吊销
const revokeOpen = ref(false)
const revokeBusy = ref(false)
const revokeTarget = ref(null)

function askRevoke(row) {
  revokeTarget.value = row
  revokeOpen.value = true
}

async function confirmRevoke() {
  if (!revokeTarget.value) return
  revokeBusy.value = true
  try {
    const name = revokeTarget.value.name
    await del(`/admin/api/tokens/${revokeTarget.value.id}`)
    revokeOpen.value = false
    revokeTarget.value = null
    notify(`令牌「${name}」已永久吊销`, 'success')
    await load()
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    revokeBusy.value = false
  }
}

async function copySecret() {
  const text = secret.value
  if (!text) return
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
    } else {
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
    copied.value = true
    notify('密钥已复制到剪贴板', 'success')
  } catch {
    const el = document.getElementById('secret-text')
    if (el) {
      const range = document.createRange()
      range.selectNodeContents(el)
      const sel = window.getSelection()
      sel.removeAllRanges()
      sel.addRange(range)
    }
    notify('自动复制被浏览器拦截，已为你选中文本，请按 Ctrl+C', 'warning')
  }
}

onMounted(load)
</script>
