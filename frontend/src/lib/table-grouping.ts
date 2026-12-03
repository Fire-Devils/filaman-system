import { escapeHtml } from './extra-fields'
import { t } from './i18n'
import { ensureHeaderControls, preserveTranslatedHeading } from './table-column-filters'

type Group = { key: string; label: string; swatch?: string; order?: number }
type GroupColumns<Key extends string> = Record<Key, string>

export function restoreGroupColumn<Key extends string>(
  value: unknown,
  columns: GroupColumns<Key>,
  legacy: Key,
): Key | null {
  if (value === true) return legacy
  return typeof value === 'string' && Object.hasOwn(columns, value) ? value as Key : null
}

export function initTableGrouping<Key extends string>(
  table: HTMLTableElement,
  clear: HTMLButtonElement,
  columns: GroupColumns<Key>,
  initial: Key | null,
  onChange: () => void,
  signal: AbortSignal,
) {
  const buttons = new Map<Key, HTMLButtonElement>()
  let active = initial

  function sync() {
    for (const [key, button] of buttons) {
      const pressed = key === active
      button.setAttribute('aria-pressed', String(pressed))
      button.title = t(pressed ? 'grouping.remove' : 'grouping.groupBy', { column: columns[key] })
    }
    clear.hidden = active === null
    if (active) {
      clear.querySelector('span')!.textContent = t('grouping.groupedBy', { column: columns[active] })
      clear.setAttribute('aria-description', t('grouping.remove', { column: columns[active] }))
    }
  }

  for (const key of Object.keys(columns) as Key[]) {
    const header = table.querySelector<HTMLTableCellElement>(`thead th.col-${key}`)
    if (!header) continue
    preserveTranslatedHeading(header, columns[key])
    const button = document.createElement('button')
    button.type = 'button'
    button.className = 'fm-header-group-trigger'
    button.setAttribute('aria-label', t('grouping.groupBy', { column: columns[key] }))
    button.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 5H4v14h3m3-14h10M10 12h10m-10 7h10"/></svg>'
    button.addEventListener('click', event => {
      event.stopPropagation()
      active = active === key ? null : key
      sync()
      onChange()
    }, { signal })
    buttons.set(key, button)
    ensureHeaderControls(header).appendChild(button)
  }

  function clearGrouping() {
    if (document.activeElement === clear) {
      document.getElementById('filter-search')?.focus({ preventScroll: true })
    }
    active = null
    sync()
  }

  clear.addEventListener('click', () => {
    clearGrouping()
    onChange()
  }, { signal })
  sync()
  return { get active() { return active }, clear: clearGrouping }
}

export function focusSearchIfGroupHeadingFocused(body: HTMLElement) {
  const focused = document.activeElement
  if (focused?.matches('.fm-table-group button') && body.contains(focused)) {
    document.getElementById('filter-search')?.focus({ preventScroll: true })
  }
}

export function renderTableGroups<Item>(
  body: HTMLElement,
  items: Item[],
  groupOf: (item: Item) => Group,
  renderRow: (item: Item) => string,
  summary: (items: Item[]) => string,
  afterToggle: () => void,
  column: string,
) {
  const groups = new Map<string, Group & { items: Item[] }>()
  for (const item of items) {
    const group = groupOf(item)
    const existing = groups.get(group.key)
    if (existing) existing.items.push(item)
    else groups.set(group.key, { ...group, items: [item] })
  }

  const collapsed = new Set<string>()
  let focusedKey: string | undefined
  if (body.dataset.groupColumn === column) {
    for (const button of body.querySelectorAll<HTMLButtonElement>('.fm-table-group button')) {
      const key = button.dataset.groupKey!
      if (button.getAttribute('aria-expanded') === 'false') collapsed.add(key)
      if (button === document.activeElement) focusedKey = key
    }
  }
  body.dataset.groupColumn = column
  const ordered = [...groups.values()].sort((a, b) => (a.order ?? 0) - (b.order ?? 0))
  const columns = body.closest('table')?.querySelector('thead tr')?.childElementCount ?? 1
  body.innerHTML = ordered.map((group, index) => {
    const id = `group-${index}`
    const expanded = !collapsed.has(group.key)
    const swatch = group.swatch ? `<span class="fm-table-group-swatch" style="background:${group.swatch}" aria-hidden="true"></span>` : ''
    return `
      <tr class="fm-table-group" data-group="${id}">
        <td colspan="${columns}">
          <button type="button" aria-expanded="${expanded}">
            <span class="fm-table-group-heading">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              ${swatch}<span>${escapeHtml(group.label)}</span>
              ${summary(group.items)}
            </span>
          </button>
        </td>
      </tr>
      ${group.items.map(item => renderRow(item).replace('<tr ', `<tr ${expanded ? '' : 'hidden '}data-group-row="${id}" `)).join('')}`
  }).join('')

  let restoredFocus: HTMLButtonElement | undefined
  body.querySelectorAll<HTMLButtonElement>('.fm-table-group button').forEach((button, index) => {
    const key = ordered[index].key
    button.dataset.groupKey = key
    if (key === focusedKey) restoredFocus = button
    button.addEventListener('click', () => {
      const header = button.closest('tr')!
      const expanded = button.getAttribute('aria-expanded') === 'true'
      button.setAttribute('aria-expanded', String(!expanded))
      let row = header.nextElementSibling as HTMLTableRowElement | null
      while (row && row.dataset.groupRow === header.dataset.group) {
        row.hidden = expanded
        row = row.nextElementSibling as HTMLTableRowElement | null
      }
      afterToggle()
    })
  })
  if (focusedKey !== undefined) {
    (restoredFocus ?? document.getElementById('filter-search'))?.focus({ preventScroll: true })
  }
}
