// 控制台统一枚举与格式化工具

export const CAPABILITIES = [
  { key: 'short', label: '短音频', hint: '单句识别，≤60 秒' },
  { key: 'file', label: '长音频', hint: '录音文件异步识别' },
  { key: 'stream', label: '实时流', hint: 'WebSocket 实时识别' },
]

export const SUPPORTED_CAPABILITIES = {
  tencent: ['short', 'file', 'stream'],
  baidu: ['short', 'stream'],
  local: ['short', 'stream'],
}

const CAPABILITY_MAP = Object.fromEntries(CAPABILITIES.map((c) => [c.key, c.label]))

export function capabilityLabel(key) {
  return CAPABILITY_MAP[key] || key || '未知'
}

export const PROVIDER_TYPES = [
  { value: 'tencent', label: '腾讯云 Tencent', short: '腾讯云' },
  { value: 'baidu', label: '百度智能云 Baidu', short: '百度智能云' },
  { value: 'local', label: '本地自建 Local', short: '本地自建' },
]

const PROVIDER_TYPE_MAP = Object.fromEntries(PROVIDER_TYPES.map((p) => [p.value, p.short]))

export function providerTypeLabel(type) {
  return PROVIDER_TYPE_MAP[type] || type || '未知'
}

export const POLICIES = {
  failover: '额度用尽自动切换下一个账号',
  strict: '首选账号直接报错，不切换',
}

export const POLICY_SHORT = {
  failover: '自动切换',
  strict: '严格单账号',
}

export function policyLabel(key) {
  return POLICIES[key] || key || '未设置'
}

export function policyShortLabel(key) {
  return POLICY_SHORT[key] || key || '未设置'
}

export function quotaUnitLabel(unit) {
  if (unit === 'count') return '次'
  if (unit === 'second') return '秒'
  return '小时'
}

export const AUDIT_ACTIONS = {
  'admin.setup': '初始化管理员',
  login: '管理员登录',
  'password.change': '修改口令',
  'token.create': '发放令牌',
  'token.update': '修改令牌',
  'token.revoke': '吊销令牌',
  'config.save': '保存整体配置',
  'config.reload': '重载配置',
  'settings.save': '更新全局配置',
  'provider.create': '新增提供商账号',
  'provider.update': '更新提供商账号',
  'provider.toggle': '启停提供商账号',
  'provider.delete': '删除提供商账号',
  'provider.probe': '账号测活',
  'provider.recognition_test': '识别测试',
  'audit.purge': '清理过期日志',
}

export function actionLabel(action) {
  return AUDIT_ACTIONS[action] || action || '未知操作'
}

const AUDIT_OUTCOMES = { ok: '成功', denied: '拒绝', error: '异常' }

export function outcomeLabel(outcome) {
  return AUDIT_OUTCOMES[outcome] || outcome || '未知'
}

export function formatTime(ts, withSeconds = false) {
  if (ts == null || ts === '') return '从未'
  const d = new Date(Number(ts) * 1000)
  if (Number.isNaN(d.getTime())) return '未知'
  const pad = (n) => String(n).padStart(2, '0')
  const base = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  return withSeconds ? `${base}:${pad(d.getSeconds())}` : base
}

export function formatNumber(val) {
  if (val == null || val === '') return '-'
  const n = Number(val)
  if (Number.isNaN(n)) return String(val)
  if (Number.isInteger(n)) return n.toLocaleString('zh-CN')
  return Number(n.toFixed(2)).toLocaleString('zh-CN')
}
