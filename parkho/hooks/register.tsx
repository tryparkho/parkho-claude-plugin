import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { ActResult, Applied, Card, ChangeEntry, ConsentCard, Figure, OfferCard, Tile, TrialCard, View } from '../types'

// Parkho's band above the prompt (#18): Parkho's main surface. One card at a time, as boxes with buttons, and the
// one-time consent question as its own small card under it.
//
// What it shows comes from `python3 lib/card.py --json --band`, read-only from the store: the fix offer session
// start chose in this session, else the verdict; nothing at all when there is neither. `--band` also touches a file
// beside the store, so the next session start knows the band draws and prints no line of its own. The offer card:
// a header row, a title in plain words, three tiles (Happens, Costs you, You'd gain: a big number and its unit), a
// badge (Not tested yet / Tested on 3 of your requests), and Apply (or Write the fix) · See the change · Not now.
// The details (the exact diff, the evidence, how it was tested, Try for 2 weeks, Ignore) are in the See the change
// pane; the card's Apply opens that pane (the diff on top) and only the pane's Apply writes (#12 rule 2). Every button runs the same script (`--act <action> --key <key>`): Apply and Undo the applier /parkho:apply
// runs, Not now and Ignore a line in the store's pending file for the next digest. Once a 2-week trial's result is
// due (#19), its card has Keep (Apply) and Drop. Claude Code 2.1.287+ only; without mods, one short session-start
// line and /parkho:apply do the same work. No network. VS Code ignores a Button's role and variant: the labels say
// it all.

type $ = EngineInterface

const CHANGE = 'parkho-change'
const CHANGES = 'parkho-changes'
// Change a shape tag when the value's fields change: it declines what an earlier version stored.
const view = atom({ plugin: 'parkho', key: 'view' } as const, null, { shape: 'view-2' })
const loads = atom({ plugin: 'parkho', key: 'loads' } as const, 0)
const isHidden = atom({ plugin: 'parkho', key: 'isHidden' } as const, false)
const applied = atom({ plugin: 'parkho', key: 'applied' } as const, null, { shape: 'applied-1' })

async function card($: $, args: string[]): Promise<unknown> {
  const env = await $.process.hookEnv() // CLAUDE_PLUGIN_DATA (the store) and the session's id
  const ran = await $.process.run(['python3', `${$.plugin.root}/lib/card.py`, ...args], { env, timeoutMs: 20000 })
  return JSON.parse(ran.stdout)
}

async function load($: $): Promise<void> {
  try {
    const got = (await card($, ['--json', '--band'])) as View
    await update($, view, () => got)
  } catch {
    // no store, no python3, a store being rebuilt: nothing drawn
  } finally {
    await update($, loads, n => n + 1)
  }
}

async function act($: $, action: string, key: string): Promise<void> {
  let out: ActResult
  try {
    out = (await card($, ['--act', action, '--key', key])) as ActResult
  } catch {
    out = { ok: false, text: 'Parkho could not do that. /parkho:apply does the same.' }
  }
  $.ui.toast(out.text)
  if (!out.ok) {
    return
  }
  if (action === 'apply' || action === 'keep') {
    await update($, applied, () => ({ key, path: out.path ?? '' }))
  } else if (action === 'undo') {
    await update($, applied, () => null)
  }
  await $.ui.close({ id: CHANGE }).catch(() => undefined)
  await load($) // the next card, if there is one
}

function fileName(path: string): string {
  return path.split('/').filter(Boolean).pop() ?? path
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    void load($)

    return started
  })

  // The session-start line may be recorded just after the first load: look once more when the first turn ends.
  on('turn.complete', async ($, e, next) => {
    if ((await read($, loads)) === 1 && !(await read($, view))?.card) {
      void load($)
    }

    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey || (await read($, isHidden))) {
      return next(e)
    }
    const { Box, Button, Text } = $.ui.resolve(e)
    const done = await read($, applied)
    if (done) {
      return (
        <Box flexDirection="row" gap={1}>
          <Text dimColor>Parkho applied the fix to {fileName(done.path)}.</Text>
          <Button key="undo" label="Undo" onPress={() => act($, 'undo', done.key)} />
        </Box>
      )
    }
    const got = await read($, view)
    const shown: Card | null = got?.card ?? null
    const consent: ConsentCard | null = got?.consent ?? null
    if (!shown && !consent) {
      return next(e)
    }
    // A tile: its label, a big number with a short unit, and a smaller line under it
    const tile = (f: Figure) => (
      <Box key={`tile-${f.label}`} flexDirection="column" borderStyle="round" paddingX={1} flexGrow={1}>
        <Text dimColor>{f.label}</Text>
        <Box flexDirection="row" gap={1}>
          <Text bold size="title">{f.value}</Text>
          <Text>{f.unit}</Text>
        </Box>
        {f.more ? <Text dimColor size="footnote">{f.more}</Text> : null}
      </Box>
    )
    const textTile = (t: Tile) => (
      <Box key={`tile-${t.label}`} flexDirection="column" borderStyle="round" paddingX={1} flexGrow={1}>
        <Text dimColor>{t.label}</Text>
        <Text bold>{t.value}</Text>
      </Box>
    )
    const consentCard = consent ? (
      <Box key="consent" flexDirection="row" gap={1} borderStyle="round" paddingX={1} flexWrap="wrap">
        <Text>{consent.title}</Text>
        <Button key="allow" label="Allow" variant="primary" onPress={() => act($, 'allow', consent.key)} />
        <Button key="consent-not-now" label="Not now" role="dismiss" onPress={() => act($, 'not_now', consent.key)} />
      </Box>
    ) : null
    let main = null
    if (shown?.kind === 'verdict') {
      main = (
        <Box key="card" flexDirection="column" borderStyle="round" paddingX={1}>
          <Text bold>{shown.head}</Text>
          <Text>{shown.title}</Text>
          <Box flexDirection="row" gap={1}>{shown.tiles.map(textTile)}</Box>
          <Box flexDirection="row" gap={1}>
            <Button key="changes" label="See your changes" variant="primary"
              onPress={() => $.ui.open({ id: CHANGES, title: 'Parkho: your changes' })} />
            <Button key="close" label="Close" role="dismiss" onPress={() => update($, isHidden, () => true)} />
          </Box>
        </Box>
      )
    } else if (shown?.kind === 'trial') {
      const trial: TrialCard = shown
      main = (
        <Box key="card" flexDirection="column" borderStyle="round" paddingX={1}>
          <Text bold>{trial.head}</Text>
          <Text>{trial.title}</Text>
          <Text dimColor>The line tried: {trial.text}</Text>
          <Box flexDirection="row" gap={1}>
            <Button key="keep" label="Keep" variant="primary" onPress={() => act($, 'keep', trial.key)} />
            <Button key="drop" label="Drop" role="dismiss" onPress={() => act($, 'drop', trial.key)} />
          </Box>
        </Box>
      )
    } else if (shown?.kind === 'offer') {
      const offer: OfferCard = shown
      main = (
        <Box key="card" flexDirection="column" borderStyle="round" paddingX={1}>
          <Box flexDirection="row" justifyContent="space-between" gap={2}>
            <Text bold>{offer.head}</Text>
            <Text color={offer.badge === 'Not tested yet' ? 'warning' : 'success'}>{offer.badge}</Text>
          </Box>
          <Text>{offer.plain}</Text>
          <Box flexDirection="row" gap={1}>{offer.boxes.map(tile)}</Box>
          <Box flexDirection="row" gap={1}>
            {offer.ready ? (
              // #12 rule 2: Apply writes one keystroke after the exact change is shown, so the band's Apply opens
              // See the change (the diff on top), whose own Apply writes
              <Button key="apply" label="Apply" variant="primary"
                onPress={() => $.ui.open({ id: CHANGE, title: 'Parkho: the change' })} />
            ) : (
              <Button key="draft" label="Write the fix" variant="primary"
                onPress={() => $.command.run({ command: 'parkho:apply-fix', args: offer.ref })} />
            )}
            <Button key="see" label="See the change"
              onPress={() => $.ui.open({ id: CHANGE, title: 'Parkho: the change' })} />
            <Button key="not-now" label="Not now" role="dismiss" onPress={() => act($, 'not_now', offer.key)} />
          </Box>
        </Box>
      )
    }
    return (
      <Box flexDirection="column">
        {main}
        {consentCard}
      </Box>
    )
  })

  // See the change: the exact diff Apply writes, the evidence for each case, and how it was tested.
  on('ui.render', { component: 'Pane', requestId: CHANGE }, async ($, e) => {
    const { Box, Button, Code, Text } = $.ui.resolve(e)
    const shown = (await read($, view))?.card
    if (!shown || shown.kind !== 'offer') {
      return <Text dimColor>Nothing to show: Parkho has no fix waiting for you in this session.</Text>
    }
    const change = shown.change
    return (
      <Box flexDirection="column" gap={1}>
        {change ? (
          <Box flexDirection="column">
            <Text bold>The change: {change.fix_type ?? 'fix'} in {change.target}</Text>
            <Code source={change.diff} format="diff" />
            {change.reason ? <Text dimColor>Why this fix: {change.reason}</Text> : null}
            {change.conflicts.map(c => (
              <Text key={`conflict-${c}`} color="warning">It may contradict: {c}</Text>
            ))}
          </Box>
        ) : (
          <Text dimColor>No change proposed yet: /parkho:apply-fix {shown.ref} writes it with you.</Text>
        )}
        <Box flexDirection="row" gap={1}>
          {shown.ready ? (
            <Button key="pane-apply" label="Apply" variant="primary" onPress={() => act($, 'apply', shown.key)} />
          ) : (
            <Button key="pane-draft" label="Write the fix" variant="primary"
              onPress={() => $.command.run({ command: 'parkho:apply-fix', args: shown.ref })} />
          )}
          {shown.ready && shown.trial ? (
            <Button key="pane-trial" label="Try for 2 weeks" onPress={() => act($, 'trial', shown.key)} />
          ) : null}
          <Button key="pane-not-now" label="Not now" onPress={() => act($, 'not_now', shown.key)} />
          <Button key="pane-never" label="Ignore" onPress={() => act($, 'never', shown.key)} />
        </Box>
        <Box flexDirection="column">
          <Text bold>{shown.head}</Text>
          <Text>{shown.plain}</Text>
          <Text dimColor>{shown.title}</Text>
          {shown.tiles.map(t => (
            <Text key={`pane-tile-${t.label}`}>{t.label}: {t.value}</Text>
          ))}
        </Box>
        <Box flexDirection="column">
          <Text bold>The evidence</Text>
          {shown.cases.map(c => (
            <Text key={`case-${c.ref}`}>{[c.when, c.ref].filter(Boolean).join(' ')}: {c.text}</Text>
          ))}
        </Box>
        <Box flexDirection="column">
          <Text bold>How it was tested</Text>
          <Text>{shown.how_tested ?? shown.tested}</Text>
        </Box>
      </Box>
    )
  })

  // Your changes: the scorecard's order, a progress bar for each change still measuring, Roll back or Archive.
  on('ui.render', { component: 'Pane', requestId: CHANGES }, async ($, e) => {
    const { Box, Button, Progress, Text } = $.ui.resolve(e)
    const list: ChangeEntry[] = (await read($, view))?.changes ?? []
    if (list.length === 0) {
      return <Text dimColor>No changes to your setup measured yet.</Text>
    }
    return (
      <Box flexDirection="column" gap={1}>
        {list.map(c => (
          <Box key={`change-${c.id}`} flexDirection="column">
            <Text bold>{c.head}</Text>
            <Text dimColor>{c.when} · {c.scope} · by {c.by}</Text>
            {c.lines.map((line, i) => (
              <Text key={`line-${c.id}-${i}`}>{line}</Text>
            ))}
            {c.progress ? (
              <Progress label="Measuring" value={c.progress.value ?? undefined} max={c.progress.max ?? undefined}
                valueText={c.progress.text} />
            ) : null}
            {c.action ? (
              <Button key={`act-${c.id}`} label={c.action.label}
                onPress={() => $.command.run({ command: 'parkho:apply-fix', args: c.action?.key ?? '' })} />
            ) : null}
          </Box>
        ))}
      </Box>
    )
  })
}
