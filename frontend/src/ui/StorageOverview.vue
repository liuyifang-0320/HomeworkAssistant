<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { request, onAdminReset, requestEpoch } from './adminApi'
const data = ref(null), loading = ref(false), error = ref('')
let alive = true
const stopReset = onAdminReset(() => { data.value = null; error.value = ''; loading.value = false })
const fields = ['total_bytes', 'student_upload_bytes', 'excel_bytes', 'export_bytes', 'other_bytes', 'project_upload_limit_bytes']
const bytes = value => value < 1024 ? `${value} B` : value < 1024 ** 2 ? `${(value / 1024).toFixed(1)} KB` : value < 1024 ** 3 ? `${(value / 1024 ** 2).toFixed(1)} MB` : `${(value / 1024 ** 3).toFixed(2)} GB`
async function load() {
  if (loading.value) return
  const current = requestEpoch()
  loading.value = true; error.value = ''
  try {
    const value = await request('/storage')
    if (!value || !fields.every(key => Number.isSafeInteger(value[key]) && value[key] >= 0)) throw new Error('存储信息未能确认，请重试。')
    if (value.quota && (!['max_projects', 'max_active_projects', 'max_storage_bytes'].every(key => Number.isSafeInteger(value.quota[key]) && value.quota[key] >= 0) || !['total', 'active'].every(key => Number.isSafeInteger(value.projects?.[key]) && value.projects[key] >= 0) || !Number.isSafeInteger(value.remaining_bytes) || value.remaining_bytes < 0)) throw new Error('容量配额未能确认，请重试。')
    for (const key of ['ordinary_used_bytes', 'account_export_bytes']) if (key in value && (!Number.isSafeInteger(value[key]) || value[key] < 0 || value[key] > value.total_bytes || (key === 'account_export_bytes' && value[key] > value.other_bytes))) throw new Error('容量配额未能确认，请重试。')
    if ('ordinary_used_bytes' in value && 'account_export_bytes' in value && value.ordinary_used_bytes + value.account_export_bytes !== value.total_bytes) throw new Error('容量配额未能确认，请重试。')
    if (alive && current === requestEpoch()) data.value = value
  } catch (e) { if (alive && current === requestEpoch() && !e.cancelled) error.value = e.message }
  finally { if (alive && current === requestEpoch()) loading.value = false }
}
onMounted(load)
onUnmounted(() => { alive = false; stopReset() })
</script>
<template>
  <section class="ui-card storage-overview" aria-labelledby="storage-heading" :aria-busy="loading">
    <div class="section-title"><h2 id="storage-heading">存储占用</h2><button class="ui-text" :disabled="loading" @click="load">{{ loading ? '正在读取…' : '刷新' }}</button></div>
    <p v-if="error" role="alert" class="ui-alert">{{ error }}</p>
    <template v-if="data"><div v-if="data.quota" class="quota-summary"><p><strong>{{ bytes(data.ordinary_used_bytes ?? data.total_bytes) }} / {{ bytes(data.quota.max_storage_bytes) }}</strong><span>可用 {{ bytes(data.remaining_bytes) }}</span></p><progress :value="Math.min(data.ordinary_used_bytes ?? data.total_bytes, data.quota.max_storage_bytes)" :max="Math.max(1, data.quota.max_storage_bytes)" aria-label="存储容量使用"></progress><div class="quota-projects"><span>项目 {{ data.projects.total }} / {{ data.quota.max_projects }}</span><span>进行中 {{ data.projects.active }} / {{ data.quota.max_active_projects }}</span></div></div><dl><div><dt>文件总占用</dt><dd>{{ bytes(data.total_bytes) }}</dd></div><div><dt>学生上传</dt><dd>{{ bytes(data.student_upload_bytes) }}</dd></div><div><dt>Excel 历史版本</dt><dd>{{ bytes(data.excel_bytes) }}</dd></div><div><dt>教师导出</dt><dd>{{ bytes(data.export_bytes) }}</dd></div><div v-if="data.account_export_bytes"><dt>临时数据导出</dt><dd>{{ bytes(data.account_export_bytes) }}</dd></div><div v-if="data.other_bytes - (data.account_export_bytes || 0)"><dt>其他文件</dt><dd>{{ bytes(data.other_bytes - (data.account_export_bytes || 0)) }}</dd></div></dl><p class="field-help">含受管上传、Excel与教师包；不含数据库和日志。每个项目累计上传上限 {{ bytes(data.project_upload_limit_bytes) }}；历史文件均保留。</p><p v-if="data.quota" class="field-help quota-policy">当前为本地评审配额，正式政策待批准。临时数据导出使用独立预算。</p></template>
  </section>
</template>
<style scoped>
.storage-overview{margin-top:30px;padding:24px}.storage-overview h2{margin:0;font-size:15px}.storage-overview dl{display:flex;flex-wrap:wrap;gap:20px 40px;margin:18px 0}.storage-overview dt{font-size:12px;color:var(--ui-muted)}.storage-overview dd{font-size:18px;margin:6px 0 0}.storage-overview .field-help{margin-bottom:0}
.quota-summary{margin:18px 0 24px}.quota-summary p,.quota-projects{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;font-size:12px}.quota-summary p span,.quota-projects{color:var(--ui-muted)}.quota-summary progress{width:100%;margin-bottom:12px}.quota-policy{margin-top:8px!important}
</style>
