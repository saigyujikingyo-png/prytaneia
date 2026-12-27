'use strict'
// Fixed, read-only Playwright operations. Input fields never contain JavaScript or selectors.
const { _electron } = require('playwright-core')
const fs = require('node:fs')
async function read() {
  if (
    process.cwd() !== '/browser' ||
    process.env.HESTIA_SANDBOX !== 'os-namespace-v1' ||
    Object.keys(require('node:os').networkInterfaces()).some((n) => n !== 'lo')
  )
    throw Error()
  const { html, url } = JSON.parse(fs.readFileSync(0, 'utf8'))
  if (
    typeof html !== 'string' ||
    Buffer.byteLength(html) > 2 ** 20 ||
    typeof url !== 'string' ||
    url.length > 1800 ||
    new URL(url).protocol !== 'https:'
  )
    throw Error()
  const app = await _electron.launch({
    executablePath: '/browser/electron/electron', // This worker is only installed under the OS sandbox below; no direct invocation.
    chromiumSandbox: false,
    timeout: 8500,
    args: [
      '--ozone-platform=headless',
      '--disable-gpu',
      '--disable-dev-shm-usage',
      '--user-data-dir=/tmp/guest',
      '/browser/web_window.cjs',
    ],
  })
  try {
    const page = await app.firstWindow({ timeout: 3000 })
    await page.context().clearPermissions()
    let served = false
    await page.context().route('**/*', (route) => {
      const req = route.request()
      if (served || req.url() !== url || req.resourceType() !== 'document' || req.method() !== 'GET')
        return route.abort()
      served = true
      return route.fulfill({
        status: 200,
        headers: {
          'Content-Type': 'text/html; charset=UTF-8',
          'Content-Security-Policy':
            "sandbox; default-src 'none'; style-src 'unsafe-inline'; script-src 'none'; object-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'",
          'Cache-Control': 'no-store',
          'Referrer-Policy': 'no-referrer',
          'X-DNS-Prefetch-Control': 'off',
        },
        body: html,
      })
    })
    const response = await page.goto(url, { timeout: 5000, waitUntil: 'domcontentloaded' })
    if (!served || response?.status() !== 200 || page.url() !== url || page.frames().length > 20)
      throw Error()
    const info = await page.evaluate(() => {
      const plain = (value, n) =>
        String(value || '')
          .replace(/[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]/g, '')
          .trim()
          .slice(0, n)
      const visible = (n) =>
        n instanceof HTMLElement &&
        n.checkVisibility({ checkVisibilityCSS: true, checkOpacity: true }) &&
        !n.closest('[hidden],[aria-hidden="true"],[inert],template') &&
        n.getClientRects().length
      const found = Array.from(document.querySelectorAll('main,article,[role="main"]')).find(visible)
      const root = found || document.body
      if (!root || !visible(root)) throw Error('no visible body')
      // innerText can include zero-opacity text. Check text parents before removing
      // styles or mutating layout, and keep a hard cap on guest-side traversal.
      const cursor = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
      const omit = []
      let seen = 0
      while (cursor.nextNode()) {
        if (++seen > 25000) throw Error('page too large')
        const child = cursor.currentNode
        if (child.data.trim() && !visible(child.parentElement)) omit.push(child)
      }
      for (const item of omit) item.remove()
      const links = []
      // A hidden link, foreign site or interactive control is not local page evidence.
      for (const n of root.querySelectorAll(
        'input,select,textarea,form,button,script,style,noscript,template,object,embed,iframe,svg,canvas,[hidden],[aria-hidden="true"],[inert]',
      ))
        n.remove()
      for (const a of root.querySelectorAll('a[href]')) {
        if (a.origin !== location.origin || !visible(a) || a.hasAttribute('download')) {
          a.remove()
          continue
        }
        const text = plain(a.innerText, 130)
        if (
          links.length < 64 &&
          text &&
          a.href.length <= 1800 &&
          !a.hasAttribute('download') &&
          a.protocol === 'https:'
        )
          links.push({ url: a.href, label: text })
      }
      const text = plain(root.innerText, 12001)
      return {
        title: plain(document.title, 180),
        text: text.slice(0, 12000),
        truncated: text.length > 12000,
        links,
      }
    })
    if (page.url() !== url || !info.text) throw Error()
    process.stdout.write(JSON.stringify(info))
  } finally {
    await app.close()
  }
}
read().catch((err) => {
  process.stderr.write(String(err.name) + '\n')
  process.exitCode = 1
})
