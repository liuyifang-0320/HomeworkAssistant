<script setup>
import { computed, ref, watch, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { projectFor, prettyTime } from './store'
import { usePublicLinks } from './publicConfig'
import { createShareQr, copyShareQr } from './shareQr'
const route = useRoute(), project = computed(() => projectFor(route.params.id)), message = ref(''), copyingQr = ref(false)
const { linkFor, retry, configError } = usePublicLinks()
const link = computed(() => linkFor(project.value))
const qr = computed(() => { try { return link.value ? createShareQr(link.value) : '' } catch { return '' } })
const downloadQr = ref('')
let qrObjectUrl = ''
function releaseQrDownload() { if (qrObjectUrl) URL.revokeObjectURL(qrObjectUrl); qrObjectUrl = ''; downloadQr.value = '' }
watch(qr, value => {
  releaseQrDownload()
  if (!value) return
  // Keep the existing SVG bytes; Blob downloads work in browsers that block data: downloads.
  if (typeof URL.createObjectURL !== 'function') { downloadQr.value = value; return }
  const svg = decodeURIComponent(value.slice(value.indexOf(',') + 1))
  qrObjectUrl = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml;charset=utf-8' }))
  downloadQr.value = qrObjectUrl
}, { immediate: true })
let messageVersion = 0, qrController = null
function clearMessage() { messageVersion++; message.value = ''; copyingQr.value = false; qrController?.abort(); qrController = null }
watch(() => route.params.id, clearMessage)
watch(link, clearMessage)
onUnmounted(clearMessage)
onUnmounted(releaseQrDownload)
async function copy() {
  if (!link.value) return
  const version = ++messageVersion
  try { await navigator.clipboard.writeText(link.value); if (version === messageVersion) message.value = '链接已复制' }
  catch { if (version === messageVersion) message.value = '请选中下方链接复制' }
}
async function copyQr() {
  if (!qr.value || copyingQr.value) return
  const version = ++messageVersion
  const controller = new AbortController()
  copyingQr.value = true; message.value = ''; qrController = controller
  try { await copyShareQr(qr.value, controller.signal); if (version === messageVersion) message.value = '二维码已复制' }
  catch { if (version === messageVersion) message.value = '暂时无法复制图片，请下载二维码' }
  finally { controller.abort(); if (qrController === controller) { copyingQr.value = false; qrController = null } }
}
</script>
<template>
  <main class="product-main share-main"><section v-if="project" class="ui-card share-card">
    <h1>分享项目</h1><h2>{{ project.name }}</h2><p class="subtle">截止：{{ prettyTime(project.deadline) }}</p>
    <p v-if="configError" class="ui-alert" role="alert">{{ configError }} <button class="ui-text" @click="retry">重试读取地址</button></p>
    <p v-else-if="!link" class="subtle" role="status">正在读取分享地址…</p>
    <template v-if="link">
      <figure v-if="qr" class="share-qr"><img :src="qr" alt="学生提交二维码" width="256" height="256"></figure>
      <p v-else class="ui-alert" role="alert">二维码暂时无法生成，请使用下方提交链接。</p>
      <label for="share-link">学生提交链接</label><input id="share-link" :value="link" readonly @focus="$event.target.select()">
      <p v-if="message" role="status" class="ui-notice">{{ message }}</p>
      <div class="share-actions"><button class="ui-button" @click="copy">复制链接</button><a class="ui-button light" :href="link" target="_blank" rel="noopener">打开提交页 ↗</a></div>
      <div v-if="qr" class="qr-actions"><button class="ui-button light" :disabled="copyingQr" @click="copyQr">{{ copyingQr?'正在复制…':'复制二维码' }}</button><a class="ui-button light" :href="downloadQr" :download="`${project.name}_提交二维码.svg`">下载二维码</a></div>
    </template>
    <RouterLink class="back-link" :to="`/admin/projects/${project.id}`">查看项目 →</RouterLink>
  </section><section v-else class="empty-state"><h1>项目不存在</h1><RouterLink to="/admin">返回项目</RouterLink></section></main>
</template>
<style scoped>
.share-qr{margin:24px auto 0;max-width:256px}.share-qr img{display:block;width:100%;height:auto;background:white;border-radius:12px}.share-card{min-width:0}.share-card h2{overflow-wrap:anywhere}.share-card input{max-width:100%}.share-actions,.qr-actions{display:flex;justify-content:center;flex-wrap:wrap;gap:10px;margin:20px 0 0}.qr-actions{margin:10px 0 26px}.share-actions .ui-button,.qr-actions .ui-button{min-width:0}.share-card .back-link{display:inline-block}
@media(max-width:600px){.share-actions .ui-button,.qr-actions .ui-button{flex:1;font-size:12px;padding:11px 9px;white-space:nowrap}.share-card h1{font-size:25px}}
</style>
