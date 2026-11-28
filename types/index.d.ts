// Contract of the /super-compact:config pane: the values its hooks keep in the engine's state.
export type Setting = {
  key: string
  value: unknown
  source: string
  description: string
  accepted: string
}

export type Notice = {
  /** One line about the last action (saved, reset, load failure). */
  message: string
  /** Error text from the CLI, by setting key. */
  errors: Record<string, string>
}

declare module 'claude-code' {
  interface PluginState {
    'super-compact': {
      /** What `config --json` printed the last time the pane loaded. */
      settings: Shaped<Setting[]>
      /** The values on screen, by setting key, as the CLI takes them (status_line comma-separated). */
      draft: Shaped<Record<string, string>>
      notice: Shaped<Notice>
    }
  }
}
