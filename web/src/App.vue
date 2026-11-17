<template>
  <p v-if="!auth.ready" class="boot">加载中…</p>
  <RouterView v-else />
</template>

<script setup>
import { auth } from './auth'
</script>
