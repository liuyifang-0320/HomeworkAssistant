import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import jsQR from 'jsqr'
import { createHash, webcrypto } from 'node:crypto'
import { Blob as NodeBlob } from 'node:buffer'
import { mkdtemp, writeFile, readFile, unlink, rmdir } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import ProjectShare from './ProjectShare.vue'
import ProjectHome from './ProjectHome.vue'
import ProjectDetail from './ProjectDetail.vue'
import ExportPreview from './ExportPreview.vue'
import StorageOverview from './StorageOverview.vue'
import { state, sharePath } from './store'
import { setCredential } from './adminApi'
import { publicConfig, loadPublicConfig } from './publicConfig'
import { createShareQr } from './shareQr'

const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data })
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
const sha = bytes => createHash('sha256').update(bytes).digest('hex')
const zipBytes = new Uint8Array([80, 75, 3, 4, 230, 151, 165, 0, 255])
const preview = { snapshot_id: 'snapshot', zip_name: '实验作业.zip', excel_name: '实验作业_提交情况.xlsx', mode: 'formal', as_of: '2026-09-18T08:00:00Z', submitted_count: 0, missing_count: 1, late_count: 0, file_count: 0, collision_count: 0, files: [] }
const generated = { ...preview, export_id: 'export', size_bytes: zipBytes.length, sha256: sha(zipBytes) }
const storage = { total_bytes: 4096, student_upload_bytes: 1024, excel_bytes: 1024, export_bytes: 2048, other_bytes: 0, project_upload_limit_bytes: 1073741824 }
const project = { id: 'project', publicToken: 'public-token', name: '实验作业', deadline: '2026-12-20T00:00:00Z', extensions: ['py'], submissions: [], rosterSnapshot: [], status: 'active' }
const serverProject = { id: 'project', public_token: 'public-token', name: '实验作业', deadline: project.deadline, allowed_extensions: ['py'], submissions: [], roster_snapshot: [], status: 'active' }
let wrappers = [], fetchMock, anchorClick
beforeEach(() => {
  Object.assign(publicConfig, { status: 'idle', origin: '', error: '' })
  state.projects = [{ ...project }]; state.courses = []; state.draft = null
  setCredential('stage03e-test')
  vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('Blob', NodeBlob)
  vi.stubGlobal('showSaveFilePicker', undefined)
  vi.stubGlobal('URL', class extends URL { static createObjectURL = vi.fn(() => 'blob:verified-zip'); static revokeObjectURL = vi.fn() })
  anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  fetchMock = vi.fn(async (url, options = {}) => {
    if (url === '/api/config') return response({ public_base_url: 'https://submit.example.edu/' })
    if (url === '/api/admin/storage') return response(storage)
    if (url === '/api/admin/projects') return response([serverProject])
    if (url === '/api/admin/projects/project') return response(serverProject)
    if (url.endsWith('/exports/preview')) return response(preview)
    if (url.endsWith('/exports') && options.method === 'POST') return response(generated)
    if (url.endsWith('/exports/export/file')) return { ok: true, status: 200, blob: async () => new Blob([zipBytes]) }
    return response({}, 404)
  })
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(async () => { wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []; await flushPromises(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers() })
const button = (wrapper, label) => wrapper.findAll('button').find(node => node.text() === label)
async function render(component, path = '/admin/projects/project/share') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/admin', component: ProjectHome }, { path: '/admin/projects/:id/share', component: ProjectShare },
    { path: '/admin/projects/:id', component: ProjectDetail }, { path: '/admin/projects/new', component: { template: '<p>创建</p>' } },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises(); return { wrapper, router }
}
async function exportDialog() {
  const wrapper = mount(ExportPreview, { props: { projectId: 'project' } }); wrappers.push(wrapper)
  await flushPromises(); await button(wrapper, '生成教师 ZIP').trigger('click'); await flushPromises()
  return wrapper
}
async function waitDone(wrapper) { await vi.waitFor(() => expect(wrapper.find('button:disabled').exists()).toBe(false)) }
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

it.each(['https://submit.example.edu/s/token-one', 'https://submit.example.edu/s/token-two', 'https://submit.example.edu/s/%E4%BD%9C%E4%B8%9A%2F%3F%23%25?name=A%26B&note=%E4%B8%AD%E6%96%87#receipt'])('本地真实二维码可由独立 jsQR 解码且完整保留 URL %s', url => {
  expect(decodeSvg(createShareQr(url))).toBe(url)
})
it('不同项目生成不同真实二维码', () => {
  const first = createShareQr('https://submit.example.edu/s/one'), second = createShareQr('https://submit.example.edu/s/two')
  expect(first).not.toBe(second); expect(decodeSvg(first)).not.toBe(decodeSvg(second))
})
it('token 特殊字符编码为单个路径段，不截断到查询或片段', () => {
  expect(sharePath({ publicToken: '作业/a?b#c%&' })).toBe('/s/%E4%BD%9C%E4%B8%9A%2Fa%3Fb%23c%25%26')
})
it('实际分享页 QR 解码、复制内容、打开链接与公共地址完全一致', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined); vi.stubGlobal('navigator', { clipboard: { writeText } })
  const { wrapper } = await render(ProjectShare)
  const url = wrapper.get('#share-link').element.value
  expect(url).toBe('https://submit.example.edu/s/public-token')
  expect(decodeSvg(wrapper.get('img[alt="学生提交二维码"]').attributes('src'))).toBe(url)
  expect(wrapper.get('.share-actions a').attributes('href')).toBe(url)
  await button(wrapper, '复制链接').trigger('click'); expect(writeText).toHaveBeenCalledWith(url)
  expect(wrapper.get('a[download]').attributes('href')).toBe('blob:verified-zip')
  const svgBlob = URL.createObjectURL.mock.calls.at(-1)[0]
  expect(svgBlob.type).toBe('image/svg+xml;charset=utf-8')
  const content = await svgBlob.text()
  expect(content).toBe(decodeURIComponent(wrapper.get('img').attributes('src').split(',')[1]))
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(['/api/config'])
})
it('列表、详情与分享页使用同一个已加载公共地址', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined); vi.stubGlobal('navigator', { clipboard: { writeText } })
  const home = await render(ProjectHome, '/admin'); await button(home.wrapper, '复制提交链接').trigger('click')
  const detail = await render(ProjectDetail, '/admin/projects/project'); await button(detail.wrapper, '复制提交链接').trigger('click')
  expect(detail.wrapper.get('.rule-side a').attributes('href')).toBe('https://submit.example.edu/s/public-token')
  expect(writeText.mock.calls).toEqual([['https://submit.example.edu/s/public-token'], ['https://submit.example.edu/s/public-token']])
  expect(fetchMock.mock.calls.filter(([url]) => url === '/api/config')).toHaveLength(1)
})
it('未配置公开地址时明确的 null 才允许 fallback 当前 origin', async () => {
  fetchMock.mockResolvedValueOnce(response({ public_base_url: null }))
  expect(await loadPublicConfig()).toBe(location.origin)
})
it('公共配置并发合并且成功结果缓存，不发送管理员凭证', async () => {
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  const first = loadPublicConfig(), second = loadPublicConfig()
  expect(fetchMock).toHaveBeenCalledTimes(1); expect(fetchMock.mock.calls[0][1].headers).toBeUndefined()
  gate.resolve(response({ public_base_url: 'https://public.example:8443/' }))
  expect(await first).toBe('https://public.example:8443'); expect(await second).toBe('https://public.example:8443')
  await loadPublicConfig(); expect(fetchMock).toHaveBeenCalledTimes(1)
})
it.each([{}, { public_base_url: 'javascript:alert(1)' }, { public_base_url: 'https://user:password@example.edu' }, { public_base_url: 'https://example.edu/path' }, { public_base_url: 'https://example.edu/?a=b' }])('错误公共配置不会悄悄回落到当前地址 %j', async value => {
  fetchMock.mockResolvedValueOnce(response(value))
  await expect(loadPublicConfig()).rejects.toThrow('公开分享地址')
  expect(publicConfig.status).toBe('error'); expect(publicConfig.origin).toBe('')
})
it('配置读取失败显示可重试中文错误，不生成错误二维码或链接', async () => {
  fetchMock.mockRejectedValueOnce(new TypeError('offline'))
  const { wrapper } = await render(ProjectShare)
  expect(wrapper.get('[role=alert]').text()).toContain('请重试')
  expect(wrapper.find('#share-link').exists()).toBe(false); expect(wrapper.find('img').exists()).toBe(false)
  await button(wrapper, '重试读取地址').trigger('click'); await flushPromises()
  expect(wrapper.get('#share-link').element.value).toBe('https://submit.example.edu/s/public-token')
  expect(wrapper.find('[role=alert]').exists()).toBe(false)
})
it('存储概览真实读取鉴权接口、呈现分项与上限并支持刷新', async () => {
  const wrapper = mount(StorageOverview); wrappers.push(wrapper); await flushPromises()
  expect(wrapper.text()).toContain('文件总占用4.0 KB'); expect(wrapper.text()).toContain('学生上传1.0 KB')
  expect(wrapper.text()).toContain('Excel 历史版本1.0 KB'); expect(wrapper.text()).toContain('教师导出2.0 KB')
  expect(wrapper.text()).toContain('1.00 GB'); expect(wrapper.text()).toContain('历史文件均保留')
  expect(wrapper.text()).toContain('含受管上传、Excel与教师包；不含数据库和日志')
  expect(fetchMock.mock.calls[0][1].headers.Authorization).toBe('Bearer stage03e-test')
  await button(wrapper, '刷新').trigger('click'); await flushPromises(); expect(fetchMock).toHaveBeenCalledTimes(2)
  expect(wrapper.findAll('button')).toHaveLength(1)
})
it('存储异常不显示虚构零值，刷新可恢复', async () => {
  fetchMock.mockResolvedValueOnce(response({ total_bytes: -1 }))
  const wrapper = mount(StorageOverview); wrappers.push(wrapper); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('未能确认'); expect(wrapper.find('dl').exists()).toBe(false)
  await button(wrapper, '刷新').trigger('click'); await flushPromises(); expect(wrapper.find('dl').exists()).toBe(true)
})
it('保存位置在点击手势中同步打开，选择前没有下载请求，close 完成才成功', async () => {
  const pick = deferred(), finish = deferred()
  const writer = { write: vi.fn().mockResolvedValue(undefined), close: vi.fn(() => finish.promise), abort: vi.fn() }
  const handle = { createWritable: vi.fn().mockResolvedValue(writer) }
  const picker = vi.fn(() => pick.promise); vi.stubGlobal('showSaveFilePicker', picker)
  const wrapper = await exportDialog(); fetchMock.mockClear()
  const click = button(wrapper, '保存 ZIP').trigger('click')
  expect(picker).toHaveBeenCalledOnce(); expect(fetchMock).not.toHaveBeenCalled()
  expect(picker.mock.calls[0][0].suggestedName).toBe('实验作业.zip')
  await click; pick.resolve(handle)
  await vi.waitFor(() => expect(writer.close).toHaveBeenCalledOnce())
  expect(wrapper.text()).not.toContain('ZIP 已保存'); expect(anchorClick).not.toHaveBeenCalled()
  expect(sha(new Uint8Array(await writer.write.mock.calls[0][0].arrayBuffer()))).toBe(generated.sha256)
  finish.resolve(); await waitDone(wrapper); expect(wrapper.text()).toContain('ZIP 已保存。')
})
it('保存 handle 实际落盘的字节与服务端 SHA 一致', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'homework-stage03e-')), path = join(directory, preview.zip_name)
  let bytes
  const writer = { write: async blob => { bytes = new Uint8Array(await blob.arrayBuffer()) }, close: async () => writeFile(path, bytes), abort: async () => {} }
  vi.stubGlobal('showSaveFilePicker', vi.fn().mockResolvedValue({ createWritable: async () => writer }))
  try {
    const wrapper = await exportDialog(); await button(wrapper, '保存 ZIP').trigger('click'); await waitDone(wrapper)
    expect(wrapper.text()).toContain('ZIP 已保存。'); expect(sha(await readFile(path))).toBe(generated.sha256)
  } finally { await unlink(path).catch(() => {}); await rmdir(directory) }
})
it('用户取消选择不算错误且不下载，可再次保存', async () => {
  const picker = vi.fn().mockRejectedValue(new DOMException('cancel', 'AbortError')); vi.stubGlobal('showSaveFilePicker', picker)
  const wrapper = await exportDialog(); fetchMock.mockClear()
  await button(wrapper, '保存 ZIP').trigger('click'); await waitDone(wrapper)
  expect(wrapper.find('[role=alert]').exists()).toBe(false); expect(wrapper.text()).toContain('已取消保存')
  expect(wrapper.text()).not.toContain('ZIP 已保存'); expect(fetchMock).not.toHaveBeenCalled(); expect(anchorClick).not.toHaveBeenCalled()
  const writer = { write: vi.fn().mockResolvedValue(undefined), close: vi.fn().mockResolvedValue(undefined), abort: vi.fn() }
  picker.mockResolvedValueOnce({ createWritable: vi.fn().mockResolvedValue(writer) })
  await button(wrapper, '保存 ZIP').trigger('click'); await waitDone(wrapper)
  expect(picker).toHaveBeenCalledTimes(2); expect(wrapper.text()).toContain('ZIP 已保存。')
})
it('选择保存位置被拒绝时显示中文错误，不静默转为浏览器下载', async () => {
  vi.stubGlobal('showSaveFilePicker', vi.fn().mockRejectedValue(new DOMException('denied', 'SecurityError')))
  const wrapper = await exportDialog(); fetchMock.mockClear()
  await button(wrapper, '保存 ZIP').trigger('click'); await waitDone(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain('保存失败')
  expect(fetchMock).not.toHaveBeenCalled(); expect(anchorClick).not.toHaveBeenCalled()
  expect(wrapper.text()).not.toContain('ZIP 已保存')
})
it.each(['createWritable', 'write', 'close'])('保存 %s 失败显示中文错误，abort 未完成写入且不报成功', async step => {
  const writer = { write: vi.fn().mockResolvedValue(undefined), close: vi.fn().mockResolvedValue(undefined), abort: vi.fn().mockResolvedValue(undefined) }
  const handle = { createWritable: vi.fn().mockResolvedValue(writer) }
  if (step === 'createWritable') handle.createWritable.mockRejectedValue(new Error('permission'))
  else writer[step].mockRejectedValue(new Error('disk unavailable'))
  vi.stubGlobal('showSaveFilePicker', vi.fn().mockResolvedValue(handle))
  const wrapper = await exportDialog(); await button(wrapper, '保存 ZIP').trigger('click'); await waitDone(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain('保存失败'); expect(wrapper.text()).not.toContain('ZIP 已保存')
  expect(anchorClick).not.toHaveBeenCalled(); if (step !== 'createWritable') expect(writer.abort).toHaveBeenCalled()
})
it('不支持保存位置时走标准下载，同样核对实际字节 SHA', async () => {
  const wrapper = await exportDialog(); expect(button(wrapper, '保存 ZIP')).toBeUndefined()
  await button(wrapper, '下载 ZIP').trigger('click'); await waitDone(wrapper)
  expect(anchorClick).toHaveBeenCalledOnce(); expect(anchorClick.mock.instances[0].download).toBe(preview.zip_name)
  expect(wrapper.text()).toContain('已开始下载'); expect(wrapper.text()).not.toContain('ZIP 已保存')
  const blob = URL.createObjectURL.mock.calls[0][0]
  expect(sha(new Uint8Array(await blob.arrayBuffer()))).toBe(generated.sha256)
})
it.each(['size', 'sha'])('文件 %s 不匹配时不写入不下载，不能出现保存成功', async mismatch => {
  const handle = { createWritable: vi.fn() }; vi.stubGlobal('showSaveFilePicker', vi.fn().mockResolvedValue(handle))
  const wrapper = await exportDialog()
  fetchMock.mockResolvedValueOnce({ ok: true, status: 200, blob: async () => new Blob([mismatch === 'size' ? zipBytes.slice(1) : new Uint8Array(zipBytes.length)]) })
  await button(wrapper, '保存 ZIP').trigger('click'); await waitDone(wrapper)
  expect(wrapper.get('[role=alert]').text()).toMatch(/完整|校验/)
  expect(handle.createWritable).not.toHaveBeenCalled(); expect(anchorClick).not.toHaveBeenCalled(); expect(wrapper.text()).not.toContain('ZIP 已保存')
})
it('关闭窗口后迟到的选择结果不发起下载', async () => {
  const pick = deferred(); vi.stubGlobal('showSaveFilePicker', vi.fn(() => pick.promise))
  const wrapper = await exportDialog(); fetchMock.mockClear()
  await button(wrapper, '保存 ZIP').trigger('click'); await wrapper.get('[aria-label="关闭打包预览"]').trigger('click')
  pick.resolve({ createWritable: vi.fn() }); await flushPromises()
  expect(fetchMock).not.toHaveBeenCalled(); expect(wrapper.text()).not.toContain('ZIP 已保存')
})
it('写入期间换项目会 abort 旧流，迟到写入不能关闭流或报告成功', async () => {
  const write = deferred(), writer = { write: vi.fn(() => write.promise), close: vi.fn(), abort: vi.fn().mockResolvedValue(undefined) }
  vi.stubGlobal('showSaveFilePicker', vi.fn().mockResolvedValue({ createWritable: async () => writer }))
  const wrapper = await exportDialog(); await button(wrapper, '保存 ZIP').trigger('click')
  await vi.waitFor(() => expect(writer.write).toHaveBeenCalledOnce())
  await wrapper.setProps({ projectId: 'another-project' }); expect(writer.abort).toHaveBeenCalled()
  write.resolve(); await flushPromises(); expect(writer.close).not.toHaveBeenCalled(); expect(wrapper.text()).not.toContain('ZIP 已保存')
})
it('卸载后迟到的可写流会被 abort，不再写入或报告成功', async () => {
  const creating = deferred(), writer = { write: vi.fn(), close: vi.fn(), abort: vi.fn().mockResolvedValue(undefined) }
  const handle = { createWritable: vi.fn(() => creating.promise) }
  vi.stubGlobal('showSaveFilePicker', vi.fn().mockResolvedValue(handle))
  const wrapper = await exportDialog(); await button(wrapper, '保存 ZIP').trigger('click')
  await vi.waitFor(() => expect(handle.createWritable).toHaveBeenCalledOnce())
  wrapper.unmount(); wrappers = wrappers.filter(value => value !== wrapper)
  creating.resolve(writer); await flushPromises()
  expect(writer.abort).toHaveBeenCalledOnce(); expect(writer.write).not.toHaveBeenCalled(); expect(writer.close).not.toHaveBeenCalled()
})
it('旧项目 close 晚到不能清掉新项目写入句柄，关闭新窗口仍会 abort 当前流', async () => {
  const oldClose = deferred(), newWrite = deferred()
  const oldWriter = { write: vi.fn().mockResolvedValue(undefined), close: vi.fn(() => oldClose.promise), abort: vi.fn().mockResolvedValue(undefined) }
  const newWriter = { write: vi.fn(() => newWrite.promise), close: vi.fn(), abort: vi.fn().mockResolvedValue(undefined) }
  const picker = vi.fn().mockResolvedValueOnce({ createWritable: async () => oldWriter }).mockResolvedValueOnce({ createWritable: async () => newWriter })
  vi.stubGlobal('showSaveFilePicker', picker)
  const wrapper = await exportDialog(); await button(wrapper, '保存 ZIP').trigger('click')
  await vi.waitFor(() => expect(oldWriter.close).toHaveBeenCalledOnce())
  await wrapper.setProps({ projectId: 'another-project' }); await flushPromises()
  await button(wrapper, '生成教师 ZIP').trigger('click'); await flushPromises()
  await button(wrapper, '保存 ZIP').trigger('click')
  await vi.waitFor(() => expect(newWriter.write).toHaveBeenCalledOnce())
  oldClose.resolve(); await flushPromises()
  expect(wrapper.text()).not.toContain('ZIP 已保存')
  await wrapper.get('[aria-label="关闭打包预览"]').trigger('click')
  expect(newWriter.abort).toHaveBeenCalledOnce()
  newWrite.resolve(); await flushPromises(); expect(newWriter.close).not.toHaveBeenCalled()
})
