<template>
  <div class="page-container">
    <header class="page-header">
      <div class="page-header-main">
        <h1 class="page-title">提供商账号</h1>
        <p class="page-sub">管理多厂商 ASR 账号池、优先级与权重、能力声明及月度免费额度护栏</p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-outlined" :disabled="reloading" @click="reloadConfig">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <polyline points="23 4 23 10 17 10" />
            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
          </svg>
          <span>{{ reloading ? '重载中…' : '重载配置' }}</span>
        </button>
        <button type="button" class="btn btn-filled" @click="openNew">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
          <span>新增账号</span>
        </button>
      </div>
    </header>

    <div v-if="error" class="banner" data-tone="error">
      <div class="banner-content"><span>{{ error }}</span></div>
    </div>

    <!-- 可关闭的识别测试 / 测活结果横幅 -->
    <section v-if="testResult" class="card card-pad" style="margin-bottom: 16px">
      <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px">
        <div style="display: flex; align-items: center; gap: 10px">
          <strong class="section-title">{{ testResult.kind === 'probe' ? '账号测活结果' : '内置样音识别测试' }} · {{ testResult.provider }}</strong>
          <span class="badge" :data-tone="testResult.ok ? 'success' : 'error'">{{ testResult.ok ? '通过' : '失败' }}</span>
        </div>
        <button type="button" class="btn-icon btn-sm" aria-label="关闭结果面板" @click="testResult = null">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12" /></svg>
        </button>
      </div>

      <template v-if="testResult.kind === 'probe'">
        <p style="margin: 0; color: var(--md-ink)">{{ testResult.detail || (testResult.ok ? '探测通过' : '探测失败') }}</p>
        <p v-if="(testResult.missing_secrets || []).length" class="field-hint" style="color: var(--md-error)">
          缺失密钥字段：{{ testResult.missing_secrets.join('、') }}
        </p>
      </template>

      <template v-else-if="testResult.ok">
        <div class="kv-list" style="margin-bottom: 10px">
          <div class="kv-item"><span>样音原文</span><strong>{{ testResult.sample && testResult.sample.expected_text }}</strong></div>
          <div class="kv-item"><span>实际识别文本</span><strong>{{ testResult.text || '（空）' }}</strong></div>
          <div class="kv-item" v-if="testResult.request_id"><span>厂商 Request ID</span><strong class="mono">{{ testResult.request_id }}</strong></div>
          <div class="kv-item"><span>样音时长</span><strong class="num">{{ testResult.duration_seconds }} 秒</strong></div>
        </div>
        <p class="field-hint" style="margin: 0">本次为真实识别调用，会产生厂商用量。</p>
      </template>

      <template v-else>
        <div class="kv-list">
          <div class="kv-item"><span>错误码</span><strong class="mono" style="color: var(--md-error)">{{ testResult.error && testResult.error.code }}</strong></div>
          <div class="kv-item"><span>错误信息</span><strong style="color: var(--md-error)">{{ testResult.error && testResult.error.message }}</strong></div>
        </div>
        <p class="field-hint" style="margin-top: 8px">请核对密钥、能力、额度或网络连通性后重试。</p>
      </template>
    </section>

    <!-- 账号池列表 -->
    <section class="card">
      <div class="toolbar">
        <div class="toolbar-group">
          <span class="section-title">账号池列表</span>
          <span class="badge">{{ rows.length }} 个账号</span>
        </div>
        <span class="field-hint" style="margin: 0">
          优先级数字越小越优先；同优先级按权重随机分摊
        </span>
      </div>

      <div class="table-wrapper" tabindex="0" role="region" aria-label="提供商账号列表">
        <table class="data-table">
          <thead>
            <tr>
              <th>账号名称</th>
              <th>平台类型</th>
              <th class="col-num">优先级</th>
              <th class="col-num">权重</th>
              <th>支持能力</th>
              <th>密钥来源</th>
              <th>启用状态</th>
              <th class="col-actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="p in rows" :key="p.name">
              <td>
                <div class="cell-primary">{{ p.name }}</div>
                <span v-if="p.type === 'local' && p.options && p.options.base_url" class="cell-sub mono">{{ p.options.base_url }}</span>
              </td>
              <td>{{ providerTypeLabel(p.type) }}</td>
              <td class="col-num">{{ p.priority }}</td>
              <td class="col-num">{{ p.weight }}</td>
              <td>
                <div class="cap-list">
                  <span v-for="cap in p.capabilities" :key="cap" class="cap-chip" :title="cap">{{ capabilityLabel(cap) }}</span>
                </div>
              </td>
              <td>
                <span class="badge" :data-tone="secretBadgeTone(p)">{{ secretSourceText(p) }}</span>
              </td>
              <td>
                <AppSwitch
                  :model-value="p.enabled"
                  :disabled="!!busy[p.name]"
                  :aria-label="`切换账号 ${p.name} 启用状态`"
                  @change="(val) => toggleEnabled(p, val)"
                />
              </td>
              <td class="col-actions">
                <div class="row-actions">
                  <button
                    type="button"
                    class="btn btn-text btn-sm"
                    :disabled="!!busy[p.name]"
                    @click="probe(p)"
                  >
                    {{ busy[p.name] === 'probe' ? '测活中…' : '测活' }}
                  </button>
                  <button
                    type="button"
                    class="btn btn-text-primary btn-sm"
                    :disabled="!!busy[p.name] || !p.enabled || !(p.capabilities || []).includes('short')"
                    :title="recTestTitle(p)"
                    @click="recTest(p)"
                  >
                    {{ busy[p.name] === 'rec' ? '测试中…' : '识别测试' }}
                  </button>
                  <button type="button" class="btn btn-outlined btn-sm" @click="openEdit(p)">编辑</button>
                  <button type="button" class="btn btn-danger-text btn-sm" @click="askDelete(p)">删除</button>
                </div>
              </td>
            </tr>

            <tr v-if="!loading && !rows.length">
              <td colspan="8">
                <div class="empty-state">
                  <div class="empty-icon">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <rect x="2" y="4" width="20" height="6" rx="2" /><rect x="2" y="14" width="20" height="6" rx="2" />
                    </svg>
                  </div>
                  <h3>还没有配置提供商账号</h3>
                  <p>添加一个腾讯云、百度智能云或本地自建 ASR 账号后即可开始路由。</p>
                  <button type="button" class="btn btn-filled" @click="openNew">
                    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
                    <span>新增第一个账号</span>
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 新增 / 编辑账号右侧抽屉 -->
    <AppDialog
      v-model:open="drawerOpen"
      :title="editing ? `编辑账号 · ${editing.name}` : '新增提供商账号'"
      variant="drawer"
      size="md"
    >
      <div v-if="dialogError" class="banner" data-tone="error">
        <div class="banner-content"><span>{{ dialogError }}</span></div>
      </div>

      <form id="provider-form" @submit.prevent="commit">
        <!-- 基本信息 -->
        <div class="drawer-section">
          <h3 class="drawer-section-title">基本信息</h3>
          <div class="grid-2">
            <div class="field">
              <label class="field-label" for="pv-name">账号名称 <span class="req">*</span></label>
              <input id="pv-name" v-model="form.name" type="text" placeholder="例如 tencent-acc1" required>
            </div>
            <div class="field">
              <span class="field-label">平台类型 <span class="req">*</span></span>
              <AppSelect v-model="form.type" :options="typeOptions" @change="onTypeChange" />
            </div>
            <div class="field">
              <label class="field-label" for="pv-prio">优先级 <span class="opt">数字越小越优先</span></label>
              <input id="pv-prio" v-model.number="form.priority" type="number" step="1" required>
            </div>
            <div class="field">
              <label class="field-label" for="pv-weight">权重 <span class="opt">同级加权随机</span></label>
              <input id="pv-weight" v-model.number="form.weight" type="number" min="0" step="0.1" required>
            </div>
          </div>
          <div style="margin-top: 14px">
            <AppSwitch v-model="form.enabled" label="启用该账号参与路由" />
          </div>
        </div>

        <!-- 平台凭据与参数 -->
        <div class="drawer-section">
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; flex-wrap: wrap">
            <h3 class="drawer-section-title" style="margin: 0">平台凭据与参数 · {{ providerTypeLabel(form.type) }}</h3>
          </div>

          <!-- 腾讯云参数 -->
          <div v-if="form.type === 'tencent'" class="platform-panel">
            <div class="grid-2">
              <div class="field">
                <label class="field-label" for="tc-sid">
                  <span>SecretId <span class="req" v-if="!hasConfiguredSecret('SECRET_ID')">*</span></span>
                  <span v-if="hasConfiguredSecret('SECRET_ID')" class="opt">已配置</span>
                </label>
                <div class="input-wrap two-btn">
                  <input
                    id="tc-sid"
                    v-model="form.secrets.SECRET_ID"
                    :type="showSecret ? 'text' : 'password'"
                    autocomplete="new-password"
                    :placeholder="hasConfiguredSecret('SECRET_ID') ? '留空保持原 SecretId 不变' : '腾讯云 SecretId'"
                  >
                  <button type="button" class="btn-icon input-suffix-btn eye" :aria-label="showSecret ? '隐藏密钥' : '显示密钥'" title="查看全文" @click="toggleSecret">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" />
                    </svg>
                  </button>
                  <button type="button" class="btn-icon input-suffix-btn" aria-label="复制" title="复制" @click="copySecret('SECRET_ID')">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <rect x="9" y="9" width="12" height="12" rx="2" /><path d="M5 15V5a2 2 0 0 1 2-2h10" />
                    </svg>
                  </button>
                </div>
              </div>
              <div class="field">
                <label class="field-label" for="tc-skey">
                  <span>SecretKey <span class="req" v-if="!hasConfiguredSecret('SECRET_KEY')">*</span></span>
                  <span v-if="hasConfiguredSecret('SECRET_KEY')" class="opt">已配置</span>
                </label>
                <div class="input-wrap two-btn">
                  <input
                    id="tc-skey"
                    v-model="form.secrets.SECRET_KEY"
                    :type="showSecret ? 'text' : 'password'"
                    autocomplete="new-password"
                    :placeholder="hasConfiguredSecret('SECRET_KEY') ? '留空保持原 SecretKey 不变' : '腾讯云 SecretKey'"
                  >
                  <button type="button" class="btn-icon input-suffix-btn eye" :aria-label="showSecret ? '隐藏密钥' : '显示密钥'" title="查看全文" @click="toggleSecret">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" />
                    </svg>
                  </button>
                  <button type="button" class="btn-icon input-suffix-btn" aria-label="复制" title="复制" @click="copySecret('SECRET_KEY')">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <rect x="9" y="9" width="12" height="12" rx="2" /><path d="M5 15V5a2 2 0 0 1 2-2h10" />
                    </svg>
                  </button>
                </div>
              </div>
            </div>

            <div class="grid-2">
              <div class="field">
                <span class="field-label">对账时长单位</span>
                <AppSelect v-model="form.options.usage_duration_unit" :options="durationUnitOptions" />
              </div>
              <div class="field">
                <label class="field-label" for="tc-es">短音频引擎</label>
                <input id="tc-es" v-model="form.options.engine_short" type="text" placeholder="16k_zh">
              </div>
              <div class="field">
                <label class="field-label" for="tc-ef">长音频引擎</label>
                <input id="tc-ef" v-model="form.options.engine_file" type="text" placeholder="16k_zh">
              </div>
              <div class="field">
                <label class="field-label" for="tc-est">实时流引擎</label>
                <input id="tc-est" v-model="form.options.engine_stream" type="text" placeholder="16k_zh">
              </div>
              <div v-if="form.caps.stream" class="field">
                <label class="field-label" for="tc-appid">
                  <span>AppId <span class="req">*</span></span>
                  <span v-if="hasConfiguredSecret('APP_ID')" class="opt">已配置</span>
                </label>
                <input
                  id="tc-appid"
                  v-model="form.secrets.APP_ID"
                  type="text"
                  autocomplete="off"
                  :placeholder="hasConfiguredSecret('APP_ID') ? '留空保持原 AppId 不变' : '账号中心可查，仅实时流需要'"
                >
              </div>
            </div>
          </div>

          <!-- 百度智能云参数 -->
          <div v-else-if="form.type === 'baidu'" class="platform-panel">
            <div class="grid-2">
              <div class="field">
                <label class="field-label" for="bd-appid">AppID <span class="req">*</span></label>
                <input id="bd-appid" v-model="form.secrets.APP_ID" type="text" autocomplete="off" placeholder="纯数字 AppID">
              </div>
              <div class="field">
                <label class="field-label" for="bd-ak">
                  <span>API Key <span class="req" v-if="!hasConfiguredSecret('API_KEY')">*</span></span>
                  <span v-if="hasConfiguredSecret('API_KEY')" class="opt">已配置</span>
                </label>
                <div class="input-wrap two-btn">
                  <input
                    id="bd-ak"
                    v-model="form.secrets.API_KEY"
                    :type="showSecret ? 'text' : 'password'"
                    autocomplete="new-password"
                    :placeholder="hasConfiguredSecret('API_KEY') ? '留空保持原 API Key 不变' : '百度 API Key'"
                  >
                  <button type="button" class="btn-icon input-suffix-btn eye" :aria-label="showSecret ? '隐藏密钥' : '显示密钥'" title="查看全文" @click="toggleSecret">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" />
                    </svg>
                  </button>
                  <button type="button" class="btn-icon input-suffix-btn" aria-label="复制" title="复制" @click="copySecret('APP_ID')">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <rect x="9" y="9" width="12" height="12" rx="2" /><path d="M5 15V5a2 2 0 0 1 2-2h10" />
                    </svg>
                  </button>
                </div>
              </div>
              <div class="field" style="grid-column: 1 / -1">
                <label class="field-label" for="bd-sk">
                  <span>Secret Key <span class="req" v-if="!hasConfiguredSecret('SECRET_KEY')">*</span></span>
                  <span v-if="hasConfiguredSecret('SECRET_KEY')" class="opt">已配置</span>
                </label>
                <div class="input-wrap two-btn">
                  <input
                    id="bd-sk"
                    v-model="form.secrets.SECRET_KEY"
                    :type="showSecret ? 'text' : 'password'"
                    autocomplete="new-password"
                    :placeholder="hasConfiguredSecret('SECRET_KEY') ? '留空保持原 Secret Key 不变' : '百度 Secret Key'"
                  >
                  <button type="button" class="btn-icon input-suffix-btn eye" :aria-label="showSecret ? '隐藏密钥' : '显示密钥'" title="查看全文" @click="toggleSecret">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" />
                    </svg>
                  </button>
                  <button type="button" class="btn-icon input-suffix-btn" aria-label="复制" title="复制" @click="copySecret('SECRET_KEY')">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <rect x="9" y="9" width="12" height="12" rx="2" /><path d="M5 15V5a2 2 0 0 1 2-2h10" />
                    </svg>
                  </button>
                </div>
              </div>
            </div>

            <div class="grid-3">
              <div class="field">
                <label class="field-label" for="bd-p1">短识别 dev_pid</label>
                <input id="bd-p1" v-model.number="form.options.dev_pid_short" type="number" placeholder="1537">
              </div>
              <div class="field">
                <label class="field-label" for="bd-p2">实时流 dev_pid</label>
                <input id="bd-p2" v-model.number="form.options.dev_pid_stream" type="number" placeholder="15372">
              </div>
              <div class="field">
                <label class="field-label" for="bd-cuid">CUID</label>
                <input id="bd-cuid" v-model="form.options.cuid" type="text" placeholder="asr-gateway">
              </div>
            </div>
          </div>

          <!-- 本地自建参数 -->
          <div v-else class="platform-panel">
            <div class="grid-2">
              <div class="field">
                <label class="field-label" for="lc-url">服务地址 Base URL <span class="req">*</span></label>
                <input id="lc-url" v-model="form.options.base_url" type="text" placeholder="http://127.0.0.1:8710">
              </div>
              <div class="field">
                <label class="field-label" for="lc-model">模型 Model</label>
                <input id="lc-model" v-model="form.options.model" type="text" placeholder="sensevoice">
              </div>
            </div>
          </div>
        </div>

        <!-- 能力与月度额度 -->
        <div class="drawer-section">
          <h3 class="drawer-section-title">支持能力</h3>
          <div class="chip-group">
            <label
              v-for="cap in CAPABILITIES"
              :key="cap.key"
              class="filter-chip"
              :class="{ checked: form.caps[cap.key], disabled: !isCapSupported(cap.key) }"
              :title="isCapSupported(cap.key) ? cap.hint : `${providerTypeLabel(form.type)}暂不支持该能力`"
            >
              <input
                type="checkbox"
                v-model="form.caps[cap.key]"
                :disabled="!isCapSupported(cap.key)"
              >
              <svg v-if="form.caps[cap.key]" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 6L9 17l-5-5" /></svg>
              <span>{{ cap.label }}</span>
            </label>
          </div>

          <h3 class="drawer-section-title" style="margin-top: 18px">月度免费额度（仅对已勾选能力生效）</h3>
          <div class="stack-16" style="gap: 10px">
            <div
              v-for="cap in activeCapList"
              :key="cap.key"
              class="quota-edit-row"
            >
              <strong style="font-size: 13.5px">{{ cap.label }}</strong>
              <AppSelect v-model="form.quota[cap.key].unit" :options="unitOptions" />
              <input
                v-model.number="form.quota[cap.key].monthly"
                type="number"
                min="0"
                step="1"
                :disabled="form.quota[cap.key].unlimited"
                placeholder="月度限额"
              >
              <AppSwitch v-model="form.quota[cap.key].unlimited" label="不限" />
            </div>
            <p v-if="!activeCapList.length" class="field-hint" style="margin: 0">请先在上方勾选至少一种能力。</p>
          </div>
        </div>
      </form>

      <template #footer>
        <button type="button" class="btn btn-outlined" :disabled="saving" @click="drawerOpen = false">取消</button>
        <button type="submit" form="provider-form" class="btn btn-filled" :disabled="saving">
          {{ saving ? '保存中…' : '保存账号' }}
        </button>
      </template>
    </AppDialog>

    <!-- 删除确认弹窗 -->
    <ConfirmDialog
      v-model:open="deleteOpen"
      title="删除提供商账号"
      :message="deleteTarget ? `确认删除账号「${deleteTarget.name}」？删除后该账号立即从路由池中移除，不再承接识别请求。` : ''"
      confirm-text="确认删除"
      :busy="deleteBusy"
      @confirm="confirmDelete"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, inject } from 'vue'
import { get, post, put, patch, del } from '../api'
import {
  CAPABILITIES,
  SUPPORTED_CAPABILITIES,
  PROVIDER_TYPES,
  capabilityLabel,
  providerTypeLabel,
} from '../labels'
import AppDialog from '../components/AppDialog.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import AppSelect from '../components/AppSelect.vue'
import AppSwitch from '../components/AppSwitch.vue'

const notify = inject('notify', () => {})
const refreshShellHealth = inject('refreshHealth', null)

const typeOptions = PROVIDER_TYPES.map((t) => ({ value: t.value, label: t.label }))
const durationUnitOptions = [
  { value: 'second', label: '秒' },
  { value: 'hour', label: '小时' },
]
const unitOptions = [
  { value: 'count', label: '次' },
  { value: 'hour', label: '小时' },
  { value: 'second', label: '秒' },
]

const rows = ref([])
const configVersion = ref(0)
const loading = ref(false)
const reloading = ref(false)
const busy = reactive({})
const error = ref('')
const testResult = ref(null)

const drawerOpen = ref(false)
const dialogError = ref('')
const editing = ref(null)
const saving = ref(false)
const showSecret = ref(false)

function emptyQuota() {
  return {
    short: { unit: 'count', monthly: 5000, unlimited: false },
    file: { unit: 'hour', monthly: 5, unlimited: false },
    stream: { unit: 'hour', monthly: 5, unlimited: false },
  }
}

function emptyForm() {
  return {
    name: '',
    type: 'tencent',
    enabled: true,
    priority: 10,
    weight: 1,
    secretsConfigured: [],
    caps: { short: true, file: false, stream: true },
    quota: emptyQuota(),
    secrets: { SECRET_ID: '', SECRET_KEY: '', APP_ID: '', API_KEY: '' },
    options: {
      usage_duration_unit: 'second',
      engine_short: '16k_zh',
      engine_file: '16k_zh',
      engine_stream: '16k_zh',
      dev_pid_short: 1537,
      dev_pid_stream: 15372,
      cuid: 'asr-gateway',
      base_url: 'http://127.0.0.1:8710',
      model: 'sensevoice',
    },
  }
}

const form = reactive(emptyForm())

function isCapSupported(capKey) {
  const allowed = SUPPORTED_CAPABILITIES[form.type] || ['short', 'file', 'stream']
  return allowed.includes(capKey)
}

const activeCapList = computed(() =>
  CAPABILITIES.filter((c) => isCapSupported(c.key) && form.caps[c.key])
)

/** 已保存的密钥是否已从服务端取回全文（编辑时点眼睛 / 复制才取，每次打开抽屉只取一次） */
const secretsLoaded = ref(false)

async function loadSavedSecrets() {
  if (secretsLoaded.value || !editing.value || !form.secretsConfigured.length) return
  const r = await get(`/admin/api/providers/${encodeURIComponent(editing.value.name)}/secrets`)
  for (const k of Object.keys(form.secrets)) {
    if (!form.secrets[k] && r.secrets && r.secrets[k]) form.secrets[k] = String(r.secrets[k])
  }
  secretsLoaded.value = true
}

/** 眼睛：默认掩码显示，点开时把已保存的密钥全文填进输入框 */
async function toggleSecret() {
  if (!showSecret.value) {
    try {
      await loadSavedSecrets()
    } catch (err) {
      notify(err.message, 'error')
      return
    }
  }
  showSecret.value = !showSecret.value
}

/** 复制：输入框为空且已保存过时先取回全文 */
async function copySecret(key) {
  try {
    await loadSavedSecrets()
    const value = form.secrets[key]
    if (!value) {
      notify('还没有填写这个密钥', 'error')
      return
    }
    await navigator.clipboard.writeText(value)
    notify('已复制到剪贴板', 'success')
  } catch (err) {
    notify(err.message || '复制失败', 'error')
  }
}

function hasConfiguredSecret(key) {
  return !!(editing.value && form.secretsConfigured.includes(key))
}

function secretSourceText(p) {
  if (p.type === 'local') return '无需密钥'
  return (p.secrets_configured || []).length ? '已配置' : '未配置'
}

function secretBadgeTone(p) {
  if (p.type === 'local') return 'neutral'
  return (p.secrets_configured || []).length ? 'info' : 'warning'
}

function recTestTitle(p) {
  if (!p.enabled) return '请先启用该账号再执行识别测试'
  if (!(p.capabilities || []).includes('short')) return '该账号未启用短音频（short）能力'
  return '使用内置样音发起一次真实识别，会计入该账号本月 short 额度'
}

function toForm(p) {
  const f = emptyForm()
  f.name = p.name || ''
  f.type = p.type || 'tencent'
  f.enabled = p.enabled !== false
  f.priority = p.priority ?? 10
  f.weight = p.weight ?? 1
  f.secretsConfigured = Array.isArray(p.secrets_configured) ? [...p.secrets_configured] : []
  if (p.secrets && typeof p.secrets === 'object') {
    f.secrets = {
      SECRET_ID: p.secrets.SECRET_ID || '',
      SECRET_KEY: p.secrets.SECRET_KEY || '',
      APP_ID: p.secrets.APP_ID || '',
      API_KEY: p.secrets.API_KEY || '',
    }
  }
  f.caps = { short: false, file: false, stream: false }
  for (const c of CAPABILITIES) {
    f.caps[c.key] = (p.capabilities || []).includes(c.key)
    const q = (p.quota || {})[c.key]
    if (q) {
      f.quota[c.key] = {
        unit: q.unit || (c.key === 'short' ? 'count' : 'hour'),
        monthly: q.monthly ?? 0,
        unlimited: !!q.unlimited,
      }
    }
  }
  const opts = p.options || {}
  if (p.type === 'local') {
    f.options.base_url = opts.base_url || 'http://127.0.0.1:8710'
    f.options.model = opts.model || 'sensevoice'
  } else if (p.type === 'baidu') {
    f.options.dev_pid_short = opts.dev_pid_short ?? 1537
    f.options.dev_pid_stream = opts.dev_pid_stream ?? 15372
    f.options.cuid = opts.cuid || 'asr-gateway'
  } else {
    f.options.usage_duration_unit = opts.usage_duration_unit || 'second'
    f.options.engine_short = opts.engine_short || '16k_zh'
    f.options.engine_file = opts.engine_file || '16k_zh'
    f.options.engine_stream = opts.engine_stream || '16k_zh'
  }
  return f
}

function onTypeChange() {
  const allowed = SUPPORTED_CAPABILITIES[form.type] || []
  for (const c of CAPABILITIES) {
    if (!allowed.includes(c.key)) form.caps[c.key] = false
  }
  if (form.type === 'local') {
    form.quota.short.unlimited = true
    form.quota.stream.unlimited = true
  } else {
    // 云厂商不是无限量成员：从 local 切回来必须复位，否则会把额度护栏整个绕过。
    const defaults = emptyQuota()
    for (const cap of CAPABILITIES) {
      const q = form.quota[cap.key]
      if (!q) continue
      q.unlimited = false
      q.monthly = defaults[cap.key]?.monthly ?? q.monthly
    }
  }
}

function buildPayload() {
  const capabilities = []
  const quota = {}
  for (const c of CAPABILITIES) {
    if (!isCapSupported(c.key) || !form.caps[c.key]) continue
    capabilities.push(c.key)
    const q = form.quota[c.key]
    quota[c.key] = q.unlimited
      ? { unit: q.unit, unlimited: true }
      : { unit: q.unit, monthly: Number(q.monthly) }
  }

  let secrets = null
  let options = {}
  if (form.type === 'tencent') {
    secrets = {
      SECRET_ID: form.secrets.SECRET_ID.trim(),
      SECRET_KEY: form.secrets.SECRET_KEY.trim(),
    }
    if (form.caps.stream) secrets.APP_ID = form.secrets.APP_ID.trim()
    options = {
      usage_duration_unit: form.options.usage_duration_unit || 'second',
      engine_short: form.options.engine_short.trim() || '16k_zh',
      engine_file: form.options.engine_file.trim() || '16k_zh',
      engine_stream: form.options.engine_stream.trim() || '16k_zh',
    }
  } else if (form.type === 'baidu') {
    secrets = {
      APP_ID: form.secrets.APP_ID.trim(),
      API_KEY: form.secrets.API_KEY.trim(),
      SECRET_KEY: form.secrets.SECRET_KEY.trim(),
    }
    options = {
      dev_pid_short: Number(form.options.dev_pid_short) || 1537,
      dev_pid_stream: Number(form.options.dev_pid_stream) || 15372,
      cuid: form.options.cuid.trim() || 'asr-gateway',
    }
  } else {
    options = {
      base_url: form.options.base_url.trim() || 'http://127.0.0.1:8710',
      model: form.options.model.trim() || 'sensevoice',
    }
  }

  return {
    name: form.name.trim(),
    type: form.type,
    enabled: !!form.enabled,
    priority: Number(form.priority),
    weight: Number(form.weight),
    capabilities,
    quota,
    secrets,
    options,
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const cfg = await get('/admin/api/config')
    rows.value = cfg.providers || []
    configVersion.value = cfg.config_version || 0
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

function openNew() {
  editing.value = null
  Object.assign(form, emptyForm())
  dialogError.value = ''
  showSecret.value = false
  secretsLoaded.value = false
  drawerOpen.value = true
}

function openEdit(p) {
  editing.value = p
  Object.assign(form, toForm(p))
  dialogError.value = ''
  showSecret.value = false
  secretsLoaded.value = false
  drawerOpen.value = true
}

async function commit() {
  dialogError.value = ''
  const name = form.name.trim()
  if (!name) { dialogError.value = '请填写账号名称'; return }
  if (!activeCapList.value.length) { dialogError.value = '请至少选择一种支持的能力'; return }

  if (form.enabled && form.type !== 'local') {
    if (form.type === 'tencent') {
      if (!form.secrets.SECRET_ID.trim() && !hasConfiguredSecret('SECRET_ID')) {
        dialogError.value = '请填写腾讯云 SecretId'; return
      }
      if (!form.secrets.SECRET_KEY.trim() && !hasConfiguredSecret('SECRET_KEY')) {
        dialogError.value = '请填写腾讯云 SecretKey'; return
      }
      if (form.caps.stream && !form.secrets.APP_ID.trim() && !hasConfiguredSecret('APP_ID')) {
        dialogError.value = '实时流需要腾讯云 AppId（账号中心可查）'; return
      }
    } else if (form.type === 'baidu') {
      if (!form.secrets.APP_ID.trim() || !form.secrets.API_KEY.trim()) {
        dialogError.value = '请填写百度 AppID 与 API Key'; return
      }
      if (form.caps.stream && !/^\d+$/.test(form.secrets.APP_ID.trim())) {
        dialogError.value = '百度实时流要求 AppID 为纯数字'; return
      }
      if (!form.secrets.SECRET_KEY.trim() && !hasConfiguredSecret('SECRET_KEY')) {
        dialogError.value = '请填写百度 Secret Key'; return
      }
    }
  }

  saving.value = true
  try {
    const payload = { ...buildPayload(), expected_version: configVersion.value }
    let res
    if (editing.value) {
      res = await put(`/admin/api/providers/${encodeURIComponent(editing.value.name)}`, payload)
    } else {
      res = await post('/admin/api/providers', payload)
    }
    rows.value = res.providers || []
    configVersion.value = res.config_version || configVersion.value
    drawerOpen.value = false
    notify(editing.value ? `账号「${payload.name}」已更新并生效` : `账号「${payload.name}」已新增并生效`, 'success')
    if (refreshShellHealth) refreshShellHealth()
  } catch (err) {
    dialogError.value = err.message
  } finally {
    saving.value = false
  }
}

async function toggleEnabled(p, nextVal) {
  busy[p.name] = 'toggle'
  try {
    const res = await patch(
      `/admin/api/providers/${encodeURIComponent(p.name)}/enabled`,
      { enabled: nextVal, expected_version: configVersion.value },
    )
    rows.value = res.providers || []
    configVersion.value = res.config_version || configVersion.value
    notify(`账号「${p.name}」已${nextVal ? '启用' : '停用'}`, 'success')
    if (refreshShellHealth) refreshShellHealth()
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    busy[p.name] = ''
  }
}

const deleteOpen = ref(false)
const deleteBusy = ref(false)
const deleteTarget = ref(null)

function askDelete(p) {
  deleteTarget.value = p
  deleteOpen.value = true
}

async function confirmDelete() {
  if (!deleteTarget.value) return
  deleteBusy.value = true
  try {
    const name = deleteTarget.value.name
    const res = await del(
      `/admin/api/providers/${encodeURIComponent(name)}?expected_version=${configVersion.value}`
    )
    rows.value = res.providers || []
    configVersion.value = res.config_version || configVersion.value
    deleteOpen.value = false
    deleteTarget.value = null
    if (testResult.value && testResult.value.provider === name) testResult.value = null
    notify(`账号「${name}」已删除`, 'success')
    if (refreshShellHealth) refreshShellHealth()
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    deleteBusy.value = false
  }
}

async function probe(p) {
  busy[p.name] = 'probe'
  try {
    const r = await post(`/admin/api/providers/${encodeURIComponent(p.name)}/probe`)
    testResult.value = { kind: 'probe', ...r }
    notify(`${p.name}：${r.ok ? '测活通过' : '测活失败 - ' + (r.detail || '')}`, r.ok ? 'success' : 'error')
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    busy[p.name] = ''
  }
}

async function recTest(p) {
  busy[p.name] = 'rec'
  try {
    const r = await post(`/admin/api/providers/${encodeURIComponent(p.name)}/recognition-test`)
    testResult.value = { kind: 'rec', ...r }
    notify(
      r.ok ? `${p.name}：内置样音识别成功` : `${p.name}：识别测试失败 - ${(r.error && r.error.message) || ''}`,
      r.ok ? 'success' : 'error'
    )
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    busy[p.name] = ''
  }
}

async function reloadConfig() {
  reloading.value = true
  try {
    const res = await post('/admin/api/config/reload')
    rows.value = res.providers || []
    notify(`配置已重载（当前修订 r${res.revision}）`, 'success')
    if (refreshShellHealth) refreshShellHealth()
  } catch (err) {
    notify(err.message, 'error')
  } finally {
    reloading.value = false
  }
}

onMounted(load)
</script>
