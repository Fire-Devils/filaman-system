# Slicer-Link

## Deutsch

Der Slicer-Link ist ein kleines Python-Skript (nur Standardbibliothek, Python 3.8+). Es läuft nach dem Slicen, liest Filamentverbrauch und Druckzeit aus dem G-Code und meldet sie an FilaMan. Dort entsteht ein offener Druckjob (`source = slicer_link`), den du beim Druckende auf der Seite „Druckjobs“ bestätigst. Erst dann wird der Verbrauch von den Spulen abgebucht. Meldet der Drucker das Druckende selbst, schließt FilaMan den Job [automatisch ab](#automatisch-abschließen).

Bambu Studio schreibt keine Verbrauchswerte je Filament in den G-Code, nur Gesamtwerte und die Liste der benutzten Filamente. Das Skript (ab 1.2.0) nimmt bei einem benutzten Filament dieses, bei mehreren verteilt es den Verbrauch anhand der Extrusion je Werkzeug im G-Code.

### Einrichtung

1. Einstellungen, Slicer-Link: Skript herunterladen und an einem festen Ort ablegen.
2. Einstellungen, API-Keys: eigenen Key anlegen. Der Key braucht die Berechtigung `print_jobs:create`.
3. Auf der Slicer-Link-Seite den Drucker wählen und die fertige Befehlszeile kopieren. `PYTHON_PATH` und `SCRIPT_PATH` durch deine Pfade ersetzen.
4. Testen: dieselbe Zeile mit `--test` im Terminal ausführen. Der Drucker steht danach als „verbunden“ auf der Seite.

```
python filaman_slicer_link.py --url https://filaman.local --key <API-KEY> --printer <ID> [--map 0=1,1=2] [--test] <gcode-pfad>
```

Der Key geht auch über die Umgebungsvariable `FILAMAN_API_KEY`. Das Skript beendet sich immer mit Exit-Code 0 und bricht das Slicen nie ab. Fehler stehen in `~/.filaman_slicer_link.log`.

### Optionen

| Option | Pflicht | Bedeutung |
|--------|---------|-----------|
| `--url` | ja | FilaMan-Adresse. Ersatz: Umgebungsvariable `FILAMAN_URL`. |
| `--key` | ja | API-Key. Ersatz: Umgebungsvariable `FILAMAN_API_KEY`. |
| `--printer <ID>` | nein | Drucker-ID in FilaMan. |
| `--map 0=1,1=2` | nein | Filament-Index im Slicer (ab 0) = Slotnummer. Ungültige Einträge werden ins Log geschrieben und übersprungen. Siehe [Slot-Zuordnung](#slot-zuordnung). |
| `--test` | nein | Nur Verbindungstest, sendet keinen Druck. Gibt „connection OK“ bzw. „connection FAILED“ aus und meldet eine neuere Skriptversion. |
| `<G-Code-Pfad>` | ja | Hängt der Slicer selbst als letztes Argument an. |

Unbekannte Optionen werden ignoriert. Der Exit-Code ist immer 0, das Slicen bricht nie ab. Fehler stehen in `~/.filaman_slicer_link.log`. Die Datei wird ab 256 KB neu angelegt.

### Je Slicer

- **PrusaSlicer / SuperSlicer:** Druckeinstellungen, Ausgabeoptionen, Nachbearbeitungsskripte: Befehlszeile eintragen.
- **OrcaSlicer / BambuStudio:** Prozess, Sonstiges, Nachbearbeitungsskripte: Befehlszeile eintragen.
- **Cura:** noch kein automatischer Aufruf. Nach dem Export den Befehl von Hand im Terminal ausführen und den G-Code-Pfad anhängen. Cura liefert nur Meter, FilaMan rechnet über Dichte und Durchmesser der Spule in Gramm um (Fallback 1,24 g/cm³ und 1,75 mm).

Der Slicer hängt den G-Code-Pfad selbst als letztes Argument an. Wie der Jobname entsteht, steht unten unter „Name des Jobs“.

### Name des Jobs

Das Skript nimmt den ersten passenden Treffer:

1. Umgebungsvariable `SLIC3R_PP_OUTPUT_NAME`. PrusaSlicer, SuperSlicer und OrcaSlicer setzen sie auf den geplanten Ausgabedateinamen. Verwendet wird der Dateiname ohne Ordner und Endung.
2. Dateiname der G-Code-Datei, ohne Ordner und Endung.
3. Name aus den G-Code-Kommentaren `; model name`, `; plate name`, `; plate_name` oder `; object name`. Fehlen diese (z. B. bei OrcaSlicer), nimmt das Skript ab Version 1.1.0 die Objektnamen aus den Zeilen `; printing object …`, ohne Endung wie `.stl`. Mehrere Objekte werden aufgezählt, ab vier gekürzt, z. B. „Halter, Deckel, Clip +2“.
4. Notlösung: der Dateiname aus Schritt 2, sonst „Slicer job“.

Stufe 1 und 2 werden übersprungen, wenn der Name wie eine Temp-Datei aussieht: nur Ziffern, 16 oder mehr Hex-Zeichen oder Beginn mit `tmp` bzw. `temp`.

**Wichtig:** OrcaSlicer (getestet mit 2.5.0) schreibt keine Modell- oder Plattennamen in den G-Code, nur die Objektnamen. Normalerweise kommt der Jobname bei Orca deshalb aus dem Ausgabedateinamen. Stufe 3 greift nur, wenn Orca über eine Temp-Datei exportiert. Den Plattennamen liest das Skript nicht aus dem Slicer-Projekt. Dafür gehört `{plate_name}` ins Dateinamen-Format (siehe unten).

Längere Namen als 255 Zeichen kürzt das Skript ab Version 1.1.0 selbst, ältere Versionen scheitern daran. Leerzeichen am Rand werden entfernt.

**Namen im Slicer steuern:**

- **OrcaSlicer:** Prozesseinstellungen → Sonstiges → Dateinamen-Format. Standard ist `{input_filename_base}_{filament_type[initial_no_support_extruder]}_{int(total_weight*10) / 10.0}g_{print_time}.gcode`. Soll der Plattenname im Namen stehen, nimm `{plate_name}` auf, z. B. `{input_filename_base}_{plate_name}.gcode`.
- **PrusaSlicer:** Druckeinstellungen → Ausgabeoptionen → Ausgabedateinamen-Format.

Alles im Dateinamen landet im Jobnamen, beim Standardformat von Orca also auch Gewicht und Druckzeit.

### Slot-Zuordnung

Standard: Werkzeug/Filament-Index `i` (T0, T1, …, ab 0) geht an den `i`-ten aktiven Slot des Druckers, sortiert nach `slot_no`. Bei Bambu-Druckern sind das erst die AMS-Slots (AMS 1 Slot 1 bis 4 sind `slot_no` 0 bis 3, AMS 2 folgt mit 4 bis 7), danach der externe Halter. Explizit überschreibst du das mit `--map 0=1,1=2` (Index=`slot_no`, nur die genannten Indizes). Die Slicer-Link-Seite zeigt die Standardzuordnung je Drucker.

Je Index meldet FilaMan zurück, welche Spule gefunden wurde, oder `null` mit Grund `no_slot` (kein Slot) bzw. `slot_empty` (Slot leer). Einträge mit 0 g werden ausgelassen.

### Automatisch abschließen

Endet ein Druck, markiert FilaMan den passenden offenen Slicer-Link-Job selbst als „Abgeschlossen“ oder „Fehlgeschlagen“. Vorerst braucht das das PrusaLink-Plugin ab Version 0.2.0, andere Druckertreiber können es noch nicht.

- **Zuordnung:** gleicher Drucker und gleicher Dateiname, der Job wurde vor Druckbeginn angelegt. Benenne die Datei beim Hochladen nicht um.
- **Nur eindeutig:** Passt kein Job oder passen mehrere (z. B. dieselbe Datei zweimal exportiert), bleiben alle offen.
- **Verbrauch:** Er kommt vom Drucker und wird nicht doppelt gebucht. Steht der Verbrauchsmodus auf „FilaMan“, bucht FilaMan die geplanten Gramm anteilig zum Druckfortschritt.
- **Unklares Ende:** Verschwindet der Druck unter 99 % Fortschritt (z. B. Verbindung weg), bleibt der Job offen. Er bleibt auch offen, wenn der Drucker nichts gebucht hat, obwohl der Druck schon lief.

### API

Alle Pfade unter `/api/v1/slicer-link`. Auth per Session oder API-Key (`Authorization: ApiKey uak.<id>.<secret>`).

- `POST /jobs` (`print_jobs:create`): `{printer_id, job_name, slicer, slicer_version?, print_time_s?, filaments:[{index, weight_g?, length_mm?, material?, color_hex?}], script_version, slot_map?}`. Antwort: `{job_id, mapping, latest_script_version, update_available}`.
- `POST /ping` (`print_jobs:create`): legt keinen Job an, merkt sich den Kontakt.
- `GET /status`: Kontakt je Drucker, Standardzuordnung, letzte Jobs, neueste Skriptversion.
- `GET /script`: Skript als Download.

Der letzte Kontakt liegt in `slicer_link_contacts.json` im Datenverzeichnis (keine Datenbankmigration).

## English

Slicer-Link is a small Python script (standard library only, Python 3.8+). It runs after slicing, reads filament usage and print time from the G-code and reports them to FilaMan. FilaMan creates an open print job (`source = slicer_link`), which you confirm on the Print Jobs page when the print is done. Only then is the consumption booked on the spools. If the printer reports the end of the print, FilaMan [completes the job automatically](#automatic-completion).

### Setup

1. Settings, Slicer-Link: download the script and keep it in a permanent place.
2. Settings, API Keys: create a key of its own. It needs the `print_jobs:create` permission.
3. On the Slicer-Link page pick the printer and copy the finished command line. Replace `PYTHON_PATH` and `SCRIPT_PATH` with your paths.
4. Test: run the same line with `--test` in a terminal. The printer then shows as connected on the page.

```
python filaman_slicer_link.py --url https://filaman.local --key <API-KEY> --printer <ID> [--map 0=1,1=2] [--test] <gcode-path>
```

The key can also come from the `FILAMAN_API_KEY` environment variable. The script always exits with code 0 and never aborts slicing. Errors go to `~/.filaman_slicer_link.log`.

### Options

| Option | Required | Meaning |
|--------|----------|---------|
| `--url` | yes | FilaMan address. Alternative: environment variable `FILAMAN_URL`. |
| `--key` | yes | API key. Alternative: environment variable `FILAMAN_API_KEY`. |
| `--printer <ID>` | no | Printer ID in FilaMan. |
| `--map 0=1,1=2` | no | Filament index in the slicer (from 0) = slot number. Invalid entries are written to the log and skipped. See [Slot Mapping](#slot-mapping). |
| `--test` | no | Connection test only, sends no print. Prints "connection OK" or "connection FAILED" and reports a newer script version. |
| `<G-code path>` | yes | The slicer appends it itself as the last argument. |

Unknown options are ignored. The exit code is always 0, so slicing never aborts. Errors are written to `~/.filaman_slicer_link.log`. The file is started anew once it reaches 256 KB.

### Per slicer

- **PrusaSlicer / SuperSlicer:** Print Settings, Output options, Post-processing scripts: enter the command line.
- **OrcaSlicer / BambuStudio:** Process, Others, Post-processing scripts: enter the command line.
- **Cura:** no automatic hook yet. After exporting, run the command by hand in a terminal and append the G-code path. Cura only reports metres, so FilaMan converts to grams with the spool's density and diameter (fallback 1.24 g/cm³ and 1.75 mm).

The slicer appends the G-code path as the last argument itself. How the job name is built is described below under "Job name".

### Job name

The script takes the first match:

1. Environment variable `SLIC3R_PP_OUTPUT_NAME`. PrusaSlicer, SuperSlicer and OrcaSlicer set it to the planned output file name. The file name without folder and extension is used.
2. File name of the G-code file, without folder and extension.
3. Name from the G-code comments `; model name`, `; plate name`, `; plate_name` or `; object name`. If these are missing (e.g. with OrcaSlicer), the script takes the object names from the `; printing object …` lines from version 1.1.0 on, without an extension such as `.stl`. Several objects are listed, from four on shortened, e.g. "Holder, Lid, Clip +2".
4. Fallback: the file name from step 2, otherwise "Slicer job".

Steps 1 and 2 are skipped if the name looks like a temp file: digits only, 16 or more hex characters, or starting with `tmp` or `temp`.

**Important:** OrcaSlicer (tested with 2.5.0) writes no model or plate names into the G-code, only the object names. So with Orca the job name normally comes from the output file name. Step 3 only applies when Orca exports via a temp file. The script does not read the plate name from the slicer project. For that, add `{plate_name}` to the filename format (see below).

From version 1.1.0 on the script shortens names longer than 255 characters itself; older versions fail on them. Leading and trailing spaces are removed.

**Controlling the name in the slicer:**

- **OrcaSlicer:** Process → Others → Filename format. The default is `{input_filename_base}_{filament_type[initial_no_support_extruder]}_{int(total_weight*10) / 10.0}g_{print_time}.gcode`. To get the plate name into the job name, include `{plate_name}`, e.g. `{input_filename_base}_{plate_name}.gcode`.
- **PrusaSlicer:** Print Settings → Output options → Output filename format.

Everything in the file name ends up in the job name, with Orca's default format that includes weight and print time.

### Slot mapping

Default: tool/filament index `i` (T0, T1, … from 0) goes to the `i`-th active slot of the printer, ordered by `slot_no`. On Bambu printers that is the AMS slots first (AMS 1 slots 1 to 4 are `slot_no` 0 to 3, AMS 2 continues with 4 to 7), then the external holder. Override explicitly with `--map 0=1,1=2` (index=`slot_no`, only the listed indexes). The Slicer-Link page shows the default mapping per printer.

For each index FilaMan reports which spool was found, or `null` with reason `no_slot` or `slot_empty`. Entries with 0 g are left out.

### Automatic completion

When a print ends, FilaMan marks the matching open Slicer-Link job as “Completed” or “Failed” by itself. For now this needs the PrusaLink plugin 0.2.0 or later; other printer drivers cannot do it yet.

- **Matching:** same printer and same file name, and the job was created before the print started. Do not rename the file when uploading it.
- **Only when unambiguous:** if no job or several jobs match (e.g. the same file exported twice), all stay open.
- **Consumption:** it comes from the printer and is not booked twice. In the “FilaMan” consumption mode, FilaMan books the planned grams in proportion to the print progress.
- **Unclear end:** if the print disappears below 99 % progress (e.g. connection lost), the job stays open. It also stays open if the printer booked nothing although the print had started.

### API

All paths under `/api/v1/slicer-link`. Auth by session or API key (`Authorization: ApiKey uak.<id>.<secret>`).

- `POST /jobs` (`print_jobs:create`): `{printer_id, job_name, slicer, slicer_version?, print_time_s?, filaments:[{index, weight_g?, length_mm?, material?, color_hex?}], script_version, slot_map?}`. Response: `{job_id, mapping, latest_script_version, update_available}`.
- `POST /ping` (`print_jobs:create`): creates no job, remembers the contact.
- `GET /status`: contact per printer, default mapping, recent jobs, latest script version.
- `GET /script`: the script as a download.

The last contact is kept in `slicer_link_contacts.json` in the data directory (no database migration).
