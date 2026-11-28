
vi.mock('./store', async () => {
  const demo = await import('./demoStore')
  return { ...demo, createProject: async draft => demo.createMockProject(draft), flushDraft: async () => {},
    importCourseFile: async file => ({ ...demo.state.courses[0], filename: file.name }),
    downloadWorkbook: async () => {}, refreshProjects: async () => {}, refreshProject: async () => {}, rosterFor: project => demo.courseFor(project)?.students || [],
    sharePath: project => `/s/${project.id}`, connection: {ready:true}, storedCredential: () => '', connect: async () => {},
    creationStatus: { pending:false }, draftStatus: { dirty:false, saving:false, error:'' } }
})
import { mount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import CourseTables from './CourseTables.vue'
import { state, freshDraft, linkedFields, selectedFields, customFieldError, validateStep, namingPreview, submitMock, migrateStoredState } from './store'

const seed = JSON.parse(JSON.stringify(state))
beforeEach(() => { Object.assign(state, JSON.parse(JSON.stringify(seed))); localStorage.clear() })

it('每张表只提供自身 schema 字段，作业列不会成为身份字段', () => {
  expect(linkedFields({ courseId: 'c1' }).map(field => field.name)).toEqual(['学号', '姓名'])
  expect(linkedFields({ courseId: 'c2' }).map(field => field.name)).toEqual(['学号', '姓名', '班级'])
  expect(linkedFields({ courseId: 'missing' })).toEqual([])
  expect(customFieldError(freshDraft(), '班级')).toBe('')
  expect(customFieldError({ ...freshDraft(), courseId: 'c2' }, '班级')).toContain('同名')
  expect(selectedFields({ ...freshDraft(), fields: ['学号', '姓名', '班级', '第一周'] })).toEqual(['学号', '姓名'])
  expect(validateStep({ ...freshDraft(), fields: ['学号', '姓名', '班级'], tokens: ['班级'] }, 5)).toContain('必填字段')
})

it('收作业表页的表头与数据均跟随当前表 schema', async () => {
  const wrapper = mount(CourseTables)
  expect(wrapper.findAll('th').map(cell => cell.text())).toEqual(['学号', '姓名', '第一周'])
  expect(wrapper.find('table').text()).not.toContain('班级')
  await wrapper.findAll('.table-select')[1].trigger('click')
  expect(wrapper.findAll('th').map(cell => cell.text())).toEqual(['学号', '姓名', '班级'])
  expect(wrapper.find('tbody tr').findAll('td').map(cell => cell.text())).toEqual(['24001234', '张三', '人工智能 2 班'])
  wrapper.unmount()
})

it('任意明确 schema 字段都可校验与拼装，不限于固定班级', () => {
  const course = state.courses[0]
  course.fields.push({ name: '学院', key: 'school' })
  course.students[0].school = '计算机学院'
  const project = { ...freshDraft(), id: 'schema-test', fields: ['学号', '姓名', '学院'], tokens: ['学号', '学院'], submissions: [], status: 'active' }
  expect(selectedFields(project)).toEqual(['学号', '姓名', '学院'])
  expect(validateStep(project, 5)).toBe('')
  expect(namingPreview(project.tokens, 'py', undefined, {}, [], project)).toBe('24001234计算机学院.py')
  const file = new File(['# sample'], 'main.py')
  expect(() => submitMock(project, { no: '24001234', name: '张三', school: '其他学院' }, file)).toThrow('学院')
  expect(submitMock(project, { no: '24001234', name: '张三', school: '计算机学院' }, file).no).toBe('24001234')
})

it('R1 旧班级配置转为自由字段，保留草稿、Token 顺序与历史提交取值', () => {
  const old = JSON.parse(JSON.stringify(seed))
  for (const course of old.courses) {
    delete course.fields
    course.identityColumns = [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }, { name: '班级', key: 'className' }]
    course.students.forEach(student => { student.className = '人工智能 2 班' })
  }
  old.projects[0].fields.push('班级')
  old.projects[0].tokens = ['学号', '班级', '_', '姓名']
  old.draft = { ...freshDraft(), name: '未完成作业', step: 5, fields: ['学号', '姓名', '班级'], tokens: ['班级', '姓名'], note: '保留备注' }
  const migrated = migrateStoredState(old)
  expect(old.courses[0].fields).toBeUndefined()
  expect(migrated.courses[0].fields.map(field => field.name)).toEqual(['学号', '姓名'])
  expect(migrated.courses[1].fields.map(field => field.name)).toEqual(['学号', '姓名', '班级'])
  expect(migrated.projects.map(project => project.id)).toEqual(old.projects.map(project => project.id))
  expect(migrated.projects[0].tokens).toEqual(old.projects[0].tokens)
  expect(migrated.projects[0].submissions).toHaveLength(old.projects[0].submissions.length)
  expect(migrated.projects[0].submissions[0]).toMatchObject({ ...old.projects[0].submissions[0], custom: { 班级: '人工智能 2 班' } })
  expect(migrated.draft).toMatchObject({ name: '未完成作业', step: 5, note: '保留备注', tokens: ['班级', '姓名'], fields: ['学号', '姓名'], customFields: [{ name: '班级', legacyKey: 'className' }] })
  Object.assign(state, migrated)
  const project = state.projects[0], submission = project.submissions[0], student = state.courses[0].students.find(row => row.no === submission.no)
  expect(namingPreview(project.tokens, 'py', student, submission.custom, project.customFields, project)).toBe('24001235人工智能 2 班_李四.py')
  expect(migrateStoredState(migrated)).toEqual(migrated)
})

it('显式 schema 不被旧表修正覆盖，未选择班级的草稿不增加自由字段', () => {
  const old = JSON.parse(JSON.stringify(seed))
  old.courses[0].fields.push({ name: '学院', key: 'school' })
  old.draft = { ...freshDraft(), note: '已有草稿' }
  const explicit = migrateStoredState(old)
  expect(explicit).toEqual(old)
  delete old.courses[0].fields
  const migrated = migrateStoredState(old)
  expect(migrated.draft).toEqual(old.draft)
  expect(migrated.projects[0].submissions).toEqual(old.projects[0].submissions)
})
