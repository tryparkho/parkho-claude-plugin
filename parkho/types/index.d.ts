// Parkho's band (hooks/register.tsx): what lib/card.py --json prints, and the values the band keeps for the session.

export type Tile = { label: string; value: string }

/** A band tile: a big number (`value`) with its short unit, and a smaller line under it (`more`, may be empty). */
export type Figure = { label: string; value: string; unit: string; more: string }

export type Case = { ref: string; when: string; text: string }

export type ProposedChange = {
  fix_type: string | null
  target: string
  reason: string
  diff: string
  conflicts: string[]
}

export type OfferCard = {
  kind: 'offer'
  key: string
  ref: string
  ready: boolean
  head: string
  /** The detector's own summary, for the pane. */
  title: string
  /** The band's title, in plain words. */
  plain: string
  /** Happens, Costs you, You'd gain, as text (the pane). */
  tiles: Tile[]
  /** The same as the band's tiles. */
  boxes: Figure[]
  /** "Not tested yet" or "Tested on 3 of your requests". */
  badge: string
  repo: string
  gain: string
  tested: string
  command: string
  change: ProposedChange | null
  cases: Case[]
  how_tested: string | null
  /** The fix can also be tried for 2 weeks without writing it (#19): a "Try for 2 weeks" button. */
  trial?: boolean
}

export type VerdictCard = {
  kind: 'verdict'
  verdict: string
  change_id: string
  head: string
  title: string
  tiles: Tile[]
  per_run: string | null
  runs: string
}

/** The one-time "allow background tests?" question, its own small card on the band (#16): Allow / Not now. */
export type ConsentCard = {
  kind: 'consent'
  key: string
  head: string
  title: string
  weekly?: number
}

/** A 2-week trial's result once it is due (#19): Keep (writes it, through Apply) / Drop (writes nothing). */
export type TrialCard = {
  kind: 'trial'
  key: string
  ref: string
  head: string
  title: string
  text: string
  verdict: string
}

export type Card = OfferCard | VerdictCard | TrialCard

export type ChangeEntry = {
  id: string
  when: string
  head: string
  scope: string
  by: string
  verdict: string | null
  lines: string[]
  progress: { value: number | null; max: number | null; text: string } | null
  action: { label: string; key: string } | null
}

export type View = { card: Card | null; consent: ConsentCard | null; changes: ChangeEntry[] }

export type Applied = { key: string; path: string }

export type ActResult = { ok: boolean; text: string; path?: string | null }

declare module 'claude-code' {
  interface PluginState {
    parkho: {
      view: Shaped<View | null>
      loads: number
      isHidden: boolean
      applied: Shaped<Applied | null>
    }
  }
}
