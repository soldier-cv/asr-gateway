import { reactive } from 'vue'

export const auth = reactive({
  ready: false,
  needsSetup: false,
  authed: false,
  username: '',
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
    auth.mustChange = false
    auth.ready = true
    return
  }
  try {
    const status = await fetch('/auth-status', { credentials: 'same-origin' }).then((r) =>
      r.ok ? r.json() : null
    )
    auth.authed = !!(status && status.authed)
    auth.username = status && status.username ? status.username : ''
    auth.mustChange = !!(status && status.must_change)
  } catch {
    auth.authed = false
    auth.username = ''
    auth.mustChange = false
  }
  auth.ready = true
}
