// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFile } from 'node:fs/promises'

vi.mock('./label-svg/runtime.mjs', async importOriginal => {
  const module = await importOriginal<typeof import('./label-svg/runtime.mjs')>()
  return { createSvgRuntime: (_readAsset: unknown, raster: boolean) => module.createSvgRuntime((path: string) => readFile(`node_modules/${path}`), raster) }
})

import {
  getDesignerLabelDimensions,
  renderDesignerLabel,
} from './label-designer'
import { API_DEFAULT_LABEL_SETTINGS, buildStandardLabelDataFromFlat, renderStandardLabel } from './label-standard'
import { abortAllRequests } from './abort'
import { waitForLabelOutputAssets } from './label-output-readiness'
import type { LabelDesignV2 } from './freeform-label/types'

const PAGE_STYLE_SENTINEL = '/* pre-existing page style */'
let pageStyle: HTMLStyleElement

beforeEach(() => {
  document.head.innerHTML = ''
  document.body.innerHTML = '<div id="label"></div>'
  pageStyle = document.createElement('style')
  pageStyle.id = 'page-style'
  pageStyle.textContent = PAGE_STYLE_SENTINEL
  document.head.appendChild(pageStyle)
  Object.assign(window, { QRCode: {} })
})

afterEach(() => {
  Reflect.deleteProperty(window, 'QRCode')
})

function expectNoBrowserPrintCss() {
  expect(document.querySelector('#page-style')).toBe(pageStyle)
  expect(pageStyle.textContent).toBe(PAGE_STYLE_SENTINEL)
  expect([...document.head.querySelectorAll('style')].some(
    style => style.textContent?.includes('@page'),
  )).toBe(false)
}

describe('label renderers', () => {
  it.each([
    ['透明', '聚乳酸', '透明 聚乳酸'],
    ['Прозрачный', 'ПЛА', 'Прозрачный ПЛА'],
    ['شفاف', 'بلاستيك', 'شفاف بلاستيك'],
    ['क', 'का', 'क का'],
    ['١٢', '٣٤', '١٢ ٣٤'],
    ['Cafe\u0301', 'Café', 'Cafe\u0301'],
    ['Cafe\u0301', 'Cafe', 'Cafe\u0301 Cafe'],
    ['PET-G', 'PETG', 'PET-G'],
    ['ПЛА', 'пла', 'ПЛА'],
    ['!!!', '???', '!!! ???'],
    ['\u0301', '\u0301', '\u0301 \u0301'],
    ['', '聚乳酸', '聚乳酸'],
    ['透明', '', '透明'],
    ['', '', ''],
  ])('preserves distinct material text for %s / %s', async (designation, material, expected) => {
    await renderStandardLabel({
      element: document.querySelector<HTMLElement>('#label')!,
      settings: { ...API_DEFAULT_LABEL_SETTINGS, showQR: false },
      data: buildStandardLabelDataFromFlat({ id: 1, designation, material }),
    })
    expect(document.querySelector('.label-designation')?.textContent).toBe(expected)
  })

  it('reads physical dimensions from a v2 freeform design', () => {
    expect(getDesignerLabelDimensions({
      version: 2,
      label: { widthMm: 72, heightMm: 36, marginMm: 1, border: false },
      elements: [],
    })).toEqual({ widthMm: 72, heightMm: 36 })
  })

  it('does not add browser print CSS when rendering a standard label', async () => {
    await renderStandardLabel({
      element: document.querySelector<HTMLElement>('#label')!,
      data: {
        id: '1',
        designation: 'PET-G',
        manufacturer: 'FilaMan',
        material: 'PETG',
        colorName: 'Black',
        hexCode: '000000',
        colorHexes: '#000000',
        multiColorStyle: 'bands',
        extraFields: [],
      },
      settings: {
        widthMm: 60,
        heightMm: 40,
        fontScale: 1,
        qrSizeMm: 18,
        showLogo: false,
        showQR: false,
        showID: true,
        showManufacturer: true,
        showMaterial: true,
        showColor: true,
        showColorSwatch: true,
        showColorHex: true,
      },
    })

    expectNoBrowserPrintCss()
    expect(document.querySelector('.label-designation')?.textContent).toBe('PET-G')
  })

  it('rejects legacy settings instead of retaining the old runtime renderer', async () => {
    await expect(renderDesignerLabel({
      element: document.querySelector<HTMLElement>('#label')!,
      data: {
        id: '1',
        'filament.id': '1',
        'filament.name': 'Sample PLA',
        'filament.material': 'PLA',
        'filament.color': 'Black',
        'filament.colors': 'Black',
        'filament.color_hex': '#000000',
        'filament.color_hexes': '#000000',
        'filament.manufacturer': 'FilaMan',
        'filament.manufacturer_id': '1',
        'filament.color_mode': 'single',
        'filament.multi_color_style': 'bands',
        'filament.extruder_temp': '210',
        'filament.bed_temp': '60',
        'filament.raw_material_weight_g': '1000',
        'filament.weight': '1000',
      },
      settings: {},
    } as unknown as Parameters<typeof renderDesignerLabel>[0]))
      .rejects.toThrow('A version 2 label design is required')
  })

  it('renders v2 freeform designs through the shared Designer entry point', async () => {
    const design: LabelDesignV2 = {
      version: 2,
      label: { widthMm: 72, heightMm: 35, marginMm: 1, border: false },
      elements: [{
        id: 'title',
        type: 'text',
        x: 2,
        y: 3,
        w: 50,
        h: 8,
        z: 0,
        template: '{filament.name}',
        fontFamily: 'Space Grotesk',
        fontSizeMm: 4,
        fontWeight: 700,
        italic: false,
        underline: false,
        align: 'left',
        color: '#000000',
        wrap: false,
      }],
    }
    const root = document.querySelector<HTMLElement>('#label')!

    await renderDesignerLabel({
      element: root,
      design,
      data: {
        id: '1',
        'filament.id': '1',
        'filament.name': 'Freeform PLA',
        'filament.material': 'PLA',
        'filament.color': 'Black',
        'filament.colors': 'Black',
        'filament.color_hex': '#000000',
        'filament.color_hexes': '#000000',
        'filament.manufacturer': 'FilaMan',
        'filament.manufacturer_id': '1',
        'filament.color_mode': 'single',
        'filament.multi_color_style': 'bands',
        'filament.extruder_temp': '210',
        'filament.bed_temp': '60',
        'filament.raw_material_weight_g': '1000',
        'filament.weight': '1000',
      },
    })

    expect(root.style.width).toBe('72mm')
    expect(root.querySelector('[data-label-svg-raster]')).not.toBeNull()
    expect(root.hasAttribute('data-label-output-error')).toBe(false)
    expect(root.querySelector('[data-label-element-id="title"]')).toBeNull()
    expectNoBrowserPrintCss()
  })
})

it('blocks a Standard label after the address request fails and allows output after retry', async () => {
  abortAllRequests()
  const element = document.querySelector<HTMLElement>('#label')!
  const fetchSettings = vi.fn()
    .mockResolvedValueOnce(new Response('', { status: 503 }))
    .mockResolvedValueOnce(Response.json({ base_url: '', effective_base_url: '' }))
  vi.stubGlobal('fetch', fetchSettings)
  class TestQrCode {
    static CorrectLevel = { H: 2 }
    constructor(node: HTMLElement, options: { text: string }) { node.textContent = options.text }
  }
  Object.assign(window, { QRCode: TestQrCode })
  const render = () => renderStandardLabel({
    element,
    settings: { ...API_DEFAULT_LABEL_SETTINGS, showLogo: false },
    data: buildStandardLabelDataFromFlat({ id: 1, designation: 'PLA' }),
  })
  try {
    await render().catch(() => undefined)
    await expect(waitForLabelOutputAssets([element])).rejects.toThrow('Could not load the label QR address')
    await render()
    expect(element.querySelector('.label-qr')?.textContent).toContain('/spools/1')
    await expect(waitForLabelOutputAssets([element])).resolves.toBeUndefined()
  } finally {
    abortAllRequests()
    vi.unstubAllGlobals()
  }
})
