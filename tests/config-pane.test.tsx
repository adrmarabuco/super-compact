import { expect, test } from 'claude-code/testing'

const PANE = {
  plugin: 'super-compact',
  component: 'Pane',
  requestId: 'config',
  props: {
    title: 'super-compact settings',
    isFocused: true,
    bodyColumns: 80,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

const SETTINGS = [
  { key: 'auto_save', value: true, source: 'default', description: 'save in background after each turn', accepted: 'on | off' },
  { key: 'auto_save_chars', value: 60000, source: 'config.json', description: 'threshold', accepted: '5k to 500k' },
  { key: 'claude_model', value: 'claude-haiku-5-5', source: 'plugin option', description: 'writer model', accepted: 'any' },
  { key: 'codex_model', value: 'gpt-6-luna', source: 'default', description: 'writer model for Codex', accepted: 'any' },
  { key: 'status_line', value: ['model', 'unsaved-tokens'], source: 'default', description: 'items', accepted: 'list' },
]

test('the pane shows the settings, the six status items and Save', async ($, on) => {
  on('command.register', () => ({ value: { command: 'super-compact-config' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('process.run', () => ({
    value: { exitCode: 0, stdout: JSON.stringify(SETTINGS), stderr: '', isStdoutTruncated: false, isStderrTruncated: false },
  }))
  await $.command.run({
    command: 'super-compact-config',
    args: '',
    origin: { kind: 'composer' },
    presentation: { isFullscreen: false, columns: 80 },
  })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  for (const item of ['model', 'unsaved-tokens', 'unsaved-messages', 'next-save', 'step', 'eta']) {
    expect(await ui.find({ type: 'Button', key: `item:${item}` })).toBeTruthy()
  }
  expect(await ui.find({ type: 'Button', key: 'save' })).toBeTruthy()
  expect(await ui.find({ type: 'Button', key: 'reset' })).toBeTruthy()
  expect((await ui.find({ type: 'Text', text: /plugin option/ }))?.text).toMatch(/overrides config.json/)
  await ui.unmount()
})
