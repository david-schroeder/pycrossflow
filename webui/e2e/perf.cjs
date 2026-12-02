// Speed check on a large synthetic graph: load, pan, zoom, hover, select, filter, search.
//
//   npm run perf      (3000 artifacts; or: python scripts/synth.py N DIR/demo.json [--deep] && node e2e/perf.cjs DIR)
//
// Serves the demo build with the given directory's demo.json and reports, per interaction, the
// main thread's blocking time (long tasks beyond 50 ms) and the longest gap between frames.
// Fails when an interaction leaves a frame gap over BUDGET ms, or on page errors.
const { chromium } = require('playwright')
const http = require('http')
const fs = require('fs')
const path = require('path')

const dist = path.join(__dirname, '..', 'dist-demo')
const BUDGET = Number(process.env.BUDGET ?? 100)   // ms between frames during an interaction
const big = path.resolve(process.argv[2] ?? 'dist-big')
const types = { '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json', '.html': 'text/html' }
const server = http.createServer((q, r) => {
  const rel = decodeURIComponent(q.url.split('?')[0]).replace(/^\/+/, '') || 'index.html'
  const f = rel === 'demo.json' ? path.join(big, rel) : path.join(dist, rel)
  fs.readFile(f, (e, d) => {
    if (e) { r.statusCode = 404; return r.end() }
    r.setHeader('Content-Type', types[path.extname(f)] ?? 'application/octet-stream')
    r.end(d)
  })
})

async function main() {
  await new Promise((ok) => server.listen(0, ok))
  const url = `http://localhost:${server.address().port}/`
  const browser = await chromium.launch()
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.addInitScript(() => {
    window.__lt = []
    window.__frames = []
    new PerformanceObserver((l) => { for (const e of l.getEntries()) window.__lt.push([e.startTime, e.duration]) })
      .observe({ type: 'longtask', buffered: true })
    const tick = (t) => { window.__frames.push(t); requestAnimationFrame(tick) }
    requestAnimationFrame(tick)
  })

  const rows = []
  const now = () => page.evaluate(() => performance.now())
  const phase = async (name, fn) => {
    const t0 = await now()
    await fn()
    await page.waitForTimeout(250)
    const t1 = await now()
    const r = await page.evaluate(([a, b]) => {
      const lt = window.__lt.filter(([s]) => s >= a && s <= b)
      const fr = window.__frames.filter((t) => t >= a && t <= b)
      let gap = 0
      for (let i = 1; i < fr.length; i++) gap = Math.max(gap, fr[i] - fr[i - 1])
      return { blocking: lt.reduce((s, [, d]) => s + Math.max(0, d - 50), 0), longest: Math.max(0, ...lt.map(([, d]) => d)), gap }
    }, [t0, t1])
    rows.push({ name, ms: Math.round(t1 - t0 - 250), ...r })
  }

  await phase('load', async () => {
    await page.goto(url)
    await page.waitForSelector('svg g.node', { timeout: 180000 })
  })
  const count = await page.locator('svg g.node').count()
  const total = await page.evaluate(() => fetch('demo.json').then((r) => r.json()).then((d) => d.state.nodes.length))
  const box = await page.locator('[data-testid=graph]').boundingBox()
  const cx = box.x + box.width / 2, cy = box.y + box.height / 2
  // centres of drawn nodes well inside the graph area (clear of the toolbar and command line)
  const visible = () => page.evaluate(([x0, y0, x1, y1]) => [...document.querySelectorAll('svg g.node rect.body')]
    .map((r) => r.getBoundingClientRect()).map((b) => [b.x + b.width / 2, b.y + b.height / 2])
    .filter(([x, y]) => x > x0 + 40 && x < x1 - 40 && y > y0 + 80 && y < y1 - 100).slice(0, 20),
  [box.x, box.y, box.x + box.width, box.y + box.height])

  await phase('pan (60 moves)', async () => {
    await page.mouse.move(cx, cy)
    await page.mouse.down()
    for (let i = 0; i < 60; i++) await page.mouse.move(cx - i * 6, cy - i * 3)
    await page.mouse.up()
  })
  await phase('wheel zoom (20)', async () => {
    for (let i = 0; i < 20; i++) { await page.mouse.wheel(0, i < 10 ? 120 : -120); await page.waitForTimeout(16) }
  })
  await phase('hover (10 nodes)', async () => {
    for (const [x, y] of (await visible()).slice(0, 10)) { await page.mouse.move(x, y); await page.waitForTimeout(30) }
  })
  await phase('refresh (a poll)', async () => { await page.locator('button[aria-label=Refresh]').click() })
  await phase('zoom far out (30)', async () => {
    await page.mouse.move(cx, cy)
    for (let i = 0; i < 30; i++) { await page.mouse.wheel(0, 120); await page.waitForTimeout(16) }
  })
  const drawn = () => page.evaluate(() => document.querySelectorAll('svg g.node').length +
    [...document.querySelectorAll('svg path.lod-node')].reduce((t, p) => t + (p.getAttribute('d').match(/M/g) ?? []).length, 0))
  const far = await drawn()
  // zoomed out, nodes are combined paths: a click finds its node in the layout
  const target = await page.evaluate(() => {
    const p = document.querySelector('svg path.lod-node')
    if (!p) return null
    const [x, y] = p.getAttribute('d').slice(1).split(/[,h]/).map(Number)
    const pt = new DOMPoint(x + 4, y + 4).matrixTransform(p.getScreenCTM())
    return [pt.x, pt.y]
  })
  if (target) {
    await page.mouse.click(target[0], target[1])
    await page.waitForSelector('[data-testid=details]', { timeout: 5000 }).catch(() => errors.push('a click when zoomed out selected nothing'))
    await page.keyboard.press('Escape')
  } else errors.push('zoomed out, no combined node paths were drawn')
  await phase('pan zoomed out', async () => {
    await page.mouse.move(cx, cy)
    await page.mouse.down()
    for (let i = 0; i < 60; i++) await page.mouse.move(cx, cy - i * 8)
    await page.mouse.up()
  })
  await phase('zoom back in (30)', async () => {
    for (let i = 0; i < 30; i++) { await page.mouse.wheel(0, -120); await page.waitForTimeout(16) }
  })
  await phase('fit', async () => { await page.getByRole('button', { name: 'Fit', exact: true }).click() })
  if (process.env.SHOT) await page.screenshot({ path: process.env.SHOT })
  await phase('select a node', async () => {
    const [x, y] = (await visible())[0]
    await page.mouse.click(x, y)
    await page.waitForSelector('[data-testid=details]')
  })
  await phase('deselect (Escape)', async () => { await page.mouse.move(5, 5); await page.keyboard.press('Escape') })
  // the most common kind, and the first value of the first key in the variant filter
  const kind = page.locator('.chips[aria-label="Kind filter"] .chip').first()
  await phase('kind filter on', async () => { await kind.click() })
  await phase('kind filter off', async () => { await kind.click() })
  await phase('variant filter on', async () => { await page.locator('.prow .chip').first().click() })
  await phase('search "=10" (typed)', async () => { await page.locator('#search').pressSequentially('=10', { delay: 40 }) })
  await phase('clear filters', async () => { await page.locator('.filters .clear').click() })

  await browser.close()
  server.close()
  console.log(`${total} artifacts, ${count} drawn, ${far} drawn zoomed out`)
  console.log('phase                  time ms  blocking ms  longest task ms  longest frame gap ms')
  for (const r of rows) {
    console.log(`${r.name.padEnd(22)} ${String(r.ms).padStart(7)}  ${String(Math.round(r.blocking)).padStart(11)}  ${String(Math.round(r.longest)).padStart(15)}  ${String(Math.round(r.gap)).padStart(20)}`)
  }
  // interactions (everything after loading) should never stall the page for long
  for (const r of rows.slice(1)) if (r.gap > BUDGET) errors.push(`${r.name}: a ${Math.round(r.gap)} ms frame gap (budget ${BUDGET} ms)`)
  if (errors.length) { console.log('problems:', errors); process.exitCode = 1 } else console.log('within budget')
}

main().catch((e) => { console.error(e); server.close(); process.exit(1) })
