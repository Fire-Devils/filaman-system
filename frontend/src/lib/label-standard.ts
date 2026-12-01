/* eslint-disable @typescript-eslint/no-explicit-any */
import { buildQrUrl, canvasToQrImage, ensureQrCodeLoaded, getQrCodeConstructor } from './qr-code'
import { loadLabelQrSettings } from './label-qr-settings'
import { LABEL_EXPORT_DPI } from './label-export'
import { clearSvgDesignerLabel } from './label-svg/browser'
import {
  buildFilamentSwatchBackground,
  getFilamentSwatchColors,
} from './label-template'
import { buildSpoolLabelDataFromApi } from './spool-label-data'

const MM_PER_INCH = 25.4
const MIN_QR_PIXEL_SIZE = 256

function getPrintQrPixelSize(sizeMm: number) {
  return Math.max(MIN_QR_PIXEL_SIZE, Math.round(sizeMm * (LABEL_EXPORT_DPI / MM_PER_INCH)))
}

export interface StandardExtraField {
  label: string
  value: string
}

export interface StandardLabelData {
  id: string | number
  designation: string
  manufacturer: string
  material: string
  colorName: string
  hexCode: string
  colorHexes: string
  multiColorStyle: string
  extraFields: StandardExtraField[]
  /** Override the QR code URL. Defaults to /spools/{id} if omitted. */
  qrUrl?: string
  entityPath?: 'spools' | 'filaments'
}

export interface StandardLabelSettings {
  widthMm: number
  heightMm: number
  fontScale: number
  qrSizeMm: number
  showLogo: boolean
  showQR: boolean
  showID: boolean
  showManufacturer: boolean
  showMaterial: boolean
  showColor: boolean
  showColorSwatch: boolean
  showColorHex: boolean
  zoom?: number | null
}

export interface RenderStandardLabelOptions {
  element: HTMLElement
  data: StandardLabelData
  settings: StandardLabelSettings
  logoUrl?: string | null
  isStale?: () => boolean
}

export const API_DEFAULT_LABEL_SETTINGS: Readonly<StandardLabelSettings> = {
  widthMm: 60, heightMm: 40, fontScale: 1, qrSizeMm: 18,
  showLogo: true, showQR: true, showID: true, showManufacturer: true,
  showMaterial: true, showColor: true, showColorSwatch: true, showColorHex: false,
}

export function apiDefaultExtraFields(remainingWeight: string | undefined): StandardExtraField[] {
  return remainingWeight ? [{ label: 'Remaining', value: `${remainingWeight} g` }] : []
}

function toStringValue(value: unknown) {
  return value === undefined || value === null ? '' : String(value)
}

function cleanHex(value: unknown) {
  return toStringValue(value).replace(/^#/, '').trim()
}

function setHidden(element: HTMLElement, hidden: boolean) {
  element.style.display = hidden ? 'none' : ''
}

function requiredElement<T extends HTMLElement>(root: ParentNode, selector: string): T {
  const element = root.querySelector<T>(selector)
  if (!element) throw new Error(`Standard label layout is missing ${selector}`)
  return element
}

export function getStandardLabelDimensions(settings: StandardLabelSettings) {
  return {
    widthMm: settings.widthMm,
    heightMm: settings.heightMm,
  }
}

export function buildStandardLabelHtml() {
  return `
    <div class="label-id-corner"></div>
    <div class="label-top"><img class="label-logo" alt=""/><div class="label-mfr-text"></div></div>
    <div class="label-divider"></div>
    <div class="label-middle">
      <div class="label-middle-left">
        <div class="label-designation"></div>
        <div class="label-color-row"><div class="label-color-swatch"></div><span class="label-color-name"></span></div>
      </div>
      <div class="label-hex-code"></div>
    </div>
    <div class="label-bottom">
      <div class="label-bottom-left">
        <div class="label-extra-fields"></div>
      </div>
      <div class="label-qr"></div>
    </div>
  `
}

export function ensureStandardLabelLayout(container: HTMLElement) {
  if (
    container.querySelector('.label-id-corner') &&
    container.querySelector('.label-top') &&
    container.querySelector('.label-bottom')
  ) return
  container.innerHTML = buildStandardLabelHtml()
}

export function buildStandardLabelDataFromFlat(data: {
  id: unknown
  designation?: unknown
  manufacturer?: unknown
  material?: unknown
  colorName?: unknown
  hexCode?: unknown
  colorHexes?: unknown
  multiColorStyle?: unknown
  extraFields?: StandardExtraField[]
  qrUrl?: string
  entityPath?: 'spools' | 'filaments'
}): StandardLabelData {
  return {
    id: toStringValue(data.id),
    designation: toStringValue(data.designation),
    manufacturer: toStringValue(data.manufacturer),
    material: toStringValue(data.material),
    colorName: toStringValue(data.colorName),
    hexCode: cleanHex(data.hexCode),
    colorHexes: toStringValue(data.colorHexes),
    multiColorStyle: toStringValue(data.multiColorStyle),
    extraFields: data.extraFields ?? [],
    qrUrl: data.qrUrl,
    entityPath: data.entityPath,
  }
}

export function buildStandardLabelDataFromApiSpool(spool: any, extraFields: StandardExtraField[] = []): StandardLabelData {
  const data = buildSpoolLabelDataFromApi(spool)
  return buildStandardLabelDataFromFlat({
    id: data.id,
    designation: data.designation,
    manufacturer: data.manufacturer,
    material: data.type,
    colorName: data.color,
    hexCode: data.hex_code,
    colorHexes: data.color_hexes,
    multiColorStyle: data.multi_color_style,
    extraFields,
  })
}

export async function renderStandardLabel(options: RenderStandardLabelOptions) {
  if (options.isStale?.()) return

  const { element: container, data, settings } = options
  clearSvgDesignerLabel(container)
  ensureStandardLabelLayout(container)

  const widthMm = settings.widthMm
  const heightMm = settings.heightMm
  const qrSizeMm = settings.qrSizeMm
  const fontScale = settings.fontScale

  container.style.width = `${widthMm}mm`
  container.style.height = `${heightMm}mm`
  container.style.setProperty('--print-label-padding', '2mm')
  container.style.setProperty('--inner-border-style', 'none')
  container.style.setProperty('--inner-border-inset', '2mm')
  if (settings.zoom !== undefined && settings.zoom !== null) {
    container.style.zoom = String(settings.zoom)
  }

  const topArea = requiredElement<HTMLElement>(container, '.label-top')
  const topDivider = requiredElement<HTMLElement>(container, '.label-divider')
  const logoImg = requiredElement<HTMLImageElement>(container, '.label-logo')
  const manufacturerText = requiredElement<HTMLElement>(container, '.label-mfr-text')

  if (settings.showLogo && options.logoUrl) {
    logoImg.src = options.logoUrl
    logoImg.style.cssText = `display:block;max-height:${fontScale * 5}mm`
    manufacturerText.style.display = 'none'
    topArea.style.display = 'flex'
    topDivider.style.display = 'block'
  } else if ((settings.showLogo || settings.showManufacturer) && data.manufacturer) {
    logoImg.removeAttribute('src')
    logoImg.style.display = 'none'
    manufacturerText.textContent = data.manufacturer
    manufacturerText.style.cssText = `display:block;font-size:${fontScale * 11}pt`
    topArea.style.display = 'flex'
    topDivider.style.display = 'block'
  } else {
    logoImg.removeAttribute('src')
    logoImg.style.display = 'none'
    manufacturerText.style.display = 'none'
    topArea.style.display = 'none'
    topDivider.style.display = 'none'
  }

  const designationElement = requiredElement<HTMLElement>(container, '.label-designation')
  const [designation, material] = [data.designation, data.material].map(value =>
    value.normalize('NFC').toLowerCase().replace(/[^\p{L}\p{N}\p{M}]/gu, ''),
  )
  const sameAsMaterial = /[\p{L}\p{N}]/u.test(designation) && designation === material
  const fullDesignation = [data.designation, settings.showMaterial && !sameAsMaterial ? data.material : ''].filter(Boolean).join(' ')
  designationElement.textContent = fullDesignation
  designationElement.style.cssText = `font-size:${fontScale * 12}pt;display:${fullDesignation ? 'block' : 'none'}`

  const colorRow = requiredElement<HTMLElement>(container, '.label-color-row')
  const colorSwatch = requiredElement<HTMLElement>(container, '.label-color-swatch')
  const colorName = requiredElement<HTMLElement>(container, '.label-color-name')
  const hexElement = requiredElement<HTMLElement>(container, '.label-hex-code')
  const hex = cleanHex(data.hexCode)
  const swatchColors = getFilamentSwatchColors(data.colorHexes, hex)
  const swatchBackground = buildFilamentSwatchBackground(swatchColors, data.multiColorStyle)

  colorSwatch.style.display = settings.showColorSwatch && swatchBackground ? 'block' : 'none'
  colorSwatch.style.background = ''
  if (settings.showColorSwatch && swatchBackground) {
    colorSwatch.style.background = swatchBackground
  }

  colorName.style.display = settings.showColor && data.colorName ? 'inline' : 'none'
  if (settings.showColor && data.colorName) {
    colorName.textContent = data.colorName
    colorName.style.fontSize = `${fontScale * 10}pt`
  }

  colorRow.style.display = (
    (settings.showColor && data.colorName) ||
    (settings.showColorSwatch && swatchBackground) ||
    (settings.showColorHex && hex)
  ) ? 'flex' : 'none'

  if (settings.showColorHex && hex) {
    hexElement.textContent = `#${hex.toUpperCase()}`
    hexElement.style.cssText = `display:block;font-size:${fontScale * 9}pt`
  } else {
    hexElement.style.display = 'none'
  }

  const idElement = requiredElement<HTMLElement>(container, '.label-id-corner')
  setHidden(idElement, !settings.showID)
  if (settings.showID) {
    idElement.textContent = `# ${data.id}`
    idElement.style.fontSize = `${fontScale * 7}pt`
  }

  const extraFieldsElement = requiredElement<HTMLElement>(container, '.label-extra-fields')
  extraFieldsElement.innerHTML = ''
  for (const extraField of data.extraFields) {
    const div = document.createElement('div')
    div.style.cssText = `font-size:${fontScale * 7}pt;color:black;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.3`
    const labelSpan = document.createElement('span')
    labelSpan.style.cssText = 'color:#555;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace'
    labelSpan.textContent = `${extraField.label}:`
    div.appendChild(labelSpan)
    div.appendChild(document.createTextNode(` ${extraField.value}`))
    extraFieldsElement.appendChild(div)
  }

  const qrElement = requiredElement<HTMLElement>(container, '.label-qr')
  setHidden(qrElement, !settings.showQR)
  delete qrElement.dataset.labelOutputError
  if (settings.showQR) {
    qrElement.replaceChildren()
    try {
      const [{ effective_base_url: baseUrl }] = await Promise.all([loadLabelQrSettings(), ensureQrCodeLoaded()])
      if (options.isStale?.()) return
      const url = (!baseUrl && data.qrUrl) || buildQrUrl('spool', '', data.id, data.entityPath ?? 'spools', baseUrl)
      qrElement.style.width = `${qrSizeMm}mm`
      qrElement.style.height = `${qrSizeMm}mm`
      const QRCode = getQrCodeConstructor()
      if (!QRCode) throw new Error('QRCode is not available')
      new QRCode(qrElement, {
        text: url,
        width: getPrintQrPixelSize(qrSizeMm),
        height: getPrintQrPixelSize(qrSizeMm),
        colorDark: '#000',
        colorLight: '#fff',
        correctLevel: QRCode.CorrectLevel.H,
      })
      const canvas = qrElement.querySelector('canvas') as HTMLCanvasElement | null
      if (canvas) {
        qrElement.innerHTML = ''
        qrElement.appendChild(canvasToQrImage(canvas))
      }
    } catch (error) {
      if (options.isStale?.()) return
      qrElement.replaceChildren()
      qrElement.dataset.labelOutputError = error instanceof Error ? error.message : 'Label QR code could not be rendered'
    }
  }

}
