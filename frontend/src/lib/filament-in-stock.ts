export const IN_STOCK_STORAGE_KEY = 'filaman-filaments-in-stock'

export function readInStock(storage: Pick<Storage, 'getItem'> = localStorage): boolean {
  try {
    return storage.getItem(IN_STOCK_STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

export function writeInStock(on: boolean, storage: Pick<Storage, 'setItem' | 'removeItem'> = localStorage): void {
  try {
    if (on) storage.setItem(IN_STOCK_STORAGE_KEY, '1')
    else storage.removeItem(IN_STOCK_STORAGE_KEY)
  } catch { /* storage unavailable: the choice just is not remembered */ }
}
