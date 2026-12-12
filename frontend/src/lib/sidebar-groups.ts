import { adminGroupId, pluginsGroupId, type SidebarLayoutGroup } from './sidebar-preferences'

interface GroupOptions {
  label: (row: SidebarLayoutGroup) => string
  toggle: (row: SidebarLayoutGroup) => void
  update: () => void
  divider: (id: string) => HTMLElement
  settingsLink?: HTMLAnchorElement
}

export function orderSidebarChildren(parent: HTMLElement, children: HTMLElement[]) {
  const expected = new Set(children)
  for (const child of Array.from(parent.children)) {
    if (!expected.has(child as HTMLElement)) child.remove()
  }
  children.forEach((child, index) => {
    const current = parent.children.item(index)
    if (current !== child) parent.insertBefore(child, current)
  })
}

export function createSidebarGroups(nav: HTMLElement, options: GroupOptions) {
  const groups = new Map<string, ReturnType<typeof createGroup>>()
  let closeOpenPreview: (() => void) | undefined
  const mouse = window.matchMedia('(hover: hover) and (pointer: fine) and (min-width: 600px)')
  const closePreview = () => closeOpenPreview?.()
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closePreview() })
  window.addEventListener('resize', closePreview)
  nav.closest('.fm-sidebar-content')?.addEventListener('scroll', closePreview, { passive: true })

  function createGroup(id: string) {
    const builtin = id === pluginsGroupId || id === adminGroupId
    const element = (builtin ? document.getElementById(id) : null) ?? document.createElement('div')
    element.id = id
    element.classList.add('sidebar-plugin-group')
    element.dataset.sidebarGroup = ''
    const templateHeading = element.querySelector<HTMLButtonElement>('#sidebar-plugin-heading')
    const heading = templateHeading ?? document.createElement('button')
    const title = element.querySelector<HTMLElement>('.sidebar-plugin-label') ?? document.createElement('div')
    const pinned = element.querySelector<HTMLElement>('#sidebar-pinned-plugins') ?? document.createElement('div')
    const extra = element.querySelector<HTMLElement>('#sidebar-plugin-preview') ?? document.createElement('div')
    const headingLabel = heading.querySelector<HTMLElement>('span') ?? document.createElement('span')
    const compactLabel = document.createElement('span')
    compactLabel.className = 'sidebar-group-compact-label'
    compactLabel.setAttribute('aria-hidden', 'true')
    const count = heading.querySelector<HTMLElement>('#sidebar-plugin-count')
    if (!templateHeading) {
      heading.type = 'button'
      heading.className = 'sidebar-plugin-heading'
      heading.append(headingLabel, compactLabel)
      const caret = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
      caret.setAttribute('class', 'sidebar-plugin-caret')
      caret.setAttribute('viewBox', '0 0 24 24')
      caret.setAttribute('width', '14')
      caret.setAttribute('height', '14')
      caret.setAttribute('aria-hidden', 'true')
      const path = document.createElementNS(caret.namespaceURI!, 'path')
      path.setAttribute('d', 'm6 9 6 6 6-6')
      path.setAttribute('fill', 'none')
      path.setAttribute('stroke', 'currentColor')
      path.setAttribute('stroke-width', '2')
      caret.append(path)
      heading.append(caret)
    }
    title.classList.add('sidebar-plugin-label')
    pinned.classList.add('sidebar-pinned-plugins')
    extra.classList.add('sidebar-plugin-preview')
    extra.id ||= 'sidebar-members-' + id
    extra.dataset.sidebarDisclosure = ''
    heading.setAttribute('aria-controls', extra.id)
    element.replaceChildren(heading, title, pinned, extra)
    let current: SidebarLayoutGroup
    let open = false
    let locked = false

    function close() {
      closeOpenPreview = undefined
      if (extra.contains(document.activeElement) && !open) heading.focus({ preventScroll: true })
      extra.hidePopover()
      extra.removeAttribute('popover')
      extra.hidden = !open
      heading.setAttribute('aria-expanded', String(open && !heading.hidden))
      options.update()
    }

    heading.addEventListener('pointerenter', event => {
      if (event.pointerType !== 'mouse' || !mouse.matches || !current.hover || open || locked
        || typeof extra.showPopover !== 'function' || heading.hidden) return
      closePreview()
      const anchor = heading.getBoundingClientRect()
      const rtl = getComputedStyle(heading).direction === 'rtl'
      extra.setAttribute('popover', 'manual')
      extra.hidden = false
      extra.style.insetInlineStart = (rtl ? innerWidth - anchor.left : anchor.right) + 'px'
      extra.style.top = anchor.top + 'px'
      extra.showPopover()
      heading.setAttribute('aria-expanded', 'true')
      extra.style.top = Math.max(8, Math.min(anchor.top, innerHeight - extra.offsetHeight - 8)) + 'px'
      closeOpenPreview = close
      options.update()
    })
    for (const target of [heading, extra]) target.addEventListener('pointerleave', event => {
      const next = event.relatedTarget
      if (closeOpenPreview === close && !(next instanceof Node && (heading.contains(next) || extra.contains(next)))) close()
    })
    heading.addEventListener('click', () => {
      if (!locked) options.toggle(current)
    })

    return {
      element,
      render(row: SidebarLayoutGroup, links: ReadonlyMap<string, HTMLElement>, expanded: boolean, saving: boolean) {
        current = row
        open = expanded
        locked = saving
        const visible: HTMLElement[] = []
        const tucked: HTMLElement[] = []
        let pendingDividers: HTMLElement[] = []
        let destination = visible
        let tuckedLinks = 0
        for (const member of row.links) {
          if ('kind' in member) {
            pendingDividers.push(options.divider(member.id))
            continue
          }
          const link = links.get(member.id)
          if (!link || !member.shown) continue
          link.hidden = false
          const needsCaret = row.show_header && row.caret && !member.pinned
          if (needsCaret) tuckedLinks++
          destination = needsCaret ? tucked : visible
          destination.push(...pendingDividers, link)
          pendingDividers = []
        }
        destination.push(...pendingDividers)
        element.hidden = !row.shown || (!visible.length && !tucked.length && (builtin || !row.show_header))
        const label = options.label(row)
        headingLabel.textContent = title.textContent = label
        compactLabel.textContent = Array.from(label).slice(0, 2).join('')
        if (count) count.textContent = String(tuckedLinks)
        heading.setAttribute('aria-label', label)
        heading.title = label
        heading.hidden = !tuckedLinks
        heading.setAttribute('aria-expanded', String(expanded && !heading.hidden))
        if (saving) heading.setAttribute('aria-disabled', 'true')
        else heading.removeAttribute('aria-disabled')
        title.hidden = !row.show_header || !heading.hidden
        if (!expanded && extra.contains(document.activeElement)) heading.focus({ preventScroll: true })
        extra.hidden = !expanded || heading.hidden
        orderSidebarChildren(pinned, visible)
        if (tucked.length && id === pluginsGroupId && options.settingsLink) tucked.push(options.settingsLink)
        orderSidebarChildren(extra, tucked)
        if (element.parentElement !== nav) nav.append(element)
        return element
      },
    }
  }

  return {
    closePreview,
    prune(ids: Set<string>) {
      for (const [id, group] of groups) {
        if (!ids.has(id) && id !== adminGroupId && id !== pluginsGroupId) {
          group.element.remove()
          groups.delete(id)
        }
      }
    },
    render(row: SidebarLayoutGroup, links: ReadonlyMap<string, HTMLElement>, expanded: boolean, locked: boolean) {
      let group = groups.get(row.id)
      if (!group) {
        group = createGroup(row.id)
        groups.set(row.id, group)
      }
      return group.render(row, links, expanded, locked)
    },
  }
}
