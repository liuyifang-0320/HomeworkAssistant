import { reactive, ref } from 'vue'
import { request, jsonRequest, setCredential, invalidateAdminRequests, onAdminReset, requestEpoch, assertRequestEpoch, usesSession } from './adminApi'

// 管理员只使用服务端数据，旧版演示数据由 demoStore 单独保留。
export const state = reactive({ courses: [], projects: [], draft: null, draftId: null })
export const connection = reactive({ ready: false, loading: false, error: '' })
export const storageWarning = ref('')
export const draftStatus = reactive({ dirty: false, saving: false, error: '' })
export const creationStatus = reactive({ pending: false })
export const freshDraft = () => ({ name: '', deadline: '', note: '', allowResubmit: true,
  exportPath: '下载文件夹', courseId: state.courses[0]?.id || '', assignment: '', extensions: ['py'], tokens: ['学号', '姓名'], fields: ['学号', '姓名'], customFields: [], step: 1 })
const clone = value => JSON.parse(JSON.stringify(value))
const canonical = value => Array.isArray(value) ? value.map(canonical) : value && typeof value === 'object' ? Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])])) : value
const rowFromServer = row => ({ ...row.extra_fields, no: row.student_no, name: row.name })
const submissionFromServer = (submission, student) => ({
  id: submission.id, studentId: submission.student_id, no: student?.student_no, name: student?.name,
  custom: submission.metadata || {}, originalName: submission.original_filename, normalizedName: submission.normalized_filename,
  time: submission.submitted_at, late: submission.late, versionNo: submission.version_no,
})
export const tableFromServer = table => ({ ...table, filename: table.source_filename, columns: [...new Set([...(table.legacy_assignment_columns || []), ...(table.assignment_columns || [])])], students: (table.students || []).map(rowFromServer) })
export function projectFromServer(project) {
  // 提交所属学生由服务端 student_id 关联项目快照，填写字段仅作为提交元数据。
  const roster = new Map((project.roster_snapshot || []).map(student => [student.student_id, student]))
  return { id: project.id, publicToken: project.public_token, name: project.name, courseId: project.course_table_id,
    assignment: project.assignment_column_name, note: project.note || '', deadline: project.deadline,
    allowResubmit: project.allow_resubmit, exportPath: project.export_path || '', extensions: project.allowed_extensions || [],
    fields: project.submission_fields || [], customFields: project.custom_fields || [], tokens: project.naming_tokens || [],
    schemaSnapshot: project.schema_snapshot || [], rosterSnapshot: (project.roster_snapshot || []).map(rowFromServer),
    status: project.status, createdAt: project.created_at, submissions: (project.submissions || []).map(submission => submissionFromServer(submission, roster.get(submission.student_id))) }
}
// 旧刷新不能覆盖更新后的项目或状态；列表与详情只接受最新请求。
let projectsRevision = 0, refreshSequence = 0
export async function refreshProjects() {
  const sequence = ++refreshSequence, revision = projectsRevision
  const projects = await request('/projects')
  if (sequence !== refreshSequence || revision !== projectsRevision) return
  state.projects = projects.map(projectFromServer)
}
export async function refreshProject(id) {
  const sequence = ++refreshSequence, revision = projectsRevision
  const project = projectFromServer(await request(`/projects/${encodeURIComponent(id)}`))
  if (sequence !== refreshSequence || revision !== projectsRevision) return
  const index = state.projects.findIndex(item => item.id === id)
  if (index < 0) state.projects.unshift(project); else state.projects.splice(index, 1, project)
}
export const courseFor = project => state.courses.find(course => course.id === project.courseId)
export const projectFor = id => state.projects.find(project => project.id === id)
export const rosterFor = project => project.rosterSnapshot || []
export const linkedFields = project => (project.schemaSnapshot || courseFor(project)?.fields || []).filter(field => field.kind !== 'legacy_assignment')
export const selectedFields = project => [...(project.fields || []).filter(name => linkedFields(project).some(field => field.name === name)), ...(project.customFields || []).map(field => field.name)]
export const pendingDraft = () => state.draft
export const sharePath = project => `/s/${encodeURIComponent(project.publicToken)}`
export function storedCredential() { try { return sessionStorage.getItem('homework-admin-credential') || '' } catch { return '' } }
export async function connect(value = storedCredential()) {
  if (usesSession()) throw new Error('请使用邮箱和密码登录。')
  return loadAdminData(value)
}
export const connectSession = () => loadAdminData(null)
async function loadAdminData(value) {
  if (connection.loading) return
  invalidateAdminRequests()
  const current = requestEpoch()
  connection.loading = true; connection.error = ''; connection.ready = false
  projectsRevision++
  if (value !== null) setCredential(value)
  try {
    const [tables, projects, draft] = await Promise.all([request('/course-tables'), request('/projects'), request('/projects/drafts/current')])
    assertRequestEpoch(current)
    state.courses = tables.map(tableFromServer); state.projects = projects.map(projectFromServer)
    state.draftId = draft?.id || null; state.draft = draft ? { ...freshDraft(), ...draft.payload, savedAt: draft.updated_at } : null
    draftVersion = draft?.updated_at || null
    unconfirmedSave = null
    revision = 0; savedRevision = 0; draftStatus.dirty = false; draftStatus.error = ''; creationAttempt = null; creationStatus.pending = false
    connection.ready = true
    if (value !== null) try { sessionStorage.setItem('homework-admin-credential', value.trim()) } catch { storageWarning.value = '浏览器无法记住连接，刷新后请重新输入管理员凭证。' }
  } catch (error) { if (current === requestEpoch() || (error.status === 401 && !usesSession())) connection.error = error.message }
  finally { if (current === requestEpoch()) connection.loading = false }
}
export async function importCourseFile(file) {
  if (!file || !/\.xlsx?$/i.test(file.name)) throw new Error('请选择 .xlsx 或 .xls 文件')
  const body = new FormData(); body.append('file', file); body.append('name', file.name.replace(/\.xlsx?$/i, ''))
  const table = tableFromServer(await request('/course-tables/import', { method: 'POST', body }))
  state.courses.unshift(table)
  return table
}
function excelImportBody(file, selection) {
  if (!file || !/\.xlsx?$/i.test(file.name)) throw new Error('请选择 .xlsx 或 .xls 文件')
  const body = new FormData()
  body.append('file', file)
  body.append('name', file.name.replace(/\.xlsx?$/i, ''))
  if (selection) body.append('selection', JSON.stringify(selection))
  return body
}
export const previewCourseFile = (file, selection) => request('/course-tables/import/preview', { method: 'POST', body: excelImportBody(file, selection) })
export async function confirmCourseFile(file, selection, requestId) {
  const body = excelImportBody(file, selection)
  body.append('request_id', requestId)
  const table = tableFromServer(await request('/course-tables/import/confirm', { method: 'POST', body }))
  const existing = state.courses.findIndex(item => item.id === table.id)
  if (existing < 0) state.courses.unshift(table); else state.courses.splice(existing, 1, table)
  return table
}
export async function downloadWorkbook(table) {
  const blob = await request(`/course-tables/${table.id}/workbook`, { download: true })
  const url = URL.createObjectURL(blob), anchor = document.createElement('a')
  anchor.href = url; anchor.download = `${table.name}.xlsx`; anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
let revision = 0, savedRevision = 0, saveJob = null, timer = null, draftVersion = null
let creating = false, creationAttempt = null, unconfirmedSave = null
onAdminReset(() => {
  clearTimeout(timer); timer = null; saveJob = null
  projectsRevision++; refreshSequence++
  state.courses = []; state.projects = []; state.draft = null; state.draftId = null
  revision = 0; savedRevision = 0; draftVersion = null; unconfirmedSave = null
  creating = false; creationAttempt = null; creationStatus.pending = false
  draftStatus.dirty = false; draftStatus.saving = false; draftStatus.error = ''; storageWarning.value = ''
  connection.ready = false; connection.loading = false; connection.error = ''
})
async function confirmDraftSave(attempt) {
  const remote = await request(`/projects/drafts/${attempt.id}`)
  if (JSON.stringify(canonical(remote.payload)) === JSON.stringify(canonical(attempt.payload))) return remote
  if (remote.updated_at === attempt.version) return null
  const error = new Error('草稿已在其他窗口更新，请刷新后恢复最新草稿')
  error.status = 409
  throw error
}
function acceptDraftSave(saved, current) {
  savedRevision = current; draftVersion = saved.updated_at
  if (state.draft) state.draft.savedAt = saved.updated_at
}
export function saveDraft(draft) {
  if (creating || creationStatus.pending) return
  state.draft = { ...clone(draft), savedAt: state.draft?.savedAt }
  revision++; draftStatus.dirty = true
  clearTimeout(timer)
  timer = setTimeout(() => { flushDraft().catch(() => {}) }, 200)
}
export async function flushDraft() {
  const account = requestEpoch()
  clearTimeout(timer)
  if (saveJob) { await saveJob; assertRequestEpoch(account); if (savedRevision !== revision) return flushDraft(); return }
  if (!state.draft || savedRevision === revision) return
  draftStatus.saving = true; draftStatus.error = ''
  saveJob = (async () => {
    // 上次写入的响应可能丢失：先核对原请求，不能拿旧版本直接覆盖最新草稿。
    if (unconfirmedSave) {
      const saved = await confirmDraftSave(unconfirmedSave)
      assertRequestEpoch(account)
      if (saved) acceptDraftSave(saved, unconfirmedSave.revision)
      unconfirmedSave = null
    }
    if (!state.draftId) {
      const created = await jsonRequest('/projects/drafts', 'POST', {})
      assertRequestEpoch(account)
      state.draftId = created.id
      draftVersion = created.updated_at
    }
    while (savedRevision !== revision) {
      const current = revision, payload = clone(state.draft)
      delete payload.savedAt
      let saved
      try { saved = await jsonRequest(`/projects/drafts/${state.draftId}`, 'PUT', { payload, expected_updated_at: draftVersion }) }
      catch (error) {
        assertRequestEpoch(account)
        if (error.status && error.status < 500) throw error
        unconfirmedSave = { id: state.draftId, payload, version: draftVersion, revision: current }
        try {
          saved = await confirmDraftSave(unconfirmedSave)
          unconfirmedSave = null
          if (!saved) throw error
        } catch (confirmationError) { throw confirmationError.status === 409 ? confirmationError : error }
      }
      assertRequestEpoch(account)
      acceptDraftSave(saved, current)
    }
    draftStatus.dirty = false
  })()
  try { await saveJob } catch (error) { if (account === requestEpoch()) draftStatus.error = `草稿尚未保存：${error.message}`; throw error }
  finally { if (account === requestEpoch()) { saveJob = null; draftStatus.saving = false } }
}
export async function discardDraft() {
  const account = requestEpoch()
  clearTimeout(timer)
  // 等待已有写入结束，再删除，避免迟到的保存重新生成草稿。
  if (saveJob) { try { await saveJob } catch { /* 删除仍可重试 */ } }
  assertRequestEpoch(account)
  if (state.draftId) await request(`/projects/drafts/${state.draftId}`, { method: 'DELETE' })
  state.draft = null; state.draftId = null; revision = 0; savedRevision = 0; draftVersion = null; unconfirmedSave = null
  draftStatus.dirty = false; draftStatus.error = ''
}
export async function createProject(draft) {
  const account = requestEpoch()
  if (creating) throw new Error('项目正在创建，请稍候')
  if (!creationAttempt) {
    for (let step = 1; step <= 5; step++) { const error = validateStep(draft, step); if (error) throw new Error(error) }
    saveDraft(draft)
  }
  creating = true
  projectsRevision++
  try {
    if (!creationAttempt) {
      await flushDraft()
      assertRequestEpoch(account)
      // 保存独立快照；未确认响应时，即使调用者的数组被修改，重试请求也必须完全相同。
      creationAttempt = clone({
      draft_id: state.draftId, name: draft.name.trim(), course_table_id: draft.courseId, assignment_column_name: draft.assignment.trim(),
      note: draft.note, deadline: new Date(draft.deadline).toISOString(), allow_resubmit: draft.allowResubmit,
      allowed_extensions: draft.extensions, submission_fields: draft.fields, custom_fields: draft.customFields.map(({id,name}) => ({id,name})),
      naming_tokens: draft.tokens, export_path: draft.exportPath,
      })
    }
    let result
    try { result = await jsonRequest('/projects', 'POST', creationAttempt) }
    catch (error) {
      assertRequestEpoch(account)
      // 无响应时服务端可能已经完成事务；使用原 draft_id 和完全相同的请求确认结果。
      creationStatus.pending = !error.status || error.status >= 500
      if (!creationStatus.pending) creationAttempt = null
      throw error
    }
    const project = projectFromServer(result)
    projectsRevision++
    const existing = state.projects.findIndex(item => item.id === project.id)
    if (existing < 0) state.projects.unshift(project); else state.projects.splice(existing, 1, project)
    const table = courseFor(project)
    if (table && !table.columns.includes(project.assignment)) table.columns.push(project.assignment)
    state.draft = null; state.draftId = null; revision = 0; savedRevision = 0; draftVersion = null; unconfirmedSave = null; draftStatus.dirty = false; draftStatus.error = ''
    creationAttempt = null; creationStatus.pending = false
    return project
  } finally { if (account === requestEpoch()) creating = false }
}
export async function updateProjectStatus(project, status) {
  projectsRevision++
  const updated = projectFromServer(await jsonRequest(`/projects/${project.id}`, 'PATCH', { status }))
  projectsRevision++
  state.projects.splice(state.projects.findIndex(item => item.id === project.id), 1, updated)
  return updated
}
window.addEventListener('beforeunload', event => { if (draftStatus.dirty) { event.preventDefault(); event.returnValue = '' } })
export function customFieldError(project, input) {
  const name = input.trim()
  if (!/^[\p{L}\p{N}][\p{L}\p{N} _-]{0,29}$/u.test(name) || name in Object.prototype) return '字段名需为 1–30 个汉字、字母或数字，可含空格、下划线或连字符'
  if (linkedFields(project).some(f => f.name === name) || courseFor(project)?.columns.includes(name)) return '收作业表已有同名列，请优先使用收作业表字段'
  if ((project.customFields || []).some(f => f.name === name)) return '自由字段名称已存在'
  if (['空格', '_', '-'].includes(name)) return '字段名不能与分隔符同名'
  return ''
}
export function addCustomField(project, name) {
  const error = customFieldError(project, name)
  if (error) throw new Error(error)
  const field = { id: crypto.randomUUID(), name: name.trim() }
  project.customFields ||= []
  project.customFields.push(field)
  return field
}
export const prettyTime = value => value ? new Date(value).toLocaleString('zh-CN', { month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false }) : '未设置'
export function namingPreview(tokens, extension = 'py', student, customValues = {}, customFields = [], project = {}) {
  const row = student ?? courseFor(project)?.students[0] ?? {}
  const values = new Map([['空格', ' '], ['_', '_'], ['-', '-']])
  for (const field of linkedFields(project)) values.set(field.name, row[field.key] ?? `[${field.name}]`)
  for (const field of customFields) values.set(field.name, customValues[field.name] ?? (field.legacyKey ? row[field.legacyKey] : undefined) ?? (field.name === '日期' ? '20260915' : field.name === '小组' ? '第1组' : `[${field.name}]`))
  return tokens.map(t => values.get(t) ?? '').join('') + '.' + extension
}
export function validateStep(draft, step) {
  if (step === 1 && !draft.name.trim()) return '请填写项目名称'
  if (step === 1 && (!draft.deadline || Number.isNaN(Date.parse(draft.deadline)))) return '请选择截止时间'
  if (step === 2 && !state.courses.some(c => c.id === draft.courseId)) return '请选择一张收作业表'
  if (step === 3 && !draft.assignment.trim()) return '请填写本次作业列名称'
  if (step === 3 && [...(courseFor(draft)?.columns || []), ...linkedFields(draft).map(field => field.name)].includes(draft.assignment.trim())) return '这张表已存在同名作业列，请换一个名称'
  if (step === 4 && !draft.extensions.length) return '请至少选择一种允许格式'
  if (step === 5 && (draft.customFields || []).some(f => linkedFields(draft).some(l => l.name === f.name))) return '自由字段与收作业表字段重名，请删除重名自由字段'
  if (step === 5 && draft.tokens.some(t => !['空格', '_', '-', ...selectedFields(draft)].includes(t))) return '请先选择命名中使用的收作业表字段或添加自由字段'
  if (step === 5 && !draft.tokens.some(t => selectedFields(draft).includes(t))) return '文件名中至少需要一个已选择的字段 Token'
  return ''
}
