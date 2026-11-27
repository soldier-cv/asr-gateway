<template>
  <div class="auth-page">
    <section class="auth-card">
      <div class="auth-brand">
        <span class="brand-badge">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z" />
            <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
            <path d="M12 19v3" />
          </svg>
        </span>
        <span class="brand-name">ASR 网关控制台</span>
      </div>

      <h1 class="auth-title">初始化管理员</h1>
      <p class="auth-sub">首次启动请创建管理员账号，与 Agent/MCP 数据面令牌完全独立。</p>

      <div v-if="error" class="banner" data-tone="error">
        <div class="banner-content">
          <svg class="banner-icon" viewBox="0 0 24 24" aria-hidden="true">
            <circle cx="12" cy="12" r="10" />
            <path d="M15 9l-6 6M9 9l6 6" />
          </svg>
          <span>{{ error }}</span>
        </div>
      </div>

      <form class="auth-form" @submit.prevent="submit">
        <div class="field">
          <label class="field-label" for="su-user">管理员用户名 <span class="req">*</span></label>
          <input
            id="su-user"
            v-model="username"
            type="text"
            autocomplete="username"
            maxlength="64"
            placeholder="例如 admin"
            autofocus
            required
          >
        </div>

        <div class="field">
          <label class="field-label" for="su-pass">口令 <span class="opt">至少 8 位</span></label>
          <div class="input-wrap">
            <input
              id="su-pass"
              v-model="password"
              :type="showPwd ? 'text' : 'password'"
              autocomplete="new-password"
              minlength="8"
              placeholder="请设置强口令"
              required
            >
            <button
              type="button"
              class="btn-icon input-suffix-btn"
              :aria-label="showPwd ? '隐藏口令' : '显示口令'"
              @click="showPwd = !showPwd"
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                <circle cx="12" cy="12" r="3" />
              </svg>
            </button>
          </div>
        </div>

        <div class="field">
          <label class="field-label" for="su-pass2">确认口令 <span class="req">*</span></label>
          <input
            id="su-pass2"
            v-model="confirm"
            :type="showPwd ? 'text' : 'password'"
            autocomplete="new-password"
            minlength="8"
            placeholder="再次输入口令"
            required
          >
        </div>

        <div class="field">
          <label class="field-label" for="su-token">一次性设置令牌 <span class="req">*</span></label>
          <input
            id="su-token"
            v-model="setupToken"
            type="text"
            autocomplete="off"
            placeholder="来自 ASR_SETUP_TOKEN 或 secrets/setup_token"
            required
          >
        </div>

        <div class="auth-actions">
          <button class="btn btn-filled" type="submit" :disabled="busy">
            {{ busy ? '创建中…' : '创建并进入控制台' }}
          </button>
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
const showPwd = ref(false)
const error = ref('')
const busy = ref(false)
const router = useRouter()

async function submit() {
  error.value = ''
  if (!username.value.trim()) { error.value = '请填写用户名'; return }
  if (password.value.length < 8) { error.value = '口令至少 8 个字符'; return }
  if (password.value !== confirm.value) { error.value = '两次输入的口令不一致'; return }
  busy.value = true
  try {
    await post('/setup', {
      username: username.value.trim(),
      password: password.value,
      setup_token: setupToken.value.trim(),
    })
    await refreshAuth()
    auth.mustChange = false
    router.push('/dashboard')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}
</script>
