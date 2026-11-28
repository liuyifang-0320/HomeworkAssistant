<script setup>
import { computed, ref, onMounted, onUnmounted } from 'vue'
import StorageOverview from './StorageOverview.vue'
import { usePublicLinks } from './publicConfig'
import { state, courseFor, prettyTime, discardDraft, pendingDraft, rosterFor, draftStatus, refreshProjects } from './store'
const discarding = ref(false), error = ref('')
async function removeDraft() { if(discarding.value)return; discarding.value=true;error.value='';try{await discardDraft();discard.value=false}catch(e){error.value=e.message}finally{discarding.value=false} }
const filter = ref('all'), query = ref(''), toast = ref(''), discard = ref(false)
const filtered = computed(() => state.projects.filter(p => (filter.value === 'all' || p.status === filter.value) && p.name.includes(query.value.trim())))
const active = computed(() => state.projects.filter(p => p.status === 'active').length)
const { linkFor, retry: retryConfig, configError, configReady } = usePublicLinks()
async function copy(project) {
  const link = linkFor(project)
  if (!link) return
  try { await navigator.clipboard.writeText(link); toast.value = '提交链接已复制' } catch { toast.value = `请复制提交链接：${link}` }
}
let refreshVersion = 0
async function refresh() {
  const version = ++refreshVersion
  try { await refreshProjects(); if (version === refreshVersion) error.value = '' }
  catch (e) { if (version === refreshVersion) error.value = `提交情况刷新失败：${e.message}` }
}
function visible() { if (document.visibilityState === 'visible') refresh() }
onMounted(() => { refresh(); window.addEventListener('focus', refresh); document.addEventListener('visibilitychange', visible) })
onUnmounted(() => { refreshVersion++; window.removeEventListener('focus', refresh); document.removeEventListener('visibilitychange', visible) })
</script>
<template>
  <main class="product-main">
    <header class="page-heading"><div><h1>我的作业项目</h1></div><RouterLink class="ui-button" to="/admin/projects/new"><span aria-hidden="true">＋</span> 创建项目</RouterLink></header>
    <p v-if="configError" class="ui-alert" role="alert">{{ configError }} <button class="ui-text" @click="retryConfig">重试读取地址</button></p><p v-if="error" role="alert" class="ui-alert">{{ error }}</p><p v-if="toast" role="status" class="ui-notice">{{ toast }}</p>
    <section v-if="pendingDraft()" class="draft-banner"><span class="soft-icon" aria-hidden="true">↺</span><div><strong>发现未完成的创建</strong><p>{{ state.draft.name || '未命名项目' }} · {{ draftStatus.dirty?'尚有未保存更改':prettyTime(state.draft.savedAt)+'已保存' }}</p></div><div class="banner-actions"><button class="ui-text" @click="discard = true">放弃草稿</button><RouterLink class="ui-button light" to="/admin/projects/new?resume=1">继续编辑 →</RouterLink></div></section>
    <div class="overview-strip"><div><span>进行中的项目</span><strong>{{ active }}<small>个</small></strong></div><div><span>累计收集作业</span><strong>{{ state.projects.reduce((sum,p) => sum + p.submissions.length, 0) }}<small>份</small></strong></div><div><span>长期收作业表</span><strong>{{ state.courses.length }}<small>张</small></strong></div></div>
    <div class="list-toolbar"><div class="segmented" aria-label="项目状态"><button v-for="tab in [{id:'all',text:'全部项目'},{id:'active',text:'进行中'},{id:'closed',text:'已结束'}]" :key="tab.id" :class="{active:filter===tab.id}" :aria-pressed="filter===tab.id" @click="filter=tab.id">{{ tab.text }}</button></div><input v-model="query" class="search-field" placeholder="搜索项目名称" aria-label="搜索项目名称"></div>
    <div class="project-grid"><article v-for="project in filtered" :key="project.id" class="project-card"><div class="card-top"><span class="project-symbol" :class="{purple:project.id==='python'}" aria-hidden="true">{{ project.extensions.includes('py') ? '</>' : '▧' }}</span><span class="ui-badge" :class="{neutral:project.status==='closed'}">{{ project.status==='active'?'进行中':'已结束' }}</span></div><RouterLink :to="`/admin/projects/${project.id}`" class="project-title">{{ project.name }}</RouterLink><p class="subtle course-label">{{ courseFor(project)?.name }}</p><div class="progress-caption"><span>已提交 <strong>{{ project.submissions.length }}</strong> / {{ rosterFor(project).length }}</span><span>{{ rosterFor(project).length - project.submissions.length }} 人未交</span></div><progress :value="project.submissions.length" :max="rosterFor(project).length || 1" aria-label="提交进度"></progress><p class="card-deadline">◷ {{ prettyTime(project.deadline) }} 截止</p><div class="card-footer"><RouterLink :to="`/admin/projects/${project.id}/share`">分享项目</RouterLink><button class="ui-text" :disabled="!configReady" @click="copy(project)">复制提交链接</button><RouterLink :to="`/admin/projects/${project.id}`">查看项目 →</RouterLink></div></article>
      <RouterLink v-if="!query && filter==='all'" to="/admin/projects/new" class="new-project-card"><span>＋</span><strong>创建项目</strong></RouterLink>
    </div><div v-if="!filtered.length" class="empty-state"><h2>未找到项目</h2></div>
    
    <StorageOverview /><div v-if="discard" class="modal-backdrop" @click.self="discard=false"><section class="ui-modal" role="dialog" aria-modal="true" aria-labelledby="discard-title"><h2 id="discard-title">放弃这份草稿？</h2><p class="subtle">将清除当前未完成的创建，已有项目不受影响。</p><div class="modal-actions"><button class="ui-button light" @click="discard=false">继续保留</button><button class="ui-button" :disabled="discarding" @click="removeDraft">放弃草稿</button></div></section></div>
  </main>
</template>
<style scoped>
.card-footer{flex-wrap:wrap;gap:12px}.card-footer>a,.card-footer>button{white-space:nowrap;min-height:36px;display:inline-flex;align-items:center}
</style>

