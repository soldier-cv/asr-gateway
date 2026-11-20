<template>
  <div class="auth-wrap">
    <section class="auth-card">
      <span class="brand-mark"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 19c7 1 14-4 14-14C10 5 4 10 5 19z"></path><path d="M5 19c3-5 7-8 11-10"></path></svg></span>
      <h2>
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 3 7v6c0 5 4 7.5 9 8 5-.5 9-3 9-8V7z"></path><path d="M9 12l2 2 4-4"></path></svg>
        初始化 · 设置管理员
      </h2>
      <p class="note">首次启动需要设置管理员账号。该账号只用于管理控制台，与调用方 API Key 完全独立。</p>
      <p v-if="error" class="error-box">{{ error }}</p>
      <form @submit.prevent="submit">
        <label for="su-user">用户名</label>
        <input id="su-user" v-model="username" type="text" autocomplete="username" required maxlength="64" placeholder="例如 admin">
        <label for="su-pass" style="margin-top:10px">口令</label>
        <input id="su-pass" v-model="password" type="password" autocomplete="new-password" required minlength="8" placeholder="至少 8 个字符">
        <label for="su-pass2" style="margin-top:10px">确认口令</label>
        <input id="su-pass2" v-model="confirm" type="password" autocomplete="new-password" required minlength="8" placeholder="再输入一次">
        <label for="su-token" style="margin-top:10px">设置令牌</label>
        <input id="su-token" v-model="setupToken" type="text" autocomplete="off" required placeholder="一次性设置令牌">
        <p class="note" style="margin-top:6px">令牌来自部署环境的 ASR_SETUP_TOKEN，或部署目录下 secrets/setup_token 文件。</p>
        <div class="actions">
          <button class="primary" type="submit" :disabled="busy">创建管理员并进入控制台</button>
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
const confirm = ref('')
const setupToken = ref('')
const error = ref('')
const busy = ref(false)
const router = useRouter()

async function submit() {
  error.value = ''
  if (!username.value.trim()) { error.value = '请填写用户名'; return }
  if (password.value.length < 8) { error.value = '口令至少 8 个字符'; return }
  if (password.value !== confirm.value) { error.value = '两次口令不一致'; return }
  busy.value = true
  try {
    await post('/setup', { username: username.value.trim(), password: password.value, setup_token: setupToken.value.trim() })
    await refreshAuth()
    auth.mustChange = false  // 自建管理员口令，后端 must_change 为 false
    router.push('/dashboard')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}
</script>
