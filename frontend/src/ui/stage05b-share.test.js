import { Blob as NodeBlob } from 'node:buffer'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import jsQR from 'jsqr'
import ProjectHome from './ProjectHome.vue'
import ProjectDetail from './ProjectDetail.vue'
import ProjectShare from './ProjectShare.vue'
import { state, projectFromServer } from './store'
import { publicConfig } from './publicConfig'
import { setCredential } from './adminApi'
import { copyShareQr, createShareQr } from './shareQr'

const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data })
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
const first = { id: 'project-one', public_token: 'public-one', name: '第一份作业', course_table_id: 'course', status: 'active',
  deadline: '2026-12-20T00:00:00Z', allowed_extensions: ['py'], allow_resubmit: true, submissions: [], roster_snapshot: [] }
const second = { ...first, id: 'project-two', public_token: 'public-two', name: '第二份作业', status: 'closed', allow_resubmit: false }
const storage = { total_bytes: 0, student_upload_bytes: 0, excel_bytes: 0, export_bytes: 0, other_bytes: 0, project_upload_limit_bytes: 1073741824 }
let wrappers = [], fetchMock
beforeEach(() => {
  state.projects = [projectFromServer(first), projectFromServer(second)]; state.courses = []; state.draft = null
  Object.assign(publicConfig, { status: 'idle', origin: '', error: '' })
  setCredential('stage05b-local-test')
  fetchMock = vi.fn(async url => {
    if (url === '/api/config') return response({ public_base_url: 'https://submit.example.edu/' })
    if (url === '/api/admin/projects') return response([first, second])
    if (url === '/api/admin/projects/project-one') return response(first)
    if (url === '/api/admin/projects/project-two') return response(second)
    if (url === '/api/admin/storage') return response(storage)
    return response({}, 404)
  })
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(async () => {
  wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []; await flushPromises()
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers()
})
const button = (wrapper, label) => wrapper.findAll('button').find(node => node.text() === label)
async function render(component = ProjectShare, path = '/admin/projects/project-one/share') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/admin', component: ProjectHome }, { path: '/admin/projects/:id', component: ProjectDetail },
    { path: '/admin/projects/:id/share', component: ProjectShare }, { path: '/admin/projects/new', component: { template: '<p>创建项目</p>' } },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises(); return { wrapper, router }
}
function decodeSvg(dataUrl) {
  const svg = decodeURIComponent(dataUrl.slice(dataUrl.indexOf(',') + 1))
  const size = Number(svg.match(/viewBox="0 0 (\d+) /)[1]), scale = 6, width = size * scale
  const rgba = new Uint8ClampedArray(width * width * 4).fill(255)
  for (const match of svg.matchAll(/M(\d+) (\d+)h1v1h-1z/g)) {
    const x = Number(match[1]) * scale, y = Number(match[2]) * scale
    for (let row = y; row < y + scale; row++) for (let column = x; column < x + scale; column++) {
      const offset = (row * width + column) * 4
      rgba[offset] = 0; rgba[offset + 1] = 0; rgba[offset + 2] = 0
    }
  }
  return jsQR(rgba, width, width)?.data
}
function rasterClipboard() {
  const images = [], drawImage = vi.fn(), png = new NodeBlob(['local png'], { type: 'image/png' })
  vi.stubGlobal('Image', class {
    constructor() { images.push(this) }
    set src(value) { this.source = value; queueMicrotask(() => this.onload?.()) }
  })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({ drawImage })
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation((callback, type) => { expect(type).toBe('image/png'); callback(png) })
  vi.stubGlobal('ClipboardItem', class { constructor(data) { this.data = data } })
  const write = vi.fn(async items => { for (const item of items) await item.data['image/png'] })
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { write, writeText } })
  return { images, drawImage, png, write, writeText }
}

it('首页每张现有项目卡都有“分享项目”入口，详情也能随时进入', async () => {
  const home = await render(ProjectHome, '/admin')
  const entries = home.wrapper.findAll('.card-footer a').filter(node => node.text() === '分享项目')
  expect(entries.map(node => node.attributes('href'))).toEqual(['/admin/projects/project-one/share', '/admin/projects/project-two/share'])
  await entries[1].trigger('click'); await flushPromises()
  expect(home.router.currentRoute.value.path).toBe('/admin/projects/project-two/share')
  const detail = await render(ProjectDetail, '/admin/projects/project-two')
  const entry = detail.wrapper.findAll('.heading-actions a').find(node => node.text() === '分享项目')
  expect(entry.attributes('href')).toBe('/admin/projects/project-two/share')
  expect(button(detail.wrapper, '复制提交链接')).toBeTruthy()
})

it.each([
  ['进行中', first], ['已结束', second], ['已过截止时间', { ...first, deadline: '2020-01-01T00:00:00Z' }],
])('%s项目复用同一分享页，二维码、复制链接和SVG下载地址一致', async (_, project) => {
  state.projects = [projectFromServer(project)]
  vi.stubGlobal('URL', class extends URL { static createObjectURL = undefined })
  const { writeText } = rasterClipboard()
  const { wrapper } = await render(ProjectShare, `/admin/projects/${project.id}/share`)
  expect(wrapper.get('h1').text()).toBe('分享项目')
  expect(wrapper.text()).not.toContain('项目已创建'); expect(wrapper.find('.success-mark').exists()).toBe(false)
  const url = wrapper.get('#share-link').element.value, svg = wrapper.get('img[alt="学生提交二维码"]').attributes('src')
  expect(url).toBe(`https://submit.example.edu/s/${project.public_token}`)
  expect(decodeSvg(svg)).toBe(url)
  expect(wrapper.get('a[download]').attributes()).toMatchObject({ href: svg, download: `${project.name}_提交二维码.svg` })
  expect(wrapper.get('.share-actions a').attributes()).toMatchObject({ href: url, target: '_blank', rel: 'noopener' })
  await button(wrapper, '复制链接').trigger('click'); await flushPromises()
  expect(writeText).toHaveBeenCalledWith(url); expect(wrapper.get('[role=status]').text()).toBe('链接已复制')
})

it('复制二维码在点击时写入PNG剪贴板，图片来源是页面的原SVG，连续点击只执行一次', async () => {
  const clipboard = rasterClipboard(), gate = deferred()
  clipboard.write.mockImplementationOnce(items => gate.promise.then(async () => { await items[0].data['image/png'] }))
  const { wrapper } = await render()
  await button(wrapper, '复制二维码').trigger('click')
  expect(clipboard.write).toHaveBeenCalledOnce()
  expect(button(wrapper, '正在复制…').element.disabled).toBe(true)
  await button(wrapper, '正在复制…').trigger('click')
  expect(clipboard.write).toHaveBeenCalledOnce()
  expect(clipboard.images[0].source).toBe(wrapper.get('img').attributes('src'))
  expect(clipboard.drawImage).toHaveBeenCalledWith(clipboard.images[0], 0, 0, 1024, 1024)
  const item = clipboard.write.mock.calls[0][0][0]
  expect(await item.data['image/png']).toBe(clipboard.png)
  gate.resolve(); await flushPromises()
  expect(wrapper.get('[role=status]').text()).toBe('二维码已复制')
  expect(button(wrapper, '复制二维码').element.disabled).toBe(false)
})

it.each(['unsupported', 'denied', 'raster-failed'])('图片复制失败%s保留SVG下载与链接复制，不误报成功', async mode => {
  const clipboard = rasterClipboard()
  if (mode === 'unsupported') vi.stubGlobal('ClipboardItem', undefined)
  if (mode === 'denied') clipboard.write.mockRejectedValue(new Error('NotAllowedError'))
  if (mode === 'raster-failed') HTMLCanvasElement.prototype.toBlob.mockImplementation(callback => callback(null))
  const { wrapper } = await render()
  await button(wrapper, '复制二维码').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=status]').text()).toBe('暂时无法复制图片，请下载二维码')
  expect(wrapper.find('a[download$=".svg"]').exists()).toBe(true)
  expect(button(wrapper, '复制二维码').element.disabled).toBe(false)
  await button(wrapper, '复制链接').trigger('click'); await flushPromises()
  expect(clipboard.writeText).toHaveBeenCalledWith('https://submit.example.edu/s/public-one')
})

it('链接复制被拒绝时仍可选中链接手动复制', async () => {
  const { writeText } = rasterClipboard(); writeText.mockRejectedValue(new Error('denied'))
  const { wrapper } = await render()
  await button(wrapper, '复制链接').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=status]').text()).toBe('请选中下方链接复制')
  const input = wrapper.get('#share-link'), select = vi.spyOn(input.element, 'select')
  await input.trigger('focus'); expect(select).toHaveBeenCalledOnce()
})

it('公共地址读取失败不生成错误二维码，重试后恢复，刷新仍读取配置而不猜测主机', async () => {
  fetchMock.mockRejectedValueOnce(new Error('offline'))
  const { wrapper } = await render()
  expect(wrapper.get('[role=alert]').text()).toContain('公开分享地址')
  expect(wrapper.find('img').exists()).toBe(false); expect(wrapper.find('#share-link').exists()).toBe(false)
  await button(wrapper, '重试读取地址').trigger('click'); await flushPromises()
  expect(wrapper.get('#share-link').element.value).toBe('https://submit.example.edu/s/public-one')
  wrapper.unmount(); wrappers = []
  Object.assign(publicConfig, { status: 'idle', origin: '', error: '' })
  fetchMock.mockResolvedValueOnce(response({ public_base_url: 'https://new.example.edu/' }))
  const refreshed = await render()
  expect(decodeSvg(refreshed.wrapper.get('img').attributes('src'))).toBe('https://new.example.edu/s/public-one')
  expect(fetchMock.mock.calls.filter(([url]) => url === '/api/config')).toHaveLength(3)
  expect(fetchMock.mock.calls.filter(([url]) => url === '/api/config').every(([, options]) => !options.headers)).toBe(true)
})

it('分享页切换项目时清除旧提示与待处理复制，迟到结果不会出现在新项目', async () => {
  const clipboard = rasterClipboard(), gate = deferred(); clipboard.write.mockReturnValueOnce(gate.promise)
  const { wrapper, router } = await render()
  await button(wrapper, '复制二维码').trigger('click')
  await router.push('/admin/projects/project-two/share'); await flushPromises()
  expect(wrapper.get('h2').text()).toBe(second.name)
  expect(decodeSvg(wrapper.get('img').attributes('src'))).toBe('https://submit.example.edu/s/public-two')
  expect(button(wrapper, '复制二维码').element.disabled).toBe(false)
  gate.resolve(); await flushPromises()
  expect(wrapper.find('[role=status]').exists()).toBe(false)
})

it('二维码复制与链接复制交错不会让图片按钮一直停留在处理中', async () => {
  const clipboard = rasterClipboard(), gate = deferred(); clipboard.write.mockReturnValueOnce(gate.promise)
  const { wrapper } = await render()
  await button(wrapper, '复制二维码').trigger('click')
  await button(wrapper, '复制链接').trigger('click'); await flushPromises()
  gate.resolve(); await flushPromises()
  expect(button(wrapper, '复制二维码').element.disabled).toBe(false)
  expect(wrapper.get('[role=status]').text()).toBe('链接已复制')
})

it('详情切换项目时旧链接复制完成不能产生新项目的成功提示', async () => {
  const gate = deferred(); vi.stubGlobal('navigator', { clipboard: { writeText: () => gate.promise } })
  const { wrapper, router } = await render(ProjectDetail, '/admin/projects/project-one')
  await button(wrapper, '复制提交链接').trigger('click')
  await router.push('/admin/projects/project-two'); await flushPromises()
  gate.resolve(); await flushPromises()
  expect(wrapper.get('h1').text()).toBe(second.name)
  expect(wrapper.find('[role=status]').exists()).toBe(false)
})

it('不存在的项目保持明确空态，不生成上一项目二维码', async () => {
  const { wrapper, router } = await render()
  await router.push('/admin/projects/missing/share'); await flushPromises()
  expect(wrapper.get('h1').text()).toBe('项目不存在')
  expect(wrapper.find('img').exists()).toBe(false); expect(wrapper.find('a[download]').exists()).toBe(false)
})

it('图片转换支持主动取消，组件离开时清理定时器', async () => {
  const clipboard = rasterClipboard()
  vi.stubGlobal('Image', class { set src(value) { this.source = value } })
  const controller = new AbortController()
  const copied = copyShareQr(createShareQr('https://submit.example.edu/s/local'), controller.signal)
  controller.abort()
  await expect(copied).rejects.toThrow('已取消复制')
  expect(clipboard.drawImage).not.toHaveBeenCalled()
})

it('SVG下载采用与原二维码完全一致的Blob字节及中文文件名', async () => {
  const objects = [], createObjectURL = vi.fn(blob => { objects.push(blob); return `blob:local-svg-${objects.length}` }), revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', class extends URL { static createObjectURL = createObjectURL; static revokeObjectURL = revokeObjectURL })
  vi.stubGlobal('Blob', NodeBlob)
  const { wrapper } = await render()
  const source = wrapper.get('img').attributes('src'), svg = decodeURIComponent(source.slice(source.indexOf(',') + 1))
  expect(createObjectURL).toHaveBeenCalledOnce()
  expect(objects[0].type).toBe('image/svg+xml;charset=utf-8'); expect(await objects[0].text()).toBe(svg)
  expect(wrapper.get('a[download]').attributes()).toMatchObject({ href: 'blob:local-svg-1', download: `${first.name}_提交二维码.svg` })
  expect(decodeSvg(`data:image/svg+xml,${encodeURIComponent(await objects[0].text())}`)).toBe(wrapper.get('#share-link').element.value)
  expect(revokeObjectURL).not.toHaveBeenCalled()
})

it('项目变化撤销旧SVG对象地址，离开页面撤销当前地址且不重复撤销', async () => {
  let serial = 0
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', class extends URL { static createObjectURL = () => `blob:local-svg-${++serial}`; static revokeObjectURL = revokeObjectURL })
  const { wrapper, router } = await render()
  expect(wrapper.get('a[download]').attributes('href')).toBe('blob:local-svg-1')
  await router.push('/admin/projects/project-two/share'); await flushPromises()
  expect(revokeObjectURL.mock.calls).toEqual([['blob:local-svg-1']]); expect(wrapper.get('a[download]').attributes('href')).toBe('blob:local-svg-2')
  await router.push('/admin/projects/missing/share'); await flushPromises()
  expect(revokeObjectURL.mock.calls).toEqual([['blob:local-svg-1'], ['blob:local-svg-2']]); expect(wrapper.find('a[download]').exists()).toBe(false)
  wrapper.unmount(); wrappers = []
  expect(revokeObjectURL).toHaveBeenCalledTimes(2)
})

it('直接卸载分享页时也撤销已生成SVG Blob地址', async () => {
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', class extends URL { static createObjectURL = () => 'blob:local-unmount'; static revokeObjectURL = revokeObjectURL })
  const { wrapper } = await render()
  wrapper.unmount(); wrappers = []
  expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith('blob:local-unmount')
})
