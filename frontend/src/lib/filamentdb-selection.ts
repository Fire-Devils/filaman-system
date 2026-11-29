/** Pure selection rules for the FilaMan-DB import wizard. */

export interface SelectableFilament {
  id?: number | null
}

/** Stable key for a manufacturer selection (order independent). */
export function mfrSelectionKey(ids: Iterable<number>): string {
  return [...ids].sort((a, b) => a - b).join(',')
}

/** Keep only values of `set` that are in `validIds` (mutates `set`). */
export function retainIds(set: Set<number>, validIds: Iterable<number>): void {
  const valid = new Set(validIds)
  for (const id of [...set]) if (!valid.has(id)) set.delete(id)
}

/**
 * Selected filament IDs that are currently visible (manufacturer selected and
 * material filter passed). Hidden ones keep their tick elsewhere but are not
 * counted nor imported.
 */
export function visibleSelectedIds<F extends SelectableFilament>(
  filaments: F[],
  selected: ReadonlySet<number>,
  isVisible: (f: F) => boolean,
): number[] {
  const out: number[] = []
  for (const f of filaments) {
    if (f.id && selected.has(f.id) && isVisible(f)) out.push(f.id)
  }
  return out
}

/** Import-Knopf: gesperrt ohne sichtbare Auswahl oder solange ein Lauf aktiv ist. */
export function importButtonDisabled(visibleSelectedCount: number, busy: boolean): boolean {
  return busy || visibleSelectedCount === 0
}
