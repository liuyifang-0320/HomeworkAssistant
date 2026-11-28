import { publicConfig } from './publicConfig'

vi.mock('./store', async () => {
  const demo = await import('./demoStore')
  return { ...demo, createProject: async draft => demo.createMockProject(draft), flushDraft: async () => {},
    importCourseFile: async file => ({ ...demo.state.courses[0], filename: file.name }),
    downloadWorkbook: async () => {}, refreshProjects: async () => {}, refreshProject: async () => {}, rosterFor: project => demo.courseFor(project)?.students || [],
    sharePath: project => `/s/${project.id}`, connection: {ready:true}, storedCredential: () => '', connect: async () => {},
    creationStatus: { pending:false }, draftStatus: { dirty:false, saving:false, error:'' } }
})
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import Wizard from './Wizard.vue'
import TokenComposer from './TokenComposer.vue'
import ProjectShare from './ProjectShare.vue'
import StudentPortal from './StudentPortal.vue'
import { state, freshDraft, storageWarning } from './store'

const seed = JSON.parse(JSON.stringify(state))
let wrappers = []
beforeEach(() => {
  Object.assign(publicConfig, { status: 'ready', origin: location.origin, error: '' })
  Object.assign(state, JSON.parse(JSON.stringify(seed)))
  localStorage.clear(); storageWarning.value = ''
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
})
afterEach(() => { wrappers.forEach(w => w.unmount()); wrappers = []; vi.restoreAllMocks(); vi.unstubAllGlobals() })
async function render(component, path = '/admin/projects/new') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/admin/projects/new', component: Wizard },
    { path: '/admin/projects/:id/share', component: ProjectShare },
    { path: '/admin/projects/:id', component: { template: '<div>项目详情</div>' } },
    { path: '/admin', component: { template: '<div>项目首页</div>' } },
    { path: '/s/:token', component: StudentPortal },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  return wrapper
}

it('R2 正常保存静默，保存失败仍有错误状态', async () => {
  const wrapper = await render(Wizard)
  await wrapper.get('#project-name').setValue('静默保存')
  expect(wrapper.text()).not.toContain('草稿已保存')
  expect(state.draft.name).toBe('静默保存')
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota') })
  await wrapper.get('#note').setValue('保存失败仍告知')
  expect(storageWarning.value).toContain('无法保存')
})

it('R2 第三步预览与当前表字段一致，第五步不显示虚构班级', async () => {
  state.draft = { ...freshDraft(), name: '作业', assignment: '第二周', step: 3 }
  const first = await render(Wizard)
  expect(first.findAll('thead th').map(n => n.text())).toEqual(['学号', '姓名', '第一周', '第二周 新增'])
  expect(first.text()).not.toContain('完成创建后才新增作业列')
  state.draft = { ...freshDraft(), courseId: 'c2', assignment: '实验二', step: 3 }
  const second = await render(Wizard)
  expect(second.findAll('thead th').map(n => n.text())).toContain('班级')
  state.draft = { ...freshDraft(), step: 5 }
  const third = await render(Wizard)
  expect(third.get('.linked-field-section').text()).not.toContain('班级')
  expect(third.text()).not.toContain('自由字段由学生填写')
})

it('R2 Excel 自定义入口打开隐藏选择器并显示选择的文件名', async () => {
  state.draft = { ...freshDraft(), step: 2 }
  const wrapper = await render(Wizard), input = wrapper.get('input[type=file]')
  expect(input.classes()).toContain('visually-hidden')
  const clicked = vi.spyOn(input.element, 'click').mockImplementation(() => {})
  await wrapper.findAll('button').find(b => b.text() === '选择 Excel').trigger('click')
  expect(clicked).toHaveBeenCalledOnce()
  Object.defineProperty(input.element, 'files', { value: [new File(['mock'], '名单.xlsx')], configurable: true })
  await input.trigger('change'); await flushPromises()
  expect(wrapper.text()).toContain('名单.xlsx')
  expect(wrapper.text()).not.toContain('未选择任何文件')
})

it('R2 Token 只有空组成区显示简短提示', async () => {
  const wrapper = mount(TokenComposer, { props: { modelValue: [], available: ['学号', '姓名'] } }); wrappers.push(wrapper)
  expect(wrapper.text()).toContain('拖到这里组成文件名')
  await wrapper.setProps({ modelValue: ['学号', '姓名'] })
  expect(wrapper.text()).not.toContain('拖到这里组成文件名')
  expect(wrapper.find('.field-help').exists()).toBe(false)
})

it('R2 分享链接可复制，失败提示允许手动复制', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const wrapper = await render(ProjectShare, '/admin/projects/demo/share')
  await wrapper.get('button').trigger('click'); await flushPromises()
  expect(writeText).toHaveBeenCalledWith(new URL('/s/demo', location.origin).href)
  expect(wrapper.get('[role=status]').text()).toContain('链接已复制')
  expect(wrapper.get('.share-actions a').attributes('href')).toBe(new URL('/s/demo', location.origin).href)
  writeText.mockRejectedValue(new Error('denied'))
  await wrapper.get('button').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=status]').text()).toContain('请选中下方链接复制')
})

it('R2 迁移后的旧班级填写仍可恢复到自由字段', async () => {
  state.projects[0].customFields = [{ id: 'legacy-class', name: '班级', legacyKey: 'className' }]
  localStorage.setItem('homework-student-ui-demo', JSON.stringify({ identity: { no: '24001234', name: '张三', className: '人工智能 2 班' }, submitted: false }))
  const wrapper = await render(StudentPortal, '/s/demo')
  expect(wrapper.get('#student-custom-legacy-class').element.value).toBe('人工智能 2 班')
})

