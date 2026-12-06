# Spool event log

Every change to a spool's state is written as a `SpoolEvent` that records what
it changed. That record is what lets FilaMan undo events exactly.

## What is tracked

These spool fields are tracked:

| Field | Changed by, for example |
| --- | --- |
| `remaining_weight_g` | consumption, measurement, adjustment, spool full |
| `empty_spool_weight_g` | tara change |
| `status_id` | status change, auto open, auto empty |
| `location_id` | move, location deleted |
| `opened_at`, `archived_at` | status change |
| `last_used_at` | consumption |
| `last_dried_at` | drying |

Each event stores the old and new value of every tracked field it touched in
`meta.changes`:

```json
{ "changes": { "remaining_weight_g": [30.0, 0.0], "status_id": [2, 5] } }
```

The pair is the real change, not the booked amount: a 50 g consumption on a spool
with 30 g left books `delta_weight_g: -50` for statistics and records
`[30.0, 0.0]`. Date values are stored as UTC ISO strings.

## How events are written

`SpoolEventLog` (`app/services/spool_event_log.py`) writes each event together
with its change. `SpoolService` uses it for every action.

A changed spool that nobody logged is caught by a `before_flush` listener
(`app/core/spool_event_listener.py`). It writes an event with
`source: "untracked"` and the exact change, so that direct ORM writes stay
reversible too, for example from a plugin. The event type is the new status key
if the status changed, `move_location` if only the location changed, and
`manual_adjust` (with `adjustment_type: "edit"`) otherwise.

## Undoing events

`POST /spools/{id}/events/undo` (permission `spool_events:undo`) undoes events
newest first, by event id (not by `event_at`, which can be backdated). For each
event FilaMan checks that the spool still holds the recorded new values, then
restores the old ones and deletes the event.

| Request field | Meaning |
| --- | --- |
| `from_event_id` | Undo this event and every newer one. Leave it out to undo all events. |
| `expected_newest_event_id` | The newest event the caller has seen. If a newer one has arrived since, the request fails with `409 history_changed`. |
| `remaining_weight_g`, `status` | Starting state after undoing **all** events. Not allowed together with `from_event_id`. |
| `dry_run`, `confirm` | `dry_run: true` previews; a real undo needs `confirm: true`. |

To undo a single wrong booking, pass the newest event as `from_event_id`. The
automatic events it caused (such as the switch to *empty*) are newer, so they are
undone with it. A UI should do a dry run first, show the events listed in
`undone`, and send the newest id it showed as `expected_newest_event_id`. That
way a print booked in the meantime is not undone without the user seeing it.

Either all events are undone or none. Linked print job usages are kept and only
lose their event link.

Event ids are never reused, even after an undo deleted the newest events. SQLite
needs `AUTOINCREMENT` for that (migration `b5d2e8f4a137`); without it a new event
could get the id of an undone one and pass an outdated `expected_newest_event_id`.

| Error | Meaning |
| --- | --- |
| `409 untracked_change` | The spool no longer holds the value the event recorded; something changed it without an event. Nothing was undone. |
| `409 not_reversible` | A weight, status or location event from before change tracking. Only undoing all events handles these, by estimate (`weight_source` `deltas` or `initial` instead of `recorded`). |
| `409 history_changed` | A newer event than `expected_newest_event_id` exists. |
| `409 status_missing` | The status to restore was deleted. |
| `409 weight_not_derivable` | Undo all over old events: the weight cannot be estimated. Pass `remaining_weight_g`. |
| `422 overrides_need_all` | `remaining_weight_g` or `status` together with `from_event_id`. |

Undoing a move to a location that was deleted since then leaves the spool without
a location and returns the warning `location_missing`.

Events without `meta.changes` that are not weight, status or location events (a
plugin's own event type, for example) are informational and are simply removed.

After an undo, a printer that sends an already booked consumption again (same
job key) books it again.

## Rules for plugins and new code

- Change spools through `SpoolService`, or through the ORM on a loaded `Spool`.
  Both are logged.
- **Never** write tracked fields with bulk SQL (`update(Spool).values(...)`). It
  bypasses the session, so no event is written, and every later undo past that
  point fails with `untracked_change`. `tests/test_spool_event_log.py` fails if
  `app/` contains such a statement.
- To log a change with your own event type, use
  `SpoolEventLog(db).record(spool, "my_event", event_at=..., changes={...})`.
  An event you add yourself without `meta.changes` cannot undo anything.
