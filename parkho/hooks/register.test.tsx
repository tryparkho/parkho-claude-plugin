import { expect, test } from 'claude-code/testing'

// Parkho's band (#18). The hooks here stand for the engine: process.run answers what lib/card.py would print
// (lib/card.py's own tests check those answers against a real store), so these check what the band draws and
// what each button runs.

const BAND = { plugin: 'parkho', component: 'AbovePrompt', props: {} } as any
const PANE = (requestId: string) =>
  ({
    plugin: 'parkho',
    component: 'Pane',
    requestId,
    props: { title: 'Parkho', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} },
  }) as any
const SURFACES = ['terminal', 'desktop'] as const

const DIFF = '--- /r/api/CLAUDE.md\n+++ /r/api/CLAUDE.md\n@@ -1,1 +1,3 @@\n # api\n+\n+Release with `make release`.\n'
const OFFER = {
  kind: 'offer', key: 'claude_md:same_commands:3f2a9c1d', ref: '3f2a', ready: true,
  head: 'Parkho · fix ready · api', title: 'You run the same release steps by hand',
  tiles: [
    { label: 'Happens', value: '9 runs a month' },
    { label: 'Costs you', value: '2 step-ins a run · $0.40 at API prices · 4 min of Claude\'s time' },
    { label: "You'd gain", value: '~18 fewer step-ins a month (likely 12 to 25)' },
  ],
  plain: 'You run the same commands by hand',
  boxes: [
    { label: 'Happens', value: '9', unit: 'runs a month', more: '' },
    { label: 'Costs you', value: '2', unit: 'step-ins a run', more: '$0.40 at API prices · 4 min of Claude\'s time' },
    { label: "You'd gain", value: '~18', unit: 'fewer step-ins a month', more: '~$3.60 at API prices' },
  ],
  badge: 'Not tested yet', repo: 'api',
  gain: '~18 fewer step-ins a month', tested: 'Not tested yet: the gain is a forecast from your history alone.',
  command: 'parkho:apply',
  change: { fix_type: 'claude_md', target: '/r/api/CLAUDE.md', reason: 'the same steps each release', diff: DIFF, conflicts: [] },
  cases: [{ ref: 's1@3', when: '2026-12-01', text: '2 step-ins · 0 errors · 4 min of Claude\'s time' }],
  how_tested: null,
}
const VERDICT = {
  kind: 'verdict', verdict: 'Helps', change_id: 'abc', head: 'Parkho · your fix helps',
  title: 'Your fix helps: Parkho\'s fix CLAUDE.md line "Release with `make release`." (repo api)',
  tiles: [
    { label: 'So far', value: '~6 fewer step-ins a month' },
    { label: 'Predicted', value: '~18 fewer step-ins a month' },
    { label: 'Other runs', value: '2 → 2 step-ins a run' },
  ],
  per_run: 'per run: 1 fewer step-in', runs: '5 runs before, 6 after',
}
const CHANGES = [
  { id: 'aaaa1111', when: '2026-12-01', head: 'CLAUDE.md line added "Lint first."', scope: 'repo web', by: 'Parkho fix x',
    verdict: 'Hurts', lines: ['Hurts (5 before, 6 after, on runs like the fix\'s)'], progress: null,
    action: { label: 'Roll back', key: 'rollback:hurts:12345678' } },
  { id: 'bbbb2222', when: '2026-12-02', head: 'skill added deploy', scope: 'global', by: 'you',
    verdict: 'Measuring', lines: ['Measuring (5 before, 2 after)'], progress: { value: 2, max: 7, text: '2 of about 7 runs' },
    action: null },
]

type Reply = { card: unknown; consent?: unknown; changes: unknown[] }

/** The engine beneath the band: card.py's answers, and a record of every call the band makes. */
function engine(on: any, view: Reply, acts: Record<string, unknown> = {}) {
  let loaded = () => {}
  const seen = {
    argv: [] as string[][], toasts: [] as string[], opened: [] as string[], commands: [] as string[],
    /** Settles when the band has read card.py's answer next (it reads in the background after session start). */
    load: null as unknown as Promise<void>,
  }
  const arm = () => { seen.load = new Promise<void>(resolve => { loaded = resolve }) }
  arm()
  on('state.set', (_: any, e: any, next: any) => {
    const out = next(e)
    if (e.plugin === 'parkho' && e.key === 'loads') { Promise.resolve(out).then(() => { loaded(); arm() }) }
    return out
  })
  on('process.hookEnv', () => ({ value: { CLAUDE_PLUGIN_DATA: '/tmp/parkho-test', CLAUDE_CODE_SESSION_ID: 's1' } }))
  on('process.run', (_: any, e: any) => {
    seen.argv.push([...e.argv])
    const act = e.argv[e.argv.indexOf('--act') + 1]
    const out = e.argv.includes('--json') ? view : acts[act] ?? { ok: true, text: `${act} done` }
    return { value: { exitCode: 0, stdout: JSON.stringify(out) + '\n', stderr: '' } }
  })
  on('ui.toast', (_: any, e: any) => { seen.toasts.push(e.text); return { value: undefined } })
  on('ui.open', (_: any, e: any) => { seen.opened.push(e.id); return { value: { isPlaced: true } } })
  on('ui.close', () => ({ value: undefined }))
  on('command.run', (_: any, e: any) => { seen.commands.push(`${e.command} ${e.args ?? ''}`.trim()); return { text: 'ok' } })
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  return seen
}

async function start($: any, seen: { load: Promise<void> }) {
  const loading = seen.load
  await $.session.start({ cwd: '/r/api', surface: 'terminal', isInteractive: true })
  await loading
}

test('nothing is drawn when there is no offer or verdict', async ($, on) => {
  on('ui.render', ($: any, e: any) => { const { Text } = $.ui.resolve(e); return <Text>engine</Text> })
  const seen = engine(on, { card: null, changes: [] })
  await start($, seen)
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect(await ui.find({ type: 'Button' })).toBeUndefined()
    expect((await ui.find({ type: 'Text' }))?.text).toBe('engine')
    await ui.unmount()
  }
  expect(seen.argv[0]!.slice(-2)).toEqual(['--json', '--band'])  // --band: session start then prints no line
  expect(seen.argv[0]![1]!.endsWith('/lib/card.py')).toBe(true)
})

test('the offer card draws as boxes: header, a plain title, three tiles, a badge and three buttons', async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] })
  await start($, seen)
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /fix ready/ }))?.text).toBe('Parkho · fix ready · api')
    expect(await ui.find({ type: 'Text', text: 'You run the same commands by hand' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /release steps/ })).toBeUndefined()  // the detector's words: in the pane
    for (const label of ['Happens', 'Costs you', "You'd gain"]) {
      expect(await ui.find({ type: 'Text', text: label })).toBeDefined()
    }
    expect(await ui.find({ type: 'Text', text: '~18' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: 'fewer step-ins a month' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /^\$0\.40 at API prices/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: 'Not tested yet' })).toBeDefined()
    expect((await ui.find({ key: 'apply' }))?.props?.variant).toBe('primary')
    expect((await ui.find({ key: 'see' }))?.props?.label).toBe('See the change')
    expect((await ui.find({ key: 'not-now' }))?.props?.role).toBe('dismiss')
    expect(await ui.find({ key: 'trial' })).toBeUndefined()   // in the pane
    expect(await ui.find({ type: 'Code' })).toBeUndefined()   // the diff: in the pane
    expect(await ui.find({ key: 'allow' })).toBeUndefined()   // no consent question inside the offer
    await ui.unmount()
  }
})

test('a tested offer says so on its badge', async ($, on) => {
  const seen = engine(on, { card: { ...OFFER, badge: 'Tested on 3 of your requests' }, changes: [] })
  await start($, seen)
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: 'Tested on 3 of your requests' })).toBeDefined()
  await ui.unmount()
})

test("the card's Apply never writes: it opens See the change, the diff on top, whose Apply writes", async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] })
  await start($, seen)
  const band = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await band.press({ key: 'apply' })
  expect(seen.argv.some(a => a.includes('--act'))).toBe(false)
  expect(seen.opened).toEqual(['parkho-change'])
  await band.unmount()
  for (const surface of SURFACES) {
    const pane = await $.ui.mount({ ...PANE('parkho-change'), surface })
    expect((await pane.find({ type: 'Code' }))?.props?.source).toBe(DIFF)
    const texts = (await pane.findAll({ type: 'Text' })).map((x: any) => String(x.text))
    const first = texts.findIndex(x => /^The change:/.test(x))
    expect(first).toBeGreaterThan(-1)
    expect(first).toBeLessThan(texts.findIndex(x => /release steps/.test(x)))  // the change on top
    expect((await pane.find({ key: 'pane-apply' }))?.props?.label).toBe('Apply')
    await pane.unmount()
  }
})

test("the pane's Apply runs the applier with the offer key, toasts, and leaves an Undo for the session", async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] }, { apply: { ok: true, text: 'Applied. Parkho measures it on your next runs like these.', path: '/r/api/CLAUDE.md' } })
  await start($, seen)
  const ui = await $.ui.mount({ ...PANE('parkho-change'), surface: 'terminal' })
  await ui.press({ key: 'pane-apply' })
  const act = seen.argv.find(a => a.includes('--act'))!
  expect(act.slice(-4)).toEqual(['--act', 'apply', '--key', OFFER.key])
  expect(seen.toasts).toEqual(['Applied. Parkho measures it on your next runs like these.'])
  await ui.unmount()
  const after = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await after.find({ key: 'apply' })).toBeUndefined()
  await after.press({ key: 'undo' })
  expect(seen.argv.find(a => a.includes('undo'))!.slice(-4)).toEqual(['--act', 'undo', '--key', OFFER.key])
  await after.unmount()
})

test('Not now runs the same script with the offer key', async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] })
  await start($, seen)
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await ui.press({ key: 'not-now' })
  expect(seen.argv.find(a => a.includes('--act'))!.slice(-4)).toEqual(['--act', 'not_now', '--key', OFFER.key])
  await ui.unmount()
})

test('See the change opens a pane with the diff, the evidence and how it was tested; Ignore is there', async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] })
  await start($, seen)
  const band = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await band.press({ key: 'see' })
  expect(seen.opened).toEqual(['parkho-change'])
  await band.unmount()
  for (const surface of SURFACES) {
    const pane = await $.ui.mount({ ...PANE('parkho-change'), surface })
    const code = await pane.find({ type: 'Code' })
    expect(code?.props?.format).toBe('diff')
    expect(code?.props?.source).toBe(DIFF)
    expect(await pane.find({ type: 'Text', text: /s1@3/ })).toBeDefined()
    expect(await pane.find({ type: 'Text', text: /release steps/ })).toBeDefined()
    expect(await pane.find({ type: 'Text', text: /^Not tested yet/ })).toBeDefined()
    expect((await pane.find({ key: 'pane-never' }))?.props?.label).toBe('Ignore')
    await pane.unmount()
  }
  const pane = await $.ui.mount({ ...PANE('parkho-change'), surface: 'terminal' })
  await pane.press({ key: 'pane-never' })
  expect(seen.argv.find(a => a.includes('never'))!.slice(-4)).toEqual(['--act', 'never', '--key', OFFER.key])
  await pane.unmount()
})

test('an offer with no draft runs /parkho:apply-fix with its ref', async ($, on) => {
  const seen = engine(on, { card: { ...OFFER, ready: false, head: 'Parkho · fix found · api', command: 'parkho:apply-fix', change: null }, changes: [] })
  await start($, seen)
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ key: 'apply' })).toBeUndefined()
  expect((await ui.find({ key: 'draft' }))?.props?.label).toBe('Write the fix')
  await ui.press({ key: 'draft' })
  expect(seen.commands).toEqual(['parkho:apply-fix 3f2a'])
  await ui.unmount()
})

test('the benefit card has its tiles and opens Your changes, with progress and Roll back', async ($, on) => {
  const seen = engine(on, { card: VERDICT, changes: CHANGES })
  await start($, seen)
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect(await ui.find({ type: 'Text', text: /^Your fix helps/ })).toBeDefined()
    for (const label of ['So far', 'Predicted', 'Other runs']) {
      expect(await ui.find({ type: 'Text', text: label })).toBeDefined()
    }
    expect(await ui.find({ key: 'changes' })).toBeDefined()
    await ui.unmount()
  }
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await ui.press({ key: 'changes' })
  expect(seen.opened).toEqual(['parkho-changes'])
  await ui.unmount()
  for (const surface of SURFACES) {
    const pane = await $.ui.mount({ ...PANE('parkho-changes'), surface })
    // A surface draws a Progress as its own elements (the terminal: a label and a bar of Boxes): found by its words
    expect((await pane.find({ type: 'Text', text: /^2 of about 7 runs$/ }))?.text).toBe('2 of about 7 runs')
    expect(await pane.find({ type: 'Text', text: /^Measuring/ })).toBeDefined()
    expect(await pane.find({ key: 'act-aaaa1111' })).toBeDefined()
    await pane.unmount()
  }
  const pane = await $.ui.mount({ ...PANE('parkho-changes'), surface: 'terminal' })
  await pane.press({ key: 'act-aaaa1111' })
  expect(seen.commands).toEqual(['parkho:apply-fix rollback:hurts:12345678'])
  await pane.unmount()
})

const CONSENT = { kind: 'consent', key: 'consent', head: 'Parkho · test fixes in the background?',
  title: 'Allow Parkho to test fixes in the background, up to 10 sessions a week? It uses your plan.', weekly: 10 }

test('the consent question is its own small card under the offer, with Allow and Not now', async ($, on) => {
  const seen = engine(on, { card: OFFER, consent: CONSENT, changes: [] })
  await start($, seen)
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect(await ui.find({ key: 'apply' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: CONSENT.title })).toBeDefined()
    expect((await ui.find({ key: 'allow' }))?.props?.variant).toBe('primary')
    expect((await ui.find({ key: 'consent-not-now' }))?.props?.label).toBe('Not now')
    await ui.unmount()
  }
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'allow' })
  expect(seen.argv.find(a => a.includes('--act'))!.slice(-4)).toEqual(['--act', 'allow', '--key', 'consent'])
  await ui.unmount()
})

test('the consent card draws alone when there is no offer', async ($, on) => {
  const seen = engine(on, { card: null, consent: CONSENT, changes: [] })
  await start($, seen)
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ key: 'allow' })).toBeDefined()
  await ui.press({ key: 'consent-not-now' })
  expect(seen.argv.find(a => a.includes('--act'))!.slice(-4)).toEqual(['--act', 'not_now', '--key', 'consent'])
  await ui.unmount()
})

test('a fix that can be tried has Try for 2 weeks in the change pane, which runs the trial action', async ($, on) => {
  const seen = engine(on, { card: { ...OFFER, trial: true }, changes: [] },
    { trial: { ok: true, text: 'Trying it for 2 weeks: added at session start in this repository, left out of 1 session in 5 at random. No file written.' } })
  await start($, seen)
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...PANE('parkho-change'), surface })
    expect((await ui.find({ key: 'pane-trial' }))?.props?.label).toBe('Try for 2 weeks')
    await ui.unmount()
  }
  const ui = await $.ui.mount({ ...PANE('parkho-change'), surface: 'terminal' })
  await ui.press({ key: 'pane-trial' })
  expect(seen.argv.find(a => a.includes('--act'))!.slice(-4)).toEqual(['--act', 'trial', '--key', OFFER.key])
  expect(seen.toasts[0]).toMatch(/^Trying it for 2 weeks/)
  await ui.unmount()
})

test('a fix that cannot be tried has no Try for 2 weeks', async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] })
  await start($, seen)
  const ui = await $.ui.mount({ ...PANE('parkho-change'), surface: 'terminal' })
  expect(await ui.find({ key: 'pane-trial' })).toBeUndefined()
  await ui.unmount()
})

const TRIAL = {
  kind: 'trial', key: OFFER.key, ref: '3f2a', head: 'Parkho · trial result · api',
  title: 'The 2-week trial helped (9 runs in 8 sessions with it, 3 runs in 2 sessions left out at random).',
  text: 'Release with `make release`.', verdict: 'Helps',
}

test('a trial result card draws Keep and Drop; Keep applies and leaves an Undo, Drop writes nothing', async ($, on) => {
  const seen = engine(on, { card: TRIAL, changes: [] }, {
    keep: { ok: true, text: 'Applied. Parkho measures it on your next runs like these.', path: '/r/api/CLAUDE.md' },
    drop: { ok: true, text: 'Dropped: the trial ended and nothing was written.' },
  })
  await start($, seen)
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect(await ui.find({ type: 'Text', text: /^The 2-week trial helped/ })).toBeDefined()
    expect((await ui.find({ key: 'keep' }))?.props?.variant).toBe('primary')
    expect((await ui.find({ key: 'drop' }))?.props?.role).toBe('dismiss')
    await ui.unmount()
  }
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await ui.press({ key: 'drop' })
  expect(seen.argv.find(a => a.includes('--act'))!.slice(-4)).toEqual(['--act', 'drop', '--key', OFFER.key])
  await ui.unmount()
  const again = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await again.press({ key: 'keep' })
  expect(seen.argv.find(a => a.includes('keep'))!.slice(-4)).toEqual(['--act', 'keep', '--key', OFFER.key])
  await again.unmount()
  const after = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await after.find({ key: 'undo' })).toBeDefined()
  await after.unmount()
})

test('a band answer that fails says so and draws nothing new', async ($, on) => {
  const seen = engine(on, { card: OFFER, changes: [] }, { apply: { ok: false, text: 'Not applied: the lines around the change are no longer there.' } })
  await start($, seen)
  const ui = await $.ui.mount({ ...PANE('parkho-change'), surface: 'terminal' })
  await ui.press({ key: 'pane-apply' })
  expect(seen.toasts).toEqual(['Not applied: the lines around the change are no longer there.'])
  await ui.unmount()
  const again = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await again.find({ key: 'undo' })).toBeUndefined()
  expect(await again.find({ key: 'apply' })).toBeDefined()
  await again.unmount()
})
