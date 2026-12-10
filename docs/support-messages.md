# Support-Nachrichten: Vertrag FilaMan ↔ FilaMan-DB

Stand: 2026-11-30, umgesetzt (FilaMan-DB ab 1.3.1).

## Entschieden

- Zentrale ist die FilaMan-DB. Ein DB-Konto ist nicht nötig.
- Jeder angemeldete FilaMan-User darf senden.
- Tickets sind privat: sichtbar für den Absender und die Admins der FilaMan-DB.
- Fehlermeldungen ohne Log werden abgelehnt.
- Fragen führen zuerst ins Handbuch.
- Abgleich stündlich und nur bei offenen Tickets, dazu ein Knopf.
- Auch Nicht-Admins senden bei Fehlern das Log mit. Jeder Absender bestätigt das vorher.
- Die Admin-PWA der FilaMan-DB zeigt Tickets und kann antworten.

## Absicherung

Die Instanz-ID benennt die Installation. Sie wird bisher bei FilaMan-DB-Anfragen als
Zähler-Header mitgeschickt und ist nicht als Geheimnis angelegt. Deshalb erzeugt FilaMan
dazu einmalig einen zufälligen Schlüssel (32 Byte), ohne Zutun des Users.

- Header: `X-FilaMan-Instance: <32 hex>` und `X-FilaMan-Support-Key: <base64url>`.
- Die erste gültige Anfrage bindet den Schlüssel an die ID (DB speichert nur den SHA-256).
- Danach gilt: falscher Schlüssel → `403 support_key_invalid`.
- FilaMan speichert den Schlüssel verschlüsselt. Er bleibt beim Restore wie die Instanz-ID
  erhalten und gehört nicht in den Backup-Export.
- Ist der Schlüssel verloren, erzeugt FilaMan eine neue Instanz-ID samt Schlüssel.
  Alte Tickets sind dann nur noch in der FilaMan-DB sichtbar.
- Der Absender wird als zufällige `sender_ref` je User gesendet, dazu ein frei wählbarer
  Anzeigename. FilaMan prüft, dass ein User nur Tickets mit seiner `sender_ref` abruft.
- Limits: 5 neue Tickets je Instanz und Tag, 30 Antworten je Instanz und Tag, dazu
  ein Limit je IP. DB-Admins können eine Instanz sperren.

## Ticket

| Feld | Werte |
|---|---|
| `type` | `bug`, `feature`, `question`, `feedback` |
| `status` | `new`, `waiting_for_user`, `todo`, `in_progress`, `done`, `rejected` |
| `title` | 5–120 Zeichen |
| `body` | 20–10.000 Zeichen |
| `language` | Sprache der Oberfläche |
| `client_ref` | UUID von FilaMan, macht wiederholtes Senden gefahrlos |
| `context` | FilaMan-Version, Datenbanktyp, Installationsart, Browser, Seite, Plugin-Versionen |
| `log` | Pflicht bei `bug`, sonst nicht erlaubt; FilaMan sendet höchstens 200 KB, die DB lehnt über 256 KB ab |

Bei `bug` sind zusätzlich Schritte zum Nachstellen Pflicht. Bei `question` wird das
gewählte Handbuchkapitel mitgesendet (`handbook_key`). `feedback` verhält sich wie
`feature`: kein Log, keine Schritte, kein Handbuchkapitel.

Antwortet der User auf `waiting_for_user` oder `done`, wird der Status wieder `new`.
`rejected` ist endgültig. Interne Notizen der Admins werden nie ausgeliefert.

## Endpunkte der FilaMan-DB

Instanz-Seite (Header siehe oben):

| Methode | Pfad | Zweck |
|---|---|---|
| POST | `/api/v1/support/tickets` | Ticket anlegen, gleiche `client_ref` → vorhandenes Ticket |
| GET | `/api/v1/support/tickets?since=<ISO>` | Geänderte Tickets der Instanz mit öffentlichen Nachrichten |
| POST | `/api/v1/support/tickets/{id}/messages` | Antwort, optional mit neuem Log |
| POST | `/api/v1/support/tickets/{id}/close` | Absender schließt selbst |
| DELETE | `/api/v1/support/tickets/{id}` | Absender löscht Ticket samt Log |

Admin-Seite: `/api/v1/admin/support/tickets` mit Liste, Filter, Verlauf, Antwort, interner
Notiz, Status, Log-Download, Löschen und Instanz-Sperre. Neue Tickets und Antworten
lösen die vorhandene Admin-Benachrichtigung (Push, Mail) aus.

PWA: `/mobile/support` mit Liste, Filter, Verlauf, Antwort, interner Notiz, Statuswechsel und
Log-Ansicht. Push bei neuem Ticket und neuer Antwort führt direkt ins Ticket.

Logs werden 90 Tage nach `done` oder `rejected` gelöscht.

## FilaMan

- Menüpunkt „Support“ am Ende des ersten Sidebar-Bereichs, Badge bei ungelesenen Antworten.
- Abgleich jede Stunde, nur solange ein Ticket offen ist (alles außer `done` und `rejected`),
  mit zufälligem Versatz je Instanz. Knopf „Jetzt abgleichen“
  mit 60 Sekunden Sperre. Nach dem Senden einer Nachricht wird gleich mit abgeglichen.
- Ist die FilaMan-DB nicht erreichbar, bleibt das Ticket als Entwurf gespeichert.

### Fragen

1. Thema wählen (aus den Handbuchkapiteln).
2. FilaMan zeigt das Kapitel in der Sprache des Users.
3. Erst nach „Das Handbuch beantwortet meine Frage nicht“ erscheint das Formular.

### Log

- Heute schreibt FilaMan nur nach stdout, produktiv ab WARNING, in mehreren Workern.
- Neu: rotierende Datei je Worker, höchstens 2 MB, App-Logger ab INFO. stdout bleibt
  unverändert. `httpx` und `httpcore` bleiben auf WARNING, weil ihre URLs Tokens
  enthalten können.
- Beim Senden führt FilaMan die Dateien nach Zeit zusammen und nimmt die letzten
  500 Einträge ab INFO, dazu bis zu 300 ältere ab WARNING der letzten 24 Stunden, jeweils mit
  Stacktrace. Auslassungen sind markiert, die Gesamtgröße bleibt unter 200 KB. Der Browser liefert kein Log, der Server hängt es selbst an.
- Vor dem Anhängen maskiert: Authorization-Header, Tokens, Passwörter, Zugangsdaten in URLs,
  E-Mail-Adressen, IP- und MAC-Adressen, Seriennummern und alle gespeicherten Plugin-Geheimnisse.
- Das Formular nennt jede mitgesendete Log-Art. Eine nicht vorausgewählte Checkbox bestätigt die
  Kenntnisnahme; ohne sie kein Senden. Der FilaMan-Server prüft das und sendet den Zeitpunkt mit.

| Log-Art | Heute | Geplant |
|---|---|---|
| App-Log mit Stacktraces | nur stdout, produktiv ab WARNING | Datei ab INFO |
| Drucker-Plugins | gleiches Logging, INFO geht produktiv verloren | in derselben Datei |
| Treiber-Zustand je Drucker (`get_health`) | vorhanden | maskiert mitsenden |
| Umgebung (Versionen, Datenbanktyp, Plugins) | vorhanden, nicht gebündelt | `context` |
| Browserfehler | nicht erfasst | letzte 50 Fehler samt fehlgeschlagener API-Aufrufe |
| Zugriffslog | stdout | nicht mitsenden (IP-Adressen, URLs) |

Die `request_id` verbindet Browserfehler und App-Log.

## Screenshots

- Bis zu 3 Bilder je Ticket und je Antwort, je höchstens 2 MB, PNG, JPEG oder WebP.
- Die DB prüft den Inhalt, kodiert neu (entfernt EXIF) und legt sie nicht öffentlich ab.
- Abruf nur über die Admin-API oder mit den Headern der Instanz:
  `GET /api/v1/support/tickets/{id}/attachments/{attachment_id}`.
- Anlegen und Antworten sind `multipart/form-data`: Feld `payload` (JSON) und Dateien `screenshots`.
- Screenshots werden mit dem Log nach 90 Tagen gelöscht.
- Bei `bug` enthält `payload` zusätzlich `logs_confirmed_at`; ohne den Wert → `422 log_confirmation_required`.

## Weitere Funktionen

- Veraltet-Hinweis in FilaMan vor dem Senden (App und Plugins), ohne Sperre.
- `fixed_in_version` am Ticket, vom Admin setzbar, wird an FilaMan ausgeliefert.
- Die Datenschutzerklärung der FilaMan-DB nennt Tickets, Logs, Screenshots und Löschfrist.

## Später

- Logs der ESP32-Waage, Textbausteine, GitHub-Issue per Klick.

## Festgelegte Details (aus der Umsetzung der DB)

- Nachrichten der Support-Seite können `ai_generated` (boolean) tragen: automatische KI-Antwort.
  FilaMan wertet nur ein echtes JSON-`true` aus, fehlt das Feld (ältere Server) oder hat es einen
  anderen Typ, gilt `false`. Bei Absender-Nachrichten wird es ignoriert. FilaMan speichert den Wert
  je Nachricht (aktualisiert beim Abgleich), liefert ihn in der Ticket-Detail-API und zeigt am
  Verlauf das Kennzeichen „Automatische KI-Antwort“. Automatische Antworten sind bis zu 6000 Zeichen
  lang plus ein Hinweistext von 500 Zeichen am Ende. Der Text wird bis 10.000 Zeichen unverkürzt übernommen.
- Der Schlüssel ist genau 43 Zeichen base64url ohne Padding und wird als Header-Text gehasht.
- Nur ein gültiges neues Ticket bindet den Schlüssel, ein GET nie.
- Die Schritte zum Nachstellen heißen `steps`. Auch Antworten brauchen eine `client_ref`.
- `close` und `DELETE` erwarten `sender_ref` als Query-Parameter.
- Anhänge sind nur an die Instanz gebunden: FilaMan prüft vor dem Abruf den Absender.
- `since` überlappt 5 Sekunden, FilaMan gleicht deshalb nach Ticket-ID ab. `deleted_ids` nennt
  gelöschte Tickets der ganzen Instanz (180 Tage).
- Ein Log in einer Antwort ist nur bei `bug` erlaubt und braucht erneut `logs_confirmed_at`.
- Fehlerformat: `{"detail": {"code", "message"}}`; 429 mit `Retry-After`.
- Bilder bis 12 Megapixel und 12.000 px je Seite; Senden höchstens 10 Anfragen je Minute, IP und Worker.

## JSON-Dateien

Ein Ticket und jede Antwort können genau eine JSON-Datei mitsenden, zum Beispiel den MQTT-Debug-Export
der Druckerseite („Als Datei speichern“ der Debug-Konsole). Erlaubt für alle Ticket-Typen.

- Multipart-Feld `data_file` neben `payload` und `screenshots`, höchstens eine Datei je Anfrage,
  höchstens 2 MB, UTF-8, Inhalt ein JSON-Objekt oder eine Liste (ein bloßer String oder eine Zahl ist ungültig).
- DB-Fehler: `413 data_file_too_large`, `422 data_file_invalid`, `422 too_many_data_files`.
  FilaMan prüft vorher selbst und gibt dieselben Codes an die Oberfläche weiter.
- FilaMan schwärzt die Datei auf dem Server, bevor sie gespeichert oder gesendet wird: Schlüssel, die nach
  Geheimnis aussehen (Wortvergleich, auch camelCase: Seriennummer, `sn`, `dev_id`, Zugangscode, IP, MAC,
  Host, User, E-Mail, Token, Passwort), werden zu `***`. In allen Texten greift dieselbe Maskierung wie beim Log
  (IP, MAC, Seriennummern, bekannte Plugin-Geheimnisse), dazu `device/<serial>/…` → `device/***/…`.
  Danach wird kompakt neu serialisiert (und bleibt höchstens 2 MB). `snow`, `tray_now`, `info` und
  Versionen wie `01.01.03.00` bleiben unverändert.
- Entwurf (DB nicht erreichbar): die geschwärzte Datei liegt wie Screenshots in `DATA_DIR/support_attachments`,
  wird beim erneuten Senden mitgeschickt und mit dem Entwurf gelöscht.
- Antwort der DB: Ticket und jede Nachricht tragen die Liste `data_files` (immer vorhanden, ggf. leer) mit
  Einträgen `{id, kind: "data_file", filename, size_bytes, created_at}`; `attachments` enthält nur Screenshots.
  FilaMan liest als Rückfall auch `attachments[]` mit `kind == "data_file"` (fehlendes `kind` = Screenshot).
- Abruf: `GET /api/v1/support/tickets/{id}/attachments/{attachment_id}` → `application/json` mit
  `Content-Disposition: attachment`. FilaMan reicht die Datei nach der Absenderprüfung durch.
- Ticket-Detail-API von FilaMan: Dateien stehen in `attachments`/`messages[].attachments` mit
  `kind: "data_file"`, `filename`, `size_bytes` und `url` (FilaMan-Proxy); Screenshots haben `kind: "screenshot"`.
