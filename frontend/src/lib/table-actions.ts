import { escapeHtml } from './extra-fields'
import { t } from './i18n'

const icons = {
  edit: 'edit',
  delete: 'trash',
  'fdb-send': 'database-upload',
  'show-filaments': 'filaments',
  'show-spools': 'spools',
}

/** Keep list actions identical without coupling their page-owned handlers. */
export function tableAction(action: keyof typeof icons, data: Record<string, string | number>, options: { disabled?: boolean; title?: string; href?: string } = {}): string {
  const label = action === 'edit' || action === 'delete' ? t(`common.${action}`) : options.title || t('common.actions')
  const attributes = Object.entries(data).map(([key, value]) => `data-${key}="${escapeHtml(String(value))}"`).join(' ')
  const filled = action === 'show-filaments' || action === 'show-spools'
  const icon = `<svg width="18" height="18" viewBox="0 0 24 24" fill="${filled ? 'currentColor' : 'none'}" stroke="${filled ? 'none' : 'currentColor'}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><use href="/icons.svg?v=5#icon-${icons[action]}" width="24" height="24" /></svg>`
  const style = action === 'fdb-send' ? 'fm-btn fm-btn-fdb' : 'fm-row-action'
  const control = `${attributes} class="btn-${action} ${style}${action === 'delete' ? ' fm-row-action-danger' : ''}" aria-label="${escapeHtml(label)}" title="${escapeHtml(options.title || label)}"`
  return options.href
    ? `<a href="${escapeHtml(options.href)}" ${control}>${icon}</a>`
    : `<button type="button" ${control} ${options.disabled ? 'disabled' : ''}>${icon}</button>`
}
