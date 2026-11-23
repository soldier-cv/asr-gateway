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
      <div class="header-actions">
        <span class="user-chip"><span class="avatar">{{ (auth.username || '管').slice(0, 1).toUpperCase() }}</span>{{ auth.username || '管理员' }}</span>
        <button type="button" @click="openPwd">修改口令</button>
        <button type="button" @click="logout">退出登录</button>
      </div>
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

    <!-- 修改口令：must_change 时强制弹出，不可通过遮罩/取消绕过 -->
    <div v-if="showPwdModal" class="modal" @click.self="closePwd">
      <div class="dialog" role="dialog" aria-modal="true" aria-label="修改口令">
        <h2>修改口令</h2>
        <p v-if="auth.mustChange" class="note">当前使用的是初始口令，请先设置新口令再继续使用控制台。</p>
        <p v-if="pwdError" class="error-box">{{ pwdError }}</p>
        <form @submit.prevent="changePwd">
          <label for="pwd-old">原口令</label>
          <input id="pwd-old" v-model="pwdForm.old_password" type="password" autocomplete="current-password" required>
          <label for="pwd-new" style="margin-top:10px">新口令（至少 8 个字符）</label>
          <input id="pwd-new" v-model="pwdForm.new_password" type="password" autocomplete="new-password" required minlength="8">
          <label for="pwd-confirm" style="margin-top:10px">确认新口令</label>
          <input id="pwd-confirm" v-model="pwdForm.confirm" type="password" autocomplete="new-password" required minlength="8">
          <div class="actions">
            <button class="primary" type="submit" :disabled="pwdBusy">保存新口令</button>
            <button v-if="!auth.mustChange" type="button" @click="closePwd">取消</button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, reactive, computed } from 'vue'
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
  auth.mustChange = false
  auth.username = ''
  router.push('/login')
}

const pwdOpen = ref(false)
const pwdError = ref('')
const pwdBusy = ref(false)
const pwdForm = reactive({ old_password: '', new_password: '', confirm: '' })
const showPwdModal = computed(() => auth.mustChange || pwdOpen.value)

function openPwd() {
  pwdError.value = ''
  pwdForm.old_password = ''
  pwdForm.new_password = ''
  pwdForm.confirm = ''
  pwdOpen.value = true
}
function closePwd() {
  if (auth.mustChange) return  // 强制改密时不允许关闭
  pwdOpen.value = false
  pwdError.value = ''
}
async function changePwd() {
  pwdError.value = ''
  if (!pwdForm.old_password) { pwdError.value = '请填写原口令'; return }
  if (pwdForm.new_password.length < 8) { pwdError.value = '新口令至少 8 个字符'; return }
  if (pwdForm.new_password !== pwdForm.confirm) { pwdError.value = '两次新口令不一致'; return }
  pwdBusy.value = true
  try {
    await post('/admin/api/password', {
      old_password: pwdForm.old_password,
      new_password: pwdForm.new_password,
    }, { keepSessionOn401: true })  // 原口令错误返回 401，但不代表会话失效，需展示错误
    auth.mustChange = false
    pwdOpen.value = false
    pwdError.value = ''
    setFlash('口令已修改')
  } catch (err) {
    pwdError.value = err.message
    pwdForm.new_password = ''
    pwdForm.confirm = ''
  } finally {
    pwdBusy.value = false
  }
}
</script>
