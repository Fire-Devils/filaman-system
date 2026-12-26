import { ensureFdbTooltip } from './filamentdb-contrib'
import { request } from './api'
import { setFormFieldValue } from './detail-edit'
import { escapeHtml } from './extra-fields'
import { createFilamentDbLookup, type LookupInstance } from './filamentdb-lookup'
import { renderFilamentSpoolImage, spoolProfileImageUrl } from './filament-detail'
import { t } from './i18n'

export interface SpoolProfile {
  id: number
  name: string
  empty_weight_g: number | null
  spool_material: string | null
  outer_diameter_mm: number | null
  width_mm: number | null
  image_file?: string | null
}

type ReelValues = Record<string, unknown>
const filamentFields = ['default_spool_weight_g', 'spool_material', 'spool_outer_diameter_mm', 'spool_width_mm'] as const
const spoolFields = ['empty_spool_weight_g', 'spool_material', 'spool_outer_diameter_mm', 'spool_width_mm'] as const
const catalogKeys = ['empty_weight_g', 'spool_material', 'outer_diameter_mm', 'width_mm'] as const
const properties = filamentFields.map((field, i) => [field, catalogKeys[i]] as const)

export interface SpoolProfilePickerOptions {
  /** Spool forms only fill fields: no profile link, no auto-match. */
  mode?: 'filament' | 'spool'
  hostSelector?: string
  /** Optional manufacturer prefilter; the user can switch it off. */
  getFilter?: () => { manufacturerId?: number | null; manufacturerName?: string | null } | null
  /** Called after an explicit selection applied its values to the form. */
  onApply?: (profile: SpoolProfile, previous: Record<string, string>) => void
}

export function matchSpoolProfile(values: ReelValues, profiles: SpoolProfile[]): SpoolProfile[] {
  return profiles.filter(profile => properties.every(([field, catalog]) => {
    const value = values[field]
    if (catalog === 'spool_material') {
      return typeof value === 'string' && !!value.trim() && value.trim().toLowerCase() === profile.spool_material?.trim().toLowerCase()
    }
    return typeof value === 'number' && Number.isFinite(value) && value > 0 && value === profile[catalog]
  }))
}

/** Neutral reel icon shown behind the photo; visible when a profile has no (or a broken) image. */
const SPOOL_PLACEHOLDER_SVG = '<svg class="spool-profile-thumb-icon" viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3"/><path d="M12 3v6M12 15v6M3 12h6M15 12h6" stroke-linecap="round" opacity=".5"/></svg>'

export function createSpoolProfilePicker(form: HTMLFormElement, onChange: (id: number | null, image: string | null) => void, options: SpoolProfilePickerOptions = {}) {
  ensureFdbTooltip()
  const spoolMode = options.mode === 'spool'
  const fieldNames = spoolMode ? spoolFields : filamentFields
  const properties = fieldNames.map((field, i) => [field, catalogKeys[i]] as const)
  const host = form.querySelector<HTMLElement>(options.hostSelector ?? '#filament-spool-profile')!
  const status = host.querySelector<HTMLElement>('[role="status"]')!
  const preview = host.querySelector<HTMLElement>('.spool-profile-preview')!
  const lookupHost = host.querySelector<HTMLElement>('.spool-profile-lookup')!
  const choose = host.querySelector<HTMLButtonElement>('.spool-profile-choose')!
  const clear = host.querySelector<HTMLButtonElement>('.spool-profile-clear')!
  let profiles: SpoolProfile[] = []
  let lookup: LookupInstance | undefined
  let selectedId: number | null = null
  let selectedImage: string | null = null
  let pinned = false
  let destroyed = false
  let loaded = false
  let pendingMatch = false
  let loadRequest = 0
  let filterActive = true
  const summary = host.querySelector<HTMLElement>('.spool-profile-summary')
  // Segmented scope switch: shows the current state ("Only <maker>" | "All makers") instead of a toggle button.
  const filterRow = document.createElement('div')
  filterRow.className = 'spool-profile-filter'
  filterRow.setAttribute('role', 'group')
  filterRow.setAttribute('aria-label', t('filamentdbLookup.spoolScopeLabel'))
  filterRow.hidden = true
  const scopeOnly = document.createElement('button')
  const scopeAll = document.createElement('button')
  for (const [button, scope] of [[scopeOnly, 'manufacturer'], [scopeAll, 'all']] as const) {
    button.type = 'button'
    button.className = 'spool-profile-filter-toggle'
    button.dataset.scope = scope
  }
  scopeAll.textContent = t('filamentdbLookup.spoolScopeAll')
  filterRow.append(scopeOnly, scopeAll)
  lookupHost.before(filterRow)

  function render(message?: string) {
    const selected = profiles.find(profile => profile.id === selectedId)
    if (spoolMode) {
      // Spool forms only copy values; nothing is linked, so show just what was taken over.
      status.textContent = message ?? (selected ? t('filamentdbLookup.spoolApplied', { name: selected.name }) : '')
    } else {
      status.textContent = message ?? selected?.name ?? (selectedId ? `${t('filamentdbLookup.spoolType')} #${selectedId}` : t('filamentdbLookup.noSpoolType'))
      if (!message && !pinned && selected) status.textContent += ` · ${t('filamentdbLookup.matchedSpoolType')}`
    }
    status.dataset.state = spoolMode || selectedId ? 'set' : 'empty'
    if (!selected && !selectedId && !message) status.dataset.state = 'empty'
    preview.innerHTML = renderFilamentSpoolImage(selectedImage, t('filamentdbLookup.spoolImage'))
    clear.hidden = spoolMode || (selectedId == null && !selectedImage)
    if (summary) summary.hidden = !status.textContent
  }
  function select(profile: SpoolProfile) {
    selectedId = profile.id
    selectedImage = profile.image_file ?? null
    render()
    onChange(selectedId, selectedImage)
  }
  function match() {
    if (pinned || spoolMode) return
    if (!loaded) { pendingMatch = true; return }
    const values: ReelValues = {}
    for (const [key] of properties) {
      const input = form.elements.namedItem(key) as HTMLInputElement | HTMLSelectElement
      values[key] = key === 'spool_material' ? input.value : input.value === '' ? null : Number(input.value)
    }
    const matches = matchSpoolProfile(values, profiles)
    if (matches.length === 1) select(matches[0])
    else {
      selectedId = null
      selectedImage = null
      render(matches.length > 1 ? t('filamentdbLookup.ambiguousSpoolType') : undefined)
      onChange(null, null)
    }
  }
  function currentFilter() {
    const filter = options.getFilter?.()
    const manufacturerId = Number(filter?.manufacturerId)
    const name = filter?.manufacturerName?.trim() || ''
    if (Number.isFinite(manufacturerId) && manufacturerId > 0) return { manufacturerId, name }
    return name ? { manufacturerId: null, name } : null
  }
  function buildLookup() {
    lookup?.destroy()
    lookupHost.innerHTML = ''
    const filter = currentFilter()
    filterRow.hidden = !filter
    if (filter) {
      scopeOnly.textContent = t('filamentdbLookup.spoolScopeManufacturer', { name: filter.name })
      scopeOnly.title = filter.name
      scopeOnly.setAttribute('aria-pressed', String(filterActive))
      scopeAll.setAttribute('aria-pressed', String(!filterActive))
    }
    const scoped = !!filter && filterActive
    lookup = createFilamentDbLookup<SpoolProfile>({
      container: lookupHost, endpoint: '/filamentdb/spool-profiles',
      placeholder: t('filamentdbLookup.searchSpoolProfile'), minChars: 0, pageSize: 100,
      ...(scoped && filter!.manufacturerId ? { extraParams: { manufacturer_id: filter!.manufacturerId } } : {}),
      ...(scoped && !filter!.manufacturerId ? { initialQuery: filter!.name } : {}),
      renderItem(profile) {
        const url = spoolProfileImageUrl(profile.image_file)
        const image = url ? `<img src="${url}" alt="" loading="lazy" onerror="this.remove()">` : ''
        const thumb = `<span class="spool-profile-thumb">${image}${SPOOL_PLACEHOLDER_SVG}</span>`
        const details = [profile.empty_weight_g == null ? '' : `${profile.empty_weight_g} g`, profile.spool_material, profile.outer_diameter_mm == null ? '' : `${profile.outer_diameter_mm} × ${profile.width_mm ?? '—'} mm`].filter(Boolean).join(' · ')
        return `<div class="spool-profile-choice">${thumb}<span class="spool-profile-text"><strong>${escapeHtml(profile.name)}</strong><small>${escapeHtml(details)}</small></span></div>`
      },
      onSelect(profile) {
        pinned = true
        // Explicit selection applies catalog defaults; later measured edits retain the selected reel.
        const previous: Record<string, string> = {}
        for (const [field, catalog] of properties) {
          const input = form.elements.namedItem(field) as HTMLInputElement | HTMLSelectElement
          previous[field] = input.value
          if (profile[catalog] != null) setFormFieldValue(input, profile[catalog])
        }
        profiles = [...profiles.filter(item => item.id !== profile.id), profile]
        select(profile)
        options.onApply?.(profile, previous)
        lookupHost.hidden = true
        filterRow.hidden = true
        choose.setAttribute('aria-expanded', 'false')
      },
    })
  }
  function chooseProfile() {
    lookupHost.hidden = !lookupHost.hidden
    choose.setAttribute('aria-expanded', String(!lookupHost.hidden))
    filterRow.hidden = lookupHost.hidden || !currentFilter()
    if (lookupHost.hidden) return
    if (!lookup) filterActive = true
    buildLookup()
  }
  function setScope(active: boolean) {
    if (filterActive === active) return
    filterActive = active
    buildLookup()
  }
  const showOnly = () => setScope(true)
  const showAll = () => setScope(false)
  function clearProfile() {
    pinned = false
    selectedId = null
    selectedImage = null
    render()
    onChange(null, null)
    match()
  }
  choose.addEventListener('click', chooseProfile)
  clear.addEventListener('click', clearProfile)
  scopeOnly.addEventListener('click', showOnly)
  scopeAll.addEventListener('click', showAll)
  return {
    async load() {
      const current = ++loadRequest
      host.hidden = false
      if (spoolMode) { loaded = true; render(); return }
      try {
        const all: SpoolProfile[] = []
        let page = 1
        let total = 0
        do {
          const response = await request<{ items: SpoolProfile[]; total: number }>(`/filamentdb/spool-profiles?page=${page++}&page_size=100`)
          if (destroyed || current !== loadRequest) return
          all.push(...response.items)
          total = response.total
          if (!response.items.length) break
        } while (all.length < total)
        profiles = all
        loaded = true
        choose.disabled = false
        clear.disabled = false
        choose.removeAttribute('title')
        render()
        if (pendingMatch) match()
      } catch {
        if (destroyed || current !== loadRequest) return
        // Catalog outages must not discard an existing saved selection.
        choose.disabled = true
        clear.disabled = true
        choose.title = t('filamentdbLookup.spoolTypesUnavailable')
        status.textContent = t('filamentdbLookup.spoolTypesUnavailable')
      }
    },
    setLink(id: number | null, image: string | null) {
      selectedId = id
      selectedImage = image
      pinned = id != null || image != null
      pendingMatch = false
      render()
    },
    match,
    destroy() {
      destroyed = true
      lookup?.destroy()
      choose.removeEventListener('click', chooseProfile)
      clear.removeEventListener('click', clearProfile)
      scopeOnly.removeEventListener('click', showOnly)
      scopeAll.removeEventListener('click', showAll)
      filterRow.remove()
    },
  }
}

/** Markup of the spool-form picker host; shared by "new spool" (static) and "edit spool" (rendered). */
export function spoolProfileHostHtml(): string {
  return `<div id="spool-profile-picker" class="filament-spool-profile" hidden>
    <div class="spool-profile-heading"><div class="spool-profile-heading-text"><span class="fm-label spool-profile-title">${escapeHtml(t('filamentdbLookup.spoolType'))}</span><p class="spool-profile-hint">${escapeHtml(t('filamentdbLookup.spoolTypeHint'))}</p></div><button type="button" class="fm-btn fm-btn-fdb spool-profile-choose" aria-expanded="false" aria-controls="spool-profile-picker-lookup" title="${escapeHtml(t('filamentdbLookup.chooseSpoolTypeTooltip'))}">${escapeHtml(t('filamentdbLookup.chooseSpoolType'))}</button></div>
    <div class="spool-profile-summary"><span role="status" aria-live="polite"></span><span class="spool-profile-preview"></span><button type="button" class="fm-btn fm-btn-fdb spool-profile-clear" hidden></button></div>
    <div id="spool-profile-picker-lookup" class="spool-profile-lookup" hidden></div>
  </div>`
}

export const SPOOL_PROFILE_PICKER_SELECTOR = '#spool-profile-picker'

/** Manufacturer prefilter for a filament record as returned by /filaments. */
export function spoolProfileFilterFor(filament: { manufacturer?: { name?: string | null; custom_fields?: Record<string, unknown> | null } | null } | null | undefined) {
  const manufacturer = filament?.manufacturer
  return manufacturer ? { manufacturerId: Number(manufacturer.custom_fields?.filamentdb_id) || null, manufacturerName: manufacturer.name ?? null } : null
}

/** Keeps "initial total weight" consistent when the empty-spool weight changes: shifts it by the difference. */
export function adjustInitialWeightForSpool(initialInput: HTMLInputElement | null, previousEmpty: string | undefined, newEmpty: number | null): void {
  if (!initialInput || newEmpty == null || initialInput.value.trim() === '' || previousEmpty == null || previousEmpty.trim() === '') return
  const initial = Number(initialInput.value)
  const previous = Number(previousEmpty)
  if (!Number.isFinite(initial) || !Number.isFinite(previous)) return
  setFormFieldValue(initialInput, Math.round((initial + newEmpty - previous) * 100) / 100)
}

/**
 * New-spool form: keeps the gross start weight at filament + empty spool while it is blank or still the value
 * filled in by the form; stays blank as long as the empty-spool weight is unknown.
 * Returns false without touching the field if the value is someone else's or the filament weight is unknown.
 */
export function syncAutoInitialWeight(initialInput: HTMLInputElement, rawWeight: number | null | undefined, emptyWeight: string | number): boolean {
  if (rawWeight == null || (initialInput.value !== '' && initialInput.value !== initialInput.dataset.autoValue)) return false
  const empty = String(emptyWeight).trim() === '' ? NaN : Number(emptyWeight)
  setFormFieldValue(initialInput, Number.isFinite(empty) ? Math.round((rawWeight + empty) * 100) / 100 : '')
  initialInput.dataset.autoValue = initialInput.value
  return true
}
