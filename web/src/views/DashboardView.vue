<template>
  <div class="page-container">
    <header class="page-header">
      <div class="page-header-main">
        <h1 class="page-title">仪表盘</h1>
        <p class="page-sub">网关实时运行状态、账号池配额健康与近期调用概览</p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-outlined" :disabled="loading" @click="load">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="23 4 23 10 17 10" />
            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
          </svg>
          <span>刷新</span>
        </button>
        <RouterLink to="/providers" class="btn btn-filled">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
          <span>管理提供商</span>
        </RouterLink>
      </div>
    </header>

    <div v-if="error" class="banner" data-tone="error">
      <div class="banner-content">
        <svg class="banner-icon" viewBox="0 0 24 24" aria-hidden="true">
          <circle cx="12" cy="12" r="10" /><path d="M15 9l-6 6M9 9l6 6" />
        </svg>
        <span>{{ error }}</span>
      </div>
    </div>

    <div v-if="health && health.config && health.config.last_error" class="banner" data-tone="warning">
      <div class="banner-content">
        <svg class="banner-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" />
          <path d="M12 9v4M12 17h.01" />
        </svg>
        <span>最近一次配置热重载失败（当前继续使用上一版）：{{ health.config.last_error }}</span>
      </div>
    </div>

    <!-- 顶部 4 列 KPI -->
    <div class="grid-4">
      <div class="kpi-card">
        <div class="kpi-top">
          <span>网关状态</span>
          <span class="badge" :data-tone="gatewayStatus.tone">{{ gatewayStatus.badge }}</span>
        </div>
        <div class="kpi-value" :class="`tone-${gatewayStatus.tone}`">{{ gatewayStatus.text }}</div>
        <div class="kpi-meta">
          <span>策略：{{ policyShortLabel(usage.usage_policy) }}</span>
          <span v-if="health">v{{ health.version }}</span>
        </div>
      </div>

      <RouterLink to="/usage-report" class="kpi-card clickable">
        <div class="kpi-top">
          <span>近 7 天消耗点数</span>
          <span class="badge" data-tone="info">调用统计</span>
        </div>
        <div class="kpi-value tone-primary">{{ loading ? '-' : formatNumber(weekCalls.total ?? 0) }}</div>
        <div class="kpi-meta">
          <span>共 {{ formatNumber(weekCalls.call_count ?? 0) }} 次识别</span>
          <span>查看报表 →</span>
        </div>
      </RouterLink>

      <RouterLink to="/providers" class="kpi-card clickable">
        <div class="kpi-top">
          <span>提供商账号池</span>
          <span class="badge" :data-tone="activeProviders > 0 ? 'success' : 'warning'">
            {{ activeProviders }} / {{ totalProviders }} 启用
          </span>
        </div>
        <div class="kpi-value">{{ loading ? '-' : activeProviders }}</div>
        <div class="kpi-meta">
          <span>{{ exhaustedCount > 0 ? `${exhaustedCount} 项额度已耗尽` : '池内额度正常' }}</span>
          <span>管理账号 →</span>
        </div>
      </RouterLink>

      <RouterLink to="/tokens" class="kpi-card clickable">
        <div class="kpi-top">
          <span>调用令牌</span>
          <span class="badge">{{ activeTokens }} / {{ totalTokens }} 启用</span>
        </div>
        <div class="kpi-value">{{ loading ? '-' : totalTokens }}</div>
        <div class="kpi-meta">
          <span>{{ activeStreams > 0 ? `当前 ${activeStreams} 路实时流` : '数据面独立认证' }}</span>
          <span>管理令牌 →</span>
        </div>
      </RouterLink>
    </div>

    <!-- 下方双栏看板 -->
    <div class="dashboard-split">
      <!-- 左侧：账号池配额健康排行 -->
      <section class="card">
        <div class="card-head">
          <h2 class="section-title">账号池本月额度健康</h2>
          <RouterLink to="/usage-report" class="btn btn-text-primary btn-sm">全部额度</RouterLink>
        </div>
        <div class="card-body">
          <div v-if="loading && !quotaItems.length" class="stack-16">
            <div class="skeleton" style="height: 44px" />
            <div class="skeleton" style="height: 44px" />
            <div class="skeleton" style="height: 44px" />
          </div>
          <div v-else-if="!quotaItems.length" class="empty-state" style="padding: 28px 16px">
            <h3>暂无提供商账号</h3>
            <p>先在提供商页面新增腾讯云、百度或本地自建 ASR 账号。</p>
            <RouterLink to="/providers" class="btn btn-filled btn-sm">前往添加</RouterLink>
          </div>
          <div v-else>
            <div v-for="item in quotaItems" :key="item.key" class="quota-row-item">
              <div class="quota-row-head">
                <div>
                  <strong class="cell-primary">{{ item.provider }}</strong>
                  <span style="margin-left: 8px" class="cap-chip">{{ capabilityLabel(item.biz) }}</span>
                  <span v-if="!item.enabled" style="margin-left: 6px" class="badge">已停用</span>
                </div>
                <div class="num" style="color: var(--md-ink-secondary)">
                  <template v-if="item.unlimited">
                    已用 <strong style="color: var(--md-ink)">{{ formatNumber(item.used) }}{{ item.unit }}</strong> / 不限
                  </template>
                  <template v-else>
                    <strong style="color: var(--md-ink)">{{ formatNumber(item.used) }}</strong> / {{ formatNumber(item.limit) }}{{ item.unit }}
                    <span style="margin-left: 6px">({{ item.pct }}%)</span>
                  </template>
                </div>
              </div>
              <div class="progress-bar" :class="item.barClass">
                <span :style="{ width: (item.unlimited ? 100 : item.pct) + '%' }" />
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- 右侧：近 7 天趋势 + 运行环境 -->
      <div class="stack-16">
        <section class="card">
          <div class="card-head">
            <h2 class="section-title">近 7 天点数趋势</h2>
            <span class="field-hint" style="margin: 0">{{ weekCalls.from || '-' }} 至 {{ weekCalls.to || '-' }}</span>
          </div>
          <div class="card-body">
            <TrendChart
              v-if="(weekCalls.series || []).length"
              :series="weekCalls.series"
              :height="170"
              aria-label="近 7 天点数消耗趋势"
            />
            <div v-else class="empty-state" style="padding: 24px 12px">
              <p style="margin: 0">近 7 天暂无识别记录</p>
            </div>
          </div>
        </section>

        <section class="card">
          <div class="card-head">
            <h2 class="section-title">运行环境与安全状态</h2>
            <RouterLink to="/config" class="btn btn-text-primary btn-sm">配置</RouterLink>
          </div>
          <div class="card-body">
            <div v-if="health" class="kv-list">
              <div class="kv-item">
                <span>服务版本</span>
                <strong class="num">v{{ health.version }}</strong>
              </div>
              <div class="kv-item">
                <span>配置修订号</span>
                <strong class="num">r{{ health.config.revision }}（{{ health.config.source }}）</strong>
              </div>
              <div class="kv-item">
                <span>每日远端对账</span>
                <strong>{{ health.reconcile && health.reconcile.enabled ? '已开启' : '已关闭' }}</strong>
              </div>
              <div class="kv-item">
                <span>网络代理隔离</span>
                <strong>{{ health.network && health.network.httpx_trust_env === false ? '强制国内直连' : '默认' }}</strong>
              </div>
              <div class="kv-item">
                <span>计费自然月</span>
                <strong class="num">{{ usage.billing_month || '-' }}</strong>
              </div>
              <div class="kv-item">
                <span>下月额度重置日</span>
                <strong class="num">{{ usage.reset_date || '-' }}</strong>
              </div>
            </div>
            <div v-else class="skeleton" style="height: 88px" />
          </div>
        </section>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, inject } from 'vue'
import { get } from '../api'
import { capabilityLabel, policyShortLabel, quotaUnitLabel, formatNumber } from '../labels'
import TrendChart from '../components/TrendChart.vue'

const refreshShellHealth = inject('refreshHealth', null)
const health = ref(null)
const usage = ref({ providers: [], tokens: [] })
const weekCalls = ref({ series: [], total: 0, call_count: 0 })
const loading = ref(false)
const error = ref('')

const totalProviders = computed(() => (usage.value.providers || []).length)
const activeProviders = computed(() => (usage.value.providers || []).filter((p) => p.enabled).length)
const totalTokens = computed(() => (usage.value.tokens || []).length)
const activeTokens = computed(() => (usage.value.tokens || []).filter((t) => t.enabled).length)
const activeStreams = computed(() =>
  (usage.value.tokens || []).reduce((sum, t) => sum + Number(t.active_streams || 0), 0)
)

const quotaItems = computed(() => {
  const list = []
  for (const p of usage.value.providers || []) {
    for (const [biz, q] of Object.entries(p.quotas || {})) {
      const unlimited = !!q.unlimited || q.limit == null
      const pct = unlimited || !q.limit ? 0 : Math.max(0, Math.min(100, Math.round((q.used / q.limit) * 100)))
      const barClass = unlimited ? 'unlimited' : pct >= 100 ? 'full' : pct >= 80 ? 'warn' : ''
      list.push({
        key: `${p.name}:${biz}`,
        provider: p.name,
        enabled: p.enabled,
        biz,
        used: q.used,
        limit: q.limit,
        unlimited,
        unit: quotaUnitLabel(q.unit),
        pct,
        barClass,
      })
    }
  }
  return list.sort((a, b) => {
    if (a.enabled !== b.enabled) return a.enabled ? -1 : 1
    if (a.unlimited !== b.unlimited) return a.unlimited ? 1 : -1
    return b.pct - a.pct
  })
})

const exhaustedCount = computed(() => quotaItems.value.filter((i) => i.enabled && !i.unlimited && i.pct >= 100).length)

const gatewayStatus = computed(() => {
  const h = health.value
  if (!h) return { tone: 'info', badge: '加载中', text: '检查中' }
  if (h.status !== 'ok') return { tone: 'error', badge: '异常', text: '服务异常' }
  if (h.config && h.config.last_error) return { tone: 'warning', badge: '配置告警', text: '重载异常' }
  if (activeProviders.value === 0) return { tone: 'warning', badge: '待配置', text: '无可用账号' }
  return { tone: 'success', badge: '健康', text: '运行正常' }
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [u, h, calls] = await Promise.all([
      get('/admin/api/usage'),
      get('/health'),
      get('/admin/api/usage/calls?days=7&dimension=token'),
    ])
    usage.value = u || { providers: [], tokens: [] }
    health.value = h
    weekCalls.value = calls || { series: [], total: 0, call_count: 0 }
    if (refreshShellHealth) refreshShellHealth()
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>
