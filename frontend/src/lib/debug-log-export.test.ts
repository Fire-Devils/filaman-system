import { describe, expect, it } from 'vitest'
import { buildDebugExport, debugExportFilename, redactDebugEntries } from './debug-log-export'

const entry = (payload: unknown, topic = 'device/01P00A123456789/report') => ({ ts: '2026-01-01T00:00:00Z', dir: 'in', topic, payload })

describe('redactDebugEntries', () => {
  it('redacts keys nested in objects and arrays, case-insensitive', () => {
    const [r] = redactDebugEntries([entry({ print: { Access_Code: '123', list: [{ Password: 'x', keep: 1 }, { token: 't' }] } })])
    expect(r.payload).toEqual({ print: { Access_Code: '***', list: [{ Password: '***', keep: 1 }, { token: '***' }] } })
  })
  it('replaces IPv4 addresses in strings', () => {
    const [r] = redactDebugEntries([entry({ msg: 'connect 192.168.1.20:8883 ok' })])
    expect(r.payload).toEqual({ msg: 'connect x.x.x.x:8883 ok' })
  })
  it('replaces serial values inside topic and other strings', () => {
    const [r] = redactDebugEntries([entry({ info: { sn: '01P00A123456789' }, note: 'dev 01P00A123456789 here' })])
    expect(r.topic).toBe('device/***/report')
    expect(r.payload).toEqual({ info: { sn: '***' }, note: 'dev *** here' })
  })
  it('does not mutate the input', () => {
    const input = [entry({ sn: 'ABCD1234', ip: '10.0.0.1' })]
    const copy = JSON.parse(JSON.stringify(input))
    redactDebugEntries(input)
    expect(input).toEqual(copy)
  })
})

describe('buildDebugExport', () => {
  it('builds header fields and entry_count', () => {
    const out = buildDebugExport([entry({ a: 1 }), entry({ b: 2 })], { printerId: '7', driverKey: 'bambu', now: new Date('2026-01-02T03:04:05Z') })
    expect(out.exported_at).toBe('2026-01-02T03:04:05.000Z')
    expect(out.printer_id).toBe('7')
    expect(out.driver_key).toBe('bambu')
    expect(out.entry_count).toBe(2)
    expect(out.entries).toHaveLength(2)
    expect('filaman_version' in out).toBe(false)
  })
  it('names the file with a timestamp', () => {
    expect(debugExportFilename('7', new Date(2026, 0, 2, 3, 4, 5))).toBe('filaman-mqtt-printer-7-20260102-030405.json')
  })
})

describe('redactDebugEntries keeps version strings', () => {
  it('does not treat firmware versions with leading zeros as IP addresses', () => {
    const [entry] = redactDebugEntries([{ ts: 't', dir: 'in', topic: 'x', payload: { sw_ver: '01.01.03.00', ap: '00.00.66.66', ip: 'a', url: 'http://192.168.1.20/x' } }])
    const p = entry.payload as Record<string, string>
    expect(p.sw_ver).toBe('01.01.03.00')
    expect(p.ap).toBe('00.00.66.66')
    expect(p.url).toBe('http://x.x.x.x/x')
  })
})

describe('redactDebugEntries covers more secrets', () => {
  it('masks the printer in the topic even when the payload has no sn', () => {
    const [e] = redactDebugEntries([{ ts: 't', dir: 'in', topic: 'device/SOMEPRINTER42/report', payload: { print: {} } }])
    expect(e.topic).toBe('device/***/report')
  })
  it('masks camelCase and compound keys, keeps look-alikes', () => {
    const [e] = redactDebugEntries([{ ts: 't', dir: 'in', topic: 'x', payload: {
      accessCode: 'a', lan_access_code: 'b', apiKey: 'c', printerSerial: 'd', ipAddress: 'e', mac: 'f', userName: 'g',
      snow: 8192, tray_now: '0', info: '240002006', ship: 1, tip: 2,
    } }])
    const p = e.payload as Record<string, unknown>
    for (const k of ['accessCode', 'lan_access_code', 'apiKey', 'printerSerial', 'ipAddress', 'mac', 'userName']) expect(p[k]).toBe('***')
    expect(p.snow).toBe(8192)
    expect(p.tray_now).toBe('0')
    expect(p.info).toBe('240002006')
    expect(p.ship).toBe(1)
    expect(p.tip).toBe(2)
  })
  it('masks Bambu serial shapes, MAC, IPv6, e-mail and URL credentials in any string', () => {
    const [e] = redactDebugEntries([{ ts: 't', dir: 'in', topic: 'x', payload: {
      msg: 'printer 01P00A123456789 at fe80::1 mac AA:BB:CC:DD:EE:FF mail a.b@example.com ftp://bblp:12345678@host/x',
    } }])
    const msg = (e.payload as Record<string, string>).msg
    expect(msg).not.toMatch(/01P00A123456789|fe80::1|AA:BB:CC|a\.b@example|bblp|12345678/)
    expect(msg).toContain('ftp://***@')
  })
})
