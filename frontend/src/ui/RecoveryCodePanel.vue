<script setup>
import { onUnmounted, ref, watch } from 'vue'
const props = defineProps({ code: { type: String, required: true }, username: { type: String, default: '' }, actionLabel: { type: String, default: '完成' }, busy: { type: Boolean, default: false } })
const emit = defineEmits(['confirm'])
const saved = ref(false), notice = ref(''), error = ref('')
let alive = true, version = 0, urls = new Set(), timers = new Set()
function clear() {
  version++; saved.value = false; notice.value = ''; error.value = ''
  for (const timer of timers) clearTimeout(timer)
  for (const url of urls) URL.revokeObjectURL(url)
  timers.clear(); urls.clear()
}
watch(() => props.code, clear)
async function copy() {
  const current = version, value = props.code
  error.value = ''; notice.value = ''
  try {
    await navigator.clipboard.writeText(value)
    if (alive && current === version && value === props.code) notice.value = '恢复码已复制。'
  } catch { if (alive && current === version) error.value = '复制未能完成，请选择恢复码复制或下载。' }
}
function download() {
  error.value = ''; notice.value = ''
  try {
    const text = `收作业助手账号恢复码\n用户名：${props.username}\n恢复码：${props.code}\n请离线保管。恢复码遗失后无法自动找回。\n`
    const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' })), anchor = document.createElement('a')
    urls.add(url); anchor.href = url; anchor.download = `收作业助手_恢复码_${props.username.replace(/[^\p{L}\p{N}_-]/gu, '_') || '账号'}.txt`
    document.body.appendChild(anchor)
    try { anchor.click(); notice.value = '请在浏览器下载列表确认已保存。' }
    finally { anchor.remove(); const timer = setTimeout(() => { URL.revokeObjectURL(url); urls.delete(url); timers.delete(timer) }, 1000); timers.add(timer) }
  } catch { error.value = '下载未能完成，请复制并妥善保存恢复码。' }
}
onUnmounted(() => { alive = false; clear() })
</script>
<template>
  <section class="recovery-panel" aria-labelledby="recovery-title">
    <h2 id="recovery-title">保存账号恢复码</h2>
    <p class="subtle">仅在本次显示。恢复码遗失后无法自动找回，请离线妥善保存。</p>
    <output class="recovery-code" data-testid="recovery-code" aria-label="账号恢复码">{{ code }}</output>
    <div class="recovery-actions"><button type="button" class="ui-button light" :disabled="busy" @click="copy">复制恢复码</button><button type="button" class="ui-button light" :disabled="busy" @click="download">下载恢复码</button></div>
    <p v-if="notice" class="ui-notice" role="status">{{ notice }}</p><p v-if="error" class="ui-alert" role="alert">{{ error }}</p>
    <label class="check-row recovery-confirm"><input v-model="saved" type="checkbox" :disabled="busy">我已保存恢复码</label>
    <button type="button" class="ui-button" :disabled="!saved || busy" @click="emit('confirm')">{{ actionLabel }}</button>
  </section>
</template>
<style scoped>
.recovery-panel{min-width:0}.recovery-panel h2{font-size:20px;margin:0 0 15px}.recovery-panel p{font-size:12px;line-height:1.8}.recovery-code{display:block;padding:18px;margin:20px 0;background:var(--ui-bg,#f5f5f7);border:1px solid var(--ui-line);border-radius:12px;overflow-wrap:anywhere;user-select:all;font-family:ui-monospace,Consolas,monospace;font-size:15px;line-height:1.9}.recovery-actions{display:flex;gap:12px;flex-wrap:wrap}.recovery-actions .ui-button{flex:1;white-space:normal;padding:11px}.recovery-confirm{margin:23px 0 15px!important;font-size:12px}.recovery-confirm input{width:16px;height:16px;margin:0;accent-color:var(--ui-blue)}.recovery-panel>.ui-button{width:100%}
</style>
