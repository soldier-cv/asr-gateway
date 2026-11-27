<template>
  <div class="chart-box" @mouseleave="hoverIdx = -1">
    <svg
      class="chart-svg"
      :viewBox="`0 0 ${W} ${H}`"
      preserveAspectRatio="none"
      role="img"
      :aria-label="ariaLabel"
    >
      <!-- 水平网格线与 Y 轴刻度 -->
      <g v-for="tick in yTicks" :key="tick.y">
        <line
          :x1="padL"
          :x2="W - padR"
          :y1="tick.y"
          :y2="tick.y"
          stroke="#e8eaed"
          stroke-dasharray="3 3"
        />
        <text
          :x="padL - 8"
          :y="tick.y + 4"
          text-anchor="end"
          font-size="11"
          fill="#80868b"
        >{{ tick.label }}</text>
      </g>

      <!-- 柱体与交互热区 -->
      <g v-for="(bar, i) in bars" :key="bar.date">
        <rect
          :x="bar.slotX"
          :y="padT"
          :width="bar.slotW"
          :height="plotH"
          :fill="hoverIdx === i ? 'rgba(26, 115, 232, 0.06)' : 'transparent'"
          @mouseenter="hoverIdx = i"
        />
        <rect
          :x="bar.x"
          :y="bar.y"
          :width="bar.w"
          :height="bar.h"
          rx="3"
          :fill="hoverIdx === i ? '#1557b0' : '#1a73e8'"
          :opacity="bar.value > 0 ? 0.92 : 0.16"
          pointer-events="none"
        />
      </g>

      <!-- X 轴刻度 -->
      <g v-for="lbl in xLabels" :key="lbl.x">
        <text
          :x="lbl.x"
          :y="H - 6"
          :text-anchor="lbl.anchor"
          font-size="11"
          fill="#80868b"
        >{{ lbl.text }}</text>
      </g>
    </svg>

    <div
      v-if="hovered"
      class="chart-tooltip"
      :style="tooltipStyle"
    >
      <div class="tt-date">{{ hovered.date }}</div>
      <div class="tt-row"><span>消耗点数</span><strong class="num">{{ formatNumber(hovered.value) }}</strong></div>
      <div v-if="hovered.calls !== undefined" class="tt-row"><span>调用次数</span><strong class="num">{{ formatNumber(hovered.calls) }} 次</strong></div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { formatNumber } from '../labels'

const props = defineProps({
  series: { type: Array, default: () => [] },
  height: { type: Number, default: 200 },
  ariaLabel: { type: String, default: '每日用量趋势图' },
})

const W = 760
const H = computed(() => Math.max(140, props.height))
const padL = 46
const padR = 12
const padT = 14
const padB = 26
const plotW = W - padL - padR
const plotH = computed(() => H.value - padT - padB)

const hoverIdx = ref(-1)

const maxVal = computed(() => {
  const rawMax = Math.max(0, ...props.series.map((p) => Number(p.value || 0)))
  if (rawMax <= 0) return 4
  const mag = Math.pow(10, Math.floor(Math.log10(rawMax)))
  const norm = rawMax / mag
  const step = norm <= 1.2 ? 1.2 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10
  return Math.max(1, Math.ceil(step * mag))
})

const yTicks = computed(() => {
  const steps = 4
  const list = []
  for (let i = 0; i <= steps; i++) {
    const val = (maxVal.value / steps) * i
    const y = padT + plotH.value - (plotH.value * i) / steps
    list.push({
      y: Math.round(y * 10) / 10,
      label: Number.isInteger(val) ? String(val) : val.toFixed(1),
    })
  }
  return list
})

const bars = computed(() => {
  const n = props.series.length
  if (!n) return []
  const slotW = plotW / n
  const barW = Math.max(4, Math.min(28, slotW * 0.62))
  return props.series.map((p, i) => {
    const val = Number(p.value || 0)
    const ratio = Math.min(1, val / maxVal.value)
    const h = val > 0 ? Math.max(3, ratio * plotH.value) : 2
    const slotX = padL + i * slotW
    const x = slotX + (slotW - barW) / 2
    const y = padT + plotH.value - h
    return { ...p, value: val, slotX, slotW, x, y, w: barW, h }
  })
})

const xLabels = computed(() => {
  const list = bars.value
  const n = list.length
  if (!n) return []
  if (n <= 7) {
    return list.map((b) => ({
      x: b.slotX + b.slotW / 2,
      text: b.date.slice(5),
      anchor: 'middle',
    }))
  }
  const indices = [0, Math.floor((n - 1) / 3), Math.floor(((n - 1) * 2) / 3), n - 1]
  return [...new Set(indices)].map((idx, pos, arr) => ({
    x: list[idx].slotX + list[idx].slotW / 2,
    text: list[idx].date.slice(5),
    anchor: pos === 0 ? 'start' : pos === arr.length - 1 ? 'end' : 'middle',
  }))
})

const hovered = computed(() => (hoverIdx.value >= 0 ? bars.value[hoverIdx.value] || null : null))

const tooltipStyle = computed(() => {
  const b = hovered.value
  if (!b) return {}
  const pct = ((b.slotX + b.slotW / 2) / W) * 100
  const alignRight = pct > 72
  return alignRight
    ? { right: `${Math.max(2, 100 - pct + 2)}%`, top: '8px' }
    : { left: `${Math.min(82, pct + 2)}%`, top: '8px' }
})
</script>

<style scoped>
.chart-box {
  position: relative;
  width: 100%;
}

.chart-svg {
  width: 100%;
  height: v-bind(height + 'px');
  display: block;
}

.chart-tooltip {
  position: absolute;
  pointer-events: none;
  background: #202124;
  color: #f8f9fa;
  border-radius: 8px;
  padding: 8px 12px;
  font-size: 12px;
  min-width: 144px;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.2);
}

.tt-date {
  color: #bdc1c6;
  margin-bottom: 4px;
  font-variant-numeric: tabular-nums;
}

.tt-row {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  line-height: 1.5;
}
</style>
