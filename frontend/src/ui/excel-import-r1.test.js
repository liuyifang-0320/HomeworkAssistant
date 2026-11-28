import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import ExcelImportPreview from './ExcelImportPreview.vue'
import CourseTables from './CourseTables.vue'
import Wizard from './Wizard.vue'
import StudentPortal from './StudentPortal.vue'
import * as admin from './store'
import { setCredential } from './adminApi'

const copy = value => JSON.parse(JSON.stringify(value))
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => copy(data) })
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r }); return { promise, resolve } }
const sourceFile = () => new File(['isolated synthetic workbook'], '兼容性测试.xlsx')
const preview = {
  source_sha256: 'synthetic-sha', sheets: [{ name: '名单', header_candidates: [{ row: 2, student_no_column: 1, name_column: 2 }] }],
  selection: { sheet: '名单', header_row: 2, student_no_column: 1, name_column: 2, columns: [{ column: 1, kind: 'identity' }, { column: 2, kind: 'identity' }, { column: 3, kind: 'linked_field' }, { column: 4, kind: 'legacy_assignment' }] },
  columns: [
    { column: 1, letter: 'A', name: '学号', kind: 'identity', sample_values: ['00001'] },
    { column: 2, letter: 'B', name: '姓名', kind: 'identity', sample_values: ['测试同学'] },
    { column: 3, letter: 'C', name: '班级', kind: 'linked_field', sample_values: ['测试班'] },
    { column: 4, letter: 'D', name: '第一章', kind: 'legacy_assignment', sample_values: ['√', '✓'], mark_count: 29 },
  ], student_count: 33, anomalies: [], warnings: [], can_confirm: true,
}
const table = {
  id: 'isolated-course', name: '兼容性测试', source_filename: '兼容性测试.xlsx', assignment_columns: [], legacy_assignment_columns: ['第一章'],
  fields: [{ name: '学号', key: 'no', kind: 'identity' }, { name: '姓名', key: 'name', kind: 'identity' }, { name: '班级', key: '班级', kind: 'linked_field' }],
  students: [{ student_no: '00001', name: '测试同学', extra_fields: { 班级: '测试班' } }],
}
let fetchMock, wrappers = []
const calls = suffix => fetchMock.mock.calls.filter(([url]) => url.endsWith(suffix))
const button = (wrapper, text) => wrapper.findAll('button').find(item => item.text() === text)
beforeEach(() => {
  vi.useFakeTimers(); localStorage.clear(); sessionStorage.clear(); setCredential('test-credential')
  Object.assign(admin.state, { courses: [], projects: [], draft: null, draftId: null })
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  fetchMock = vi.fn(async (url, options = {}) => {
    if (url.endsWith('/import/preview')) {
      const selection = options.body.get('selection') ? JSON.parse(options.body.get('selection')) : preview.selection
      const value = { ...copy(preview), selection: { ...copy(preview.selection), ...selection } }
      if (selection.columns?.length) value.columns = value.columns.map(column => ({ ...column, kind: selection.columns.find(item => item.column === column.column)?.kind || column.kind }))
      return response(value)
    }
    if (url.endsWith('/import/confirm')) return response(table, 201)
    return response({ error: { message: '未配置请求' } }, 404)
  })
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(async () => {
  for (const wrapper of wrappers) wrapper.unmount()
  wrappers = []
  try { await admin.discardDraft() } catch {}
  vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals()
})
async function render(component = ExcelImportPreview, props = { file: sourceFile() }) {
  const wrapper = mount(component, { props }); wrappers.push(wrapper); await flushPromises(); return wrapper
}
async function chooseFile(wrapper, file = sourceFile()) {
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change'); await flushPromises()
}

it('预览以 multipart 发送原 File，展示表头、33 人、字段分类和历史标记，确认前不保存', async () => {
  const file = sourceFile(), wrapper = await render(ExcelImportPreview, { file })
  expect(calls('/import/preview')).toHaveLength(1)
  expect(calls('/import/preview')[0][1].body.get('file')).toBe(file)
  expect(calls('/import/preview')[0][1].body.get('name')).toBe('兼容性测试')
  expect(wrapper.get('#import-header').element.value).toBe('2')
  expect(wrapper.text()).toContain('33 名有效学生')
  expect(wrapper.text()).toContain('29 个历史标记')
  expect(wrapper.get('[aria-label="C列用途"]').element.value).toBe('linked_field')
  expect(wrapper.get('[aria-label="D列用途"]').element.value).toBe('legacy_assignment')
  expect(admin.state.courses).toEqual([]); expect(calls('/import/confirm')).toHaveLength(0)
})

it('多个 sheet/header 候选提示核对，手动 sheet/header/身份列映射发送准确 selection', async () => {
  fetchMock.mockResolvedValueOnce(response({ ...preview, sheets: [preview.sheets[0], { name: '第二班', header_candidates: [{ row: 3, student_no_column: 1, name_column: 2 }, { row: 4, student_no_column: 1, name_column: 2 }] }] }))
  const wrapper = await render()
  expect(wrapper.text()).toContain('多个识别候选')
  await wrapper.get('#import-sheet').setValue('第二班'); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection'))).toMatchObject({ sheet: '第二班', header_row: 3, student_no_column: 1, name_column: 2, columns: [] })
  await wrapper.get('#import-header').setValue(6); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection')).header_row).toBe(6)
  await wrapper.get('#import-student-no').setValue('3'); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection'))).toMatchObject({ student_no_column: 3 })
  await wrapper.get('#import-student-name').setValue('1'); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection'))).toMatchObject({ student_no_column: 3, name_column: 1 })
})

it('管理员可明确更改 linked/history 分类，确认发送同一列映射且保存真实 schema', async () => {
  const wrapper = await render()
  await wrapper.get('[aria-label="C列用途"]').setValue('legacy_assignment'); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection')).columns).toContainEqual({ column: 3, kind: 'legacy_assignment' })
  await button(wrapper, '确认导入').trigger('click'); await flushPromises()
  const body = calls('/import/confirm')[0][1].body
  expect(JSON.parse(body.get('selection')).columns).toContainEqual({ column: 3, kind: 'legacy_assignment' })
  expect(body.get('request_id')).toMatch(/^[0-9a-f]{32}$/)
  expect(wrapper.emitted('confirmed')[0][0].id).toBe('isolated-course')
  expect(admin.state.courses).toHaveLength(1)
})

it('异常行明确展示，身份歧义或精度风险时不允许确认', async () => {
  fetchMock.mockResolvedValueOnce(response({ ...preview, can_confirm: false, anomalies: [{ row: 8, code: 'precision', message: '学号存在精度风险' }, { row: 9, code: 'duplicate', message: '学号重复' }] }))
  const wrapper = await render()
  expect(wrapper.text()).toContain('第 8 行：学号存在精度风险')
  expect(wrapper.text()).toContain('第 9 行：学号重复')
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeDefined()
  expect(calls('/import/confirm')).toHaveLength(0)
})

it('高级 Excel 特性提示须明确勾选，确认请求保留 acknowledge_warnings', async () => {
  fetchMock.mockResolvedValueOnce(response({ ...preview, warnings: [{ code: 'charts', message: '该文件含图表，保存后可能无法保留全部特性' }] }))
  const wrapper = await render()
  expect(wrapper.text()).toContain('该文件含图表')
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeDefined()
  await wrapper.get('.import-warnings input').setValue(true); await flushPromises()
  expect(calls('/import/preview')).toHaveLength(1)
  await button(wrapper, '确认导入').trigger('click'); await flushPromises()
  expect(JSON.parse(calls('/import/confirm')[0][1].body.get('selection')).acknowledge_warnings).toBe(true)
})

it('更改映射后必须重新确认特性提示，勾选不能绕过结构异常', async () => {
  const warning = { code: 'charts', message: '该文件含图表' }
  fetchMock.mockResolvedValueOnce(response({ ...preview, warnings: [warning] }))
  const wrapper = await render()
  await wrapper.get('.import-warnings input').setValue(true)
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeUndefined()
  fetchMock.mockResolvedValueOnce(response({ ...preview, warnings: [warning], can_confirm: false, anomalies: [{ row: 2, message: '身份列重复' }] }))
  await wrapper.get('#import-student-name').setValue('1'); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection')).acknowledge_warnings).toBe(false)
  expect(wrapper.get('.import-warnings input').element.checked).toBe(false)
  await wrapper.get('.import-warnings input').setValue(true)
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeDefined()
})

it('超出自动候选范围可手动指定表头行，不因物理行号大误阻止有效名单', async () => {
  const wrapper = await render()
  expect(wrapper.get('#import-header').attributes('max')).toBe('1048576')
  await wrapper.get('#import-header').setValue(6000); await flushPromises()
  const selection = JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection'))
  expect(selection).toMatchObject({ header_row: 6000, student_no_column: 1, name_column: 2, columns: [] })
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeUndefined()
})

it('取消正在识别的预览不创建课程，迟到响应不会重新打开预览', async () => {
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  const wrapper = await render(CourseTables, {})
  await chooseFile(wrapper)
  expect(wrapper.text()).toContain('正在识别')
  await button(wrapper, '取消').trigger('click')
  gate.resolve(response(preview)); await flushPromises()
  expect(wrapper.find('.excel-import-preview').exists()).toBe(false)
  expect(admin.state.courses).toEqual([]); expect(calls('/import/confirm')).toHaveLength(0)
  expect(wrapper.get('input[type=file]').element.value).toBe('')
})

it('多个候选禁止初次直接确认，明确选用当前 sheet/header 后才允许导入', async () => {
  fetchMock.mockResolvedValueOnce(response({ ...preview, can_confirm: false, warnings: [{ code: 'selection_required', message: '检测到多个候选，请选择工作表和表头行后重新识别。' }] }))
  const wrapper = await render()
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeDefined()
  expect(wrapper.find('.import-warnings input').exists()).toBe(false)
  await button(wrapper, '使用当前工作表与表头').trigger('click'); await flushPromises()
  expect(JSON.parse(calls('/import/preview').at(-1)[1].body.get('selection'))).toMatchObject({ sheet: '名单', header_row: 2 })
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeUndefined()
})

it('确认响应丢失时锁定编辑和取消，使用相同 request_id/selection 重试，不伪造成功', async () => {
  let lost = true
  fetchMock.mockImplementation(async (url) => {
    if (url.endsWith('/preview')) return response(preview)
    if (lost) { lost = false; throw new TypeError('lost response') }
    return response(table)
  })
  const wrapper = await render()
  await button(wrapper, '确认导入').trigger('click'); await flushPromises()
  expect(admin.state.courses).toEqual([]); expect(wrapper.emitted('confirmed')).toBeUndefined()
  expect(wrapper.get('fieldset').attributes('disabled')).toBeDefined()
  expect(button(wrapper, '取消').attributes('disabled')).toBeDefined()
  const first = calls('/import/confirm')[0][1].body
  await button(wrapper, '重试确认').trigger('click'); await flushPromises()
  const second = calls('/import/confirm')[1][1].body
  expect(second.get('request_id')).toBe(first.get('request_id'))
  expect(second.get('selection')).toBe(first.get('selection'))
  expect(admin.state.courses).toHaveLength(1)
})

it('连续点击确认只发送一次，确认失败保留预览、允许更正重试', async () => {
  const gate = deferred()
  const wrapper = await render()
  fetchMock.mockReturnValueOnce(gate.promise)
  await button(wrapper, '确认导入').trigger('click')
  await button(wrapper, '正在导入…').trigger('click')
  expect(calls('/import/confirm')).toHaveLength(1)
  gate.resolve(response({ error: { message: '保存失败，请重试' } }, 422)); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('保存失败')
  expect(admin.state.courses).toEqual([])
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeUndefined()
  expect(button(wrapper, '取消').attributes('disabled')).toBeUndefined()
})

it('重识别失败后旧预览不可确认，选择更正并成功识别后恢复', async () => {
  const wrapper = await render()
  fetchMock.mockResolvedValueOnce(response({ error: { message: '该表头不完整' } }, 422))
  await wrapper.get('#import-header').setValue(3); await flushPromises()
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeDefined()
  expect(wrapper.get('[role=alert]').text()).toContain('该表头不完整')
  await wrapper.get('#import-header').setValue(2); await flushPromises()
  expect(button(wrapper, '确认导入').attributes('disabled')).toBeUndefined()
})

it('.xls 仍需预览确认，使用原首表首行规则、允许列用途分类，不调用旧直导', async () => {
  const wrapper = await render(ExcelImportPreview, { file: new File(['old format fixture'], '原名单.xls') })
  expect(wrapper.get('#import-sheet').attributes('disabled')).toBeDefined()
  expect(wrapper.get('#import-header').attributes('disabled')).toBeDefined()
  expect(wrapper.get('#import-student-no').attributes('disabled')).toBeUndefined()
  expect(wrapper.text()).toContain('.xls 使用第一张工作表、第 1 行表头')
  expect(admin.state.courses).toEqual([])
  await button(wrapper, '确认导入').trigger('click'); await flushPromises()
  expect(calls('/import/confirm')[0][1].body.get('name')).toBe('原名单')
  expect(calls('/course-tables/import')).toHaveLength(0)
})

it('重复确认同一服务端表不会在前端生成重复课程', async () => {
  const file = sourceFile()
  await admin.confirmCourseFile(file, preview.selection, 'a'.repeat(32))
  await admin.confirmCourseFile(file, preview.selection, 'a'.repeat(32))
  expect(admin.state.courses).toHaveLength(1)
  expect(admin.state.courses[0].columns).toEqual(['第一章'])
})

it('历史作业列不作为 Linked/Token，且同名新作业列校验被阻止', () => {
  admin.state.courses = [admin.tableFromServer({ ...table, fields: [...table.fields, { name: '第一章', key: '第一章', kind: 'legacy_assignment' }] })]
  const draft = { ...admin.freshDraft(), courseId: table.id, assignment: '第一章', fields: ['学号', '姓名', '第一章'], tokens: ['第一章'] }
  expect(admin.linkedFields(draft).map(field=>field.name)).toEqual(['学号', '姓名', '班级'])
  expect(admin.selectedFields(draft)).not.toContain('第一章')
  expect(admin.validateStep(draft, 3)).toContain('同名作业列')
  expect(admin.validateStep(draft, 5)).toContain('请先选择')
})

it('向导第 2 步预览可取消，保留原课程和草稿、未确认时不允许进入下一步', async () => {
  admin.state.courses = [admin.tableFromServer(table)]
  admin.state.draft = { ...admin.freshDraft(), courseId: table.id, name: '保留草稿', step: 2 }
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/admin/projects/new', component: Wizard }, { path: '/admin', component: CourseTables }] })
  await router.push('/admin/projects/new'); await router.isReady()
  const wrapper = mount(Wizard, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await chooseFile(wrapper)
  expect(button(wrapper, '下一步').attributes('disabled')).toBeDefined()
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('h2').text()).toBe('关联收作业表')
  await button(wrapper, '取消').trigger('click')
  expect(admin.state.draft).toMatchObject({ courseId: table.id, name: '保留草稿', step: 2 })
  expect(admin.state.courses).toHaveLength(1)
  expect(wrapper.text()).not.toContain('首行必须')
  expect(button(wrapper, '下一步').attributes('disabled')).toBeUndefined()
})

it('新快照的 Linked 字段不要求学生重复填，也不发送恢复数据中的 Linked 值', async () => {
  localStorage.setItem('homework-student-ui-new-token', JSON.stringify({ identity: { no: '00001', name: '测试同学', 班级: '学生旧填班', custom: { 日期: '20261003' } } }))
  const metadata = { id: 'isolated-project', name: '测试提交', status: 'active', allowed_extensions: ['py'], submission_fields: ['学号', '姓名', '班级'], schema_snapshot: table.fields,
    custom_fields: [{ id: 'date', name: '日期' }], allow_resubmit: true }
  fetchMock.mockImplementation(async url => url.endsWith('/submissions') ? response({ receipt_token: 'isolated-receipt', submitted_at: '2026-10-03T12:00:00Z', version_no: 1, late: false }, 201) : response(metadata))
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/s/:token', component: StudentPortal }] })
  await router.push('/s/new-token'); await router.isReady()
  const wrapper = mount(StudentPortal, { global: { plugins: [router] } }); wrappers.push(wrapper); await flushPromises()
  expect(wrapper.findAll('.identity-grid input')).toHaveLength(3)
  expect(wrapper.find('[id="student-班级"]').exists()).toBe(false)
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [new File(['print(1)'], 'test.py')] } })
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(JSON.parse(calls('/submissions')[0][1].body.get('fields'))).toEqual({ 学号: '00001', 姓名: '测试同学', 日期: '20261003' })
  expect(wrapper.text()).toContain('提交成功')
})
