// super-compact status bar for Claude Code (Claude Code shows it under the plugin's name): `claude-haiku-5-5 · −9k tokens · 8 messages · ▮▮▮▯▯ 60% to next save`.
//
// No logic about the conversation lives here: the Python core writes <home>/sessions/<session id>.json
// whenever the state changes (super_compact/statusfile.py), and this module only reads it and draws
// the line. Segments come from the `status_line` setting (plugin option first, then config.json).
import type { EngineInterface, Timer } from 'claude-code'

export type Status = {
  unsaved: { chars: number; tokens: number; messages: number }
  auto_save: boolean
  next_save: number | null
  building: { step: number; steps: number; eta_secs: number; started_epoch?: number } | null
  pending: { degraded: boolean } | null
  resumed: boolean
  nodes: number
  writer: { model: string; fallback: string | null }
  status_line?: string[]
  /** Context window use (percent) that shows the compact soon warning; 0 or absent: never. */
  compact_warn?: number | null
  /** Outcome of the last build attempt (save or compact). */
  last_save?: { ok: boolean; error?: string; at?: number } | null
}

export const ITEMS = ['model', 'unsaved-tokens', 'unsaved-messages', 'next-save', 'step', 'eta']

function tokens(n: number): string {
  return n >= 1000 ? `${Math.round(n / 1000)}k` : String(n)
}

function secs(s: number): string {
  const v = Math.max(0, Math.round(s))
  return v >= 60 ? `${Math.floor(v / 60)} min ${String(v % 60).padStart(2, '0')} s` : `${v} s`
}

function meter(fraction: number): string {
  const filled = Math.max(0, Math.min(5, Math.round(fraction * 5)))
  return '▮'.repeat(filled) + '▯'.repeat(5 - filled)
}

/**
 * The status line for one state. States, the warnings and the fallback warning always show; the rest follows
 * `items`. `ctx` is the context window use in percent (null when unknown): at or above `st.compact_warn` the line
 * starts with `▲ compact soon`, except while writing, ready for /clear or right after a resume.
 */
export function line(st: Status, items: readonly string[], now: number, ctx: number | null = null): string {
  const w = st.writer
  const who = w.fallback ? `⚠ ${w.model}` : w.model
  const parts: string[] = []
  const b = st.building
  if (b) {
    const left = b.eta_secs - (now - (b.started_epoch ?? now))
    let named = false
    for (const item of items) {
      if (item === 'model') { parts.push(`${who} writing`); named = true }
      else if (item === 'step') parts.push(`step ${b.step}/${b.steps}`)
      else if (item === 'eta') parts.push(`~${secs(left)} left`)
    }
    if (!named) parts.unshift(w.fallback ? `${who} writing` : 'writing')
  } else if (st.pending) {
    if (st.pending.degraded) parts.push('⚠ package saved with limits')
    parts.push('ready for /clear')
  } else if (st.resumed && st.unsaved.messages === 0) {
    parts.push('resumed', `${st.nodes} nodes`)
  } else if (st.unsaved.messages === 0 && st.unsaved.tokens === 0) {
    if (items.includes('model') || w.fallback) parts.push(who)
    parts.push('up to date')
  } else {
    for (const item of items) {
      if (item === 'model') parts.push(who)
      else if (item === 'unsaved-tokens') parts.push(`−${tokens(st.unsaved.tokens)} tokens`)
      else if (item === 'unsaved-messages') parts.push(`${st.unsaved.messages} messages`)
      else if (item === 'next-save') {
        parts.push(st.auto_save && st.next_save !== null
          ? `${meter(st.next_save)} ${Math.round(st.next_save * 100)}% to next save`
          : 'auto-save off')
      }
    }
    if (w.fallback && !items.includes('model')) parts.unshift(who)
  }
  const warn = st.compact_warn ?? 0
  const afterResume = st.resumed && st.unsaved.messages === 0
  if (!b && !st.pending && !afterResume && warn > 0 && ctx !== null && ctx >= warn) {
    parts.unshift(`▲ compact soon (${Math.round(ctx)}%)`)
  }
  if (!b && !st.pending?.degraded && st.last_save && st.last_save.ok === false) {  // a degraded package already says so
    parts.push(`⚠ last save failed (${st.last_save.error || 'unknown error'})`)
  }
  if (w.fallback) parts.push(`${w.fallback} unavailable`)
  return parts.join(' · ')
}

let drawn = ''

/** Draws `text` and, when it changes, records it in <home>/sessions/<id>.bar.json (proof of what the bar shows). */
async function draw($: EngineInterface, home: string, id: string, text: string): Promise<void> {
  $.ui.status(text)
  if (text === drawn) return
  drawn = text
  try {
    await $.fs.write(`${home}/sessions/${id}.bar.json`, JSON.stringify({ text, at: new Date().toISOString() }) + '\n')
  } catch {
    // the record is only a diagnostic
  }
}

/** The context window use in percent from the engine, or null when it is unavailable (the warning is then skipped). */
async function contextPercent($: EngineInterface): Promise<number | null> {
  try {
    const { context } = await $.session.usage()
    if (typeof context.percent === 'number') return context.percent
    if (typeof context.tokens === 'number' && context.window > 0) return (context.tokens / context.window) * 100
  } catch {
    // no reading: no warning
  }
  return null
}

/** Reads this session's status file and draws the line; a missing file means nothing was saved yet. */
async function refresh($: EngineInterface, option: unknown): Promise<void> {
  let home = ''
  let id = ''
  try {
    id = await $.session.id()
    const custom = await $.env.get('SUPER_COMPACT_HOME')
    const userHome = (await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME'))
    home = custom ?? `${userHome}/.super-compact`
    const file = `${home}/sessions/${id}.json`
    if (!(await $.fs.exists(file))) {
      await draw($, home, id, 'waiting for the first save')
      return
    }
    const text = await $.fs.read(file)
    const st = JSON.parse(typeof text === 'string' ? text : '') as Status
    const items = Array.isArray(option) && option.length ? (option as string[]) : (st.status_line ?? ITEMS)
    await draw($, home, id, line(st, items, Date.now() / 1000, st.compact_warn ? await contextPercent($) : null))
  } catch (err) {
    const text = `status unavailable (${String(err).slice(0, 80)})`
    if (home && id) await draw($, home, id, text)
    else $.ui.status(text)
  }
}

let timer: Timer | undefined

/** Starts the 2 s refresh of the status line; the module's single session.start hook calls it. */
export function startStatusBar($: EngineInterface, option: unknown): void {
  timer?.cancel()
  timer = $.clock.every(2000, () => { void refresh($, option) })
  void refresh($, option)
}
