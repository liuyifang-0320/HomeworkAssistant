import { reactive, ref } from 'vue'

const KEY = 'homework-ui-v1'
export const storageWarning = ref('')
export function readLocal(key, fallback) {
  try { const value = localStorage.getItem(key); return value ? JSON.parse(value) : fallback }
  catch { storageWarning.value = '浏览器暂时无法恢复记录，本次操作仍可继续。'; return fallback }
}
export function writeLocal(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); return true }
  catch { storageWarning.value = '浏览器无法保存记录，请保持此页面打开。'; return false }
}
const sampleStudents = [
  { no: '24001234', name: '张三', className: '人工智能 2 班' },
  { no: '24001235', name: '李四', className: '人工智能 2 班' },
  { no: '24001236', name: '王五', className: '人工智能 2 班' },
  { no: '24001237', name: '赵六', className: '人工智能 2 班' },
  { no: '24001238', name: '陈晨', className: '人工智能 2 班' },
  { no: '24001239', name: '林悦', className: '人工智能 2 班' },
]
export const freshDraft = () => ({ name: '', deadline: '2026-12-20T23:59', note: '', allowResubmit: true,
  exportPath: '下载文件夹', courseId: 'c1', assignment: '', extensions: ['py'], tokens: ['学号', '姓名'], fields: ['学号', '姓名'], customFields: [], step: 1 })
const initial = () => ({
  courses: [
    { id: 'c1', name: '24人工2 · 数据结构', filename: '24人工2数据结构.xlsx', fields: [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }], columns: ['第一周'], students: sampleStudents.map(({ no, name }) => ({ no, name })) },
    { id: 'c2', name: '24人工2 · Python 程序设计', filename: '24人工2Python.xlsx', fields: [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }, { name: '班级', key: 'className' }], columns: [], students: sampleStudents },
  ],
  projects: [
    { ...freshDraft(), id: 'demo', name: '第一周 · 数据结构作业', assignment: '第一周', courseId: 'c1', status: 'active',
      note: '完成教材第 2 章课后练习 1–3 题。\n请只提交一个 .py 文件，不要上传整个工程文件夹。',
      createdAt: '2026-09-10T08:00:00.000Z', submissions: [
        { no: '24001235', name: '李四', time: '2026-09-10T08:20:00.000Z', late: false, originalName: 'homework.py' },
        { no: '24001236', name: '王五', time: '2026-09-10T08:30:00.000Z', late: true, originalName: 'main.py' },
        { no: '24001238', name: '陈晨', time: '2026-09-10T08:45:00.000Z', late: false, originalName: 'week1.py' },
      ] },
    { ...freshDraft(), id: 'python', name: 'Python · 函数与模块', assignment: '实验一', courseId: 'c2', status: 'active',
      deadline: '2026-12-25T23:59', note: '完成函数与模块练习，提交一个 Python 源文件。', createdAt: '2026-09-09T08:00:00.000Z', submissions: [] },
    { ...freshDraft(), id: 'closed', name: '开学练习 · 环境配置', assignment: '课前练习', courseId: 'c2', status: 'closed',
      deadline: '2026-09-08T23:59', note: '提交运行结果截图。', extensions: ['png', 'jpg'], createdAt: '2026-09-01T08:00:00.000Z', submissions: [] },
  ], draft: null,
})
// R1 的 c1 被统一附加了班级。只迁移已知旧表，显式 schema 始终保留。
export function migrateStoredState(value) {
  const next = JSON.parse(JSON.stringify(value))
  const correctedCourses = new Set()
  const defaults = initial().courses
  for (const course of next.courses) {
    if (Array.isArray(course.fields)) continue
    const oldFields = course.identityColumns
    const isR1Default = !oldFields || JSON.stringify(oldFields) === JSON.stringify(defaults[1].fields)
    if (course.id === 'c1' && isR1Default) {
      course.fields = defaults[0].fields.map(field => ({ ...field }))
      correctedCourses.add(course.id)
    } else {
      course.fields = (oldFields || defaults.find(item => item.id === course.id)?.fields || []).map(field => ({ ...field }))
    }
  }
  for (const project of [...next.projects, ...(next.draft ? [next.draft] : [])]) {
    if (!correctedCourses.has(project.courseId)) continue
    if (!(project.fields || []).includes('班级') && !(project.tokens || []).includes('班级')) continue
    project.fields = (project.fields || []).filter(name => name !== '班级')
    project.customFields ||= []
    if (!project.customFields.some(field => field.name === '班级')) project.customFields.push({ id: 'legacy-className', name: '班级', legacyKey: 'className' })
    const course = next.courses.find(item => item.id === project.courseId)
    for (const submission of project.submissions || []) {
      submission.custom ||= {}
      const className = submission.className ?? course.students.find(student => student.no === submission.no)?.className
      if (className !== undefined && submission.custom.班级 === undefined) submission.custom.班级 = className
    }
  }
  return next
}
const cached = readLocal(KEY, null)
export const state = reactive(cached && Array.isArray(cached.projects) && Array.isArray(cached.courses) ? migrateStoredState(cached) : initial())
// 演示的管理员页和学生页可以在不同标签页打开。
window.addEventListener('storage', event => {
  if (event.key !== KEY || !event.newValue) return
  try {
    const next = JSON.parse(event.newValue)
    if (Array.isArray(next.projects) && Array.isArray(next.courses)) Object.assign(state, migrateStoredState(next))
  } catch { /* 损坏的外部记录不覆盖当前页面。 */ }
})
export const persist = () => writeLocal(KEY, state)
export function saveDraft(draft) { state.draft = { ...JSON.parse(JSON.stringify(draft)), savedAt: new Date().toISOString() }; return persist() }
export function discardDraft() { state.draft = null; persist() }
export const courseFor = project => state.courses.find(c => c.id === project.courseId)
export const projectFor = id => state.projects.find(p => p.id === id)
export const linkedFields = project => courseFor(project)?.fields || []
export const selectedFields = project => [...(project.fields || []).filter(name => linkedFields(project).some(field => field.name === name)), ...(project.customFields || []).map(f => f.name)]
export const pendingDraft = () => state.draft && !state.draft.completedProjectId ? state.draft : null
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
export function namingPreview(tokens, extension = 'py', student, customValues = {}, customFields = [], project = { courseId: 'c1' }) {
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
  if (step === 3 && courseFor(draft)?.columns.includes(draft.assignment.trim())) return '这张表已存在同名作业列，请换一个名称'
  if (step === 4 && !draft.extensions.length) return '请至少选择一种允许格式'
  if (step === 5 && (draft.customFields || []).some(f => linkedFields(draft).some(l => l.name === f.name))) return '自由字段与收作业表字段重名，请删除重名自由字段'
  if (step === 5 && draft.tokens.some(t => !['空格', '_', '-', ...selectedFields(draft)].includes(t))) return '命名中使用的字段需要设为学生必填字段'
  if (step === 5 && !draft.tokens.some(t => selectedFields(draft).includes(t))) return '文件名中至少需要一个已选择的字段 Token'
  return ''
}
export function createMockProject(draft) {
  for (let step = 1; step <= 5; step++) { const message = validateStep(draft, step); if (message) throw new Error(message) }
  const project = { ...JSON.parse(JSON.stringify(draft)), id: crypto.randomUUID(), name: draft.name.trim(), assignment: draft.assignment.trim(), status: 'active', submissions: [], createdAt: new Date().toISOString() }
  state.projects.unshift(project)
  courseFor(project).columns.push(project.assignment)
  state.draft = { ...JSON.parse(JSON.stringify(draft)), completedProjectId: project.id }
  persist()
  return project
}
export function validateFile(file, extensions) {
  if (!file) return '请先选择作业文件'
  if (!extensions.includes(file.name.split('.').pop().toLowerCase())) return `文件格式不符合要求，仅支持 ${extensions.map(e => '.' + e).join('、')}`
  if (file.size > 20 * 1024 * 1024) return '文件超过 20 MB，请重新选择'
  if (file.size === 0) return '文件内容为空，请重新选择'
  return ''
}
export function submitMock(project, identity, file) {
  if (project.status !== 'active') throw new Error('本次作业已关闭提交')
  const student = courseFor(project)?.students.find(s => s.no === identity.no.trim() && s.name === identity.name.trim())
  if (!student) throw new Error('学号与姓名不匹配，请检查后重新填写')
  for (const field of linkedFields(project)) {
    if (project.fields.includes(field.name) && String(student[field.key] || '') !== String(identity[field.key] || '').trim()) throw new Error(`请检查填写的${field.name}`)
  }
  const custom = {}
  for (const field of project.customFields || []) {
    const value = String(identity.custom?.[field.name] || '').trim()
    if (!value) throw new Error(`请填写${field.name}`)
    if (value.length > 100) throw new Error(`${field.name}不能超过 100 个字符`)
    custom[field.name] = value
  }
  const error = validateFile(file, project.extensions); if (error) throw new Error(error)
  const previous = project.submissions.findIndex(s => s.no === student.no)
  if (previous >= 0 && !project.allowResubmit) throw new Error('你已提交过本次作业，当前不允许再次提交')
  const submission = { no: student.no, name: student.name, custom, time: new Date().toISOString(), originalName: file.name, late: Date.now() > Date.parse(project.deadline) }
  if (previous >= 0) project.submissions.splice(previous, 1, submission); else project.submissions.push(submission)
  persist(); return submission
}
