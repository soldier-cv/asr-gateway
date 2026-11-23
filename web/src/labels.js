// 控制台统一枚举展示：后端存英文 code，页面只显示人话，code 作为次要提示保留。

export const CAPABILITIES = [
  { key: 'short', label: '短音频', hint: '单句识别，≤60 秒' },
  { key: 'file', label: '长音频', hint: '录音文件识别' },
  { key: 'stream', label: '实时流', hint: 'WebSocket 实时识别' },
]

const CAPABILITY_MAP = Object.fromEntries(CAPABILITIES.map((c) => [c.key, c.label]))

export function capabilityLabel(key) {
  return CAPABILITY_MAP[key] || key || '未知'
}

export const POLICIES = {
  failover: '额度用尽自动切换下一个账号',
  strict: '首选账号直接报错，不切换',
}

export function policyLabel(key) {
  return POLICIES[key] ? `${POLICIES[key]}（${key}）` : key || '未设置'
}

export const AUDIT_ACTIONS = {
  'admin.setup': '初始化管理员',
  login: '管理员登录',
  'password.change': '修改口令',
  'token.create': '发放令牌',
  'token.update': '修改令牌',
  'token.revoke': '吊销令牌',
  'config.save': '保存配置',
  'provider.probe': '账号测活',
  'provider.recognition_test': '识别测试（真实调用）',
  'audit.purge': '清理过期日志',
}

export function actionLabel(action) {
  return AUDIT_ACTIONS[action] || action || '未知操作'
}

const AUDIT_OUTCOMES = { ok: '成功', denied: '拒绝', error: '异常' }

export function outcomeLabel(outcome) {
  return AUDIT_OUTCOMES[outcome] || outcome || '未知'
}

export function formatTime(ts) {
  if (ts == null || ts === '') return '从未'
  const d = new Date(Number(ts) * 1000)
  if (Number.isNaN(d.getTime())) return '未知'
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function formatDate(value) {
  if (!value) return '—'
  return String(value)
}
