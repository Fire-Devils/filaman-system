/** Tab bar of the FilaMan-DB area: permission-based visibility and the open-submissions badge. */
import { api } from './api'
import { getMe, hasPermission } from './auth'
import { t } from './i18n'

const OPEN_STATUSES = ['pending', 'waiting', 'changes_requested']

export function countOpenOwn(items: { status: string; created_by?: number | null }[], userId: number | null): number {
  if (userId === null) return 0
  return items.filter(item => item.created_by === userId && OPEN_STATUSES.includes(item.status)).length
}

/** Fills every [data-fdb-open-count] (tab badge). */
export function setOpenCount(count: number, root: ParentNode = document): void {
  root.querySelectorAll<HTMLElement>('[data-fdb-open-count]').forEach(el => {
    el.hidden = count === 0
    el.textContent = String(count)
    el.setAttribute('aria-label', t('fdbArea.openCount', { count }))
    el.setAttribute('title', t('fdbArea.openCount', { count }))
  })
}

/** Reveals the permitted tabs. The bar stays invisible (but keeps its space) until the permissions are known. */
export async function initFdbTabs(): Promise<void> {
  const nav = document.querySelector<HTMLElement>('[data-fdb-tabs]')
  if (!nav) return
  const user = await getMe().catch(() => null)
  nav.querySelectorAll<HTMLElement>('[data-permission]').forEach(el => {
    el.hidden = !(user && hasPermission(user, el.dataset.permission ?? ''))
  })
  nav.dataset.ready = 'true'
  if (user && hasPermission(user, 'filamentdb:contribute')) {
    try {
      const list = await api.get<{ items: { status: string; created_by?: number | null }[] }>('/filamentdb/contributions')
      setOpenCount(countOpenOwn(list.items, user.id))
    } catch { /* badge is optional */ }
  }
}
