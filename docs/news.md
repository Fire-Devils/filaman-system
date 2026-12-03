# Neuigkeiten (News): Vertrag FilaMan ↔ FilaMan-DB

Stand: 2026-12-03, umgesetzt auf Branch feature/news.

## Entschieden

- Quelle der News ist die FilaMan-DB. Admins legen sie dort an (Admin-Seite oder MCP).
- Die DB liefert alle aktiven News an jeden, ohne Anmeldung und ohne Instanz-Header.
  Zielregeln (Version, Plugin) prüft FilaMan lokal. So verlässt keine Instanz-Info das System.
- Der Gelesen-Status liegt in FilaMan, serverseitig pro User.
- Wichtige News (`important`) erscheinen zusätzlich einmal als Banner auf dem Dashboard.
- Admins von FilaMan können den Abruf abschalten (Einstellung `news_enabled`, Standard an).
  Die anonyme Rückmeldung (nur ein Zufallswert je News) schaltet `news_stats_enabled` ab.

## News (Datenmodell in der FilaMan-DB)

| Feld | Werte |
|---|---|
| `id` | Integer, fortlaufend |
| `type` | `info`, `plugin`, `release`, `important` |
| `title` | Objekt je Sprache `{de, en, fr?}`, `de` und `en` Pflicht, je 3–120 Zeichen, eine Zeile |
| `body` | Objekt je Sprache `{de, en, fr?}`, `de` und `en` Pflicht, Markdown, je höchstens 4000 Zeichen |
| `link_url` | optional: `https://…` oder ein FilaMan-Pfad, der mit `/` beginnt (z. B. `/plugins`) |
| `link_label` | optional, nur mit `link_url`: Objekt `{de, en, fr?}`, je höchstens 60 Zeichen |
| `min_version` | optional, Semver `X.Y.Z`: nur Instanzen ab dieser Version |
| `max_version` | optional, Semver `X.Y.Z`: nur Instanzen bis einschließlich dieser Version |
| `requires_plugin` | optional, Plugin-Key (z. B. `octoprint`): nur Instanzen mit diesem installierten Plugin |
| `status` | `draft`, `published`, `withdrawn` (nur intern, nie öffentlich ausgeliefert) |
| `publish_at` | optional, UTC: veröffentlicht, aber erst ab diesem Zeitpunkt sichtbar |
| `expires_at` | optional, UTC: ab diesem Zeitpunkt nicht mehr sichtbar |
| `published_at` | UTC, gesetzt beim Veröffentlichen (bei `publish_at` = dieser Wert) |
| `updated_at` | UTC |

Markdown-Umfang (CommonMark-nah, ohne HTML und Bilder):

- Inline: `*kursiv*` und `_kursiv_`, `**fett**` und `__fett__`, `***fett kursiv***`,
  `~~durchgestrichen~~`, `` `code` ``, Links `[Text](url)`, nackte `https://`-URLs werden automatisch
  verlinkt. Unterstriche innerhalb von Wörtern (`snake_case_name`) sind keine Hervorhebung.
  Backslash-Escapes (`\*`, `\_`, `` \` ``, `\[` usw.) sind erlaubt.
- Block: Überschriften `#` bis `###` (dargestellt als h3 bis h5, `####` und mehr wie `###`), Absätze,
  Zeilenumbrüche innerhalb eines Absatzes, Listen mit `-`, `*` oder `+`, nummerierte Listen
  `1.` (Startnummer wird beachtet), eine Verschachtelungsebene per Einrückung (2 bis 4 Leerzeichen),
  Zitate mit `>`, Codeblöcke mit ```` ``` ```` (Sprache wird ignoriert, Inhalt bleibt wörtlich) und
  horizontale Linien `---`, `***`, `___`.
- Bilder `![Alt](url)` werden nie geladen, sondern als normaler Link mit dem Alt-Text dargestellt.
- Kein HTML: Die DB lehnt Texte mit `<` gefolgt von einem Buchstaben oder `/` ab
  (`422 news_html_not_allowed`).
- Link-Ziele (Links, Bilder, nackte URLs) wie bei `link_url`: `https://…` oder ein Pfad mit genau
  einem führenden `/`. Die DB lehnt unzulässige Ziele ab (`422 news_invalid_link`), der Renderer
  zeigt sie sonst als Text.

## Öffentlicher Endpunkt (FilaMan-DB)

`GET /api/v1/news`, ohne Anmeldung.

- Liefert nur `status = published`, `publish_at` leer oder ≤ jetzt, `expires_at` leer oder > jetzt.
- Neueste zuerst (`published_at` absteigend), höchstens 50.
- Header `Cache-Control: public, max-age=300`, Rate-Limit je IP wie andere öffentliche Endpunkte.

```json
{
  "items": [
    {
      "id": 7,
      "type": "plugin",
      "title": {"de": "OctoPrint-Plugin ist da", "en": "OctoPrint plugin available"},
      "body": {"de": "…", "en": "…"},
      "link_url": "/plugins",
      "link_label": {"de": "Zu den Plugins", "en": "Open plugins"},
      "min_version": "3.3.0",
      "max_version": null,
      "requires_plugin": null,
      "published_at": "2026-12-03T10:00:00Z",
      "expires_at": null,
      "updated_at": "2026-12-03T10:00:00Z"
    }
  ],
  "generated_at": "2026-12-03T10:05:00Z"
}
```

Nicht ausgeliefert: `status`, `publish_at`, Ersteller, interne Felder.

## Pflege in der FilaMan-DB

- Admin-Seite `/admin/news`: Liste mit Status, Anlegen, Bearbeiten, Vorschau (gerendert je Sprache),
  Veröffentlichen (sofort oder mit `publish_at`), Zurückziehen, Löschen nur von Entwürfen.
- Admin-API unter `/api/v1/admin/news` (nur Admins), jede Schreibaktion im Audit-Log.
- MCP (`POST /mcp`, dieselben Tokens wie Support):
  - `support:read`: `list_news` (alle Status, Filter `status`), `get_news`
  - `support:write`: `create_news_draft` (legt immer `draft` an), `update_news`,
    `publish_news` (optional `publish_at`), `withdraw_news`, `delete_news_draft`
  - Veröffentlichen erreicht alle Instanzen. Claude zeigt dem Admin den Entwurf vorher und
    ruft `publish_news` erst nach ausdrücklichem OK auf. Änderungen an einer veröffentlichten
    News sind sofort sichtbar.

## FilaMan

- Abruf `GET {filamentdb_url}/api/v1/news`, Timeout 5 s, Cache 15 min im Speicher.
  Bei Fehlern gilt das letzte gute Ergebnis, sonst eine leere Liste. Nie ein 5xx, nie ein 401.
- Nur wenn `news_enabled` an ist. Kein Abruf beim Start, erst bei der ersten Anfrage.
- Filter lokal: App-Version gegen `min_version`/`max_version`, `requires_plugin` gegen die
  installierten Plugins. Einträge mit unlesbarer Version werden übersprungen, nicht der ganze Abruf.
- Gelesen-Status: Tabelle `news_reads (user_id, news_id, read_at)`, Primärschlüssel
  `(user_id, news_id)`. Gelöschte User entfernen ihre Einträge (FK mit `ON DELETE CASCADE`).
- Endpunkte (jeder angemeldete User, Regel „Lesen == authentifiziert“):
  - `GET /api/v1/news` → `{"enabled": bool, "items": [... + "read": bool], "unread_count": int}`
  - `POST /api/v1/news/{id}/read` → 204 (idempotent, auch für unbekannte IDs)
  - `POST /api/v1/news/read-all` → 204 (markiert alle aktuell sichtbaren)
  - `POST /api/v1/news/{id}/shown` → 204 (idempotent; löst die anonyme `shown`-Meldung aus, siehe „Zähler“)
- Anzeige: Menüpunkt „Neuigkeiten“ mit Zähler ungelesener News, Seite mit allen sichtbaren News,
  Banner auf dem Dashboard für ungelesene `important`-News (Wegklicken = gelesen).
- Sprache: Sprache des Users, sonst `en`, sonst `de`.
- Markdown wird im Browser sicher gerendert: erst HTML escapen, dann nur den oben genannten Umfang
  umsetzen. Links nur `https://` (neues Tab, `rel="noopener noreferrer"`) oder `/…` (gleiches Tab).

## Zähler: angezeigt und gelesen (anonym)

Entschieden 2026-12-03: Die DB zählt je News, wie viele Instanzen sie angezeigt und wie viele sie
gelesen haben. FilaMan meldet das anonym. Die DB kann Instanzen nicht über mehrere News hinweg
wiedererkennen und nicht mit Support-Tickets verbinden.

- Geheimnis: eigener zufälliger News-Schlüssel (`app_settings.news_stats_key_enc`, verschlüsselt,
  nicht im Backup), getrennt vom Support-Schlüssel, verlässt FilaMan nie. Wird bei Bedarf einmalig
  erzeugt; ist er nicht entschlüsselbar, wird ein neuer erzeugt (Zählung beginnt neu).
- Token je News: `token = hex(HMAC-SHA256(key=news_stats_key, msg="filaman-news:" + str(news_id)))`,
  64 Zeichen klein hex. Für jede News anders, ohne Schlüssel nicht rückrechenbar.
- Meldung: `POST {filamentdb_url}/api/v1/news/{id}/stats` mit JSON `{"event": "shown"|"read", "token": "<64 hex>"}`.
  Ohne Instanz-Header, ohne Support-Key, ohne User-Daten. User-Agent wie beim Abruf (`FilaMan/<Version>`).
- `shown`: einmal je Instanz und News, sobald ein User sie gesehen hat (Karte auf der News-Seite
  sichtbar oder Banner auf dem Dashboard angezeigt). `read`: einmal je Instanz und News, sobald
  der erste User sie als gelesen markiert hat (einzeln, „alle gelesen“ oder Banner wegklicken).
  `read` schließt `shown` ein: FilaMan schickt dann beide, falls `shown` noch fehlt.
- FilaMan merkt sich gesendete Meldungen in der Tabelle `news_reports (news_id, event, sent_at)`,
  Primärschlüssel `(news_id, event)`. Fehlgeschlagene Meldungen werden beim nächsten Anlass erneut
  versucht, höchstens alle 5 Minuten. Senden blockiert nie die Oberfläche (Hintergrund, Timeout 5 s).
- Nur wenn `news_enabled` an ist und zusätzlich `news_stats_enabled` (neue Einstellung, Standard an,
  Schalter „Anonym melden, welche Neuigkeiten angezeigt und gelesen wurden“).
- DB: Tabelle `news_stats (news_id FK ON DELETE CASCADE, event, token_hash, created_at)`, eindeutig
  `(news_id, event, token_hash)`, `token_hash = sha256(token)`. Die DB speichert keine IP.
  Antwort immer `204`, auch bei Wiederholung (idempotent). `404` für unbekannte oder nicht
  veröffentlichte News, `422 news_stats_invalid` bei falschem `event` oder Token. Rate-Limit je IP
  (z. B. 60/min). Der Endpunkt ist ohne Anmeldung erreichbar.
- Anzeige in der DB: Admin-Liste und Editor zeigen „Angezeigt: N · Gelesen: M“ (Instanzen).
  MCP `list_news` und `get_news` liefern `stats: {"shown": N, "read": M}`.
- Grenze: Die Zahlen sind nicht fälschungssicher (jeder kann zufällige Tokens schicken). Sie sind
  eine Orientierung, keine exakte Statistik.
