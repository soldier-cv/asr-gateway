import { reactive } from 'vue'

export const auth = reactive({
  ready: false,       // 首启状态探测是否完成
  needsSetup: false,  // /health.needs_setup
  authed: false,      // 管理会话是否有效
  username: '',
  // 后端登录响应带 must_change（用生成的初始口令登录时为 true），需要强制改密。
  // 注意：/auth-status 不返回该字段，刷新页面后无法从服务端恢复这个值，
  // 因此这里只在登录/首启时维护，不臆造接口去查询。
  mustChange: false,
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
    auth.mustChange = false  // 首启向导创建的账号 must_change 为 false
    auth.ready = true
    return
  }
  try {
    const status = await fetch('/auth-status').then((r) => (r.ok ? r.json() : null))
    auth.authed = !!(status && status.authed)
    auth.username = status && status.username ? status.username : ''
    // /auth-status 不含 must_change，刷新页面后无法得知；保留本次登录时设置的值，
    // 不在这里根据猜测覆盖（登录成功后 LoginView 会先 refreshAuth 再写入该值）。
  } catch {
    auth.authed = false
    auth.username = ''
    auth.mustChange = false
  }
  auth.ready = true
}
