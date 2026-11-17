import { reactive } from 'vue'

export const auth = reactive({
  ready: false,       // 首启状态探测是否完成
  needsSetup: false,  // /health.needs_setup
  authed: false,      // 管理会话是否有效
  username: '',
})

export async function refreshAuth() {
  try {
    const health = await fetch('/health').then((r) => (r.ok ? r.json() : null))
    auth.needsSetup = !!(health && health.needs_setup)
  } catch {
    auth.needsSetup = false
  }
  if (auth.needsSetup) {
    auth.authed = false
    auth.username = ''
    auth.ready = true
    return
  }
  try {
    const status = await fetch('/auth-status').then((r) => (r.ok ? r.json() : null))
    auth.authed = !!(status && status.authed)
    auth.username = status && status.username ? status.username : ''
  } catch {
    auth.authed = false
    auth.username = ''
  }
  auth.ready = true
}
