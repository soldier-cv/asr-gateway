<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="6" rx="2"></rect><rect x="3" y="14" width="18" height="6" rx="2"></rect></svg>
      提供商
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>

    <div class="actions" style="justify-content:flex-end">
      <button type="button" @click="reload">重新加载配置</button>
      <button type="button" class="primary" @click="openNew">+ 新增账号</button>
    </div>

    <div class="scroll"><table>
      <thead><tr>
        <th>名称</th><th>类型</th><th>优先级</th><th>权重</th><th>能力</th><th>状态</th><th>操作</th>
      </tr></thead>
      <tbody>
        <tr v-for="p in rows" :key="p.name">
          <td><b>{{ p.name }}</b></td>
          <td>{{ p.type }}</td>
          <td>{{ p.priority }}</td>
          <td>{{ p.weight }}</td>
          <td>
            <span v-for="cap in p.capabilities" :key="cap" class="scope-tag">{{ capabilityLabel(cap) }} <small>{{ cap }}</small></span>
          </td>
          <td><span class="badge" :data-tone="p.enabled ? 'success' : 'neutral'">{{ p.enabled ? '启用' : '停用' }}</span></td>
          <td>
            <div class="row-actions">
              <button type="button" @click="toggle(p)">{{ p.enabled ? '停用' : '启用' }}</button>
              <button type="button" @click="openEdit(p)">编辑</button>
              <button type="button" :disabled="busy[p.name]" @click="probe(p)">测活</button>
              <button type="button" :disabled="busy[p.name]" title="用内置样音发起真实识别，会产生厂商用量并计入该账号 short 额度" @click="recTest(p)">识别测试</button>
              <button type="button" class="danger" @click="remove(p)">{{ armed[p.name] ? '确认删除' : '删除' }}</button>
            </div>
          </td>
        </tr>
        <tr v-if="!rows.length"><td colspan="7">
          <div class="empty-state">
            <div class="empty-mark"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="6" rx="2"></rect><rect x="3" y="14" width="18" height="6" rx="2"></rect></svg></div>
            <b>还没有供应商账号</b>
            <p>新增一个账号后即可在这里管理优先级、能力与额度</p>
            <button type="button" class="primary" @click="openNew">+ 新增账号</button>
          </div>
        </td></tr>
      </tbody>
    </table></div>

    <div v-if="testResult" class="rec-test-result">
      <h3>
        识别测试 · {{ testResult.provider }}
        <span class="badge" :data-tone="testResult.ok ? 'success' : 'error'">{{ testResult.ok ? '成功' : '失败' }}</span>
      </h3>
      <template v-if="testResult.ok">
        <p><b>样音原文</b>：{{ testResult.sample.expected_text }}</p>
        <p><b>识别结果</b>：{{ testResult.text || '（空）' }}</p>
        <p class="muted">识别结果不保证逐字一致；本次为真实调用，已计入该账号 short 额度。</p>
      </template>
      <template v-else>
        <p><b>错误码</b>：{{ testResult.error.code }}</p>
        <p><b>错误信息</b>：{{ testResult.error.message }}</p>
        <p class="muted">{{ testResult.note || '请核对密钥、能力、额度与网络后重试。' }}</p>
      </template>
    </div>

    <div v-if="dialogOpen" class="modal" @click.self="dialogOpen = false">
      <div class="dialog dialog-wide" role="dialog" aria-modal="true" :aria-label="editing ? '编辑账号' : '新增账号'">
        <header class="dialog-head">
          <h2>{{ editing ? '编辑账号' : '新增账号' }}</h2>
          <button type="button" class="dialog-close" aria-label="关闭" @click="dialogOpen = false">×</button>
        </header>
        <div class="dialog-body">
          <p class="error-box" v-if="dialogError">{{ dialogError }}</p>
          <div class="dialog-col">
            <h3>基础</h3>
            <div class="grid-2">
              <div><label>名称</label><input v-model="form.name" type="text" placeholder="例如 tencent-acc1"></div>
              <div><label>平台类型</label><AppSelect v-model="form.type" :options="typeOptions" @change="onTypeChange" /></div>
              <div><label>优先级（小者优先）</label><input v-model.number="form.priority" type="number"></div>
              <div><label>权重</label><input v-model.number="form.weight" type="number" step="0.1"></div>
            </div>

            <h3>平台配置 · {{ typeLabels[form.type] || form.type }}</h3>
            <div class="platform-box" v-if="form.type === 'tencent'">
              <div class="grid-3">
                <div><label>SecretId</label><input v-model="form.secrets.SECRET_ID" type="text" placeholder="腾讯云 SecretId" autocomplete="off"></div>
                <div><label>SecretKey</label><input v-model="form.secrets.SECRET_KEY" type="password" placeholder="腾讯云 SecretKey" autocomplete="new-password"></div>
                <div><label>AppId</label><input v-model="form.secrets.APP_ID" type="text" placeholder="实时流识别需要" autocomplete="off"></div>
              </div>
              <div class="grid-3" style="margin-top:10px">
                <div><label>地域 Region</label><input v-model="form.options.region" type="text" placeholder="ap-guangzhou"></div>
                <div><label>对账时长单位</label><AppSelect v-model="form.options.usage_duration_unit" :options="durationUnitOptions" /></div>
                <div><label>短音频引擎</label><input v-model="form.options.engine_short" type="text" placeholder="16k_zh"></div>
                <div><label>录音文件引擎</label><input v-model="form.options.engine_file" type="text" placeholder="16k_zh"></div>
                <div><label>实时流引擎</label><input v-model="form.options.engine_stream" type="text" placeholder="16k_zh"></div>
              </div>
            </div>
            <div class="platform-box" v-else-if="form.type === 'baidu'">
              <div class="grid-3">
                <div><label>AppID</label><input v-model="form.secrets.APP_ID" type="text" placeholder="百度应用 AppID" autocomplete="off"></div>
                <div><label>API Key</label><input v-model="form.secrets.API_KEY" type="text" placeholder="百度 API Key" autocomplete="off"></div>
                <div><label>Secret Key</label><input v-model="form.secrets.SECRET_KEY" type="password" placeholder="百度 Secret Key" autocomplete="new-password"></div>
              </div>
              <div class="grid-3" style="margin-top:10px">
                <div><label>短识别模型 dev_pid</label><input v-model.number="form.options.dev_pid_short" type="number" placeholder="1537"></div>
                <div><label>实时模型 dev_pid</label><input v-model.number="form.options.dev_pid_stream" type="number" placeholder="15372"></div>
                <div><label>CUID</label><input v-model="form.options.cuid" type="text" placeholder="asr-gateway"></div>
              </div>
              <p class="note">实时识别固定 16kHz 单声道；暂不提供长音频 file 能力。</p>
            </div>
            <div class="platform-box" v-else>
              <div class="grid-2">
                <div><label>服务地址 Base URL</label><input v-model="form.options.base_url" type="text" placeholder="http://127.0.0.1:8710"></div>
                <div><label>模型 Model</label><input v-model="form.options.model" type="text" placeholder="sensevoice"></div>
              </div>
            </div>
          </div>

          <div class="dialog-col">
            <h3>可用能力</h3>
            <div class="scopes">
              <label v-for="cap in caps" :key="cap" class="cap-check">
                <input type="checkbox" v-model="form.caps[cap]"> {{ capabilityLabel(cap) }} <small>{{ cap }}</small>
              </label>
            </div>

            <h3>额度（按业务）</h3>
            <div class="quota-rows">
              <div v-for="cap in caps" :key="cap" class="quota-row">
                <span class="quota-name">{{ capabilityLabel(cap) }} <small>{{ cap }}</small></span>
                <AppSelect v-model="form.quota[cap].unit" :options="unitOptions" />
                <input v-model.number="form.quota[cap].monthly" type="number" min="0" step="1" :disabled="form.quota[cap].unlimited">
                <label class="inline"><input type="checkbox" v-model="form.quota[cap].unlimited"> 不限</label>
              </div>
            </div>

            <label class="inline" style="margin-top:16px"><input type="checkbox" v-model="form.enabled"> 启用该账号</label>
          </div>
        </div>
        <footer class="dialog-foot">
          <button type="button" class="primary" :disabled="saving" @click="commit">保存</button>
          <button type="button" @click="dialogOpen = false">取消</button>
        </footer>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get, put, post } from '../api'
import { capabilityLabel, CAPABILITIES } from '../labels'
import AppSelect from '../components/AppSelect.vue'

const emit = defineEmits(['flash'])
const caps = CAPABILITIES.map((c) => c.key)
const typeOptions = [
  { value: 'tencent', label: '腾讯云 Tencent' },
  { value: 'baidu', label: '百度智能云 Baidu' },
  { value: 'local', label: '本地自建 Local' },
]
const typeLabels = { tencent: '腾讯云', baidu: '百度智能云', local: '本地自建 ASR' }
const durationUnitOptions = [
  { value: 'second', label: '秒' },
  { value: 'hour', label: '小时' },
]
const unitOptions = [{ value: 'count', label: '次' }, { value: 'hour', label: '小时' }]

const rows = ref([])
const busy = reactive({})
const armed = reactive({})
const error = ref('')
const testResult = ref(null)
const dialogOpen = ref(false)
const dialogError = ref('')
const editing = ref(null)
const saving = ref(false)
const form = reactive(emptyForm())

function emptyQuota() {
  const q = {}
  for (const c of caps) q[c] = { unit: c === 'short' ? 'count' : 'hour', monthly: c === 'short' ? 5000 : 5, unlimited: false }
  return q
}
function emptyForm() {
  return {
    name: '', type: 'tencent', enabled: true, priority: 10, weight: 1,
    caps: { short: false, file: false, stream: false },
    quota: emptyQuota(),
    secrets: { SECRET_ID: '', SECRET_KEY: '', APP_ID: '', API_KEY: '' },
    options: { region: 'ap-guangzhou', usage_duration_unit: 'second',
               engine_short: '16k_zh', engine_file: '16k_zh', engine_stream: '16k_zh',
               dev_pid_short: 1537, dev_pid_stream: 15372, cuid: 'asr-gateway' },
  }
}

function toForm(p) {
  const f = emptyForm()
  f.name = p.name || ''
  f.type = p.type || 'tencent'
  f.enabled = p.enabled !== false
  f.priority = p.priority ?? 10
  f.weight = p.weight ?? 1
  if (p.secrets && typeof p.secrets === 'object') {
    f.secrets = {
      SECRET_ID: p.secrets.SECRET_ID || '',
      SECRET_KEY: p.secrets.SECRET_KEY || '',
      APP_ID: p.secrets.APP_ID || '',
      API_KEY: p.secrets.API_KEY || '',
    }
  }
  for (const c of caps) {
    f.caps[c] = (p.capabilities || []).includes(c)
    const q = (p.quota || {})[c]
    if (q) f.quota[c] = { unit: q.unit || 'count', monthly: q.monthly ?? 0, unlimited: !!q.unlimited }
  }
  if (p.type === 'local') {
    f.options = { base_url: (p.options || {}).base_url || 'http://127.0.0.1:8710',
                  model: (p.options || {}).model || 'sensevoice' }
  } else if (p.type === 'baidu') {
    f.options = { dev_pid_short: (p.options || {}).dev_pid_short ?? 1537,
                  dev_pid_stream: (p.options || {}).dev_pid_stream ?? 15372,
                  cuid: (p.options || {}).cuid || 'asr-gateway' }
  } else {
    f.options = { region: (p.options || {}).region || 'ap-guangzhou',
                  usage_duration_unit: (p.options || {}).usage_duration_unit || 'second',
                  engine_short: (p.options || {}).engine_short || '16k_zh',
                  engine_file: (p.options || {}).engine_file || '16k_zh',
                  engine_stream: (p.options || {}).engine_stream || '16k_zh' }
  }
  return f
}

function onTypeChange() {
  if (form.type === 'local') {
    form.options = { base_url: 'http://127.0.0.1:8710', model: 'sensevoice' }
  } else if (form.type === 'baidu') {
    form.options = { dev_pid_short: 1537, dev_pid_stream: 15372, cuid: 'asr-gateway' }
  } else {
    form.options = { region: 'ap-guangzhou', usage_duration_unit: 'second',
                     engine_short: '16k_zh', engine_file: '16k_zh', engine_stream: '16k_zh' }
  }
}

function fromForm(base) {
  const quota = {}
  const capabilities = []
  for (const c of caps) {
    if (form.caps[c]) capabilities.push(c)
    quota[c] = form.quota[c].unlimited
      ? { unit: form.quota[c].unit, unlimited: true }
      : { unit: form.quota[c].unit, monthly: Number(form.quota[c].monthly) }
  }
  let secrets = null
  let options = {}
  if (form.type === 'tencent') {
    secrets = {
      SECRET_ID: form.secrets.SECRET_ID.trim(),
      SECRET_KEY: form.secrets.SECRET_KEY.trim(),
      APP_ID: form.secrets.APP_ID.trim(),
    }
    options = { region: form.options.region.trim(), usage_duration_unit: form.options.usage_duration_unit,
                engine_short: form.options.engine_short.trim(), engine_file: form.options.engine_file.trim(),
                engine_stream: form.options.engine_stream.trim() }
  } else if (form.type === 'baidu') {
    secrets = {
      APP_ID: form.secrets.APP_ID.trim(),
      API_KEY: form.secrets.API_KEY.trim(),
      SECRET_KEY: form.secrets.SECRET_KEY.trim(),
    }
    options = { dev_pid_short: Number(form.options.dev_pid_short),
                dev_pid_stream: Number(form.options.dev_pid_stream),
                cuid: form.options.cuid.trim() || 'asr-gateway' }
  } else {
    options = { base_url: form.options.base_url.trim(), model: form.options.model.trim() }
  }
  return {
    ...(base || {}),
    name: form.name.trim(),
    type: form.type,
    enabled: !!form.enabled,
    priority: Number(form.priority),
    weight: Number(form.weight),
    secrets,
    options,
    capabilities,
    quota,
  }
}

async function load() {
  try {
    const cfg = await get('/admin/api/config')
    rows.value = cfg.providers || []
  } catch (err) { error.value = err.message }
}

async function saveAll(next) {
  const cfg = await get('/admin/api/config')
  await put('/admin/api/config', { settings: cfg.settings, providers: next })
  await load()
}

function openNew() {
  editing.value = null
  Object.assign(form, emptyForm())
  dialogError.value = ''
  dialogOpen.value = true
}
function openEdit(p) {
  editing.value = p
  Object.assign(form, toForm(p))
  dialogError.value = ''
  dialogOpen.value = true
}
async function commit() {
  dialogError.value = ''
  if (!form.name.trim()) { dialogError.value = '请填写名称'; return }
  if (!caps.some((c) => form.caps[c])) { dialogError.value = '至少选择一种能力'; return }
  if (form.type === 'tencent') {
    if (!form.secrets.SECRET_ID.trim() || !form.secrets.SECRET_KEY.trim()) {
      dialogError.value = '请填写 SecretId 与 SecretKey'; return
    }
  }
  if (rows.value.some((p) => p.name === form.name.trim() && (!editing.value || p.name !== editing.value.name))) {
    dialogError.value = '该名称已存在'; return
  }
  saving.value = true
  try {
    const next = rows.value.map((p) => (editing.value && p.name === editing.value.name ? fromForm(p) : p))
    if (!editing.value) next.push(fromForm(null))
    await saveAll(next)
    emit('flash', editing.value ? '账号已更新' : '账号已新增')
    dialogOpen.value = false
  } catch (err) { dialogError.value = err.message }
  finally { saving.value = false }
}
async function toggle(p) {
  try {
    await saveAll(rows.value.map((x) => (x.name === p.name ? { ...x, enabled: !x.enabled } : x)))
    emit('flash', `${p.name} 已${p.enabled ? '停用' : '启用'}`)
  } catch (err) { error.value = err.message }
}
function disarmAll() {
  for (const key of Object.keys(armed)) delete armed[key]
}
async function remove(p) {
  if (!armed[p.name]) { disarmAll(); armed[p.name] = true; return }  // 切换目标时复位其它按钮
  try {
    await saveAll(rows.value.filter((x) => x.name !== p.name))
    emit('flash', `${p.name} 已删除`)
    disarmAll()
  } catch (err) {
    armed[p.name] = false
    error.value = err.message
  }
}
async function probe(p) {
  busy[p.name] = true
  try {
    const r = await post(`/admin/api/providers/${encodeURIComponent(p.name)}/probe`)
    emit('flash', `${p.name}：${r.ok ? '正常' : '异常 - ' + (r.detail || '')}`)
  } catch (err) { emit('flash', err.message) }
  finally { busy[p.name] = false }
}
async function recTest(p) {
  busy[p.name] = true
  try {
    testResult.value = await post(`/admin/api/providers/${encodeURIComponent(p.name)}/recognition-test`)
    emit('flash', testResult.value.ok
      ? `${p.name}：识别测试成功`
      : `${p.name}：识别测试失败 - ${testResult.value.error.message}`)
  } catch (err) { emit('flash', err.message) }
  finally { busy[p.name] = false }
}
async function reload() {
  try {
    await get('/health')
    emit('flash', '配置已重新加载')
    await load()
  } catch (err) { emit('flash', err.message) }
}
onMounted(load)
</script>

<style scoped>
.rec-test-result {
  margin-top: 14px;
  padding: 12px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--panel-2);
  font-size: 0.867rem;
}
.rec-test-result h3 {
  margin: 0 0 8px;
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--ink);
}
.rec-test-result p { margin: 4px 0; }
.rec-test-result .muted { color: var(--muted); }
</style>
