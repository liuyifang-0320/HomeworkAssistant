import { publicConfig } from './publicConfig'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import * as admin from './store'
import AdminLayout from './AdminLayout.vue'
import Wizard from './Wizard.vue'
import CourseTables from './CourseTables.vue'
import ProjectHome from './ProjectHome.vue'
import ProjectDetail from './ProjectDetail.vue'
import ProjectShare from './ProjectShare.vue'
import StudentPortal from './StudentPortal.vue'

const copy = value => JSON.parse(JSON.stringify(value))
const table = {
  id: 'table-real', name: '真实课程', source_filename: '真实名单.xlsx', assignment_columns: ['第一周'],
  fields: [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }, { name: '学院', key: '学院' }],
  students: [{ id: 'student-real', student_no: '00123', name: '张同学', extra_fields: { 学院: '计算机学院' } }],
}
const project = {
  id: 'project-real', public_token: 'public-random-token', name: '第二周作业', course_table_id: table.id,
  assignment_column_name: '第二周', note: '请提交源文件', deadline: '2026-12-20T15:59:00Z',
  allow_resubmit: true, allowed_extensions: ['py'], naming_tokens: ['学号', '姓名'],
  submission_fields: ['学号', '姓名'], custom_fields: [], export_path: '下载文件夹', status: 'active',
  schema_snapshot: table.fields, roster_snapshot: [{ student_id: 'student-real', student_no: '00123', name: '张同学', extra_fields: { 学院: '计算机学院' } }],
}
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => copy(data) })
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r }); return { promise, resolve } }
let fetchMock, current, projects, tables, draftTick, wrappers = []
function server(url, options = {}) {
  const path = url.replace('/api/admin', ''), body = options.body && typeof options.body === 'string' ? JSON.parse(options.body) : null
  if (path === '/course-tables') return Promise.resolve(response(tables))
  if (path === '/projects' && !options.method) return Promise.resolve(response(projects))
  if (path === '/projects/drafts/current') return Promise.resolve(response(current))
  if (path === '/projects/drafts/draft-real' && !options.method) return Promise.resolve(response(current))
  if (path === '/projects/drafts' && options.method === 'POST') { current = { id: 'draft-real', payload: {}, updated_at: '2026-09-14T01:00:00Z' }; return Promise.resolve(response(current, 201)) }
  if (path === '/projects/drafts/draft-real' && options.method === 'PUT') {
    if (body.expected_updated_at !== current.updated_at) return Promise.resolve(response({ error: { message: '草稿已在其他窗口更新，请刷新后恢复最新草稿' } }, 409))
    current = { id: 'draft-real', payload: body.payload, updated_at: `2026-09-14T01:${String(++draftTick).padStart(2, '0')}:00Z` }
    return Promise.resolve(response(current))
  }
  if (path === '/projects/drafts/draft-real' && options.method === 'DELETE') { current = null; return Promise.resolve(response(null, 204)) }
  if (path === '/projects' && options.method === 'POST') {
    const result = { ...copy(project), ...body, id: 'project-real' }; projects = [result]; current = null
    return Promise.resolve(response(result, 201))
  }
  if (path === '/projects/project-real' && !options.method) return Promise.resolve(response(projects.find(item => item.id === 'project-real') || project))
  if (path === '/projects/project-real' && options.method === 'PATCH') { projects[0].status = body.status; return Promise.resolve(response(projects[0])) }
  return Promise.resolve(response({ error: { message: '测试未配置此请求' } }, 404))
}
beforeEach(async () => {
  Object.assign(publicConfig, { status: 'ready', origin: location.origin, error: '' })
  vi.useFakeTimers(); localStorage.clear(); sessionStorage.clear()
  current = null; projects = []; tables = [copy(table)]; draftTick = 0
  fetchMock = vi.fn(server); vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  await admin.connect('review-credential')
  fetchMock.mockClear()
})
afterEach(async () => {
  for (const wrapper of wrappers) wrapper.unmount()
  wrappers = []
  await flushPromises()
  vi.clearAllTimers(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals()
})
async function render(component, path = '/admin/projects/new') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/admin', component: ProjectHome }, { path: '/admin/tables', component: CourseTables },
    { path: '/admin/projects/new', component: Wizard }, { path: '/admin/projects/:id/share', component: ProjectShare },
    { path: '/admin/projects/:id', component: ProjectDetail }, { path: '/s/:token', component: StudentPortal },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  return { wrapper, router }
}
const validDraft = () => ({ ...admin.freshDraft(), name: '第二周作业', assignment: '第二周', deadline: '2026-12-20T23:59', step: 5 })
const writes = () => fetchMock.mock.calls.filter(([, options]) => options.method === 'PUT')
const finals = () => fetchMock.mock.calls.filter(([url, options]) => url === '/api/admin/projects' && options.method === 'POST')

it('管理员初始状态和刷新只使用服务端，不读取旧 Mock；空课程可导入', async () => {
  localStorage.setItem('homework-ui-v1', JSON.stringify({ projects: [{ id: 'demo' }], courses: [{ id: 'c1' }] }))
  tables = []; await admin.connect('review-credential')
  expect(admin.state.projects).toEqual([]); expect(admin.state.courses).toEqual([])
  const { wrapper } = await render(CourseTables, '/admin/tables')
  expect(wrapper.text()).toContain('导入第一张收作业表'); expect(wrapper.find('table').exists()).toBe(false)
  expect(admin.validateStep(admin.freshDraft(), 2)).toContain('请选择')
})

it('鉴权失败保留登录入口和中文错误，成功后才显示管理员内容', async () => {
  admin.connection.ready = false
  fetchMock.mockResolvedValue(response({ error: { message: '管理员凭证无效' } }, 401))
  const { wrapper } = await render(AdminLayout, '/admin')
  await flushPromises()
  await wrapper.get('#admin-credential').setValue('incorrect')
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('管理员凭证无效')
  expect(wrapper.find('.project-grid').exists()).toBe(false)
  fetchMock.mockImplementation(server)
  await wrapper.get('#admin-credential').setValue('review-credential')
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.text()).toContain('我的作业项目')
  expect(sessionStorage.getItem('homework-admin-credential')).toBe('review-credential')
})

it('真实 Excel 导入以 multipart 发送，返回 schema 和前导零学号驱动界面', async () => {
  const imported = { ...copy(table), id: 'imported', name: '本周名单', source_filename: '本周名单.xlsx', assignment_columns: [] }
  fetchMock.mockResolvedValue(response(imported, 201))
  const file = new File(['fixture'], '本周名单.xlsx')
  const result = await admin.importCourseFile(file)
  const [url, options] = fetchMock.mock.calls[0]
  expect(url).toBe('/api/admin/course-tables/import')
  expect(options.headers).toEqual({ Authorization: 'Bearer review-credential' })
  expect(options.body.get('file')).toBe(file); expect(options.body.get('name')).toBe('本周名单')
  expect(result.students[0]).toMatchObject({ no: '00123', 学院: '计算机学院' })
  expect(admin.linkedFields({ courseId: 'imported' }).map(field => field.name)).toEqual(['学号', '姓名', '学院'])
})

it('空系统首用从向导第 2 步导入 Excel，保留必填字段和默认 Token 并完成创建', async () => {
  tables = []; await admin.connect('review-credential'); fetchMock.mockClear()
  expect(admin.state.courses).toEqual([]); expect(admin.state.draft).toBeNull()
  expect(admin.freshDraft()).toMatchObject({ courseId: '', fields: ['学号', '姓名'], tokens: ['学号', '姓名'] })
  const imported = {
    id: 'first-table', name: '首用名单', source_filename: '首用名单.xlsx', assignment_columns: [],
    fields: [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }],
    students: [{ id: 'first-student', student_no: '0001', name: '张三', extra_fields: {} }],
  }
  fetchMock.mockImplementation((url, options = {}) => {
    if (url === '/api/admin/course-tables/import/preview' && options.method === 'POST') {
      return Promise.resolve(response({ sheets: [{ name: 'Sheet1', header_candidates: [{ row: 1 }] }],
        selection: { sheet: 'Sheet1', header_row: 1, student_no_column: 1, name_column: 2, columns: [{ column: 1, kind: 'identity' }, { column: 2, kind: 'identity' }] },
        columns: [{ column: 1, letter: 'A', name: '学号', kind: 'identity', sample_values: ['0001'] }, { column: 2, letter: 'B', name: '姓名', kind: 'identity', sample_values: ['张三'] }],
        student_count: 1, anomalies: [], warnings: [], can_confirm: true }))
    }
    if (url === '/api/admin/course-tables/import/confirm' && options.method === 'POST') {
      tables = [copy(imported)]
      return Promise.resolve(response(imported, 201))
    }
    if (url === '/api/admin/projects' && options.method === 'POST') {
      const created = { ...copy(project), ...JSON.parse(options.body), schema_snapshot: imported.fields, roster_snapshot: imported.students }
      projects = [created]; current = null
      return Promise.resolve(response(created, 201))
    }
    return server(url, options)
  })
  const { wrapper, router } = await render(Wizard)
  expect(wrapper.get('h2').text()).toBe('基本信息')
  await wrapper.get('#project-name').setValue('首用第一周作业')
  await wrapper.get('#deadline').setValue('2026-12-20T23:59')
  expect(admin.state.courses).toEqual([])
  expect(admin.state.draft.fields).toEqual(['学号', '姓名'])
  expect(admin.state.draft.tokens).toEqual(['学号', '姓名'])
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('h2').text()).toBe('关联收作业表')
  const file = new File(['first-run-fixture'], '首用名单.xlsx')
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [file] })
  await input.trigger('change'); await flushPromises()
  const upload = fetchMock.mock.calls.find(([url]) => url === '/api/admin/course-tables/import/preview')
  expect(upload[1].body.get('file')).toBe(file)
  expect(admin.state.courses).toEqual([])
  await wrapper.findAll('button').find(button => button.text() === '确认导入').trigger('click'); await flushPromises()
  expect(admin.linkedFields(admin.state.draft).map(field => field.name)).toEqual(['学号', '姓名'])
  expect(admin.state.draft).toMatchObject({ courseId: 'first-table', fields: ['学号', '姓名'], tokens: ['学号', '姓名'] })
  expect(wrapper.get('input[type=radio][value=first-table]').element.checked).toBe(true)
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('h2').text()).toBe('新增本次作业列')
  await wrapper.get('#assignment').setValue('第一周')
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('h2').text()).toBe('文件规则')
  expect(admin.state.draft.extensions).toEqual(['py'])
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('h2').text()).toBe('提交字段与命名')
  const mandatory = wrapper.findAll('.linked-field-section input[type=checkbox]')
  expect(mandatory).toHaveLength(2)
  for (const checkbox of mandatory) {
    expect(checkbox.element.checked).toBe(true)
    expect(checkbox.element.disabled).toBe(true)
  }
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('0001张三.py')
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(finals()).toHaveLength(1)
  expect(JSON.parse(finals()[0][1].body)).toMatchObject({
    course_table_id: 'first-table', submission_fields: ['学号', '姓名'], naming_tokens: ['学号', '姓名'],
  })
  expect(router.currentRoute.value.path).toBe('/admin/projects/project-real/share')
  expect(admin.state.projects[0].name).toBe('首用第一周作业')
  const share = await render(ProjectShare, router.currentRoute.value.path)
  expect(share.wrapper.get('h1').text()).toBe('分享项目')
})

it('恢复缺少学号姓名的旧草稿时补齐必填字段，保留原已选字段和命名 Token', async () => {
  current = { id: 'draft-real', payload: { ...validDraft(), fields: ['学院'], tokens: ['学院'] }, updated_at: '2026-09-14T01:00:00Z' }
  await admin.connect('review-credential')
  const { wrapper } = await render(Wizard)
  expect(wrapper.text()).toContain('已恢复草稿')
  const mandatory = wrapper.findAll('.linked-field-section input[type=checkbox]').filter(input => input.element.disabled)
  expect(mandatory).toHaveLength(2)
  for (const checkbox of mandatory) expect(checkbox.element.checked).toBe(true)
  expect(admin.state.draft.fields).toEqual(expect.arrayContaining(['学号', '姓名', '学院']))
  expect(admin.state.draft.fields).toHaveLength(3)
  expect(admin.state.draft.tokens).toEqual(['学院'])
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('计算机学院.py')
})

it('导入失败不伪造课程、不显示选择成功，允许再次选择同一文件', async () => {
  admin.state.draft = { ...validDraft(), step: 2 }
  fetchMock.mockResolvedValue(response({ error: { message: 'Excel 缺少姓名列' } }, 422))
  const { wrapper } = await render(Wizard), input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['bad'], '错误.xlsx')] })
  await input.trigger('change'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('缺少姓名列')
  expect(admin.state.courses).toHaveLength(1); expect(wrapper.findAll('.ui-notice').map(item=>item.text()).join('')).not.toContain('错误.xlsx')
  expect(input.element.value).toBe('')
  await wrapper.findAll('button').find(button=>button.text()==='取消').trigger('click')
  expect(wrapper.find('.excel-import-preview').exists()).toBe(false)
  await input.trigger('change'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('缺少姓名列')
})

it('Excel 的 id 额外列保留真实值，课程表和快照不会被内部学生标识覆盖', () => {
  const withId = { ...copy(table), fields: [...table.fields, { name: 'id', key: 'id' }], students: [{ ...table.students[0], extra_fields: { id: '课内编号 42' } }] }
  const imported = admin.tableFromServer(withId)
  expect(imported.students[0].id).toBe('课内编号 42')
  const snapshot = admin.projectFromServer({ ...project, schema_snapshot: withId.fields, roster_snapshot: withId.students })
  expect(snapshot.rosterSnapshot[0].id).toBe('课内编号 42')
  expect(admin.namingPreview(['id'], 'py', snapshot.rosterSnapshot[0], {}, [], snapshot)).toBe('课内编号 42.py')
})

it('自动保存等待当前请求并写入最新编辑，旧响应不会覆盖新内容', async () => {
  const gate = deferred(); let first = true
  fetchMock.mockImplementation((url, options) => {
    if (options.method === 'PUT' && first) { first = false; return gate.promise }
    return server(url, options)
  })
  const draft = validDraft(); admin.saveDraft(draft)
  const saving = admin.flushDraft(); await flushPromises()
  admin.saveDraft({ ...draft, note: '最后一次编辑' })
  expect(writes()).toHaveLength(1)
  gate.resolve(response({ updated_at: '2026-09-14T01:00:00Z' })); await saving
  expect(writes()).toHaveLength(2)
  expect(JSON.parse(writes()[1][1].body).payload.note).toBe('最后一次编辑')
  expect(admin.state.draft.note).toBe('最后一次编辑'); expect(admin.draftStatus.dirty).toBe(false)
  expect(admin.state.courses[0].columns).toEqual(['第一周'])
})

it('自动保存失败保留内容和错误；重试保存后才清除未保存状态', async () => {
  fetchMock.mockImplementation((url, options) => options.method === 'PUT' ? Promise.reject(new TypeError('offline')) : server(url, options))
  admin.saveDraft({ ...validDraft(), note: '待保存备注' })
  await expect(admin.flushDraft()).rejects.toThrow('无法连接')
  expect(admin.draftStatus.error).toContain('草稿尚未保存'); expect(admin.draftStatus.dirty).toBe(true)
  expect(admin.state.draft.note).toBe('待保存备注')
  fetchMock.mockImplementation(server); await admin.flushDraft()
  expect(admin.draftStatus.error).toBe(''); expect(admin.draftStatus.dirty).toBe(false)
})

it('新建和恢复草稿均携带服务端版本，每次保存沿用最新回包版本', async () => {
  admin.saveDraft(validDraft()); await admin.flushDraft()
  expect(JSON.parse(writes()[0][1].body).expected_updated_at).toBe('2026-09-14T01:00:00Z')
  const firstSavedVersion = current.updated_at
  admin.saveDraft({ ...validDraft(), note: '第二次保存' }); await admin.flushDraft()
  expect(JSON.parse(writes()[1][1].body).expected_updated_at).toBe(firstSavedVersion)
  const resumedVersion = current.updated_at
  await admin.connect('review-credential')
  admin.saveDraft({ ...admin.state.draft, note: '恢复后编辑' }); await admin.flushDraft()
  expect(JSON.parse(writes()[2][1].body).expected_updated_at).toBe(resumedVersion)
})

it('其他窗口更新草稿时保留本地编辑和冲突，不自动覆盖服务端版本', async () => {
  admin.saveDraft(validDraft()); await admin.flushDraft()
  const localVersion = current.updated_at
  current = { ...current, payload: { ...current.payload, note: '其他窗口已保存' }, updated_at: '2026-09-14T02:00:00Z' }
  admin.saveDraft({ ...validDraft(), note: '本窗口待保存' })
  await expect(admin.flushDraft()).rejects.toThrow('草稿已在其他窗口更新')
  expect(admin.state.draft.note).toBe('本窗口待保存')
  expect(admin.draftStatus.dirty).toBe(true); expect(admin.draftStatus.error).toContain('其他窗口')
  expect(current.payload.note).toBe('其他窗口已保存')
  await expect(admin.flushDraft()).rejects.toThrow('草稿已在其他窗口更新')
  expect(JSON.parse(writes().at(-1)[1].body).expected_updated_at).toBe(localVersion)
  expect(current.payload.note).toBe('其他窗口已保存')
})

it('草稿已落库但响应丢失时对账原保存快照，再以新版本保存期间的编辑', async () => {
  const gate = deferred(); let lost = true
  fetchMock.mockImplementation((url, options) => {
    if (options.method === 'PUT' && lost) {
      lost = false; server(url, options)
      return gate.promise.then(() => { throw new TypeError('lost saved response') })
    }
    return server(url, options)
  })
  admin.saveDraft({ ...validDraft(), note: '已到服务端' })
  const saving = admin.flushDraft(); await flushPromises()
  const committedVersion = current.updated_at
  admin.saveDraft({ ...validDraft(), note: '等待期间继续编辑' })
  gate.resolve(); await saving
  expect(writes()).toHaveLength(2)
  expect(JSON.parse(writes()[1][1].body).expected_updated_at).toBe(committedVersion)
  expect(current.payload.note).toBe('等待期间继续编辑')
  expect(admin.state.draft.note).toBe('等待期间继续编辑')
  expect(admin.draftStatus.error).toBe(''); expect(admin.draftStatus.dirty).toBe(false)
})

it('落库后暂时断网，对账也失败时保留编辑，恢复网络重试可继续保存', async () => {
  let offline = true
  fetchMock.mockImplementation((url, options) => {
    if (options.method === 'PUT' && offline) { server(url, options); return Promise.reject(new TypeError('offline after commit')) }
    if (url === '/api/admin/projects/drafts/draft-real' && !options.method && offline) return Promise.reject(new TypeError('offline'))
    return server(url, options)
  })
  admin.saveDraft({ ...validDraft(), note: '已落库' })
  await expect(admin.flushDraft()).rejects.toThrow('无法连接')
  const committedVersion = current.updated_at
  admin.saveDraft({ ...validDraft(), note: '断网期间编辑' })
  offline = false; await admin.flushDraft()
  expect(JSON.parse(writes()[1][1].body).expected_updated_at).toBe(committedVersion)
  expect(current.payload.note).toBe('断网期间编辑')
  expect(admin.draftStatus.dirty).toBe(false)
})

it('最终创建必须先完成草稿保存，保存失败不发创建请求', async () => {
  fetchMock.mockImplementation((url, options) => options.method === 'PUT' ? Promise.reject(new TypeError('offline')) : server(url, options))
  await expect(admin.createProject(validDraft())).rejects.toThrow('无法连接')
  expect(finals()).toHaveLength(0); expect(admin.state.projects).toHaveLength(0)
  expect(admin.state.courses[0].columns).toEqual(['第一周'])
})

it('最终创建保存所有配置，仅确认服务端成功后追加项目和本次作业列', async () => {
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/admin/projects' && options.method === 'POST' ? gate.promise : server(url, options))
  const draft = { ...validDraft(), note: '保留备注', extensions: ['py', 'pdf'], fields: ['学号', '姓名', '学院'], customFields: [{ id: 'date', name: '日期' }], tokens: ['学院', '_', '日期'], allowResubmit: false }
  const creating = admin.createProject(draft); await flushPromises()
  expect(admin.state.projects).toEqual([]); expect(admin.state.courses[0].columns).toEqual(['第一周'])
  const payload = JSON.parse(finals()[0][1].body)
  expect(payload).toMatchObject({ draft_id: 'draft-real', note: '保留备注', allowed_extensions: ['py', 'pdf'], submission_fields: ['学号', '姓名', '学院'], custom_fields: [{ id: 'date', name: '日期' }], naming_tokens: ['学院', '_', '日期'], allow_resubmit: false, export_path: '下载文件夹' })
  expect(payload.deadline).toBe(new Date(draft.deadline).toISOString())
  gate.resolve(response({ ...project, ...payload })); await creating
  expect(admin.state.courses[0].columns).toEqual(['第一周', '第二周'])
  expect(admin.state.draft).toBeNull(); expect(admin.sharePath(admin.state.projects[0])).toBe('/s/public-random-token')
})

it('最终响应丢失后原请求幂等确认，不再 PUT 已消费草稿，不重复添加项目', async () => {
  let lost = true
  fetchMock.mockImplementation((url, options) => {
    if (url === '/api/admin/projects' && options.method === 'POST' && lost) { lost = false; return Promise.reject(new TypeError('lost response')) }
    return server(url, options)
  })
  const draft = validDraft()
  await expect(admin.createProject(draft)).rejects.toThrow('无法连接')
  const putsBeforeRetry = writes().length
  expect(admin.creationStatus.pending).toBe(true); expect(admin.state.projects).toHaveLength(0)
  draft.tokens.reverse(); draft.extensions.push('pdf'); draft.fields.push('学院'); draft.customFields.push({ id: 'late', name: '日期' })
  await admin.createProject(draft)
  expect(writes()).toHaveLength(putsBeforeRetry)
  expect(finals()).toHaveLength(2); expect(finals()[0][1].body).toBe(finals()[1][1].body)
  expect(admin.state.projects).toHaveLength(1); expect(admin.creationStatus.pending).toBe(false)
})

it('最终结果待确认时全部编辑内容 inert，组成区不能交互且重试按钮仍可用', async () => {
  admin.state.draft = validDraft()
  let lost = true
  fetchMock.mockImplementation((url, options) => {
    if (url === '/api/admin/projects' && options.method === 'POST' && lost) { lost = false; return Promise.reject(new TypeError('lost response')) }
    return server(url, options)
  })
  const { wrapper, router } = await render(Wizard)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('fieldset').attributes('inert')).toBeDefined()
  expect(wrapper.get('.composition-zone').element.closest('[inert]')).toBe(wrapper.get('fieldset').element)
  const retry = wrapper.get('button[type=submit]')
  expect(retry.text()).toBe('重试确认'); expect(retry.attributes('disabled')).toBeUndefined()
  expect(retry.element.closest('[inert]')).toBeNull()
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(router.currentRoute.value.path).toBe('/admin/projects/project-real/share')
  expect(finals()[0][1].body).toBe(finals()[1][1].body)
})

it('重复点击创建时禁用按钮，服务端重复列错误后保留草稿并允许重试', async () => {
  const gate = deferred()
  admin.state.draft = validDraft()
  fetchMock.mockImplementation((url, options) => url === '/api/admin/projects' && options.method === 'POST' ? gate.promise : server(url, options))
  const { wrapper, router } = await render(Wizard)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('button[type=submit]').attributes('disabled')).toBeDefined()
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(finals()).toHaveLength(1)
  gate.resolve(response({ error: { message: '同名作业列已存在' } }, 409)); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('同名作业列')
  expect(router.currentRoute.value.path).toBe('/admin/projects/new')
  expect(wrapper.get('button[type=submit]').attributes('disabled')).toBeUndefined()
  expect(admin.state.projects).toEqual([]); expect(admin.state.draft).not.toBeNull()
})

it('刷新从服务端恢复真实草稿步骤、备注和 schema，无本地演示数据覆盖', async () => {
  current = { id: 'draft-real', payload: { ...validDraft(), step: 5, note: '服务端恢复', fields: ['学号', '姓名', '学院'], tokens: ['学号', '学院'] }, updated_at: '2026-09-14T01:00:00Z' }
  projects = [copy(project)]; await admin.connect('review-credential')
  const { wrapper } = await render(Wizard)
  expect(wrapper.text()).toContain('已恢复草稿'); expect(wrapper.get('h2').text()).toBe('提交字段与命名')
  expect(wrapper.get('.linked-field-section').text()).toContain('学院')
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('00123计算机学院.py')
  expect(admin.state.draft.note).toBe('服务端恢复'); expect(admin.state.projects[0].id).toBe('project-real')
})

it('切换收作业表会移除旧 schema 的隐藏字段和 Token，保留自由字段', async () => {
  const other = { ...copy(table), id: 'table-other', name: '新课程', fields: table.fields.slice(0, 2), assignment_columns: [] }
  admin.state.courses.push(admin.tableFromServer(other))
  admin.state.draft = { ...validDraft(), step: 2, fields: ['学号', '姓名', '学院'], customFields: [{ id: 'date', name: '日期' }], tokens: ['学号', '_', '学院', '日期'] }
  const { wrapper } = await render(Wizard)
  await wrapper.get('input[type=radio][value=table-other]').setValue(true)
  await admin.flushDraft()
  expect(admin.state.draft.fields).toEqual(['学号', '姓名'])
  expect(admin.state.draft.tokens).toEqual(['学号', '_', '日期'])
  expect(admin.state.draft.customFields).toEqual([{ id: 'date', name: '日期' }])
  for (let step = 2; step <= 4; step++) await wrapper.get('form').trigger('submit')
  await wrapper.get('form').trigger('submit'); await flushPromises()
  const payload = JSON.parse(finals()[0][1].body)
  expect(payload.course_table_id).toBe('table-other')
  expect(payload.submission_fields).toEqual(['学号', '姓名'])
  expect(payload.naming_tokens).toEqual(['学号', '_', '日期'])
})

it('项目计数和名单读取创建时快照，当前课程后续变化不改项目名单', async () => {
  projects = [copy(project)]; await admin.connect('review-credential')
  admin.state.courses[0].students.push({ no: '99999', name: '后来学生' })
  admin.state.courses[0].fields = [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }]
  const { wrapper } = await render(ProjectDetail, '/admin/projects/project-real')
  expect(wrapper.get('.detail-overview').text()).toContain('/ 1')
  expect(wrapper.text()).toContain('张同学'); expect(wrapper.text()).not.toContain('后来学生')
  expect(admin.linkedFields(admin.state.projects[0]).map(field => field.name)).toContain('学院')
  expect(admin.rosterFor(admin.state.projects[0])[0]).toMatchObject({ no: '00123', 学院: '计算机学院' })
})

it('项目状态只在服务器成功后变化，失败不出现伪关闭状态', async () => {
  projects = [copy(project)]; await admin.connect('review-credential')
  fetchMock.mockResolvedValue(response({ error: { message: '保存状态失败' } }, 500))
  await expect(admin.updateProjectStatus(admin.state.projects[0], 'closed')).rejects.toThrow('保存状态失败')
  expect(admin.state.projects[0].status).toBe('active')
  fetchMock.mockImplementation(server); await admin.updateProjectStatus(admin.state.projects[0], 'closed')
  expect(admin.state.projects[0].status).toBe('closed')
})

it('真实分享链接使用 public_token，学生入口只显示暂未开放', async () => {
  projects = [copy(project)]; await admin.connect('review-credential')
  const { wrapper } = await render(ProjectShare, '/admin/projects/project-real/share')
  expect(wrapper.get('#share-link').element.value).toBe(new URL('/s/public-random-token', location.origin).href)
  expect(wrapper.get('.share-actions a').attributes('href')).toBe(new URL('/s/public-random-token', location.origin).href)
  const student = await render(StudentPortal, '/s/public-random-token')
  expect(student.wrapper.text()).toContain('提交暂未开放')
  expect(student.wrapper.find('form').exists()).toBe(false)
  expect(student.wrapper.text()).not.toMatch(/提交成功|Token|重命名/)
})

it('放弃草稿等待已有写入后删除，删除失败保留可恢复内容', async () => {
  admin.saveDraft(validDraft()); await admin.flushDraft()
  fetchMock.mockResolvedValue(response({ error: { message: '暂时无法删除' } }, 500))
  await expect(admin.discardDraft()).rejects.toThrow('无法删除')
  expect(admin.state.draftId).toBe('draft-real'); expect(admin.state.draft.name).toBe('第二周作业')
  fetchMock.mockImplementation(server); await admin.discardDraft()
  expect(admin.state.draft).toBeNull()
})

