<template>
  <div v-if="!auth.ready" class="boot-screen">
    <div class="boot-bar" role="progressbar" aria-label="加载中" />
    <span>正在连接 ASR 网关…</span>
  </div>
  <RouterView v-else />
</template>

<script setup>
import { auth } from './auth'
</script>
