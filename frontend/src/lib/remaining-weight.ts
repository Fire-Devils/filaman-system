import { getLang, t } from './i18n'
import { formatGrams } from './spool-reel'

export function formatRemainingWeight(total: number | null | undefined, unknownCount = 0, inGroup = false): string {
  if (total === null) return t(inGroup ? 'spools.remainingWeightUnknown' : 'common.unknown')
  const weight = formatGrams(total, getLang())
  if (unknownCount > 0) {
    return t('spools.remainingWeightPartial', { weight, count: new Intl.NumberFormat(getLang()).format(unknownCount) })
  }
  return inGroup ? t('spools.remainingAmount', { weight }) : weight
}
