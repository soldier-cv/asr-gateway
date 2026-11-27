import { createRouter, createWebHistory } from 'vue-router'
import { auth, refreshAuth } from './auth'
import AppShell from './components/AppShell.vue'
import SetupView from './views/SetupView.vue'
import LoginView from './views/LoginView.vue'
import DashboardView from './views/DashboardView.vue'
import TokensView from './views/TokensView.vue'
import UsageView from './views/UsageView.vue'
import ProvidersView from './views/ProvidersView.vue'
import ConfigView from './views/ConfigView.vue'
import AuditView from './views/AuditView.vue'

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/setup', name: 'setup', component: SetupView, meta: { title: '初始化管理员' } },
    { path: '/login', name: 'login', component: LoginView, meta: { title: '登录' } },
    {
      path: '/',
      component: AppShell,
      children: [
        { path: '', redirect: '/dashboard' },
        { path: 'dashboard', name: 'dashboard', component: DashboardView, meta: { title: '仪表盘' } },
        { path: 'tokens', name: 'tokens', component: TokensView, meta: { title: '调用令牌' } },
        // 不能叫 /usage：那是数据面 GET /usage 接口，直接访问会被 API 抢先匹配返回 JSON。
        { path: 'usage-report', name: 'usage', component: UsageView, meta: { title: '用量报表' } },
        { path: 'providers', name: 'providers', component: ProvidersView, meta: { title: '提供商账号' } },
        { path: 'config', name: 'config', component: ConfigView, meta: { title: '全局配置' } },
        { path: 'audit', name: 'audit', component: AuditView, meta: { title: '日志审计' } },
      ],
    },
    { path: '/:pathMatch(.*)*', redirect: '/dashboard' },
  ],
})

router.beforeEach(async (to) => {
  if (!auth.ready) await refreshAuth()
  if (auth.needsSetup && to.name !== 'setup') return { name: 'setup' }
  if (!auth.needsSetup && !auth.authed && to.name !== 'login') return { name: 'login' }
  if (auth.authed && (to.name === 'login' || to.name === 'setup')) return { name: 'dashboard' }
  return true
})

router.afterEach((to) => {
  const title = to.meta && to.meta.title
  document.title = title ? `${title} - ASR 网关控制台` : 'ASR 网关控制台'
})
