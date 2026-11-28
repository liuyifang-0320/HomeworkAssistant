<script setup>
import { computed, ref, watch, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import ExportPreview from './ExportPreview.vue'
import { usePublicLinks } from './publicConfig'
import { projectFor, courseFor, prettyTime, rosterFor, updateProjectStatus, refreshProject } from './store'
const route=useRoute(), project=computed(()=>projectFor(route.params.id)), query=ref(''), filter=ref('all'), toast=ref(''), exportOpen=ref(false), changing=ref(false), error=ref('')
const course=computed(()=>project.value&&courseFor(project.value))
const rows=computed(()=>(project.value?rosterFor(project.value):[]).map(s=>({...s, submission:project.value.submissions.find(v=>v.no===s.no&&v.name===s.name)})).filter(s=>(s.no+s.name).includes(query.value.trim()) && (filter.value==='all' || filter.value==='missing'&&!s.submission || filter.value==='submitted'&&s.submission || filter.value==='late'&&s.submission?.late)))
const late=computed(()=>project.value?.submissions.filter(s=>s.late).length || 0)
const { linkFor, retry: retryConfig, configError, configReady } = usePublicLinks()
const publicLink = computed(() => linkFor(project.value))
async function copy(){const link=publicLink.value,id=route.params.id;if(!link)return;try{await navigator.clipboard.writeText(link);if(route.params.id===id)toast.value='提交链接已复制'}catch{if(route.params.id===id)toast.value=`请复制提交链接：${link}`}}
async function toggle(){if(changing.value)return;changing.value=true;error.value='';try{const next=await updateProjectStatus(project.value,project.value.status==='active'?'closed':'active');toast.value=next.status==='active'?'已重新开放提交':'已关闭本次提交'}catch(e){error.value=e.message}finally{changing.value=false}}
let refreshVersion = 0
async function refresh() {
  const version = ++refreshVersion
  try { await refreshProject(route.params.id); if (version === refreshVersion) error.value = '' }
  catch (e) { if (version === refreshVersion) error.value = `提交情况刷新失败：${e.message}` }
}
function visible() { if (document.visibilityState === 'visible') refresh() }
watch(() => route.params.id, () => { exportOpen.value = false; toast.value = ''; query.value = ''; filter.value = 'all'; refresh() }, { immediate: true })
onMounted(() => { window.addEventListener('focus', refresh); document.addEventListener('visibilitychange', visible) })
onUnmounted(() => { refreshVersion++; window.removeEventListener('focus', refresh); document.removeEventListener('visibilitychange', visible) })
</script>
<template><main class="product-main" v-if="project"><RouterLink class="back-link" to="/admin">← 全部项目</RouterLink><header class="page-heading"><div><span class="ui-badge" :class="{neutral:project.status==='closed'}">{{ project.status==='active'?'进行中':'已结束' }}</span><h1>{{ project.name }}</h1><p class="subtle">{{ course?.name }} · {{ prettyTime(project.deadline) }} 截止</p></div><div class="heading-actions"><RouterLink class="ui-button" :to="`/admin/projects/${project.id}/share`">分享项目</RouterLink><button class="ui-button light" :disabled="!configReady" @click="copy">复制提交链接</button><button class="ui-button light" @click="exportOpen=true">打包预览</button></div></header>
<p v-if="configError" class="ui-alert" role="alert">{{ configError }} <button class="ui-text" @click="retryConfig">重试读取地址</button></p><p v-if="error" class="ui-alert" role="alert">{{ error }}</p><p v-if="toast" class="ui-notice" role="status">{{ toast }}</p>
<div class="overview-strip detail-overview"><button :class="{active:filter==='submitted'}" @click="filter='submitted'"><span>已提交</span><strong>{{ project.submissions.length }}<small>/ {{ rosterFor(project).length }}</small></strong></button><button :class="{active:filter==='missing'}" @click="filter='missing'"><span>未提交</span><strong>{{ rosterFor(project).length-project.submissions.length }}<small>人</small></strong></button><button :class="{active:filter==='late'}" @click="filter='late'"><span>迟交</span><strong>{{ late }}<small>人</small></strong></button></div>
<section class="ui-card rules-card"><div><h2>提交要求</h2><p class="preserve-lines">{{ project.note || '暂无额外要求。' }}</p><div class="rule-tags"><span v-for="ext in project.extensions" :key="ext">.{{ ext }}</span><span>{{ project.allowResubmit?'允许再次提交':'仅允许提交一次' }}</span></div></div><div class="rule-side"><a v-if="publicLink" class="ui-text" :href="publicLink" target="_blank" rel="noopener">打开学生提交页 ↗</a><button class="ui-text" :disabled="changing" @click="toggle">{{ project.status==='active'?'关闭提交':'重新开放提交' }}</button></div></section>
<section class="ui-card roster-card"><div class="section-title"><div><h2>提交情况</h2></div><input v-model="query" class="search-field" placeholder="搜索学号或姓名" aria-label="搜索学号或姓名"></div><div class="segmented compact"><button v-for="item in [{id:'all',label:'全部'},{id:'submitted',label:'已交'},{id:'missing',label:'未交'},{id:'late',label:'迟交'}]" :key="item.id" :class="{active:filter===item.id}" @click="filter=item.id">{{ item.label }}</button></div>
<div class="table-scroll desktop-roster"><table><thead><tr><th>学生</th><th>提交状态</th><th>规范文件名</th><th>提交时间</th></tr></thead><tbody><tr v-for="student in rows" :key="student.no"><td><strong>{{ student.name }}</strong><small>{{ student.no }}</small></td><td><span class="ui-badge" :class="{neutral:!student.submission,amber:student.submission?.late}">{{ !student.submission?'未提交':student.submission.late?'迟交':'已提交' }}</span></td><td>{{ student.submission?student.submission.normalizedName:'—' }}</td><td>{{ student.submission?prettyTime(student.submission.time):'—' }}</td></tr></tbody></table></div>
<div class="mobile-roster"><article v-for="student in rows" :key="student.no"><div><strong>{{ student.name }}</strong><span class="ui-badge" :class="{neutral:!student.submission,amber:student.submission?.late}">{{ !student.submission?'未提交':student.submission.late?'迟交':'已提交' }}</span></div><p>{{ student.no }}</p><small v-if="student.submission">{{ prettyTime(student.submission.time) }}</small></article></div><p v-if="!rows.length" class="empty-state">没有符合条件的学生。</p></section>
<ExportPreview v-if="exportOpen" :key="project.id" :project-id="project.id" @close="exportOpen=false" />
</main><main v-else class="product-main empty-state"><p v-if="configError" class="ui-alert" role="alert">{{ configError }} <button class="ui-text" @click="retryConfig">重试读取地址</button></p><p v-if="error" class="ui-alert" role="alert">{{ error }}</p><h1>项目不存在</h1><RouterLink to="/admin">返回项目首页</RouterLink></main></template>

