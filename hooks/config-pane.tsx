// /super-compact-config: a pane where the settings are changed with controls. No model is involved: every
// change runs the Python CLI (`config <key> <value>`), which validates and saves it.
import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Setting } from '../types'
import { ITEMS, line } from './status-bar'
import type { Status } from './status-bar'

const PANE = 'config'
const THRESHOLDS = ['30k', '60k', '120k', '250k']
const WARNS = ['off', '75', '85', '90', '95']

const settings = atom({ plugin: 'super-compact', key: 'settings' } as const, [], { shape: 'settings-1' })
const draft = atom({ plugin: 'super-compact', key: 'draft' } as const, {}, { shape: 'draft-1' })
const notice = atom({ plugin: 'super-compact', key: 'notice' } as const, { message: '', errors: {} }, {
  shape: 'notice-1',
})

/** A setting's value as the CLI takes it on the command line. */
function show(s: Setting): string {
  if (s.key === 'auto_save') return s.value === false ? 'off' : 'on'
  if (s.key === 'auto_save_chars' && typeof s.value === 'number') {
    return s.value % 1000 === 0 ? `${s.value / 1000}k` : String(s.value)
  }
  if (s.key === 'compact_warn') return s.value ? String(s.value) : 'off'
  if (Array.isArray(s.value)) return s.value.join(',')
  return String(s.value ?? '')
}

function draftOf(list: readonly Setting[]): Record<string, string> {
  const out: Record<string, string> = {}
  for (const s of list) out[s.key] = show(s)
  return out
}

function itemsOf(text: string | undefined): string[] {
  return (text ?? '').split(',').map(x => x.trim()).filter(x => x !== '')
}

/** Runs the CLI; the message is stderr (or stdout) when it fails. */
async function cli($: EngineInterface, args: string[]): Promise<{ ok: boolean; text: string }> {
  try {
    const r = await $.process.run(['python', `${$.plugin.root}/super-compact.py`, 'config', ...args], {
      timeoutMs: 15000,
    })
    const out = (r.stderr.trim() || r.stdout.trim()).split('\n').pop() ?? ''
    return { ok: r.exitCode === 0, text: out }
  } catch (err) {
    return { ok: false, text: String(err).slice(0, 200) }
  }
}

/** Reads the settings from the CLI; the keys in `keepDraft` keep the values on screen. */
async function load($: EngineInterface, keepDraft: readonly string[]): Promise<void> {
  let list: Setting[] = []
  let problem = ''
  try {
    const r = await $.process.run(['python', `${$.plugin.root}/super-compact.py`, 'config', '--json'], {
      timeoutMs: 15000,
    })
    if (r.exitCode !== 0) problem = r.stderr.trim().split('\n').pop() ?? 'config --json failed'
    else list = JSON.parse(r.stdout) as Setting[]
  } catch (err) {
    problem = `could not load the settings: ${String(err).slice(0, 160)}`
  }
  await update($, settings, () => list)
  const fresh = draftOf(list)
  await update($, draft, old => {
    const next = { ...fresh }
    for (const k of keepDraft) if (old[k] !== undefined) next[k] = old[k]
    return next
  })
  if (problem) await update($, notice, () => ({ message: problem, errors: {} }))
}

async function save($: EngineInterface): Promise<void> {
  const list = await read($, settings)
  const values = await read($, draft)
  const errors: Record<string, string> = {}
  let changed = 0
  for (const s of list) {
    const want = (values[s.key] ?? show(s)).trim()
    if (want === show(s)) continue
    const arg = s.key === 'status_line' && want === '' ? '[]' : want
    const r = await cli($, [s.key, arg])
    if (r.ok) changed++
    else errors[s.key] = r.text || 'refused'
  }
  const failed = Object.keys(errors)
  await load($, failed)
  const message = failed.length
    ? `${changed} saved, ${failed.length} refused (see below)`
    : changed ? `Saved ${changed} setting${changed === 1 ? '' : 's'}.` : 'Nothing changed.'
  await update($, notice, () => ({ message, errors }))
}

async function reset($: EngineInterface): Promise<void> {
  const list = await read($, settings)
  const errors: Record<string, string> = {}
  for (const s of list) {
    const r = await cli($, ['--reset', s.key])
    if (!r.ok) errors[s.key] = r.text || 'refused'
  }
  await load($, [])
  const failed = Object.keys(errors).length
  await update($, notice, () => ({ message: failed ? 'Some settings could not be reset.' : 'Back to defaults.', errors }))
}

async function setDraft($: EngineInterface, key: string, value: string): Promise<void> {
  await update($, draft, old => ({ ...old, [key]: value }))
}

/** Shown items first, in order, then the hidden ones. */
function rowsOf(selected: readonly string[]): { item: string; on: boolean }[] {
  return [
    ...selected.map(item => ({ item, on: true })),
    ...ITEMS.filter(item => !selected.includes(item)).map(item => ({ item, on: false })),
  ]
}

function moved(selected: readonly string[], item: string, by: number): string {
  const next = [...selected]
  const at = next.indexOf(item)
  const to = at + by
  if (at < 0 || to < 0 || to >= next.length) return next.join(',')
  next[at] = next[to]!
  next[to] = item
  return next.join(',')
}

function sourceNote(s: Setting | undefined): string {
  if (!s) return ''
  if (s.source === 'plugin option') {
    return 'source: plugin option (overrides config.json: clear it in the plugin settings for a change here to apply)'
  }
  return `source: ${s.source}`
}

/** Declares /super-compact-config (module commands are not namespaced: "config" is the built-in /config); the module's single session.start hook calls it. */
export async function registerConfigCommand($: EngineInterface): Promise<void> {
  await $.command.register({ name: 'super-compact-config', description: 'Change super-compact settings' })
}

export const registerConfigPane: Register = on => {
  on('command.run', { command: 'super-compact-config' }, async $ => {
    await update($, notice, () => ({ message: '', errors: {} }))
    await load($, [])
    // Opened as a dialog: focus + closeOnEscape + holdToasts make it take the keys
    // (Tab and the arrows walk it, Esc closes it); rows/columns give it the room to show every setting.
    const opened = await $.ui.open({
      id: PANE, title: 'super-compact settings', focus: true, closeOnEscape: true, holdToasts: true, rows: 40, columns: 999,
    })
    return opened.isPlaced
      ? { text: 'super-compact settings opened.', isTextDisplayOnly: true }
      : { text: `Could not open the settings pane: ${opened.reason}` }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Input, Select } = $.ui.resolve(e)
    const list = await read($, settings)
    const values = await read($, draft)
    const note = await read($, notice)
    const by = (key: string) => list.find(s => s.key === key)
    const value = (key: string) => values[key] ?? ''
    const selected = itemsOf(values['status_line'])
    const dim = (key: string) => <Text dimColor>{by(key)?.description ?? ''}</Text>
    const src = (key: string) => <Text dimColor>{sourceNote(by(key))}</Text>
    const err = (key: string) => (note.errors[key] ? <Text color="red">{note.errors[key]}</Text> : null)

    if (list.length === 0) {
      return (
        <Box flexDirection="column">
          <Text color="red">{note.message || 'No settings loaded.'}</Text>
          <Button key="close" onPress={() => void $.ui.close({ id: PANE })}>Close</Button>
        </Box>
      )
    }

    const sample: Status = {
      unsaved: { chars: 36000, tokens: 9000, messages: 8 },
      auto_save: value('auto_save') !== 'off',
      next_save: 0.6,
      building: null,
      pending: null,
      resumed: false,
      nodes: 0,
      writer: { model: value('claude_model') || 'claude-haiku-5-5', fallback: null },
    }
    const preview = selected.length ? line(sample, selected, 0) : '(no items: only states are shown)'

    return (
      <Box flexDirection="column">
        <Text dimColor>Tab / arrows: move · Enter: choose or press · s: save · r: reset · Esc: close</Text>
        {note.message !== '' && <Text color={Object.keys(note.errors).length ? 'red' : 'green'}>{note.message}</Text>}

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Automatic save</Text>
          {dim('auto_save')}
          <Select
            key="auto_save"
            autoFocus
            options={[{ value: 'on', label: 'on' }, { value: 'off', label: 'off' }]}
            value={value('auto_save')}
            onSelect={v => void setDraft($, 'auto_save', v)}
          />
          {src('auto_save')}
          {err('auto_save')}
        </Box>

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Save threshold (characters)</Text>
          {dim('auto_save_chars')}
          <Select
            key="auto_save_chars_pick"
            options={THRESHOLDS.map(v => ({ value: v, label: v }))}
            value={THRESHOLDS.includes(value('auto_save_chars')) ? value('auto_save_chars') : undefined}
            onSelect={v => void setDraft($, 'auto_save_chars', v)}
          />
          <Input
            key="auto_save_chars"
            label="custom:"
            placeholder="5k to 500k, e.g. 45k"
            value={value('auto_save_chars')}
            onInput={v => void setDraft($, 'auto_save_chars', v)}
            onSubmit={v => void setDraft($, 'auto_save_chars', v)}
            submitLabel="set"
          />
          {src('auto_save_chars')}
          {err('auto_save_chars')}
        </Box>

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Compact soon warning (context use %)</Text>
          {dim('compact_warn')}
          <Select
            key="compact_warn_pick"
            options={WARNS.map(v => ({ value: v, label: v }))}
            value={WARNS.includes(value('compact_warn')) ? value('compact_warn') : undefined}
            onSelect={v => void setDraft($, 'compact_warn', v)}
          />
          <Input
            key="compact_warn"
            label="custom:"
            placeholder="50 to 99, or off"
            value={value('compact_warn')}
            onInput={v => void setDraft($, 'compact_warn', v)}
            onSubmit={v => void setDraft($, 'compact_warn', v)}
            submitLabel="set"
          />
          {src('compact_warn')}
          {err('compact_warn')}
        </Box>

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Claude Code writer model</Text>
          {dim('claude_model')}
          <Input
            key="claude_model"
            value={value('claude_model')}
            onInput={v => void setDraft($, 'claude_model', v)}
            onSubmit={v => void setDraft($, 'claude_model', v)}
            submitLabel="set"
          />
          {src('claude_model')}
          {err('claude_model')}
        </Box>

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Codex writer model</Text>
          {dim('codex_model')}
          <Input
            key="codex_model"
            value={value('codex_model')}
            onInput={v => void setDraft($, 'codex_model', v)}
            onSubmit={v => void setDraft($, 'codex_model', v)}
            submitLabel="set"
          />
          {src('codex_model')}
          {err('codex_model')}
        </Box>

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Status bar items</Text>
          {dim('status_line')}
          {rowsOf(selected).map(({ item, on: isOn }, i) => (
            <Box key={`row:${item}`} flexDirection="row">
              <Button
                key={`item:${item}`}
                plain
                onPress={() =>
                  void setDraft($, 'status_line', (isOn ? selected.filter(x => x !== item) : [...selected, item]).join(','))}
              >
                {isOn ? '[x]' : '[ ]'} {item}
              </Button>
              {isOn && i > 0 && (
                <Button key={`up:${item}`} plain onPress={() => void setDraft($, 'status_line', moved(selected, item, -1))}>
                  {'  up'}
                </Button>
              )}
              {isOn && i < selected.length - 1 && (
                <Button key={`down:${item}`} plain onPress={() => void setDraft($, 'status_line', moved(selected, item, 1))}>
                  {'  down'}
                </Button>
              )}
            </Box>
          ))}
          <Text dimColor>preview:</Text>
          <Text>{preview}</Text>
          {src('status_line')}
          {err('status_line')}
        </Box>

        <Box flexDirection="row" marginTop={1}>
          <Button key="save" variant="primary" hotkey="s" onPress={() => void save($)}>Save</Button>
          <Text> </Text>
          <Button key="reset" hotkey="r" onPress={() => void reset($)}>Reset to defaults</Button>
          <Text> </Text>
          <Button key="close" role="dismiss" onPress={() => void $.ui.close({ id: PANE })}>Close</Button>
        </Box>
      </Box>
    )
  })
}
