<script setup>
import { computed, reactive, ref, watch, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { state, freshDraft, pendingDraft, saveDraft, validateStep, createProject, flushDraft, namingPreview, courseFor, linkedFields, selectedFields, addCustomField, creationStatus } from './store'
import TokenComposer from './TokenComposer.vue'
import ExcelImportPreview from './ExcelImportPreview.vue'
const router = useRouter()
const restored = !!pendingDraft()
const draft = reactive({ ...freshDraft(), ...JSON.parse(JSON.stringify(pendingDraft() || {})) })
const step = ref(draft.step || 1), error = ref(''), imported = ref(''), fieldName = ref(''), addingField = ref(false), fieldError = ref(''), excelInput = ref(null), importFile = ref(null), creating = ref(false), importNotice = ref('')
const steps = ['基本信息', '关联收作业表', '新增本次作业列', '文件规则', '提交字段与命名']
const course = computed(() => courseFor(draft))
const preview = computed(() => namingPreview(draft.tokens, draft.extensions[0] || 'py', undefined, {}, draft.customFields, draft))
watch(draft, () => { saveDraft(draft) }, { deep: true, flush: 'sync' })
watch(() => draft.courseId, () => {
  // 恢复或切换课程时保持必填身份字段；尚无课程时不清理默认字段与 Token。
  const missing = ['学号', '姓名'].filter(name => !draft.fields.includes(name))
  if (missing.length) draft.fields = [...draft.fields, ...missing]
  if (!course.value) return
  const fields = draft.fields.filter(name => linkedFields(draft).some(field => field.name === name))
  if (fields.length !== draft.fields.length) draft.fields = fields
  const available = ['空格', '_', '-', ...selectedFields(draft)]
  const tokens = draft.tokens.filter(token => available.includes(token))
  if (tokens.length !== draft.tokens.length) draft.tokens = tokens
}, { flush: 'sync', immediate: true })
onUnmounted(() => { flushDraft().catch(() => {}) })
function navigate(value) { if(creating.value || importFile.value || creationStatus.pending)return; error.value = ''; if (value > step.value) { error.value = validateStep(draft, step.value); if (error.value) return }; step.value = value; draft.step = value }
async function finish() { if(creating.value)return; creating.value=true;error.value='';try { const project = await createProject(draft); await router.push(`/admin/projects/${project.id}/share`) } catch(e) { error.value = e.message } finally { creating.value=false } }
function toggle(list, value) { const at = list.indexOf(value); if (at >= 0) list.splice(at, 1); else list.push(value) }
function toggleField(value) { toggle(draft.fields, value); if (!draft.fields.includes(value)) draft.tokens = draft.tokens.filter(t => t !== value) }
function createField() { try { addCustomField(draft, fieldName.value); fieldName.value=''; fieldError.value=''; addingField.value=false } catch(e) { fieldError.value=e.message } }
function removeField(field) { draft.customFields=draft.customFields.filter(f=>f.id!==field.id); draft.tokens=draft.tokens.filter(t=>t!==field.name) }
function importExcel(event) { const file=event.target.files[0];event.target.value='';if(!file||importFile.value)return;error.value='';importNotice.value='';imported.value='';importFile.value=file }
function acceptImport(table) { imported.value=table.filename;draft.courseId=table.id;importNotice.value=table.import_notice||'';importFile.value=null }
</script>
<template>
  <main class="product-main wizard-main"><RouterLink class="back-link" to="/admin">← 返回项目</RouterLink>
    <header class="page-heading"><h1>创建项目</h1></header>
    <p v-if="restored" class="ui-notice">已恢复草稿</p>
    <div class="wizard-layout"><ol class="wizard-steps"><li v-for="(label,index) in steps" :key="label" :class="{current:step===index+1,complete:step>index+1}"><button :disabled="index+1>step" :aria-current="step===index+1?'step':undefined" @click="navigate(index+1)"><span>{{ step>index+1?'✓':index+1 }}</span><strong>{{ label }}</strong></button></li></ol>
    <section class="wizard-panel"><h2>{{ steps[step-1] }}</h2>
      <p v-if="error" role="alert" class="ui-alert">{{ error }}</p>
      <p v-if="creationStatus.pending" role="alert" class="ui-alert">上次创建结果尚未确认，请重试确认，或刷新后查看项目。</p>
      <form :inert="creating || undefined" @submit.prevent="step<5?navigate(step+1):finish()">
      <fieldset :disabled="creationStatus.pending" :inert="creationStatus.pending || undefined" style="display:contents">
      <div v-if="step===1" class="field-stack"><label for="project-name">项目名称 <span class="required">*</span></label><input id="project-name" v-model="draft.name" maxlength="100" placeholder="例如：第二周数据结构作业"><label for="deadline">截止时间 <span class="required">*</span></label><input id="deadline" v-model="draft.deadline" type="datetime-local"><label for="note">备注 / 提交要求 <span class="optional">选填</span></label><textarea id="note" v-model="draft.note" rows="4" maxlength="1000" placeholder="填写题目范围、文件要求等"></textarea><details class="advanced"><summary>更多设置</summary><label class="check-row"><input v-model="draft.allowResubmit" type="checkbox">允许再次提交，覆盖上一次文件</label><label for="export-path">保存位置</label><input id="export-path" v-model="draft.exportPath" placeholder="下载文件夹"></details></div>
      <div v-if="step===2" class="field-stack"><label v-for="table in state.courses" :key="table.id" class="course-option" :class="{chosen:draft.courseId===table.id}"><input v-model="draft.courseId" :disabled="!!importFile" type="radio" :value="table.id" name="course"><span class="sheet-icon" aria-hidden="true">▤</span><span><strong>{{ table.name }}</strong><small>{{ table.filename }} · {{ table.students.length }} 名学生</small></span></label><div class="excel-picker"><input ref="excelInput" class="visually-hidden" type="file" accept=".xlsx,.xls" aria-label="选择 Excel 文件" @change="importExcel"><button type="button" class="ui-button light" :disabled="!!importFile" @click="excelInput.click()">选择 Excel</button></div><ExcelImportPreview v-if="importFile" :file="importFile" @cancel="importFile=null" @confirmed="acceptImport" /><p v-if="imported" class="ui-notice">{{ imported }}</p><p v-if="importNotice" class="ui-notice">{{ importNotice }}</p><p v-if="!state.courses.length && !importFile" class="field-help">请先选择 Excel 导入课程名单。</p></div>
      <div v-if="step===3" class="field-stack"><label for="assignment">作业列名称 <span class="required">*</span></label><input id="assignment" v-model="draft.assignment" maxlength="40" placeholder="例如：第二周、实验一"><div class="suggestions"><button v-for="word in ['第二周','第三周','实验一']" :key="word" type="button" @click="draft.assignment=word">{{ word }}</button></div><div class="sheet-preview"><div class="preview-label">{{ course?.name }}</div><div class="table-scroll"><table><thead><tr><th v-for="field in linkedFields(draft)" :key="field.key">{{ field.name }}</th><th v-for="col in course?.columns" :key="col">{{ col }}</th><th class="new-column">{{ draft.assignment || '本次作业' }} <small>新增</small></th></tr></thead><tbody><tr v-for="student in course?.students.slice(0,3)" :key="student.no"><td v-for="field in linkedFields(draft)" :key="field.key">{{ student[field.key] }}</td><td v-for="col in course?.columns" :key="col">—</td><td class="new-column">—</td></tr></tbody></table></div></div></div>
      <div v-if="step===4" class="field-stack"><label>允许格式 <span class="required">*</span></label><div class="format-grid"><label v-for="format in ['py','c','cpp','java','pdf','doc','docx','xlsx','pptx','zip','rar','7z','jpg','png']" :key="format" :class="{chosen:draft.extensions.includes(format)}"><input type="checkbox" :checked="draft.extensions.includes(format)" @change="toggle(draft.extensions,format)"><strong>.{{ format }}</strong></label></div><p class="field-help">单个文件，最大 20 MB。</p></div>
      <div v-if="step===5" class="naming-step">
        <section class="student-fields"><h3>字段设置</h3><div class="linked-field-section"><h4>收作业表字段</h4><p class="field-help naming-field-help">选择可用于命名的字段。</p><div class="field-chips"><label v-for="field in linkedFields(draft)" :key="field.name"><input type="checkbox" :checked="draft.fields.includes(field.name)" :disabled="['学号','姓名'].includes(field.name)" @change="toggleField(field.name)">{{ field.name }}</label></div><p v-if="linkedFields(draft).some(field=>!['学号','姓名'].includes(field.name))" class="field-help">补充字段从名单读取，学生无需重复填写。</p></div>
          <div class="custom-field-section"><div class="field-section-heading"><h4>自由字段</h4><button type="button" class="ui-text" @click="addingField=!addingField;fieldError=''">＋ 自由字段</button></div><div v-if="addingField" class="add-field-form"><label for="custom-field-name" class="visually-hidden">自由字段名称</label><input id="custom-field-name" v-model="fieldName" maxlength="30" placeholder="例如：日期、小组" @keydown.enter.prevent="createField"><button type="button" class="ui-button light" @click="createField">添加</button></div><p v-if="fieldError" role="alert" class="ui-alert">{{ fieldError }}</p><div class="custom-fields"><span v-for="field in draft.customFields" :key="field.id" class="custom-field-chip">{{ field.name }}<button type="button" :aria-label="`删除自由字段${field.name}`" @click="removeField(field)">×</button></span></div></div>
        </section>
        <TokenComposer v-model="draft.tokens" :available="selectedFields(draft)" />
        <div class="filename-preview"><span>文件名预览</span><strong data-testid="filename-preview">{{ preview }}</strong></div>
      </div>
      </fieldset>
      <footer class="wizard-actions"><RouterLink v-if="step===1" class="ui-text" to="/admin">暂时退出</RouterLink><button v-else type="button" class="ui-button light" :disabled="creationStatus.pending || !!importFile" @click="navigate(step-1)">上一步</button><button class="ui-button" type="submit" :disabled="creating || !!importFile">{{ creating?'正在创建…':creationStatus.pending?'重试确认':step===5?'创建项目':'下一步' }}</button></footer>
      </form>
    </section></div>
  </main>
</template>
