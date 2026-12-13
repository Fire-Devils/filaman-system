export interface VersionStatus {
  installed_version: string
  latest_version: string | null
  update_available: boolean
  latest_plugins?: { update_available?: boolean }[]
  firmware_updates?: {
    project: string
    latest_version: string
    current_version?: string | null
    update_available?: boolean
  }[]
  firmware_auto_import?: boolean
  firmware_update_check?: boolean
  system_update_check?: boolean
}

const notifications = new EventTarget()
let latest: { data: VersionStatus; signal: AbortSignal } | undefined

export function publishVersionStatus(data: VersionStatus, signal: AbortSignal) {
  latest = { data, signal }
  notifications.dispatchEvent(new CustomEvent('change', { detail: data }))
}

export function observeVersionStatus(render: (data: VersionStatus) => void, signal: AbortSignal) {
  if (signal.aborted) return
  notifications.addEventListener('change', event => render((event as CustomEvent<VersionStatus>).detail), { signal })
  // The response can arrive before the panel finishes initialization.
  if (latest && !latest.signal.aborted) render(latest.data)
}
