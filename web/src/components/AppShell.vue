<template>
  <div class="app-shell" :class="{ rail: collapsed, 'mobile-open': mobileOpen }">
    <!-- Fixed Google Cloud Style Top App Bar -->
    <header class="topbar">
      <div class="topbar-left">
        <button
          type="button"
          class="btn-icon"
          :aria-label="collapsed ? '展开导航栏' : '收起导航栏'"
          :title="collapsed ? '展开导航栏' : '收起导航栏'"
          @click="toggleNav"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M4 6h16M4 12h16M4 18h16" />
          </svg>
        </button>
        <RouterLink to="/dashboard" class="brand-link">
          <span class="brand-badge">
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z" />
              <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
              <path d="M12 19v3" />
            </svg>
          </span>
          <span class="brand-name">ASR 网关控制台</span>
        </RouterLink>
      </div>

      <div class="topbar-right">
        <RouterLink to="/dashboard" class="health-pill" :data-tone="healthState.tone" :title="healthState.tip">
          <span class="status-dot" />
          <span>{{ healthState.label }}</span>
        </RouterLink>

        <div ref="userMenuWrap" class="user-menu-wrap">
          <button
            type="button"
            class="user-trigger"
            :aria-expanded="userMenuOpen"
            aria-haspopup="menu"
            @click="userMenuOpen = !userMenuOpen"
          >
            <span class="user-avatar">{{ (auth.username || '管').slice(0, 1).toUpperCase() }}</span>
            <span>{{ auth.username || '管理员' }}</span>
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" /></svg>
          </button>

          <div v-if="userMenuOpen" class="menu-dropdown" role="menu">
            <div class="menu-header">
              <strong>{{ auth.username || '管理员' }}</strong>
              <span>控制台管理员会话</span>
            </div>
            <button type="button" class="menu-item" role="menuitem" @click="openPwd">
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <rect x="3" y="11" width="18" height="11" rx="2" />
                <path d="M7 11V7a5 5 0 0 1 10 0v4" />
              </svg>
              <span>修改口令</span>
            </button>
            <button type="button" class="menu-item danger" role="menuitem" @click="logout">
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
                <polyline points="16 17 21 12 16 7" />
                <line x1="21" y1="12" x2="9" y2="12" />
              </svg>
              <span>退出登录</span>
            </button>
          </div>
        </div>
      </div>
    </header>

    <div class="shell-body">
      <div class="nav-scrim" @click="mobileOpen = false" />

      <aside class="nav-drawer" aria-label="主导航">
        <div v-for="group in navGroups" :key="group.title" class="nav-group">
          <div class="nav-group-label">{{ group.title }}</div>
          <RouterLink
            v-for="item in group.items"
            :key="item.path"
            :to="item.path"
            class="nav-link"
            :title="collapsed ? item.label : undefined"
            @click="mobileOpen = false"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true" v-html="item.icon" />
            <span class="nav-link-text">{{ item.label }}</span>
          </RouterLink>
        </div>

        <div class="nav-footer">
          <span v-if="!collapsed">ASR Gateway {{ gatewayVersion ? `v${gatewayVersion}` : '' }}</span>
          <span v-else>{{ gatewayVersion ? `v${gatewayVersion}` : 'v' }}</span>
        </div>
      </aside>

      <main class="main-canvas">
        <RouterView v-slot="{ Component }">
          <component :is="Component" @flash="onLegacyFlash" @health-updated="refreshHealth" />
        </RouterView>
      </main>
    </div>

    <!-- Accessible Snackbar Region (modern-web-guidance persistent-toast-notifications) -->
    <div
      class="snackbar-region"
      role="region"
      aria-label="系统通知"
      aria-live="polite"
    >
      <div
        v-for="item in toasts"
        :key="item.id"
        class="snackbar-item"
        :data-tone="item.tone"
        @mouseenter="pauseToast(item)"
        @mouseleave="resumeToast(item)"
        @focusin="pauseToast(item)"
        @focusout="resumeToast(item)"
      >
        <span class="snackbar-dot" aria-hidden="true">
          <svg v-if="item.tone === 'success'" viewBox="0 0 24 24"><path d="M20 6L9 17l-5-5" /></svg>
          <svg v-else-if="item.tone === 'error'" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10" /><path d="M15 9l-6 6M9 9l6 6" /></svg>
          <svg v-else-if="item.tone === 'warning'" viewBox="0 0 24 24"><path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" /><path d="M12 9v4M12 17h.01" /></svg>
          <svg v-else viewBox="0 0 24 24"><circle cx="12" cy="12" r="10" /><path d="M12 16v-4M12 8h.01" /></svg>
        </span>
        <span class="snackbar-msg">{{ item.text }}</span>
        <button
          type="button"
          class="snackbar-close"
          aria-label="关闭通知"
          @click="dismissToast(item.id)"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12" /></svg>
        </button>
      </div>
    </div>

    <!-- 修改口令弹窗：must_change 时不可取消关闭 -->
    <AppDialog
      :open="showPwdModal"
      title="修改管理员口令"
      size="sm"
      :dismissible="!auth.mustChange"
      @update:open="closePwd"
    >
      <div v-if="auth.mustChange" class="banner" data-tone="warning">
        <div class="banner-content">
          <svg class="banner-icon" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" />
            <path d="M12 9v4M12 17h.01" />
          </svg>
          <span>当前使用的是初始口令，请先设置新口令再继续使用控制台。</span>
        </div>
      </div>

      <div v-if="pwdError" class="banner" data-tone="error">
        <div class="banner-content"><span>{{ pwdError }}</span></div>
      </div>

      <form id="pwd-change-form" class="stack-16" @submit.prevent="changePwd">
        <div class="field">
          <label class="field-label" for="pwd-old">原口令 <span class="req">*</span></label>
          <div class="input-wrap">
            <input
              id="pwd-old"
              v-model="pwdForm.old_password"
              :type="showOldPwd ? 'text' : 'password'"
              autocomplete="current-password"
              autofocus
              required
            >
            <button
              type="button"
              class="btn-icon input-suffix-btn"
              :aria-label="showOldPwd ? '隐藏口令' : '显示口令'"
              @click="showOldPwd = !showOldPwd"
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                <circle cx="12" cy="12" r="3" />
              </svg>
            </button>
          </div>
        </div>

        <div class="field">
          <label class="field-label" for="pwd-new">新口令 <span class="opt">至少 8 位</span></label>
          <div class="input-wrap">
            <input
              id="pwd-new"
              v-model="pwdForm.new_password"
              :type="showNewPwd ? 'text' : 'password'"
              autocomplete="new-password"
              required
              minlength="8"
            >
            <button
              type="button"
              class="btn-icon input-suffix-btn"
              :aria-label="showNewPwd ? '隐藏口令' : '显示口令'"
              @click="showNewPwd = !showNewPwd"
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                <circle cx="12" cy="12" r="3" />
              </svg>
            </button>
          </div>
        </div>

        <div class="field">
          <label class="field-label" for="pwd-confirm">确认新口令 <span class="req">*</span></label>
          <input
            id="pwd-confirm"
            v-model="pwdForm.confirm"
            :type="showNewPwd ? 'text' : 'password'"
            autocomplete="new-password"
            required
            minlength="8"
          >
        </div>
      </form>

      <template #footer>
        <button
          v-if="!auth.mustChange"
          type="button"
          class="btn btn-outlined"
          :disabled="pwdBusy"
          @click="closePwd"
        >
          取消
        </button>
        <button
          type="submit"
          form="pwd-change-form"
          class="btn btn-filled"
          :disabled="pwdBusy"
        >
          {{ pwdBusy ? '保存中…' : '保存新口令' }}
        </button>
      </template>
    </AppDialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, provide, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { auth } from '../auth'
import { get, post } from '../api'
import AppDialog from './AppDialog.vue'

const navGroups = [
  {
    title: '监控',
    items: [
      {
        path: '/dashboard',
        label: '仪表盘',
        icon: '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
      },
      {
        path: '/usage-report',
        label: '用量报表',
        icon: '<path d="M4 19V5"/><path d="M4 19h16"/><path d="M8 15v-4"/><path d="M12 15V8"/><path d="M16 15v-6"/>',
      },
    ],
  },
  {
    title: '资源',
    items: [
      {
        path: '/providers',
        label: '提供商账号',
        icon: '<rect x="2" y="4" width="20" height="6" rx="2"/><rect x="2" y="14" width="20" height="6" rx="2"/><line x1="6" y1="7" x2="6.01" y2="7"/><line x1="6" y1="17" x2="6.01" y2="17"/>',
      },
      {
        path: '/tokens',
        label: '调用令牌',
        icon: '<circle cx="7.5" cy="15.5" r="4.5"/><path d="M11 12l9-9"/><path d="M16 7l3 3"/><path d="M19 4l2 2"/>',
      },
    ],
  },
  {
    title: '系统',
    items: [
      {
        path: '/config',
        label: '全局配置',
        icon: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
      },
      {
        path: '/audit',
        label: '日志审计',
        icon: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/>',
      },
    ],
  },
]

const router = useRouter()
const collapsed = ref(localStorage.getItem('asr_nav_rail') === '1')
const mobileOpen = ref(false)
const userMenuOpen = ref(false)
const userMenuWrap = ref(null)

function toggleNav() {
  if (window.innerWidth <= 860) {
    mobileOpen.value = !mobileOpen.value
  } else {
    collapsed.value = !collapsed.value
    localStorage.setItem('asr_nav_rail', collapsed.value ? '1' : '0')
  }
}

// 顶栏网关健康态
const healthData = ref(null)
const gatewayVersion = computed(() => (healthData.value && healthData.value.version) || '')
const healthState = computed(() => {
  const h = healthData.value
  if (!h) return { tone: 'neutral', label: '检查中…', tip: '正在获取网关健康状态' }
  if (h.status !== 'ok') return { tone: 'error', label: '服务异常', tip: `status=${h.status}` }
  if (h.config && h.config.last_error) {
    return { tone: 'error', label: '配置重载异常', tip: h.config.last_error }
  }
  const activeCount = (h.providers || []).filter((p) => p.enabled).length
  if (activeCount === 0) {
    return { tone: 'warning', label: '无启用账号', tip: '当前没有启用的提供商账号' }
  }
  return { tone: 'success', label: `运行正常 · ${activeCount} 账号在线`, tip: `版本 v${h.version}` }
})

async function refreshHealth() {
  try {
    healthData.value = await get('/health')
  } catch {
    healthData.value = { status: 'unreachable' }
  }
}

// Snackbar 通知系统
let toastSeq = 0
const toasts = ref([])

function notify(text, tone = 'success', duration = 4500) {
  if (!text) return
  const id = ++toastSeq
  const item = reactive({ id, text, tone, duration, timer: null })
  toasts.value.push(item)
  if (toasts.value.length > 4) {
    const oldest = toasts.value.shift()
    if (oldest && oldest.timer) clearTimeout(oldest.timer)
  }
  startToastTimer(item)
}

function startToastTimer(item) {
  if (item.timer) clearTimeout(item.timer)
  if (item.duration > 0) {
    item.timer = setTimeout(() => dismissToast(item.id), item.duration)
  }
}

function pauseToast(item) {
  if (item.timer) {
    clearTimeout(item.timer)
    item.timer = null
  }
}

function resumeToast(item) {
  startToastTimer(item)
}

function dismissToast(id) {
  const idx = toasts.value.findIndex((t) => t.id === id)
  if (idx >= 0) {
    const [removed] = toasts.value.splice(idx, 1)
    if (removed && removed.timer) clearTimeout(removed.timer)
  }
}

function onLegacyFlash(payload) {
  if (!payload) return
  if (typeof payload === 'string') {
    const isErr = payload.includes('失败') || payload.includes('异常') || payload.includes('错误')
    notify(payload, isErr ? 'error' : 'success')
  } else {
    notify(payload.text, payload.tone || 'success', payload.duration || 4500)
  }
}

provide('notify', notify)
provide('refreshHealth', refreshHealth)

// 用户菜单与退出登录
async function logout() {
  userMenuOpen.value = false
  try { await post('/admin/api/logout') } catch { /* 忽略 */ }
  auth.authed = false
  auth.mustChange = false
  auth.username = ''
  router.push('/login')
}

// 修改口令
const pwdOpen = ref(false)
const pwdError = ref('')
const pwdBusy = ref(false)
const showOldPwd = ref(false)
const showNewPwd = ref(false)
const pwdForm = reactive({ old_password: '', new_password: '', confirm: '' })
const showPwdModal = computed(() => auth.mustChange || pwdOpen.value)

function openPwd() {
  userMenuOpen.value = false
  pwdError.value = ''
  pwdForm.old_password = ''
  pwdForm.new_password = ''
  pwdForm.confirm = ''
  showOldPwd.value = false
  showNewPwd.value = false
  pwdOpen.value = true
}

function closePwd() {
  if (auth.mustChange) return
  pwdOpen.value = false
  pwdError.value = ''
}

async function changePwd() {
  pwdError.value = ''
  if (!pwdForm.old_password) { pwdError.value = '请填写原口令'; return }
  if (pwdForm.new_password.length < 8) { pwdError.value = '新口令至少 8 个字符'; return }
  if (pwdForm.new_password !== pwdForm.confirm) { pwdError.value = '两次输入的新口令不一致'; return }
  pwdBusy.value = true
  try {
    await post('/admin/api/password', {
      old_password: pwdForm.old_password,
      new_password: pwdForm.new_password,
    }, { keepSessionOn401: true })
    auth.mustChange = false
    pwdOpen.value = false
    pwdError.value = ''
    notify('管理员口令已更新，其他历史会话已自动下线', 'success')
  } catch (err) {
    pwdError.value = err.message
    pwdForm.new_password = ''
    pwdForm.confirm = ''
  } finally {
    pwdBusy.value = false
  }
}

function onDocClick(e) {
  if (userMenuOpen.value && userMenuWrap.value && !userMenuWrap.value.contains(e.target)) {
    userMenuOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('pointerdown', onDocClick)
  refreshHealth()
})

onUnmounted(() => {
  document.removeEventListener('pointerdown', onDocClick)
  for (const t of toasts.value) {
    if (t.timer) clearTimeout(t.timer)
  }
})
</script>
