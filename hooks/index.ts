// The plugin's single hooks module: the status bar and the /super-compact-config pane.
import type { Register } from 'claude-code'

import { registerConfigCommand, registerConfigPane } from './config-pane'
import { startStatusBar } from './status-bar'

export const register: Register = (on, options) => {
  // One session.start hook for the whole module (the engine refuses two without a matcher).
  on('session.start', async ($, e, next) => {
    const result = await next(e)
    // The status bar starts first and alone: nothing else in this hook may keep it from drawing.
    startStatusBar($, options.status_line)
    try {
      await registerConfigCommand($)
    } catch (err) {
      $.ui.toast(`super-compact: settings command unavailable (${String(err).slice(0, 120)})`)
    }
    return result
  })
  registerConfigPane(on, options)
}
