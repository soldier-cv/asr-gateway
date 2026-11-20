<template>
  <div class="auth-wrap">
    <section class="auth-card">
      <span class="brand-mark"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 19c7 1 14-4 14-14C10 5 4 10 5 19z"></path><path d="M5 19c3-5 7-8 11-10"></path></svg></span>
      <h2>
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="11" width="14" height="9" rx="2"></rect><path d="M8 11V8a4 4 0 0 1 8 0v3"></path></svg>
        管理员登录
      </h2>
      <p class="note">使用初始化时设置的管理员账号登录。</p>
      <p v-if="error" class="error-box">{{ error }}</p>
      <form @submit.prevent="submit">
        <label for="lg-user">用户名</label>
        <input id="lg-user" v-model="username" type="text" autocomplete="username" required>
        <label for="lg-pass" style="margin-top:10px">口令</label>
        <input id="lg-pass" v-model="password" type="password" autocomplete="current-password" required>
        <div class="actions">
          <button class="primary" type="submit" :disabled="busy">登录</button>
        </div>
      </form>
    </section>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { post } from '../api'
import { auth, refreshAuth } from '../auth'

const username = ref('')
const password = ref('')
const error = ref('')
const busy = ref(false)
const router = useRouter()

async function submit() {
  error.value = ''
  busy.value = true
  try {
    const result = await post('/admin/api/login',
      { username: username.value.trim(), password: password.value },
      { keepSessionOn401: true })  // 口令错误返回 401，属于凭证校验失败，不触发会话跳转
    await refreshAuth()
    // 后端在管理员用生成的初始口令登录时返回 must_change=true，交由 AppShell 强制改密。
    auth.mustChange = !!(result && result.must_change)
    router.push('/dashboard')
  } catch (err) {
    error.value = err.message
    password.value = ''
  } finally {
    busy.value = false
  }
}
</script>
