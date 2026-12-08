import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { ActResult, Applied, Card, ChangeEntry, OfferCard, Tile, TrialCard, View } from '../types'

// Parkho's band above the prompt (#18): one card at a time, with buttons.
//
// What it shows comes from `python3 lib/card.py --json`, read-only from the store: the fix offer the session-start
// line showed in this session, else the verdict it told; nothing at all when there is neither. Every button runs
// the same script (`--act <action> --key <key>`): Apply and Undo the applier /parkho:apply runs, Not now and Ignore
// a line in the store's pending file for the next digest. A CLAUDE.md fix can also be tried for 2 weeks (#19, Try
// for 2 weeks: nothing written); once the trial's result is due, its card has Keep (Apply) and Drop. Claude Code 2.1.287+ only; without mods, the
// session-start line and /parkho:apply do the same work. No network.

type $ = EngineInterface

const CHANGE = 'parkho-change'
const CHANGES = 'parkho-changes'
// Change a shape tag when the value's fields change: it declines what an earlier version stored.
const view = atom({ plugin: 'parkho', key: 'view' } as const, null, { shape: 'view-1' })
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
    const got = (await card($, ['--json'])) as View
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
    const { Box, Button, Code, Text } = $.ui.resolve(e)
    const done = await read($, applied)
    if (done) {
      return (
        <Box flexDirection="row" gap={1}>
          <Text dimColor>Parkho applied the fix to {fileName(done.path)}.</Text>
          <Button key="undo" label="Undo" onPress={() => act($, 'undo', done.key)} />
        </Box>
      )
    }
    const shown: Card | null = (await read($, view))?.card ?? null
    if (!shown) {
      return next(e)
    }
    const tiles = (list: Tile[]) => (
      <Box flexDirection="row" gap={2} flexWrap="wrap">
        {list.map(t => (
          <Box key={`tile-${t.label}`} flexDirection="column">
            <Text dimColor>{t.label}</Text>
            <Text>{t.value}</Text>
          </Box>
        ))}
      </Box>
    )
    if (shown.kind === 'consent') {
      return (
        <Box flexDirection="column">
          <Text bold>{shown.head}</Text>
          <Text>{shown.title}</Text>
          {shown.text ? <Text dimColor>{shown.text}</Text> : null}
          <Box flexDirection="row" gap={1}>
            <Button key="allow" label="Allow" variant="primary" onPress={() => act($, 'allow', shown.key)} />
            <Button key="not-now" label="Not now" role="dismiss" onPress={() => act($, 'not_now', shown.key)} />
          </Box>
        </Box>
      )
    }
    if (shown.kind === 'verdict') {
      return (
        <Box flexDirection="column">
          <Text bold>{shown.head}</Text>
          <Text>{shown.title}</Text>
          {tiles(shown.tiles)}
          <Text dimColor>{[shown.per_run, shown.runs].filter(Boolean).join(' · ')}</Text>
          <Box flexDirection="row" gap={1}>
            <Button key="changes" label="See your changes" variant="primary"
              onPress={() => $.ui.open({ id: CHANGES, title: 'Parkho: your changes' })} />
            <Button key="close" label="Close" role="dismiss" onPress={() => update($, isHidden, () => true)} />
          </Box>
        </Box>
      )
    }
    if (shown.kind === 'trial') {
      const trial: TrialCard = shown
      return (
        <Box flexDirection="column">
          <Text bold>{trial.head}</Text>
          <Text>{trial.title}</Text>
          <Text dimColor>The line tried: {trial.text}</Text>
          <Box flexDirection="row" gap={1}>
            <Button key="keep" label="Keep" variant="primary" onPress={() => act($, 'keep', trial.key)} />
            <Button key="drop" label="Drop" role="dismiss" onPress={() => act($, 'drop', trial.key)} />
          </Box>
        </Box>
      )
    }
    const offer: OfferCard = shown
    return (
      <Box flexDirection="column">
        <Text bold>{offer.head}</Text>
        <Text>{offer.title}</Text>
        {tiles(offer.tiles)}
        <Text dimColor>{offer.tested}</Text>
        {offer.ready && offer.change ? (
          // The exact change Apply writes, shown before Apply (#12 rule 2): Apply is one keystroke after it
          <Box flexDirection="column">
            <Text dimColor>The change: {offer.change.fix_type ?? 'fix'} in {offer.change.target}</Text>
            <Code source={offer.change.diff} format="diff" />
          </Box>
        ) : null}
        <Box flexDirection="row" gap={1}>
          {offer.ready ? (
            <Button key="apply" label="Apply" variant="primary" onPress={() => act($, 'apply', offer.key)} />
          ) : (
            <Button key="draft" label="Write the fix" variant="primary"
              onPress={() => $.command.run({ command: 'parkho:apply-fix', args: offer.ref })} />
          )}
          {offer.ready && offer.trial ? (
            <Button key="trial" label="Try for 2 weeks" onPress={() => act($, 'trial', offer.key)} />
          ) : null}
          <Button key="see" label={offer.ready ? 'See the change' : 'See why'}
            onPress={() => $.ui.open({ id: CHANGE, title: 'Parkho: the change' })} />
          <Button key="not-now" label="Not now" role="dismiss" onPress={() => act($, 'not_now', offer.key)} />
        </Box>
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
        <Box flexDirection="column">
          <Text bold>{shown.head}</Text>
          <Text>{shown.title}</Text>
          {shown.tiles.map(t => (
            <Text key={`pane-tile-${t.label}`}>{t.label}: {t.value}</Text>
          ))}
        </Box>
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
        <Box flexDirection="row" gap={1}>
          {shown.ready ? (
            <Button key="pane-apply" label="Apply" variant="primary" onPress={() => act($, 'apply', shown.key)} />
          ) : null}
          <Button key="pane-not-now" label="Not now" onPress={() => act($, 'not_now', shown.key)} />
          <Button key="pane-never" label="Ignore" onPress={() => act($, 'never', shown.key)} />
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
