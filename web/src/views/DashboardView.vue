<template>
  <section>
    <h2>
      <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19V5"></path><path d="M4 19h16"></path><path d="M8 16v-5"></path><path d="M12 16V8"></path><path d="M16 16v-8"></path></svg>
      仪表
    </h2>
    <p v-if="error" class="error-box">{{ error }}</p>
    <div class="kpi">
      <div><b>{{ kpi.providers }}</b><span>账号总数</span></div>
      <div><b>{{ kpi.active }}</b><span>启用账号</span></div>
      <div><b>{{ kpi.tokens }}</b><span>令牌总数</span></div>
      <div><b>{{ kpi.status }}</b><span>网关状态</span></div>
      <div><b>{{ kpi.policy }}</b><span>额度策略</span></div>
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

const kpi = reactive({ providers: '-', active: '-', tokens: '-', status: '-', policy: '-' })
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
    health.value = h
  } catch (err) {
    error.value = err.message
  }
})
</script>
