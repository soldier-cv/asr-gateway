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
    auth.authed = false
    throw new ApiError((data && data.error && data.error.message) || '登录已失效', 401)
  }
  if (!resp.ok) {
    throw new ApiError((data && data.error && data.error.message) || `请求失败 ${resp.status}`, resp.status)
  }
  return data
}

export const get = (path) => api(path)
export const post = (path, json) => api(path, { method: 'POST', json })
export const put = (path, json) => api(path, { method: 'PUT', json })
export const patch = (path, json) => api(path, { method: 'PATCH', json })
export const del = (path, json) => api(path, { method: 'DELETE', json })
