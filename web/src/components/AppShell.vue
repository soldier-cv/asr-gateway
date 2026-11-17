<template>
  <div class="shell">
    <header class="shell-header">
      <div class="brand">
        <span class="brand-mark"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 19c7 1 14-4 14-14C10 5 4 10 5 19z"></path><path d="M5 19c3-5 7-8 11-10"></path></svg></span>
        <div>
          <div class="brand-title">ASR 网关控制台</div>
          <div class="brand-sub">多厂商语音识别 · 统一入口</div>
        </div>
      </div>
      <button type="button" @click="logout">退出登录</button>
    </header>
    <div class="layout">
      <nav class="sidebar" aria-label="主导航">
        <RouterLink v-for="item in nav" :key="item.path" :to="item.path">{{ item.label }}</RouterLink>
      </nav>
      <main class="content">
        <p v-if="flash" class="flash">{{ flash }}</p>
        <RouterView v-slot="{ Component }">
          <component :is="Component" @flash="setFlash" />
        </RouterView>
      </main>
    </div>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { auth } from '../auth'
import { post } from '../api'

const nav = [
  { path: '/dashboard', label: '仪表' },
  { path: '/tokens', label: '令牌' },
  { path: '/usage-report', label: '用量' },
  { path: '/providers', label: '提供商' },
  { path: '/config', label: '配置面板' },
  { path: '/audit', label: '日志审计' },
]

const flash = ref('')
const router = useRouter()
function setFlash(text) {
  flash.value = text || ''
  if (text) setTimeout(() => { if (flash.value === text) flash.value = '' }, 5000)
}
async function logout() {
  try { await post('/admin/api/logout') } catch { /* 忽略 */ }
  auth.authed = false
  auth.username = ''
  router.push('/login')
}
</script>
