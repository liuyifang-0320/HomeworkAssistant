import { computed, onMounted, reactive } from 'vue'
import { sharePath } from './store'

export const publicConfig = reactive({ status: 'idle', origin: '', error: '' })
let pending = null
export async function loadPublicConfig() {
  if (publicConfig.status === 'ready') return publicConfig.origin
  if (pending) return pending
  publicConfig.status = 'loading'; publicConfig.error = ''; publicConfig.origin = ''
  pending = (async () => {
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 20000)
    try {
      const response = await fetch('/api/config', { signal: controller.signal })
      if (!response.ok) throw new Error()
      const config = await response.json()
      let origin = location.origin
      if (config?.public_base_url !== null) {
        if (typeof config?.public_base_url !== 'string') throw new Error()
        const url = new URL(config.public_base_url)
        if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== '/' || url.search || url.hash) throw new Error()
        origin = url.origin
      }
      publicConfig.origin = origin; publicConfig.status = 'ready'
      return origin
    } catch {
      publicConfig.status = 'error'
      publicConfig.error = '无法读取公开分享地址，请重试；若持续失败，请检查服务中的公开地址配置。'
      throw new Error(publicConfig.error)
    } finally { clearTimeout(timer); pending = null }
  })()
  return pending
}
export function usePublicLinks() {
  const retry = () => loadPublicConfig().catch(() => {})
  const linkFor = project => publicConfig.status === 'ready' && project ? new URL(sharePath(project), publicConfig.origin).href : ''
  onMounted(retry)
  return { linkFor, retry, configError: computed(() => publicConfig.error), configReady: computed(() => publicConfig.status === 'ready') }
}
