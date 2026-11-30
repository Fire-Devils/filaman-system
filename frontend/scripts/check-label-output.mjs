// Local browser fixtures only: never sends writes or print commands to a server.
import assert from 'node:assert/strict';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { chromium } from 'playwright-core';

const origin = process.argv[2] || 'http://127.0.0.1:4321';
if (!['127.0.0.1', 'localhost'].includes(new URL(origin).hostname)) throw new Error('Local test server required');
const directory = process.env.LABEL_EVIDENCE_DIR;
if (directory) await mkdir(directory, { recursive: true });
const logo = await readFile('public/logo-qr.png');
const design = { version: 2, label: { widthMm: 60, heightMm: 40, marginMm: 1, border: false }, elements: [
  { id: 'text', type: 'text', x: 2, y: 9, w: 33, h: 21, z: 0,
    template: '{filament.name}\n[font=Fraunces]Grüße[/font] [font=Space Mono]Ä Ö Ü ß[/font]\n[font=Roboto Condensed][b]größere Füße[/b][/font]',
    fontFamily: 'Space Grotesk', fontSizeMm: 2.5, fontWeight: 400, wrap: true, fitToWidth: true, minFontSizeMm: 1.5 },
  { id: 'image', type: 'image', assetId: '12345678-1234-1234-1234-123456789abc', x: 2, y: 1, w: 28, h: 7, z: 1, objectFit: 'contain' },
  { id: 'shape', type: 'shape', shape: 'circle', x: 3, y: 32, w: 5, h: 5, z: 2, fill: '#f4a123', stroke: '#000', strokeWidthMm: .3 },
  { id: 'qr', type: 'qr', x: 39, y: 12, w: 18, h: 18, z: 3, mode: 'colorLogo', linkMode: 'spool', urlTemplate: '' },
] };
const filament = { id: 8, designation: 'Matte Charcoal 11101', material_type: 'PLA', diameter_mm: 1.75, manufacturer_id: 1, manufacturer: { id: 1, name: 'Bambu Lab' }, extra: {} };
const spool = { id: 295, filament_id: 8, filament, remaining_weight_g: 432, purchase_date: '2026-10-05', extra: {} };
const migratedFilament = { ...filament, drying_temp_c: 55, bed_temp_range_c: { min: 60.1, max: 70 },
  custom_fields: { bed_temp_range_c: { min: 55, max: 65 }, spoolman_extra: { settings_extruder_temp: 210 } },
  label_field_aliases: {
    bed_temp: { target: 'bed_temp_range_c.min', definition: { field_type: 'number', config: { unit: '°C', decimal_places: 1 } } },
    my_dryer: { target: 'drying_temp_c', definition: { field_type: 'number', config: { unit: '°C', decimal_places: 1 } } },
    'spoolman_extra.settings_extruder_temp': { target: 'extruder_temp_range_c.min', definition: { field_type: 'number', config: { unit: '°C', decimal_places: 1 } } },
  } };
const migratedSpool = { ...spool, filament: migratedFilament, label_field_aliases: { bed: 'bed_temp_range_c' },
  custom_fields: { rfid_uid_2: 'CUSTOM-TAG', spool_outer_diameter_mm: 198 },
  custom_field_definitions: { spool_outer_diameter_mm: { label: 'Outer diameter', field_type: 'number', config: { unit: 'mm' } } } };
const standardDefinition = { label: 'Drying temperature', field_type: 'number', config: { unit: '°C', decimal_places: 1 } };
const temperatureDefinition = { ...standardDefinition, label: 'Extruder temperature' };
const standardFilament = { ...filament, drying_temp_c: 55, extruder_temp_range_c: { min: 225, max: 230 },
  custom_fields: { settings_extruder_temp: 210, note: 'Keep dry' }, label_field_aliases: {
    dry_temp: { target: 'drying_temp_c', definition: standardDefinition },
    settings_extruder_temp: { target: 'extruder_temp_range_c.min', definition: temperatureDefinition,
      wire: { target: 'extruder_temp_range_c', value: 210, native: { min: 210, max: 210 }, source: ['settings_extruder_temp'], retained: true, definition: temperatureDefinition } },
  } };
let standardFixture = false;
let migrated = false;
let entityResponseGate = null;
let definitionResponseGate = null;
const browser = await chromium.launch({ executablePath: process.env.CHROME_EXECUTABLE_PATH, headless: true });
try {
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  const page = await context.newPage();
  async function openDesigner() {
    await page.locator('#label-preview .label-designation, #freeform-canvas-host [data-label-svg-raster]').first().waitFor({ state: 'attached' });
    await page.locator('#tab-btn-designer').click();
  }
  page.setDefaultTimeout(30_000);
  page.on('dialog', async dialog => { console.error(dialog.message()); await dialog.dismiss(); });
  await context.addInitScript(design => {
    for (const entity of ['spool', 'filament']) {
      const key = `filaman-${entity}-label-designer-v1`;
      if (!localStorage.getItem(key)) localStorage.setItem(key, JSON.stringify({ version: 2, design }));
    }
    localStorage.setItem('sidebar-collapsed', 'true');
  }, design);
  await context.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.includes('/label-assets/') && path.endsWith('/content') || path.endsWith('/label-logo')) return route.fulfill({ contentType: 'image/png', body: logo });
    if (path.endsWith('/labels/qr-settings')) {
      return route.fulfill({ json: { base_url: 'http://192.168.1.50:8080', effective_base_url: 'http://192.168.1.50:8080' } })
    }
    let data = [];
    if (path.endsWith('/me')) data = { id: 1, email: 'label@example.test', language: 'en', roles: ['user'], permissions: [] };
    if (/\/filaments\/[89]$/.test(path)) data = { ...(standardFixture ? standardFilament : migrated ? migratedFilament : filament), id: Number(path.split('/').at(-1)) };
    if (/\/spools\/29[56]$/.test(path)) data = { ...(standardFixture ? { ...spool, filament: standardFilament } : migrated ? migratedSpool : spool), id: Number(path.split('/').at(-1)) };
    if (/\/(filaments\/[89]|spools\/29[56])$/.test(path)) {
      await entityResponseGate;
    }
    if (path.endsWith('/system-extra-fields')) await definitionResponseGate;
    if (migrated && path.endsWith('/system-extra-fields') && new URL(route.request().url()).searchParams.get('target_type') === 'filament') data = [{ id: 1, key: 'bed_temp_range_c', label: 'Bed range', field_type: 'range', config: { unit: '°C' } }];
    if (path.endsWith('/label-assets')) data = [{ id: design.elements[1].assetId, display_name: 'Fixture logo', width: 100, height: 50 }];
    if (path.endsWith('/events/stream')) return route.fulfill({ contentType: 'text/event-stream', body: ': ready\n\n' });
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
  });
  // Early preview renders must not replace saved selections before async controls exist.
  standardFixture = true;
  for (const selected of [true, false]) for (const [url, batch] of [
    ['/filaments/8/print', false], ['/spools/295/print', false],
    ['/filaments/print?ids=8,9', true], ['/spools/print?ids=295,296', true],
  ]) {
    const standardPage = await context.newPage();
    const errors = [];
    standardPage.on('pageerror', error => errors.push(error.message));
    await standardPage.addInitScript(({ selected, batch }) => {
      const separator = batch ? ':' : '.';
      const settings = { _v: 2, extraFields: selected ? {
        ['filament' + separator + 'dry_temp']: true,
        ['filament' + separator + 'settings_extruder_temp']: true,
      } : {} };
      for (const key of ['filaman-label-settings', 'filaman-filament-label-settings', 'filaman-filament-batch-label-settings']) {
        localStorage.setItem(key, JSON.stringify(settings));
      }
      localStorage.removeItem('filaman-label-active-tab');
      localStorage.removeItem('filaman-filament-label-active-tab');
    }, { selected, batch });
    await standardPage.goto(origin + url);
    await standardPage.waitForFunction(() => document.querySelector('.label-designation')?.textContent.includes('Matte Charcoal'));
    if (selected) {
      await standardPage.waitForFunction(() => [...document.querySelectorAll('.label-extra-fields')]
        .some(element => element.textContent.includes('55.0 °C') && element.textContent.includes('225.0 °C')));
      assert.equal(await standardPage.getByText('Drying temperature', { exact: true }).count(), 1);
    } else {
      await standardPage.waitForTimeout(250);
      assert.equal(await standardPage.getByText('Drying temperature', { exact: true }).count(), 0);
    }
    assert.ok(!(await standardPage.locator('.label-extra-fields').allTextContents()).some(text => text.includes('210.0')));
    assert.equal(await standardPage.locator('[data-field-token="{extra.filament.dry_temp}"], [data-field-token="{extra.filament.settings_extruder_temp}"]').count(), 0);
    assert.deepEqual(errors, []);
    await standardPage.close();
    console.log(`${url}: saved Standard aliases selected=${selected} passed`);
  }
  // Defaults cancels saved selections even when their controls arrive later.
  for (const entity of ['filament', 'spool']) for (const pending of ['entity', 'definitions']) for (const handoff of [false, true]) {
    const standardPage = await context.newPage();
    const id = entity === 'filament' ? 8 : 295;
    const settingsKey = entity === 'filament' ? 'filaman-filament-label-settings' : 'filaman-label-settings';
    await standardPage.addInitScript(({ entity, id, settingsKey, handoff }) => {
      localStorage.setItem(settingsKey, JSON.stringify({ _v: 2, showQR: false, extraFields: { 'filament.dry_temp': true } }));
      localStorage.removeItem(entity === 'filament' ? 'filaman-filament-label-active-tab' : 'filaman-label-active-tab');
      sessionStorage.clear();
      if (handoff) sessionStorage.setItem(entity === 'filament' ? 'filaman-filament-label-extra-fields' : 'filaman-label-extra-fields', JSON.stringify({
        entityId: String(id), fields: [{ key: 'filament.note', label: 'Note', source: 'filament', value: 'Keep dry' }],
      }));
    }, { entity, id, settingsKey, handoff });
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    if (pending === 'entity') entityResponseGate = gate;
    else definitionResponseGate = gate;
    const waiting = standardPage.waitForRequest(request => {
      const path = new URL(request.url()).pathname;
      return pending === 'entity' ? path === `/api/v1/${entity}s/${id}` : path.endsWith('/system-extra-fields');
    });
    try {
      await standardPage.goto(`${origin}/${entity}s/${id}/print`, { waitUntil: 'domcontentloaded' });
      await waiting;
      await standardPage.locator('#btn-reset').click();
      await standardPage.locator('#check-mat').uncheck();
      if (handoff) await standardPage.locator('[id="check-ef-filament.note"]').check();
      release();
      await standardPage.locator('[id="check-ef-filament.note"]').waitFor();
      await standardPage.waitForFunction(() => document.querySelector('.label-designation')?.textContent === 'Matte Charcoal 11101');
      assert.equal(await standardPage.locator('[id="check-ef-filament.dry_temp"]:checked').count(), 0);
      assert.ok(!(await standardPage.locator('.label-extra-fields').allTextContents()).some(text => text.includes('55.0')));
      assert.equal(await standardPage.locator('#check-mat').isChecked(), false);
      assert.equal(await standardPage.locator('[id="check-ef-filament.note"]').isChecked(), handoff);
      if (!handoff) await standardPage.locator('[id="check-ef-filament.note"]').check();
      await standardPage.waitForFunction(() => document.querySelector('.label-extra-fields')?.textContent.includes('Keep dry'));
      const stored = await standardPage.evaluate(key => JSON.parse(localStorage.getItem(key)), settingsKey);
      assert.notEqual(stored.extraFields['filament.dry_temp'], true);
      console.log(`${entity}: Defaults during ${pending}, handoff=${handoff}, later choice preserved`);
    } finally {
      release();
      entityResponseGate = null;
      definitionResponseGate = null;
      await standardPage.close();
    }
  }
  standardFixture = false;
  // A late entity response must not reset a tab the user already selected.
  for (const url of ['/spools/295/print', '/filaments/8/print', '/spools/print?ids=295,296', '/filaments/print?ids=8,9']) {
    console.log(`Checking pending-data Designer selection: ${url}`);
    let release;
    entityResponseGate = new Promise(resolve => { release = resolve; });
    const requested = page.waitForRequest(request => /\/api\/v1\/(spools\/295|filaments\/8)$/.test(new URL(request.url()).pathname));
    await page.goto(`${origin}${url}`, { waitUntil: 'domcontentloaded' });
    await requested;
    assert.equal(new URL(page.url()).pathname, url.split('?')[0]);
    await page.locator('#tab-btn-designer').click();
    assert.equal(await page.locator('#tab-btn-designer').getAttribute('aria-selected'), 'true');
    release();
    entityResponseGate = null;
    await page.locator('#freeform-canvas-host [data-label-svg-raster]').first().waitFor();
    await page.waitForFunction(() => document.querySelector('#freeform-canvas-host [data-label-element-id="text"]')?.textContent.includes('Matte Charcoal 11101'));
    assert.equal(await page.locator('#tab-btn-designer').getAttribute('aria-selected'), 'true');
    await page.evaluate(() => {
      localStorage.removeItem('filaman-label-active-tab');
      localStorage.removeItem('filaman-filament-label-active-tab');
    });
  }
  console.log('Single/batch labels: early Designer selection survives pending entity data');
  // Saved dynamic tokens render after promotion, but never become picker choices.
  migrated = true;
  for (const handoff of [false, true]) for (const entity of ['spools', 'filaments']) {
    const id = entity === 'spools' ? 295 : 8;
    await page.goto(`${origin}/${entity}/${id}/print`);
    await openDesigner();
    await page.evaluate(async ({ entity, id, handoff, design, filament }) => {
      const kind = entity === 'spools' ? 'spool' : 'filament';
      localStorage.setItem(`filaman-${kind}-label-designer-v1`, JSON.stringify({ version: 2, design: {
        ...design, elements: [{ ...design.elements[0], template: 'Dryer={extra.filament.my_dryer}; Bed={extra.spool.bed}; Tag={extra.spool.rfid_uid_2}; Dia={extra.spool.spool_outer_diameter_mm}; Range={extra.filament.bed_temp_range_c}; Printer={extra.filament.spoolman_extra.settings_extruder_temp}; Bed scalar={extra.filament.bed_temp}', w: 56, h: 30 }],
      } }));
      const { buildFilamentExtraFieldsForPrint } = await import('/src/lib/filament-label-data.ts');
      if (handoff) sessionStorage.setItem(kind === 'spool' ? 'filaman-label-extra-fields' : 'filaman-filament-label-extra-fields', JSON.stringify({
        entityId: String(id), fields: [{ key: `${kind}.note`, label: 'Note', source: kind, value: 'Keep dry' },
          ...(kind === 'filament' ? buildFilamentExtraFieldsForPrint(filament) : [])],
      }));
    }, { entity, id, handoff, design, filament: migratedFilament });
    await page.reload();
    await openDesigner();
    await page.locator('#freeform-canvas-host [data-label-svg-raster]').waitFor();
    await page.waitForFunction(expected => {
      const text = document.querySelector('#freeform-canvas-host [data-label-element-id="text"]')?.firstElementChild?.cloneNode(true);
      text?.querySelectorAll('[data-template-missing]').forEach(marker => marker.remove());
      return text?.textContent === expected;
    },
      entity === 'spools' ? 'Dryer=55.0 °C; Bed=60.1–70; Tag=CUSTOM-TAG; Dia=198 mm; Range=55–65 °C; Printer=210.0 °C; Bed scalar=60.1 °C' : 'Dryer=55.0 °C; Bed=; Tag=; Dia=; Range=55–65 °C; Printer=210.0 °C; Bed scalar=60.1 °C').catch(async error => {
        console.error({ entity, handoff, actual: await page.locator('#freeform-canvas-host [data-label-element-id="text"]').textContent() });
        throw error;
      });
    assert.equal(await page.locator('[data-field-token="{extra.filament.my_dryer}"], [data-field-token="{extra.filament.spoolman_extra.settings_extruder_temp}"], [data-field-token="{extra.spool.bed}"], [data-field-token="{extra.spool.rfid_uid_2}"], [data-field-token="{extra.spool.spool_outer_diameter_mm}"]').count(), 0);
    assert.equal(await page.locator('[id="check-ef-filament.my_dryer"], [id="check-ef-spool.bed"]').count(), 0);
  }
  migrated = false;
  await page.evaluate(design => {
    for (const entity of ['spool', 'filament']) localStorage.setItem(`filaman-${entity}-label-designer-v1`, JSON.stringify({ version: 2, design }));
    localStorage.removeItem('filaman-label-active-tab');
    localStorage.removeItem('filaman-filament-label-active-tab');
  }, design);
  console.log('Single labels: migrated aliases render with/without session handoff and stay hidden from pickers');
  for (const entity of ['spools', 'filaments']) {
    await page.goto(`${origin}/${entity}/${entity === 'spools' ? 295 : 8}/print`);
    await openDesigner();
    const surface = page.locator('#freeform-canvas-host .label-preview').first();
    await surface.locator('[data-label-svg-raster]').waitFor();
    assert.equal(await surface.locator('[data-label-output-error]').count(), 0);
    const initial = await surface.locator('[data-label-svg-raster]').getAttribute('src');
    await surface.locator('[data-label-element-id="text"]').click();
    await page.keyboard.press('End');
    await page.keyboard.type(' Ende');
    await page.waitForFunction(previous => {
      const image = document.querySelector('#freeform-canvas-host [data-label-svg-raster]');
      return image && image.getAttribute('src') !== previous;
    }, initial);
    await page.keyboard.press('Escape');
    const saved = await page.evaluate(entity => JSON.parse(localStorage.getItem(`filaman-${entity === 'spools' ? 'spool' : 'filament'}-label-designer-v1`)), entity);
    assert.ok(saved.design.elements.find(e => e.id === 'text').template.includes('Ende'));
    // Exercise undo/redo through the real keyboard controller.
    await page.locator('#freeform-canvas-host').focus();
    await page.keyboard.press('ControlOrMeta+z');
    await page.waitForFunction(key => !JSON.parse(localStorage.getItem(key)).design.elements.find(element => element.id === 'text').template.includes('Ende'), `filaman-${entity === 'spools' ? 'spool' : 'filament'}-label-designer-v1`);
    await page.keyboard.press('ControlOrMeta+Shift+z');
    await page.waitForFunction(key => JSON.parse(localStorage.getItem(key)).design.elements.find(element => element.id === 'text').template.includes('Ende'), `filaman-${entity === 'spools' ? 'spool' : 'filament'}-label-designer-v1`);
    const shape = surface.locator('[data-label-element-id="shape"][data-label-interaction-bound]');
    await shape.click();
    const frame = surface.locator('[data-label-selection-for="shape"]');
    await frame.waitFor();
    await frame.scrollIntoViewIfNeeded();
    const before = await frame.boundingBox();
    await page.mouse.move(before.x + before.width / 2, before.y + before.height / 2);
    await page.mouse.down();
    await page.mouse.move(before.x + before.width / 2 + 20, before.y + before.height / 2, { steps: 5 });
    await page.mouse.up();
    await page.waitForFunction(key => JSON.parse(localStorage.getItem(key)).design.elements.find(element => element.id === 'shape').x > 3, `filaman-${entity === 'spools' ? 'spool' : 'filament'}-label-designer-v1`);
    await page.keyboard.press('Escape');
    if (directory) await surface.screenshot({ path: `${directory}/${entity}-shared-editor.png` });
    const beforeReload = await page.evaluate(entity => localStorage.getItem(`filaman-${entity === 'spools' ? 'spool' : 'filament'}-label-designer-v1`), entity);
    await page.reload();
    await openDesigner();
    await surface.locator('[data-label-svg-raster]').waitFor();
    assert.equal(await page.evaluate(entity => localStorage.getItem(`filaman-${entity === 'spools' ? 'spool' : 'filament'}-label-designer-v1`), entity), beforeReload);
    await page.waitForFunction(async () => {
      try {
        const { renderSvgElementOutput } = await import('/src/lib/label-svg/browser.ts');
        await renderSvgElementOutput(document.querySelector('#freeform-canvas-host .label-preview'), 1417, 945, false);
        return true;
      } catch { return false; }
    });
    const exported = await page.evaluate(async () => {
      const { captureLabelElement, createLabelPagesPdf } = await import('/src/lib/label-export.ts');
      const { renderSvgElementOutput, pngDataUrl } = await import('/src/lib/label-svg/browser.ts');
      const root = document.querySelector('#freeform-canvas-host .label-preview');
      const png = await captureLabelElement(root);
      const expected = pngDataUrl((await renderSvgElementOutput(root, 1417, 945, false)).png);
      if (png !== expected) throw new Error('Export differs from shared pixels');
      const pdf = await createLabelPagesPdf([{ dataUrl: png, widthMm: 60, heightMm: 40 }]);
      const bytes = new Uint8Array(await pdf.output('blob').arrayBuffer());
      let binary = ''; for (const byte of bytes) binary += String.fromCharCode(byte);
      return { png: png.split(',')[1], pdf: btoa(binary) };
    });
    assert.equal(Buffer.from(exported.pdf, 'base64').subarray(0, 5).toString(), '%PDF-');
    if (directory) {
      await writeFile(`${directory}/${entity}-export-600dpi.png`, Buffer.from(exported.png, 'base64'));
      await writeFile(`${directory}/${entity}-export.pdf`, Buffer.from(exported.pdf, 'base64'));
    }
    for (const mode of ['individual', 'sheet']) {
      if (mode === 'sheet') {
        await page.locator('#tab-btn-sheets').click();
        await page.locator('[name="label-sheet-source"][value="designer"]').check();
        for (const [id, value] of [['sheet-columns', '2'], ['sheet-rows', '2'], ['sheet-copies', '5']]) {
          await page.locator('#' + id).fill(value);
          await page.locator('#' + id).press('Tab');
        }
        await page.locator('#sheet-print-grid').check();
        await page.waitForFunction(() => document.querySelectorAll('.label-sheet-page [data-label-svg]').length === 5);
      }
      await page.evaluate(() => {
        window.__previewInvoked = false;
        window.print = () => { window.__previewInvoked = true; }; // No physical printing.
      });
      await page.locator('#check-print-pdf').uncheck();
      await page.locator('#btn-print').click();
      await page.waitForFunction(() => window.__previewInvoked);
      const info = await page.evaluate(() => {
        const host = document.querySelector('#filaman-label-print-host');
        if (host.querySelector('[data-label-editor-chrome], [contenteditable], [data-label-selection-for]')) throw new Error('Editor chrome leaked into print');
        return { invoked: window.__previewInvoked, pages: host.querySelectorAll('.filaman-print-page').length,
          expectedWidths: [...host.querySelectorAll('[data-label-svg]')].map(label => Math.round(parseFloat(label.style.width) * 600 / 25.4)),
          widths: [...host.querySelectorAll('[data-label-svg-raster]')].map(image => image.naturalWidth) };
      });
      assert.ok(info.invoked);
      assert.equal(info.pages, mode === 'individual' ? 1 : 2);
      assert.deepEqual(info.widths, info.expectedWidths);
      const pdf = await page.pdf({ ...(directory ? { path: `${directory}/${entity}-${mode}-browser-print.pdf` } : {}), preferCSSPageSize: true, printBackground: true });
      assert.equal(pdf.subarray(0, 5).toString(), '%PDF-');
      await page.evaluate(async () => (await import('/src/lib/label-browser-print.ts')).cleanupLabelBrowserPrint());
    }
    // Switching away must not export the last designer bitmap or leave stale output errors.
    await page.locator('#tab-btn-print').click();
    await page.waitForFunction(() => document.querySelector('#label-preview .label-designation')?.textContent.includes('Matte'));
    assert.equal(await page.locator('#label-preview').getAttribute('data-label-svg'), null);
    const [download] = await Promise.all([page.waitForEvent('download'), page.locator('#btn-export-png').click()]);
    const chunks = [];
    for await (const chunk of await download.createReadStream()) chunks.push(chunk);
    const standard = Buffer.concat(chunks);
    assert.deepEqual(standard.subarray(0, 8), Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]));
    assert.notEqual(standard.toString('base64'), exported.png);
    if (directory) await writeFile(`${directory}/${entity}-standard-after-designer.png`, standard);
    await page.evaluate(() => { window.__previewInvoked = false; });
    await page.locator('#btn-print').click();
    await page.waitForFunction(() => window.__previewInvoked);
    await page.evaluate(async () => (await import('/src/lib/label-browser-print.ts')).cleanupLabelBrowserPrint());
    console.log(`${entity}: mixed fonts, image, decorated QR, inline edit, undo/redo, drag, reload passed`);
  }
} finally { await browser.close(); }
