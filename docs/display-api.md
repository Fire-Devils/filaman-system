# Display API — build your own dashboard or digital swatch board

`GET /api/v1/display` is a read-only feed of every printer FilaMan manages: each
AMS unit, each slot, and the filament in it (colour, material, manufacturer,
remaining amount), plus a small printer/job summary. It exists so you can build
a wall display, an e-paper swatch panel, a tablet kiosk or a Home Assistant card
without knowing anything about FilaMan's internals or the printer driver.

FilaMan ships a reference client at `/display`, listed in the sidebar as
**Slot View** (a full-screen swatch board that runs in any browser). Read its
source in `frontend/src/pages/display.astro` — it uses nothing but this
endpoint.

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/v1/display` | All active printers |
| `GET` | `/api/v1/display/printers/{id}` | One printer, same envelope |

Query parameters:

- `fields=full` (default) — everything below.
- `fields=slots` — only what a swatch board needs (id/name/state/active + per slot:
  `slot, label, empty, active, extruder, color, material, remaining_percent, spool_id`).
  A two-AMS printer is well under 2 KB; fine for a microcontroller.

## Authentication

Any principal holding the `display:read` permission:

- a logged-in browser session (the kiosk page uses this),
- a personal API key,
- **a registered device** — register your panel like a scale (Admin → Devices),
  give it the `display:read` scope, and send `Authorization: Device <token>`.

Users and viewers get `display:read` by default.

## Polling cheaply

The response carries an `ETag`. Send it back as `If-None-Match`; if nothing on
the board changed you get `304 Not Modified` with no body. Poll every 3–10 s.

```
GET /api/v1/display?fields=slots
If-None-Match: W/"9f2c…"
Authorization: Device 12.34.abcdef…
```

## Schema (version 3)

```jsonc
{
  "schema_version": 3,
  "generated_at": "2026-09-04T18:00:00+00:00",
  "currency": "EUR",              // for remaining_cost; app setting, default EUR
  "printers": [
    {
      "id": 11,
      "name": "P2S",
      "driver": "bambuddy",
      "connected": true,              // null when the driver reports nothing
      "state": "RUNNING",             // driver's state string, "unknown" if none
      "job": {                        // null without live data
        "name": "benchy.3mf",
        "progress": 42,               // 0-100
        "layer": 57, "total_layers": 130,
        "remaining_seconds": 3720,
        "elapsed_seconds": 900,       // null when the queue did not start this job
        "filament_grams": 42.5,       // slicer estimate for this job, null if unknown
        "eta": "2026-09-04T19:02:00+00:00"  // UTC wall clock; null when no time remains
      },
      "queue": {                      // null when the driver has no queue
        "depth": 2,                   // jobs waiting; the one printing is not counted
        "next": {                     // null when the queue has nothing waiting
          "name": "lid.3mf",
          "filament_grams": 12,
          "print_time_seconds": 1800
        }
      },
      "temperatures": {               // null without live data; °C integers
        "nozzle": 220, "nozzle_target": 220,
        "nozzle_2": null, "nozzle_2_target": null,  // second hotend; null on a single-nozzle printer
        "bed": 60,  "bed_target": 60,
        "chamber": 31, "chamber_target": null
      },
      "speed_level": 2,               // Bambu 1-4, raw
      "active": { "ams_id": 0, "slot": 1 },   // slot currently feeding, or null
      "alerts": [
        { "id": "print-paused", "severity": "warn", "title": "Print paused",
          "detail": "benchy.3mf", "source": "printer" }
      ],
      "ams": [
        {
          "ams_id": 0,                // as the printer numbers it (AMS-HT start at 128; -1 = toolheads)
          "kind": "ams",              // "ams" | "ams_ht" | "external" (spool holder, id 254/255) | "toolhead" (Moonraker toolheads, id -1, slots "T1".."TN")
          "model": "ams_2_pro",       // "ams" | "ams_lite" | "ams_2_pro" | "ams_ht", null when the driver does not say
          "label": "AMS A",           // "AMS A".."AMS D", "HT1".. — use it or make your own
          "temperature": 25.4, "humidity": 3,
          "drying": null,             // or { status, target_temp, time }
          "slots": [
            {
              "ams_id": 0, "slot": 0, "label": "A1",
              "empty": false,
              "active": false,
              "extruder": null,       // dual-nozzle printers: "left" | "right", the hotend this slot is loaded in
              "color": "#F8A813",     // always #RRGGBB; first color; "#202020" when empty
              "colors": ["#F8A813"],  // ordered #RRGGBB; more than one when the filament is multi
              "color_style": "",      // "striped" | "gradient" | "" (only when colors has 2+)
              "finish": "",           // "solid" | "translucent" | "neon" | "glow" | ""
              "color_name": "Orange",
              "material": "PLA",
              "material_subgroup": "", // filament subgroup, e.g. "galaxy"; "" when unset or empty
              "manufacturer": "SUNLU",
              "filament": "PLA Plus",
              "spool_id": 128,        // FilaMan spool id, null if only the printer sees filament
              "remaining_percent": 51,
              "remaining_grams": 510,
              "remaining_cost": 12.75, // purchase price still on the spool; null without a price or weight
              "remaining_source": "filaman",   // "filaman" | "printer" | null
              "nozzle_min": 190, "nozzle_max": 230,
              "rfid": true,
              "profile_base_name": "eSun PLA+",  // slicer profile base name; "" when unset
              "last_used": "2026-09-03T21:10:00+00:00",
              "backup_of": "B2"       // another slot with the same material+colour, or null
            }
          ]
        }
      ]
    }
  ]
}
```

Rules you can rely on:

- Numbers are raw. No pre-formatted strings, no thresholds — decide "low" yourself.
- `color` is always a 7-char `#RRGGBB`. Alpha is stripped. `colors` is that same list in filament order: one entry unless the filament's color mode is multi. `color_style` is `striped` or `gradient` only then. `finish` is the filament finish type. Slot View paints `translucent` and `glow` from that field, and also when `material_subgroup` is exactly `translucent` or `glow` and finish is unset. `galaxy`, `sparkle`, and `glitter` get specks. `cf` or `gf` on the subgroup or the material type (`PA6-CF`) gets a fiber tick. `fields=slots` does not include these extra keys.
- `profile_base_name` is the Bambuddy slicer profile base name, without the printer or nozzle suffix. It is the assigned spool's extra field `bambu_profile_base_name`, or the parent filament's field when the spool has none. It is `""` when neither is set, and when the bay has no FilaMan spool. `fields=slots` omits it.
- `job.eta` is UTC (`YYYY-MM-DDTHH:MM:SS+00:00`). Format it in the viewer's timezone. `job.filament_grams` is the job's filament weight when the queue knows it, not a live scale reading. `job.elapsed_seconds` is set when that queue item recorded a start time.
- `nozzle_2` / `nozzle_2_target` are null when the printer has one nozzle or is not reporting the second hotend.
- `remaining_cost` uses the same currency as `currency` on the payload. It is the spool purchase price (or the filament price) times remaining filament over a full spool. `fields=slots` omits it.
- A regular AMS always lists slots 0–3, even when empty. An AMS-HT lists slot 0; the external holder lists as many trays as the printer reports (labels `Ext1`, `Ext2`, …; a single holder is labelled `Ext`).
- `spool_id` is set only when FilaMan has a spool assigned to that slot; a slot
  can still be non-empty (the printer sees filament) with `spool_id: null`.
- Adding fields never bumps `schema_version`; changing a field's meaning does.

## What the feed is built from

1. **FilaMan's slot assignments** — which spool is in which slot. This works for
   every printer, with any driver, and yields colour/material/remaining from the
   spool record.
2. **The driver's live state (optional)** — a driver may implement
   `get_display_state()` on its `BaseDriver` subclass to add tray contents as the
   printer sees them, job progress, temperatures, drying and the active slot.
   Drivers for printers with toolheads (e.g. Moonraker) may return
   `active_toolhead`, the 0-based toolhead index. It takes precedence over
   `active_tray`, and `active` is then `{ "ams_id": -1, "slot": n }` (the
   toolhead unit); an empty toolhead is never marked active.
3. **The driver's health, as a fallback** — a driver without that hook still
   reports `health()`, and `connected` plus the AMS `ams_units` it carries are
   enough for the online badge and for per-unit temperature, humidity and
   `model` (from an entry's `module_type` or `info`). So
   every driver contributes something; without the hook, `job`, `temperatures`
   and `state` stay `null` and the board is still complete.

Driver authors: return either the normalised shape documented in
`app/services/display_service.py::normalize_driver_state`, or a Bambu-style
status dict — both are accepted. Keep it cached; it is called on every poll.
For `model`, pass an AMS unit's `info` hex string on as the printer sent it, or
Bambuddy's `module_type` (`ams`, `n3f`, `n3s`); either one is enough.
A Bambu-style `remain` of 0 counts as a fill level only when the tray carries a
chip id (`tag_uid`, `tray_uuid`, `rfid_uid`); an id of only zeros is no chip.
Bambu sends 0 for a spool entered by hand, which is unknown rather than empty,
so the slot then gets `remaining_percent: null`. A driver that knows a real 0
sends `remaining_percent: 0` instead.

### Freshness across workers

FilaMan runs several Gunicorn workers, but a printer driver lives in the primary
one only. The primary publishes an atomic snapshot and every other
worker serves that snapshot, so any worker can answer a poll. The primary
refreshes the snapshot every 15 seconds independently of the driver watchdog.
A poll served by the primary reads local driver state directly.
A value can be briefly behind after a filament change. A driver that is stopped
drops out of the snapshot at once rather than lingering.
