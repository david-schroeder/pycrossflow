// End-to-end check of the web UI against a real `xflow web`, desktop and phone, light and dark.
//
//   npm run e2e [-- SCREENSHOT_DIR]      (PYTHON=path/to/python if `python3` lacks pycrossflow)
//
// Copies examples/cpu_sweep to a temporary directory, builds and stales some artifacts with
// the CLI, starts `xflow web` on a free port and drives the page with Playwright.
const { chromium, devices } = require('playwright')
const { execFileSync, spawn } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const REPO = path.resolve(__dirname, '../..')
const PY = process.env.PYTHON || 'python3'
const SHOTS = process.argv[2]
let failures = 0

function check(ok, what) {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}`)
  if (!ok) failures++
}

function project() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xflow-e2e-'))
  const proj = path.join(dir, 'cpu_sweep')
  fs.cpSync(path.join(REPO, 'examples/cpu_sweep'), proj, { recursive: true, filter: (s) => !/\.crossflow|\/build(\/|$)|results|__pycache__/.test(s) })
  fs.appendFileSync(path.join(proj, 'crossflow.py'), `

@flow.action
def report(c):
    """Print the cycle count of the current point."""
    cyc = c.need(Cycles)
    def run(work):
        sh(["echo", f"cycles: {cyc.cycles}"])
    return run
`)
  const xflow = (...a) => execFileSync(PY, ['-m', 'pycrossflow.cli', ...a], { cwd: proj, env: { ...process.env, PYTHONPATH: REPO }, stdio: 'pipe' })
  xflow('get', 'cycles', 'cpu=turvo32,picorv32', 'sw.bench=*')
  fs.writeFileSync(path.join(proj, 'rtl/picorv32/picorv32.sv'), 'module picorv32(input clk);\n  // v2\nendmodule\n')
  return proj
}

async function serve(proj) {
  const port = 20000 + Math.floor(Math.random() * 20000)
  const srv = spawn(PY, ['-m', 'pycrossflow.cli', 'web', '--port', String(port)], { cwd: proj, env: { ...process.env, PYTHONPATH: REPO } })
  for (let i = 0; i < 100; i++) {
    try { await fetch(`http://127.0.0.1:${port}/api/state`); return { srv, url: `http://127.0.0.1:${port}/` } } catch { await new Promise((r) => setTimeout(r, 100)) }
  }
  throw new Error('xflow web did not start')
}

async function shot(page, name) {
  if (SHOTS) await page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
}

async function noOverflow(page, what) {
  const o = await page.evaluate(() => document.scrollingElement.scrollWidth - document.scrollingElement.clientWidth)
  check(o <= 0, `${what}: no sideways scroll (${o}px)`)
}

async function desktop(browser, url, scheme) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: scheme })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(String(e)))
  // the 400 of the deliberate typo below is expected
  page.on('console', (m) => m.type() === 'error' && !m.text().includes('status of 400') && errors.push(m.text()))
  await page.goto(url)
  await page.waitForSelector('g.node')
  const state = await (await fetch(`${url}api/state`)).json()
  check(await page.locator('g.node').count() === state.nodes.length, `${scheme}: graph shows all ${state.nodes.length} nodes`)
  const bg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor)
  check(scheme === 'dark' ? bg === 'rgb(14, 16, 20)' : bg === 'rgb(255, 255, 255)', `${scheme}: background follows the colour scheme (${bg})`)
  await noOverflow(page, `${scheme} desktop`)
  if (scheme === 'dark') { await shot(page, 'desktop-dark'); check(errors.length === 0, `dark: no console errors ${errors}`); return ctx.close() }

  // hover popover, selection, details, log
  const elf = page.locator('g.node', { hasText: 'elf' }).first()
  await elf.hover()
  await page.waitForSelector('.popover')
  check((await page.locator('.popover').innerText()).includes('elf'), 'hover shows a popover for the node')
  await page.waitForFunction(() => document.querySelector('.popover')?.textContent?.includes('fields'))
  check((await page.locator('.popover').innerText()).includes('prog.elf'), 'popover shows the artifact fields')
  // the node and its popover hover as one: the pointer can cross the gap and use the popover's links
  const nb = await elf.boundingBox(), pb = await page.locator('.popover').boundingBox()
  await page.mouse.move(nb.x + nb.width - 2, nb.y + nb.height / 2)
  await page.mouse.move(pb.x + 20, pb.y + 20, { steps: 8 })
  await page.waitForTimeout(500)
  const link = page.locator('.popover a.path', { hasText: 'prog.elf' })
  check(await link.count() === 1, 'the popover stays open under the pointer, and its path is a link')
  check(await link.getAttribute('target') === '_blank', 'path links open in a new tab')
  await link.hover()
  await shot(page, 'desktop-popover-links')
  const tab = page.context().waitForEvent('page')
  await link.click()
  const opened = await tab
  const res = await page.request.get(await opened.url())
  check(res.status() === 200 && (await res.body()).length > 0, `the link opens the file (${res.status()}, ${res.headers()['content-type']})`)
  await opened.close()
  await page.mouse.move(pb.x + pb.width + 200, pb.y + pb.height + 150)
  await page.waitForSelector('.popover', { state: 'detached', timeout: 2000 }).catch(() => {})
  check(await page.locator('.popover').count() === 0, 'leaving the popover closes it')
  await elf.click()
  await page.waitForSelector('[data-testid=details] .det-head')
  await page.waitForFunction(() => document.querySelector('[data-testid=details]')?.textContent?.includes('Config reads'), null, { timeout: 3000 }).catch(() => {})
  check((await page.locator('[data-testid=details]').innerText()).includes('Config reads'), 'click selects: details show config reads')
  check(await page.locator('[data-testid=details] a.path').count() >= 3, 'details link the field paths, input files and store entry')
  check(await page.locator('g.node.faded').count() > 0, 'selection fades unrelated nodes')
  await page.getByRole('button', { name: 'Log', exact: true }).click()
  await page.waitForFunction(() => document.querySelector('[data-testid=log] pre')?.textContent?.includes('$ riscv64-unknown-elf-gcc'))
  check(true, 'log pane shows the build log')
  await shot(page, 'desktop-selected')

  // search and filters
  await page.keyboard.press('Escape')
  await page.fill('#search', 'dhrystone')
  check(await page.locator('g.node.faded').count() > 0, 'search dims non-matching nodes')
  await page.getByLabel('hide what the search doesn').check()
  const shown = await page.locator('g.node').count()
  check(shown > 0 && shown < state.nodes.length, `search can hide non-matching nodes (${shown} shown)`)
  await page.locator('.filters .clear').click()
  await page.getByLabel('hide what the search doesn').uncheck()
  await page.locator('.pill', { hasText: 'stale' }).click()
  check(await page.locator('g.node').count() === state.nodes.filter((n) => n.status === 'stale').length, 'status pill filters the graph')
  await page.locator('.pill', { hasText: 'stale' }).click()

  // variant and param filter: cpu=picorv32 keeps picorv32 builds and cpu-independent ones
  const all = await page.locator('g.node').count()
  const pf = page.locator('[aria-label="Point filter"]')
  await pf.locator('.prow', { has: page.locator('code.pkey', { hasText: /^cpu$/ }) }).getByRole('button', { name: /picorv32/ }).click()
  const pico = await page.locator('g.node').count()
  check(pico > 0 && pico < all, `variant filter cpu=picorv32 narrows the graph (${all} → ${pico})`)
  const visible = await page.locator('g.node').evaluateAll((gs) => gs.map((g) => g.getAttribute('data-id')))
  const uses = new Map((await (await fetch(`${url}api/state`)).json()).nodes.map((n) => [n.id, n.uses ?? {}]))
  check(visible.every((id) => !uses.get(id).cpu || uses.get(id).cpu.includes('picorv32')),
    'every shown artifact uses cpu=picorv32 or no cpu at all')
  await page.getByLabel("also hide artifacts that don't use these keys").check()
  const strict = await page.locator('g.node').count()
  check(strict < pico && await page.locator('g.node', { hasText: /^elf/ }).count() === 0, `strict mode also hides cpu-independent artifacts (${strict})`)
  check((await page.locator('.toolbar .filter-btn').innerText()).includes('1'), 'the Filter button counts active filters')
  await page.locator('.toolbar').getByRole('button', { name: 'Clear filters' }).click()
  await page.getByLabel("also hide artifacts that don't use these keys").uncheck().catch(() => {})
  check(await page.locator('g.node').count() === all, 'clearing filters restores the graph')

  // shift-click hides what a chip or pill matches; a plain click on a hidden one shows it again
  const kindChip = page.locator('[aria-label="Kind filter"] .chip', { hasText: /^elf/ })
  await kindChip.click({ modifiers: ['Shift'] })
  const noElf = await page.locator('g.node').count()
  check(noElf < all && await page.locator('g.node', { hasText: /^elf/ }).count() === 0 &&
    await kindChip.evaluate((b) => b.classList.contains('not')), `shift-click on a kind hides it (${all} → ${noElf})`)
  const stalePill = page.locator('.pill', { hasText: 'stale' })
  await stalePill.click({ modifiers: ['Shift'] })
  check(await page.locator('g.node.t-warn').count() === 0 && await page.locator('g.node').count() < noElf,
    'shift-click on a status pill hides that status too')
  check((await page.locator('.toolbar .filter-btn').innerText()).includes('2'), 'the Filter button counts hidden chips')
  const picoChip = pf.locator('.prow', { has: page.locator('code.pkey', { hasText: /^cpu$/ }) }).getByRole('button', { name: /picorv32/ })
  await picoChip.click({ modifiers: ['Shift'] })
  const shownIds = await page.locator('g.node').evaluateAll((gs) => gs.map((g) => g.getAttribute('data-id')))
  check(shownIds.length > 0 && shownIds.every((id) => !(uses.get(id).cpu ?? []).includes('picorv32')),
    `shift-click on a variant hides what uses it (${shownIds.length} left)`)
  await kindChip.click()
  await stalePill.click()
  await picoChip.click()
  check(await page.locator('g.node').count() === all && await page.locator('.chip.not, .pill.not').count() === 0,
    'a plain click on a hidden chip shows it again')

  // command line: a build job, and an error with a suggestion
  await page.fill('#cmd', 'get cylces')
  await page.keyboard.press('Enter')
  await page.waitForSelector('.cmd-error')
  check((await page.locator('.cmd-error').innerText()).includes("did you mean 'cycles'"), 'command line shows errors with suggestions')
  await page.fill('#cmd', 'get cycles sw.bench=dhrystone cpu=picorv32')
  await page.keyboard.press('Enter')
  await page.waitForSelector('.job.s-running, .job.s-done')
  await page.waitForSelector('.job.s-done', { timeout: 15000 })
  check((await page.locator('.job').first().innerText()).includes('built'), 'build job runs and reports built artifacts')

  // its result: a row per point, linked to the graph
  const row = page.locator('.job').first().locator('[data-testid=results] .res').first()
  await row.waitFor()
  const rowId = await row.getAttribute('data-id')
  check(!!rowId && (await row.innerText()).includes('cycles') && await row.locator('.badge').innerText() === 'built',
    'the result lists the point, its status and its fields')
  check(await page.locator(`g.node.hl[data-id="${rowId}"]`).count() === 1, 'a finished get lights up its node in the graph')
  const graphBox = await page.locator('[data-testid=graph]').boundingBox()
  await page.waitForTimeout(500)   // the glide
  const nb2 = await page.locator(`g.node[data-id="${rowId}"]`).boundingBox()
  const inView = (b) => b && b.x >= graphBox.x && b.x + b.width <= graphBox.x + graphBox.width && b.y >= graphBox.y && b.y + b.height <= graphBox.y + graphBox.height
  check(inView(nb2), 'and brings it into view')
  await page.waitForTimeout(2600)   // the flash is over
  await row.hover()
  check(await page.locator(`g.node.hl[data-id="${rowId}"]`).count() === 1 && await page.locator('g.node.hl').count() === 1,
    'hovering a result row lights up its node')
  check(await page.locator('.chip.val.hl', { hasText: 'dhrystone' }).count() === 1, 'and its values among the filters')
  await page.mouse.move(graphBox.x + 5, graphBox.y + graphBox.height - 5)   // pan the node away, then click the row
  await page.mouse.down(); await page.mouse.move(graphBox.x + 5 - 900, graphBox.y + graphBox.height - 5, { steps: 6 }); await page.mouse.up()
  await row.click()
  await page.waitForTimeout(500)
  check(inView(await page.locator(`g.node[data-id="${rowId}"]`).boundingBox()) && await page.locator(`g.node.sel[data-id="${rowId}"]`).count() === 1,
    'clicking a result row selects its node and centers the graph on it')
  check(await row.evaluate((r) => r.classList.contains('sel')), 'the selected node marks its result row')
  await shot(page, 'desktop-job-result')
  await page.fill('#cmd', 'show elf sw.bench=median')
  await page.keyboard.press('Enter')
  await page.waitForFunction(() => document.querySelector('.job')?.textContent?.includes('nothing was built'), null, { timeout: 15000 })
  check((await page.locator('.job').first().locator('.res .badge').innerText()) !== '' && await page.locator('.job').first().locator('details.raw').count() === 1,
    'show lists its planned result, with the text output folded away')

  // composer: plan a request
  await page.getByRole('button', { name: '+ New' }).click()
  await page.selectOption('#composer-target', 'elf')
  await page.locator('.sheet .group', { hasText: 'sw' }).getByRole('button', { name: 'median', exact: true }).click()
  await page.fill('#in-sw\\.flags', '-O3')
  const line = await page.locator('[data-testid=composer-line]').innerText()
  check(line === 'xflow get elf sw.bench=median sw.flags=-O3', `composer builds the command line (${line})`)
  await shot(page, 'desktop-composer')
  await page.getByRole('button', { name: 'Plan' }).click()
  await page.waitForSelector('.requests li', { hasText: 'sw.flags=-O3' })
  check(true, 'planning from the composer adds the request to the graph')

  // an action, with its own log
  await page.getByRole('button', { name: '+ New' }).click()
  await page.getByRole('tab', { name: 'Run an action' }).click()
  await page.getByRole('button', { name: 'Run', exact: true }).last().click()
  await page.waitForSelector('.job.s-done >> text=do report', { timeout: 15000 })
  await page.locator('.job', { hasText: 'do report' }).getByRole('button', { name: 'Action log' }).click()
  await page.waitForFunction(() => document.querySelector('[data-testid=log] pre')?.textContent?.includes('cycles:'))
  check(true, 'actions run and their output is readable')

  // panes: collapse, expand, resize; theme toggle
  await page.getByRole('button', { name: 'Collapse Browse' }).click()
  check(await page.locator('.pane.left .rail').count() === 1, 'left pane collapses to a rail')
  await page.getByRole('button', { name: 'Expand Browse' }).click()
  const r = await page.locator('.pane.right').boundingBox()
  const handle = await page.locator('.resizer').nth(1).boundingBox()
  await page.mouse.move(handle.x + 2, handle.y + 200)
  await page.mouse.down()
  await page.mouse.move(handle.x - 120, handle.y + 200, { steps: 5 })
  await page.mouse.up()
  const r2 = await page.locator('.pane.right').boundingBox()
  check(Math.abs(r2.width - r.width - 120) < 8, `right pane resizes (${r.width} → ${r2.width})`)
  await page.getByRole('button', { name: /^Theme/ }).click()
  await page.waitForFunction(() => document.documentElement.dataset.theme === 'light', null, { timeout: 2000 }).catch(() => {})
  check(await page.evaluate(() => document.documentElement.dataset.theme) === 'light', 'theme toggle sets an explicit theme')
  await shot(page, 'desktop-light')
  check(errors.length === 0, `light: no console errors ${errors}`)
  await ctx.close()
}

async function phone(browser, url, scheme) {
  const ctx = await browser.newContext({ ...devices['iPhone 13'], colorScheme: scheme })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(String(e)))
  await page.goto(url)
  await page.waitForSelector('g.node')
  await noOverflow(page, `${scheme} phone graph`)
  check(await page.locator('nav.tabs button').count() === 3, `${scheme} phone: tab bar with three panes`)
  await page.locator('g.node', { hasText: 'elf' }).first().tap()
  await page.waitForSelector('.popover.pinned')
  await shot(page, `phone-${scheme}-popover`)
  await page.locator('.popover').getByRole('button', { name: 'Details' }).click()
  await page.waitForSelector('[data-testid=details]')
  check(true, `${scheme} phone: tap, popover, details`)
  await noOverflow(page, `${scheme} phone browse`)
  await shot(page, `phone-${scheme}-browse`)
  await page.getByRole('button', { name: 'Graph' }).click()
  const before = await page.locator('g.node').count()
  await page.locator('.toolbar .filter-btn').click()
  await page.waitForSelector('.sheet[aria-label=Filters]')
  await page.locator('.sheet [aria-label="Point filter"] .prow', { has: page.locator('code.pkey', { hasText: /^cpu$/ }) }).getByRole('button', { name: /picorv32/ }).click()
  await noOverflow(page, `${scheme} phone filter sheet`)
  await shot(page, `phone-${scheme}-filters`)
  await page.locator('.sheet').getByRole('button', { name: 'Show', exact: true }).click()
  const after = await page.locator('g.node').count()
  check(after > 0 && after < before, `${scheme} phone: filter sheet narrows the graph (${before} → ${after})`)
  await page.locator('.toolbar').getByRole('button', { name: 'Clear filters' }).click()
  await page.getByRole('button', { name: 'Jobs' }).click()
  await page.waitForSelector('[data-testid=jobs]')
  await noOverflow(page, `${scheme} phone jobs`)
  await shot(page, `phone-${scheme}-jobs`)
  await page.getByRole('button', { name: 'Graph' }).click()
  await page.getByRole('button', { name: '+ New' }).click()
  await page.waitForSelector('.sheet')
  const sheet = await page.locator('.sheet').boundingBox()
  check(sheet.width <= 390 && sheet.x >= 0, `${scheme} phone: composer fits the screen`)
  await noOverflow(page, `${scheme} phone composer`)
  await shot(page, `phone-${scheme}-composer`)
  check(errors.length === 0, `${scheme} phone: no page errors ${errors}`)
  await ctx.close()
}

;(async () => {
  const proj = project()
  const { srv, url } = await serve(proj)
  const browser = await chromium.launch()
  try {
    if (SHOTS) fs.mkdirSync(SHOTS, { recursive: true })
    await desktop(browser, url, 'light')
    await desktop(browser, url, 'dark')
    await phone(browser, url, 'light')
    await phone(browser, url, 'dark')
  } catch (e) {
    console.log('FAIL', e.message)
    failures++
  } finally {
    await browser.close()
    srv.kill()
    fs.rmSync(path.dirname(proj), { recursive: true, force: true })
  }
  console.log(failures ? `${failures} check(s) failed` : 'all checks passed')
  process.exit(failures ? 1 : 0)
})()
