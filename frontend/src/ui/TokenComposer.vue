<script setup>
import { computed, onUnmounted, ref } from 'vue'
const props = defineProps({ modelValue: { type: Array, required: true }, available: { type: Array, required: true } })
const emit = defineEmits(['update:modelValue'])
const zone = ref(null), dragging = ref(null), insertion = ref(-1), announcement = ref('')
const pool = computed(() => [...props.available, '空格', '_', '-'])
let origin = null, suppressClick = false, clickTimer
function add(token) {
  if (suppressClick) { suppressClick = false; return }
  emit('update:modelValue', [...props.modelValue, token]); announcement.value = `已添加${token}`
}
function remove(index) { emit('update:modelValue', props.modelValue.filter((_, i) => i !== index)) }
function place(source, at) {
  const result = [...props.modelValue]
  let target = at
  if (source.index !== null) { result.splice(source.index, 1); if (source.index < at) target-- }
  result.splice(Math.max(0, target), 0, source.token)
  emit('update:modelValue', result); announcement.value = `${source.token}已放置到第${Math.max(0, target) + 1}位`
}
function start(event, token, index = null) {
  if (event.button !== 0 || event.target.closest('[data-remove]')) return
  origin = { token, index, x: event.clientX, y: event.clientY, pointerId: event.pointerId }
  window.addEventListener('pointermove', move, { passive: false })
  window.addEventListener('pointerup', end); window.addEventListener('pointercancel', cancel)
}
function move(event) {
  if (!origin || event.pointerId !== origin.pointerId) return
  if (!dragging.value && Math.hypot(event.clientX - origin.x, event.clientY - origin.y) < 6) return
  event.preventDefault(); dragging.value = { ...origin, x: event.clientX, y: event.clientY }
  const bounds = zone.value.getBoundingClientRect()
  if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) { insertion.value = -1; return }
  const chips = [...zone.value.querySelectorAll('[data-token-index]')]
  insertion.value = chips.length
  for (let index = 0; index < chips.length; index++) {
    const box = chips[index].getBoundingClientRect()
    if (event.clientY < box.top || (event.clientY <= box.bottom && event.clientX < box.left + box.width / 2)) { insertion.value = index; break }
  }
}
function end(event) {
  if (!origin || event.pointerId !== origin.pointerId) return
  if (dragging.value) {
    suppressClick = true
    if (insertion.value >= 0) place(origin, insertion.value)
    clickTimer=setTimeout(() => { suppressClick = false }, 0)
  }
  cancel()
}
function cancel() {
  dragging.value = null; insertion.value = -1; origin = null
  window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', end); window.removeEventListener('pointercancel', cancel)
}
function keyboard(event, index) {
  if (event.key === 'Delete' || event.key === 'Backspace') { event.preventDefault(); remove(index) }
  if (!event.altKey || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return
  event.preventDefault()
  const target = index + (event.key === 'ArrowLeft' ? -1 : 1)
  if (target >= 0 && target < props.modelValue.length) place({ token: props.modelValue[index], index }, target + (target > index ? 1 : 0))
}
onUnmounted(()=>{cancel();clearTimeout(clickTimer)})
</script>
<template>
  <section class="composer"><h3>文件名组成</h3>
    <div ref="zone" class="composition-zone" :class="{receiving:insertion>=0}" aria-label="文件名组成" data-testid="composition-zone">
      <template v-for="(token,index) in modelValue" :key="index">
        <span class="insertion-marker" :class="{visible:insertion===index}" aria-hidden="true"></span>
        <div class="composition-token" :class="{moving:dragging?.index===index}" :data-token-index="index" tabindex="0" :aria-label="`${token}，第${index+1}位`" aria-describedby="token-keyboard" @pointerdown="start($event,token,index)" @keydown="keyboard($event,index)" @dragstart.prevent><span class="token-grip" aria-hidden="true">⠿</span><strong>{{ token==='空格'?'␣ 空格':token }}</strong><button type="button" data-remove :aria-label="`移除第${index+1}个Token`" @click="remove(index)">×</button></div>
      </template>
      <span class="insertion-marker" :class="{visible:insertion===modelValue.length}" aria-hidden="true"></span>
      <span v-if="!modelValue.length" class="drop-prompt">拖到这里组成文件名</span>
    </div>
    <p class="pool-label">可用 Token</p><div class="available-tokens"><button v-for="token in pool" :key="token" type="button" :data-pool-token="token" :class="{separator:['空格','_','-'].includes(token)}" @pointerdown="start($event,token)" @click="add(token)" @dragstart.prevent>{{ token==='空格'?'␣ 空格':token }}</button></div>
    <span id="token-keyboard" class="visually-hidden">可用 Token 可点击添加；组成区使用 Alt 加左右方向键排序，Delete 删除。</span><span role="status" class="visually-hidden">{{ announcement }}</span>
    <Teleport to="body"><div v-if="dragging" class="token-drag-ghost" :style="{left:dragging.x+12+'px',top:dragging.y+12+'px'}">{{ dragging.token }}</div></Teleport>
  </section>
</template>
