import { getAbortSignal, isAbortError } from './abort'
import { LabelOutputAssetError } from './label-output-readiness'

interface LabelQrSettings {
  base_url: string
  effective_base_url: string
}

let request: Promise<LabelQrSettings> | undefined
let requestSignal: AbortSignal | undefined

export function loadLabelQrSettings(): Promise<LabelQrSettings> {
  const signal = getAbortSignal()
  if (request && requestSignal === signal) return request

  requestSignal = signal
  const pending = fetch('/api/v1/labels/qr-settings', { signal, cache: 'no-store' }).then(async response => {
    if (!response.ok) throw new LabelOutputAssetError('Could not load the label QR address')
    const data = await response.json()
    if (typeof data?.base_url !== 'string' || typeof data?.effective_base_url !== 'string') {
      throw new LabelOutputAssetError('Invalid label QR settings')
    }
    return data
  }).catch(error => {
    if (request === pending) request = undefined
    if (isAbortError(error) || error instanceof LabelOutputAssetError) throw error
    throw new LabelOutputAssetError('Could not load the label QR address')
  })
  request = pending
  return pending
}

export async function refreshLabelQrSettings(): Promise<boolean> {
  const previous = requestSignal === getAbortSignal() ? request : undefined
  request = undefined
  const current = await loadLabelQrSettings()
  return current.effective_base_url !== (await previous?.catch(() => undefined))?.effective_base_url
}
