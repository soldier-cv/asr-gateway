import { auth } from './auth'

export class ApiError extends Error {
  constructor(message, status) {
    super(message)
    this.status = status
  }
}

export async function api(path, options = {}) {
  const opts = options || {}
  const headers = Object.assign({}, opts.headers || {})
  let body = opts.body
  if (opts.json !== undefined) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(opts.json)
  }
  let resp
  try {
    resp = await fetch(path, {
      method: opts.method || 'GET',
      headers,
      body,
      credentials: 'same-origin',
    })
  } catch (err) {
    throw new ApiError('无法连接网关服务', 0)
  }
  const text = await resp.text()
  let data = null
  if (text) {
    try { data = JSON.parse(text) } catch { data = null }
  }
  if (resp.status === 401) {
    // 登录/改密这类"凭证校验"接口用 401 表示凭证错误，并不代表会话失效，
    // 调用方传 keepSessionOn401 时不改会话状态、不跳转，以便视图展示后端错误信息。
    if (!opts.keepSessionOn401) {
      auth.authed = false
      // 会话失效即回登录页。这里用动态 import 而不是顶层静态 import：
      // router.js → AppShell/各视图 → api.js 会形成 ESM 循环依赖，动态导入在运行时
      // 拿到的是已求值模块，可安全避开该环。
      // 与 App.vue 里 watch(auth.authed) 的方案相比，把跳转放在 401 发生处不会干扰
      // AppShell 退出登录时自己发起的 router.push('/login')。
      import('./router').then(({ router }) => {
        const name = router.currentRoute.value && router.currentRoute.value.name
        if (name !== 'login' && name !== 'setup') router.push('/login')
      }).catch(() => { /* 路由尚未就绪时忽略，保留下面的 ApiError 供视图展示 */ })
    }
    throw new ApiError((data && data.error && data.error.message) || '登录已失效', 401)
  }
  if (!resp.ok) {
    throw new ApiError((data && data.error && data.error.message) || `请求失败 ${resp.status}`, resp.status)
  }
  return data
}

export const get = (path) => api(path)
export const post = (path, json, opts) => api(path, Object.assign({ method: 'POST', json }, opts || {}))
export const put = (path, json) => api(path, { method: 'PUT', json })
export const patch = (path, json) => api(path, { method: 'PATCH', json })
export const del = (path, json) => api(path, { method: 'DELETE', json })
