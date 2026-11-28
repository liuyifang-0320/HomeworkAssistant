import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import StudentPortal from './StudentPortal.vue'
import { storageWarning } from './demoStore'

const metadata = {
  id: 'stage05b-project', name: '实验作业', status: 'active', deadline: '2026-12-20T15:59:00Z', note: '',
  allow_resubmit: true, allowed_extensions: ['py', 'png'], submission_fields: ['学号', '姓名', '小组'],
  custom_fields: [{ id: 'group', name: '小组' }], schema_snapshot: [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }],
}
const firstIdentity = { no: '0001', name: '张三', custom: { 小组: '第一组' } }
const receipt = { receipt_token: 'receipt-one', submitted_at: '2026-10-23T10:11:12Z', late: false, version_no: 1 }
const key = 'homework-student-ui-stage05b'
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => structuredClone(data) })
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
const assignment = () => new File(['print(1)'], 'main.py', { type: 'text/plain' })
const button = (wrapper, text) => wrapper.findAll('button').find(item => item.text() === text)
let wrappers, fetchMock

beforeEach(() => {
  wrappers = []; localStorage.clear(); storageWarning.value = ''
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  fetchMock = vi.fn(async (url, options = {}) => options.method === 'POST'
    ? response(receipt, 201)
    : response(url.includes('/receipts/') ? { ...receipt, active_version: true } : metadata))
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => {
  wrappers.forEach(wrapper => wrapper.unmount())
  vi.restoreAllMocks(); vi.unstubAllGlobals()
})
async function render(path = '/s/stage05b') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/s/:token', component: StudentPortal }] })
  await router.push(path); await router.isReady()
  const wrapper = mount(StudentPortal, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}
async function fill(wrapper, identity = firstIdentity, file = assignment()) {
  await wrapper.get('#student-no').setValue(identity.no)
  await wrapper.get('#student-name').setValue(identity.name)
  await wrapper.get('#student-custom-group').setValue(identity.custom.小组)
  if (file) await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [file] } })
}
async function submit(wrapper) { await wrapper.get('form').trigger('submit'); await flushPromises() }
const posts = () => fetchMock.mock.calls.filter(([, options]) => options.method === 'POST')

it('当前身份贯穿表单、成功和再次提交，同一学生再次提交保留字段并重新选择文件', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  expect(wrapper.get('[aria-label="当前学生"]').text()).toContain('张三')
  expect(wrapper.get('[aria-label="当前学生"]').text()).toContain('0001')
  await submit(wrapper)
  expect(wrapper.get('.success-card [aria-label="当前学生"]').text()).toContain('张三')
  expect(wrapper.get('.success-card [aria-label="当前学生"]').text()).toContain('0001')
  await button(wrapper, '再次提交').trigger('click')
  expect(wrapper.get('#student-no').element.value).toBe('0001')
  expect(wrapper.get('#student-name').element.value).toBe('张三')
  expect(wrapper.get('#student-custom-group').element.value).toBe('第一组')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBeUndefined()
  await submit(wrapper); expect(posts()).toHaveLength(1)
  expect(wrapper.get('[role=alert]').text()).toContain('选择作业文件')
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [assignment()] } })
  await submit(wrapper)
  expect(posts()[1][1].body.get('request_id')).not.toBe(posts()[0][1].body.get('request_id'))
  expect(posts()[1][1].body.get('fields')).toBe(posts()[0][1].body.get('fields'))
})

it('换人清空全部填写、原生文件输入和恢复状态，相同文件可被另一人重新选择', async () => {
  localStorage.setItem(key, JSON.stringify({ identity: firstIdentity, submitted: false }))
  const { wrapper } = await render(), sameFile = assignment()
  expect(wrapper.text()).toContain('你的填写内容已恢复')
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'value', { configurable: true, writable: true, value: 'C:\\fakepath\\main.py' })
  Object.defineProperty(input.element, 'files', { configurable: true, value: [sameFile] })
  await input.trigger('change')
  await wrapper.get('.upload-zone').trigger('dragover')
  expect(wrapper.get('.upload-zone').classes()).toContain('dragging')
  await button(wrapper, '换一位同学').trigger('click')
  expect(input.element.value).toBe('')
  expect(wrapper.get('#student-no').element.value).toBe('')
  expect(wrapper.get('#student-name').element.value).toBe('')
  expect(wrapper.get('#student-custom-group').element.value).toBe('')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(wrapper.get('.upload-zone').classes()).not.toContain('dragging')
  expect(wrapper.text()).not.toContain('你的填写内容已恢复')
  expect(wrapper.find('[role=alert]').exists()).toBe(false)
  expect(JSON.parse(localStorage.getItem(key))).toEqual({ identity: { no: '', name: '', custom: {} }, submitted: false })
  await fill(wrapper, { no: '0002', name: '李四', custom: { 小组: '第二组' } }, null)
  await input.trigger('change')
  expect(wrapper.get('.selected-file').text()).toBe('main.py')
  await submit(wrapper)
  expect(JSON.parse(posts()[0][1].body.get('fields'))).toEqual({ 学号: '0002', 姓名: '李四', 小组: '第二组' })
})

it.each(['no', 'name'])('手动更改%s会清理上一身份的文件，不能携带原文件提交', async field => {
  const { wrapper } = await render(); await fill(wrapper)
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'value', { configurable: true, writable: true, value: 'C:\\fakepath\\main.py' })
  await wrapper.get(`#student-${field}`).setValue(field === 'no' ? '0002' : '李四')
  expect(input.element.value).toBe('')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(wrapper.text()).toContain('身份已更改，请重新选择文件')
  await submit(wrapper); expect(posts()).toHaveLength(0)
  expect(wrapper.get('[role=alert]').text()).toContain('选择作业文件')
})

it('成功后换人丢弃上一回执与自由字段，新学生使用新请求且不覆盖显示的身份', async () => {
  const { wrapper } = await render(); await fill(wrapper); await submit(wrapper)
  const firstRequestId = posts()[0][1].body.get('request_id')
  await button(wrapper, '换一位同学').trigger('click')
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(wrapper.get('#student-custom-group').element.value).toBe('')
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBeUndefined()
  await fill(wrapper, { no: '0002', name: '李四', custom: { 小组: '第二组' } })
  fetchMock.mockResolvedValueOnce(response({ ...receipt, receipt_token: 'receipt-two' }, 201))
  await submit(wrapper)
  expect(posts()[1][1].body.get('request_id')).not.toBe(firstRequestId)
  expect(wrapper.get('[aria-label="当前学生"]').text()).toContain('李四')
  expect(wrapper.get('[aria-label="当前学生"]').text()).not.toContain('张三')
  expect(JSON.parse(localStorage.getItem(key))).toMatchObject({ identity: { no: '0002', name: '李四', custom: { 小组: '第二组' } }, receiptToken: 'receipt-two' })
})

it('正在提交或结果未知时禁止换人，确认重试沿用原请求与原身份', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await wrapper.get('form').trigger('submit')
  expect(button(wrapper, '换一位同学').element.disabled).toBe(true)
  await button(wrapper, '换一位同学').trigger('click')
  expect(wrapper.get('#student-no').element.value).toBe('0001')
  gate.reject(new TypeError('offline')); await flushPromises()
  expect(button(wrapper, '换一位同学').element.disabled).toBe(true)
  expect(wrapper.text()).toContain('请先重试确认本次提交结果，再换人')
  await button(wrapper, '换一位同学').trigger('click')
  expect(wrapper.get('.selected-file').text()).toBe('main.py')
  await submit(wrapper)
  expect(posts()[1][1].body.get('request_id')).toBe(posts()[0][1].body.get('request_id'))
  expect(posts()[1][1].body.get('fields')).toBe(posts()[0][1].body.get('fields'))
  expect(button(wrapper, '换一位同学').element.disabled).toBe(false)
})

it('回执未确认时禁止换人，确认成功后才允许清理上一学生', async () => {
  localStorage.setItem(key, JSON.stringify({ identity: firstIdentity, submitted: true, receiptToken: receipt.receipt_token }))
  fetchMock.mockImplementation(url => url.includes('/receipts/') ? Promise.reject(new TypeError('offline')) : Promise.resolve(response(metadata)))
  const { wrapper } = await render()
  expect(wrapper.get('h1').text()).toBe('正在确认提交结果')
  expect(wrapper.get('[aria-label="当前学生"]').text()).toContain('张三')
  expect(button(wrapper, '换一位同学').element.disabled).toBe(true)
  await button(wrapper, '换一位同学').trigger('click')
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBe(receipt.receipt_token)
  fetchMock.mockResolvedValueOnce(response({ ...receipt, active_version: true }))
  await button(wrapper, '重试确认').trigger('click'); await flushPromises()
  await button(wrapper, '换一位同学').trigger('click')
  expect(wrapper.get('#student-no').element.value).toBe('')
  expect(posts()).toHaveLength(0)
})

it('不允许重交的项目成功后仍可换人，服务端重复提交规则继续生效', async () => {
  fetchMock.mockResolvedValueOnce(response({ ...metadata, allow_resubmit: false }))
  const { wrapper } = await render(); await fill(wrapper); await submit(wrapper)
  expect(button(wrapper, '再次提交')).toBeUndefined()
  expect(wrapper.text()).toContain('本次作业不接受再次提交')
  await button(wrapper, '换一位同学').trigger('click')
  await fill(wrapper)
  fetchMock.mockResolvedValueOnce(response({ error: { message: '你已提交过本次作业' } }, 409))
  await submit(wrapper)
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(wrapper.get('[role=alert]').text()).toBe('你已提交过本次作业')
  expect(wrapper.get('#student-no').element.value).toBe('0001')
  expect(button(wrapper, '换一位同学').element.disabled).toBe(false)
})

it('关闭项目可展示已确认回执并换人，但不重新开放提交', async () => {
  localStorage.setItem(key, JSON.stringify({ identity: firstIdentity, submitted: true, receiptToken: receipt.receipt_token }))
  fetchMock.mockImplementation(url => Promise.resolve(response(url.includes('/receipts/') ? { ...receipt, active_version: true } : { ...metadata, status: 'closed' })))
  const { wrapper } = await render()
  expect(wrapper.get('h1').text()).toBe('提交成功')
  expect(button(wrapper, '再次提交')).toBeUndefined()
  await button(wrapper, '换一位同学').trigger('click')
  expect(wrapper.get('h1').text()).toBe('本次作业已结束')
  expect(wrapper.find('form').exists()).toBe(false)
  expect(posts()).toHaveLength(0)
})

it('换人后刷新不恢复旧身份、自由字段、回执或文件，也不会自动提交', async () => {
  const first = await render(); await fill(first.wrapper); await submit(first.wrapper)
  await button(first.wrapper, '换一位同学').trigger('click')
  first.wrapper.unmount(); wrappers = wrappers.filter(item => item !== first.wrapper)
  fetchMock.mockClear()
  const { wrapper } = await render()
  expect(wrapper.get('#student-no').element.value).toBe('')
  expect(wrapper.get('#student-name').element.value).toBe('')
  expect(wrapper.get('#student-custom-group').element.value).toBe('')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(wrapper.text()).not.toContain('你的填写内容已恢复')
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(posts()).toHaveLength(0)
})

it.each(['换人', '改身份', '选择新文件', '切项目'])('剪贴板文件读取晚到时不会污染%s后的页面', async action => {
  const blobGate = deferred(), getType = vi.fn(() => blobGate.promise)
  vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }))
  vi.stubGlobal('isSecureContext', true); vi.stubGlobal('ClipboardItem', class {})
  vi.stubGlobal('navigator', { clipboard: { read: vi.fn().mockResolvedValue([{ types: ['image/png'], getType }]) } })
  const { wrapper, router } = await render(); await fill(wrapper, firstIdentity, null)
  await button(wrapper, '粘贴文件').trigger('click'); await flushPromises()
  expect(getType).toHaveBeenCalledOnce()
  if (action === '换人') await button(wrapper, '换一位同学').trigger('click')
  if (action === '改身份') await wrapper.get('#student-name').setValue('李四')
  if (action === '选择新文件') await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [assignment()] } })
  if (action === '切项目') { await router.push('/s/another-project'); await flushPromises() }
  blobGate.resolve(new Blob(['png'], { type: 'image/png' })); await flushPromises()
  if (action === '选择新文件') expect(wrapper.get('.selected-file').text()).toBe('main.py')
  else expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(wrapper.find('[role=alert]').exists()).toBe(false)
  expect(posts()).toHaveLength(0)
})

it('新项目恢复自己的草稿，旧项目字段与文件不会混入', async () => {
  localStorage.setItem('homework-student-ui-another-project', JSON.stringify({ identity: { no: '0002', name: '李四', custom: { 小组: '第二组' } }, submitted: false }))
  const { wrapper, router } = await render(); await fill(wrapper)
  await router.push('/s/another-project'); await flushPromises()
  expect(wrapper.get('#student-no').element.value).toBe('0002')
  expect(wrapper.get('#student-name').element.value).toBe('李四')
  expect(wrapper.get('#student-custom-group').element.value).toBe('第二组')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(JSON.parse(localStorage.getItem(key)).identity).toEqual(firstIdentity)
  expect(posts()).toHaveLength(0)
})
