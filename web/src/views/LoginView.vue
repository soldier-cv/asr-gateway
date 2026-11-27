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

      <h1 class="auth-title">管理员登录</h1>
      <p class="auth-sub">使用管理员账号进入控制台。数据面 API Key 无法登录管理界面。</p>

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
          <label class="field-label" for="lg-user">用户名</label>
          <input
            id="lg-user"
            v-model="username"
            type="text"
            autocomplete="username"
            placeholder="请输入管理员用户名"
            autofocus
            required
          >
        </div>

        <div class="field">
          <label class="field-label" for="lg-pass">口令</label>
          <div class="input-wrap">
            <input
              id="lg-pass"
              v-model="password"
              :type="showPwd ? 'text' : 'password'"
              autocomplete="current-password"
              placeholder="请输入口令"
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

        <div class="auth-actions">
          <button class="btn btn-filled" type="submit" :disabled="busy">
            {{ busy ? '登录中…' : '登录' }}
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
const showPwd = ref(false)
const error = ref('')
const busy = ref(false)
const router = useRouter()

async function submit() {
  error.value = ''
  busy.value = true
  try {
    const result = await post(
      '/admin/api/login',
      { username: username.value.trim(), password: password.value },
      { keepSessionOn401: true }
    )
    await refreshAuth()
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
