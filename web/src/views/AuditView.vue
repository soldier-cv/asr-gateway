<template>
  <div class="page-container">
    <header class="page-header">
      <div class="page-header-main">
        <h1 class="page-title">日志审计</h1>
        <p class="page-sub">追踪管理控制台登录、令牌发放、配置变更与识别测试等全部安全事件</p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-outlined" :disabled="loading" @click="load(0)">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="23 4 23 10 17 10" />
            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
          </svg>
          <span>刷新</span>
        </button>
        <button type="button" class="btn btn-danger" @click="purgeOpen = true">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="3 6 5 6 21 6" />
            <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
            <path d="M10 11v6M14 11v6" />
          </svg>
          <span>清理过期日志</span>
        </button>
      </div>
    </header>

    <div v-if="error" class="banner" data-tone="error">
      <div class="banner-content"><span>{{ error }}</span></div>
    </div>

    <section class="card">
      <!-- 查询工具栏 -->
      <div class="toolbar">
        <div class="toolbar-group" style="flex: 1">
          <div class="segmented" role="group" aria-label="时间范围">
            <button
              v-for="opt in rangeOptions"
              :key="opt.value"
              type="button"
              class="segmented-btn"
              :class="{ active: range === opt.value }"
              @click="range = opt.value; load(0)"
            >
              {{ opt.label }}
            </button>
          </div>

          <div class="search-wrap" style="width: 180px">
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" />
            </svg>
            <input
              v-model="actor"
              type="search"
              placeholder="按操作者精确筛选"
              @keyup.enter="load(0)"
            >
          </div>

          <div style="width: 190px">
            <AppSelect v-model="action" :options="actionSelectOptions" @change="load(0)" />
          </div>

          <button type="button" class="btn btn-tonal btn-sm" @click="load(0)">查询</button>
          <button
            v-if="actor || action || range !== 7"
            type="button"
            class="btn btn-text btn-sm"
            @click="resetFilters"
          >
            重置
          </button>
        </div>

        <span class="field-hint num" style="margin: 0">共 {{ formatNumber(total) }} 条记录</span>
      </div>

      <!-- 审计表格 -->
      <div class="table-wrapper" tabindex="0" role="region" aria-label="审计日志列表">
        <table class="data-table">
          <thead>
            <tr>
              <th>发生时间</th>
              <th>操作者</th>
              <th>事件类型</th>
              <th>结果</th>
              <th>操作对象</th>
              <th>来源 IP</th>
              <th class="col-actions">详情</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in items"
              :key="item.id"
              class="clickable"
              @click="selected = item"
            >
              <td class="num" style="white-space: nowrap; color: var(--md-ink-secondary)">
                {{ formatTime(item.created_at, true) }}
              </td>
              <td class="cell-primary">{{ item.actor }}</td>
              <td>
                <div class="cell-primary">{{ actionLabel(item.action) }}</div>
                <span class="cell-sub mono">{{ item.action }}</span>
              </td>
              <td>
                <span class="badge" :data-tone="tone(item.outcome)">{{ outcomeLabel(item.outcome) }}</span>
              </td>
              <td>{{ item.target || '-' }}</td>
              <td class="mono" style="white-space: nowrap; color: var(--md-ink-secondary)">
                {{ item.ip || '-' }}
              </td>
              <td class="col-actions">
                <button
                  type="button"
                  class="btn btn-text-primary btn-sm"
                  @click.stop="selected = item"
                >
                  查看
                </button>
              </td>
            </tr>

            <tr v-if="!loading && !items.length">
              <td colspan="7">
                <div class="empty-state">
                  <h3>没有符合条件的审计日志</h3>
                  <p>可扩大时间范围或清除筛选条件重新查询。</p>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- 分页栏 -->
      <div v-if="total > 0" class="pagination">
        <span class="num">
          第 {{ offset + 1 }}–{{ Math.min(offset + items.length, total) }} 条，共 {{ formatNumber(total) }} 条
        </span>
        <div class="pagination-controls">
          <button
            type="button"
            class="btn btn-outlined btn-sm"
            :disabled="offset <= 0 || loading"
            @click="load(Math.max(0, offset - pageSize))"
          >
            上一页
          </button>
          <span class="num">第 {{ currentPage }} / {{ totalPages }} 页</span>
          <button
            type="button"
            class="btn btn-outlined btn-sm"
            :disabled="offset + pageSize >= total || loading"
            @click="load(offset + pageSize)"
          >
            下一页
          </button>
        </div>
      </div>
    </section>

    <!-- 日志详情抽屉 -->
    <AppDialog
      :open="!!selected"
      title="审计事件详情"
      variant="drawer"
      size="sm"
      @update:open="(v) => { if (!v) selected = null }"
    >
      <div v-if="selected" class="stack-16">
        <div class="kv-list">
          <div class="kv-item"><span>事件 ID</span><strong class="num">#{{ selected.id }}</strong></div>
          <div class="kv-item">
            <span>执行结果</span>
            <div style="margin-top: 4px">
              <span class="badge" :data-tone="tone(selected.outcome)">{{ outcomeLabel(selected.outcome) }}</span>
            </div>
          </div>
          <div class="kv-item"><span>操作者</span><strong>{{ selected.actor }}</strong></div>
          <div class="kv-item"><span>来源 IP</span><strong class="mono">{{ selected.ip || '-' }}</strong></div>
          <div class="kv-item"><span>事件类型</span><strong>{{ actionLabel(selected.action) }}</strong></div>
          <div class="kv-item"><span>事件编码</span><strong class="mono">{{ selected.action }}</strong></div>
          <div class="kv-item"><span>操作对象</span><strong>{{ selected.target || '-' }}</strong></div>
          <div class="kv-item"><span>发生时间</span><strong class="num">{{ formatTime(selected.created_at, true) }}</strong></div>
        </div>

        <div class="field">
          <span class="field-label">附加明细（JSON）</span>
          <pre class="json-block mono">{{ formattedDetail }}</pre>
        </div>
      </div>

      <template #footer>
        <button type="button" class="btn btn-filled" @click="selected = null">关闭</button>
      </template>
    </AppDialog>

    <!-- 清理过期日志弹窗 -->
    <AppDialog v-model:open="purgeOpen" title="清理过期审计日志" size="sm" :dismissible="!purgeBusy">
      <div class="banner" data-tone="warning">
        <div class="banner-content">
          <span>该操作将永久删除超过保留天数的历史审计记录，且无法恢复。</span>
        </div>
      </div>
      <div class="field">
        <label class="field-label" for="purge-days">保留最近天数 <span class="req">*</span></label>
        <input id="purge-days" v-model.number="retentionDays" type="number" min="1" step="1">
        <p class="field-hint">早于 {{ retentionDays || 30 }} 天前的所有记录将被清除。</p>
      </div>

      <template #footer>
        <button type="button" class="btn btn-outlined" autofocus :disabled="purgeBusy" @click="purgeOpen = false">取消</button>
        <button type="button" class="btn btn-danger-filled" :disabled="purgeBusy" @click="confirmPurge">
          {{ purgeBusy ? '清理中…' : '确认清理' }}
        </button>
      </template>
    </AppDialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, inject } from 'vue'
import { get, del } from '../api'
import { AUDIT_ACTIONS, actionLabel, outcomeLabel, formatTime, formatNumber } from '../labels'
import AppDialog from '../components/AppDialog.vue'
import AppSelect from '../components/AppSelect.vue'

const notify = inject('notify', () => {})

const pageSize = 50
const items = ref([])
const total = ref(0)
const offset = ref(0)
const range = ref(7)
const actor = ref('')
const action = ref('')
const loading = ref(false)
const error = ref('')
let auditSeq = 0
const selected = ref(null)

const purgeOpen = ref(false)
const purgeBusy = ref(false)
const retentionDays = ref(30)

const rangeOptions = [
  { value: 1, label: '24 小时' },
  { value: 7, label: '近 7 天' },
  { value: 30, label: '近 30 天' },
  { value: 0, label: '全部' },
]

const actionSelectOptions = computed(() => [
  { value: '', label: '全部事件' },
  ...Object.entries(AUDIT_ACTIONS).map(([value, label]) => ({ value, label })),
])

const currentPage = computed(() => Math.floor(offset.value / pageSize) + 1)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

const formattedDetail = computed(() => {
  if (!selected.value || !selected.value.detail) return '（无附加明细）'
  try {
    return JSON.stringify(JSON.parse(selected.value.detail), null, 2)
  } catch {
    return String(selected.value.detail)
  }
})

function tone(outcome) {
  return outcome === 'ok' ? 'success' : outcome === 'denied' ? 'warning' : 'error'
}

function resetFilters() {
  range.value = 7
  actor.value = ''
  action.value = ''
  load(0)
}

async function load(nextOffset = offset.value) {
  const mine = ++auditSeq
  loading.value = true
  error.value = ''
  try {
    const params = new URLSearchParams({ limit: String(pageSize), offset: String(nextOffset) })
    if (range.value > 0) params.set('since', String(Math.floor(Date.now() / 1000) - range.value * 86400))
    if (actor.value.trim()) params.set('actor', actor.value.trim())
    if (action.value) params.set('action', action.value)
    const data = await get(`/admin/api/audit?${params}`)
    if (mine !== auditSeq) return
    items.value = data.items || []
    total.value = data.total ?? items.value.length
    offset.value = data.offset ?? nextOffset
  } catch (err) {
    if (mine === auditSeq) error.value = err.message
  } finally {
    if (mine === auditSeq) loading.value = false
  }
}

async function confirmPurge() {
  purgeBusy.value = true
  try {
    const days = Math.max(1, Number(retentionDays.value) || 30)
    const r = await del(`/admin/api/audit?retention_days=${days}`)
    purgeOpen.value = false
    notify(`已清理 ${r.removed} 条过期审计日志`, 'success')
    await load(0)
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    purgeBusy.value = false
  }
}

onMounted(() => load(0))
</script>
