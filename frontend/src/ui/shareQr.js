import QRCode from 'qrcode'

// Encode locally; the SVG and copied URL share the exact same input string.
export function createShareQr(url) {
  const { modules } = QRCode.create(url, { errorCorrectionLevel: 'M' })
  const size = modules.size + 8
  let path = ''
  for (let row = 0; row < modules.size; row++) {
    for (let column = 0; column < modules.size; column++) {
      if (modules.get(row, column)) path += `M${column + 4} ${row + 4}h1v1h-1z`
    }
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${size} ${size}" width="256" height="256" shape-rendering="crispEdges"><path fill="#fff" d="M0 0h${size}v${size}H0z"/><path fill="#000" d="${path}"/></svg>`
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
}

// Clipboard image support varies by browser. Rasterize the existing SVG locally.
export function copyShareQr(svgUrl, signal) {
  if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined' || ClipboardItem.supports?.('image/png') === false) {
    return Promise.reject(new Error('此浏览器暂不支持复制图片'))
  }
  const png = new Promise((resolve, reject) => {
    const image = new Image()
    let finished = false
    const finish = (error, blob) => {
      if (finished) return
      finished = true; clearTimeout(timer); signal?.removeEventListener('abort', abort)
      image.onload = null; image.onerror = null
      if (error) reject(error); else resolve(blob)
    }
    const abort = () => finish(new Error('已取消复制'))
    const timer = setTimeout(() => finish(new Error('二维码图片读取超时')), 10000)
    image.onload = () => {
      try {
        const canvas = document.createElement('canvas')
        canvas.width = 1024; canvas.height = 1024
        const context = canvas.getContext('2d')
        if (!context) throw new Error('无法复制二维码图片')
        context.imageSmoothingEnabled = false
        context.drawImage(image, 0, 0, canvas.width, canvas.height)
        canvas.toBlob(blob => blob ? finish(null, blob) : finish(new Error('无法复制二维码图片')), 'image/png')
      } catch (error) { finish(error) }
    }
    image.onerror = () => finish(new Error('二维码图片读取失败'))
    signal?.addEventListener('abort', abort, { once: true })
    if (signal?.aborted) abort(); else image.src = svgUrl
  })
  // Keep write() within the click gesture, including browsers that require it.
  png.catch(() => {})
  try { return Promise.resolve(navigator.clipboard.write([new ClipboardItem({ 'image/png': png })])) }
  catch (error) { return Promise.reject(error) }
}
