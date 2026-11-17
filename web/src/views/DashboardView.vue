<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19V5"></path><path d="M4 19h16"></path><path d="M8 16v-5"></path><path d="M12 16V8"></path><path d="M16 16v-8"></path></svg>
      仪表
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>
    <div class="dashboard-grid">
      <div class="hero-card">
        <div class="hero-top"><span class="hero-dot"></span> 网关状态 · 实时</div>
        <div class="hero-number">{{ kpi.status }}<span>运行正常</span></div>
        <div class="chips">
          <span v-for="p in providerNames" :key="p" class="chip"><i></i>{{ p }}</span>
        </div>
        <div class="hero-foot">
          <span>{{ kpi.providers }} 个账号在池中 · {{ kpi.active }} 个启用</span>
          <span>策略 {{ kpi.policy }} →</span>
        </div>
      </div>
      <div class="mini-kpis">
        <div class="mini accent"><b>{{ kpi.providers }}</b><span>账号总数</span></div>
        <div class="mini"><b>{{ kpi.active }}</b><span>启用账号</span></div>
        <div class="mini"><b>{{ kpi.tokens }}</b><span>令牌总数</span></div>
        <div class="mini policy"><b>{{ policyLabel(kpi.policy) }}</b><span>额度策略</span></div>
      </div>
    </div>
    <div v-if="health && health.config && health.config.last_error" class="error-box" style="margin-top:14px">
      配置重载失败：{{ health.config.last_error }}
    </div>
    <div v-if="health" class="note" style="margin-top:14px">
      版本 {{ health.version }} · 配置来源 {{ health.config.source }} · 修订 {{ health.config.revision }}
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { get } from '../api'
import { policyLabel } from '../labels'

const kpi = reactive({ providers: '-', active: '-', tokens: '-', status: '-', policy: '-' })
const providerNames = ref([])
const health = ref(null)
const error = ref('')

onMounted(async () => {
  try {
    const [usage, h] = await Promise.all([get('/usage'), get('/health')])
    const providers = usage.providers || []
    kpi.providers = providers.length
    kpi.active = providers.filter((p) => p.enabled).length
    kpi.tokens = (usage.tokens || []).length
    kpi.status = h.status || '-'
    kpi.policy = usage.usage_policy || '-'
    providerNames.value = providers.map((p) => p.name)
    health.value = h
  } catch (err) {
    error.value = err.message
  }
})
</script>
