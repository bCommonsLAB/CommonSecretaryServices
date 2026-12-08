# Tickets einer Web-Instanz (Welle T1)

Stand: 08.12.2026. Gegenseite in KnowledgeScout: Welle T2.

Desktop-Geräte im Büro-Modus schicken Dateien direkt an den Secretary, ohne den
Dienst-Schlüssel `SECRETARY_SERVICE_API_KEY` zu kennen. Die Web-Instanz von
KnowledgeScout hält den Schlüssel, prüft die Rechte und stellt je Auftrag ein
kurzlebiges, unterschriebenes **Ticket** aus. Der Secretary vertraut nur Tickets, die mit
dem Dienst-Schlüssel unterschrieben sind. Ergebnisse holt das Gerät ab (Status-Abfrage oder
SSE); einen Rückruf an das Gerät gibt es nicht.

Der Dienst-Schlüssel funktioniert unverändert weiter.

Code: `src/core/tickets/` (Format, Bereich, Speicher, Abholen), `src/api/ticket_auth.py`
(Anmeldung im API-Blueprint), Tests: `.tests/test_tickets.py`.

---

## 1. Ablauf

```
Gerät ──(1) Auftrag──▶ Web-Instanz: prüft Rechte, stellt Ticket aus
Gerät ──(2) POST <pfad> + X-Secretary-Ticket──▶ Secretary
        ◀── synchron: Ergebnis-JSON         (Audio, Video, Bild-OCR, Bildanalyse)
        ◀── Job: 202 + job.id + abholschluessel   (PDF, Mistral-OCR, Office)
Gerät ──(3) GET /api/jobs/<id> oder /stream + X-Secretary-Job-Key──▶ Secretary
Gerät ──(4) GET <teile> + X-Secretary-Job-Key──▶ Secretary (Downloads)
        └─ nach dem vollständigen Abholen löscht der Secretary alles (loeschen_nach_abholen)
```

## 2. Ticket-Format

Header:

```
X-Secretary-Ticket: <payload>.<signatur>
```

- `payload` = base64url **ohne Padding** über das UTF-8-JSON des Tickets.
- `signatur` = base64url **ohne Padding** über `HMAC-SHA256(key = SECRETARY_SERVICE_API_KEY,
  message = ASCII-Zeichenkette <payload>)`. Unterschrieben wird also die base64url-Form, nicht
  das JSON; Reihenfolge und Leerzeichen im JSON sind egal.

Felder (alle Pflicht, **keine weiteren** erlaubt):

| Feld | Typ | Regel |
|---|---|---|
| `v` | Zahl | `1`; andere Versionen → 401 `TICKET_VERSION_UNKNOWN` |
| `lib` | Text | Library-Id, `[A-Za-z0-9._:-]{1,200}` |
| `auftrag` | Text | Auftrags-Id in KnowledgeScout, `[A-Za-z0-9._:-]{1,200}` |
| `pfad` | Text | genau ein Routen-Pfad aus Abschnitt 3, z. B. `/api/pdf/process` |
| `max_bytes` | Zahl > 0 | Obergrenze für `Content-Length` der **ganzen** HTTP-Anfrage |
| `exp` | Zahl | Ablauf in Unix-Sekunden |
| `nonce` | Text | zufällig, `[A-Za-z0-9_-]{16,128}`, nur einmal verwendbar |
| `kein_cache` | bool | `true`: der Auftrag liest und schreibt keinen Cache |
| `loeschen_nach_abholen` | bool | `true`: Eingabe und Ergebnis werden nach dem Abholen gelöscht |

Prüfung im Secretary (in dieser Reihenfolge):

1. Form `<payload>.<signatur>`, base64url ohne Padding, Header höchstens 4096 Zeichen.
2. Signatur, zeitkonstant verglichen, **bevor** das JSON gelesen wird.
3. JSON-Objekt, Version, alle Felder vorhanden und typrichtig, keine unbekannten Felder.
4. `exp + Toleranz >= jetzt` und `exp <= jetzt + Höchstdauer + Toleranz`.
5. `pfad` nimmt Tickets an (Abschnitt 3) und ist **genau** der Pfad der Anfrage; Methode POST.
6. `Content-Length` ist gesetzt (kein Chunked-Upload) und `<= max_bytes`.
7. Kein `callback_url`, kein `wait_ms > 0` in Abfrage, Formular oder JSON.
8. Nonce zuletzt: sie wird atomar in MongoDB (`ticket_nonces`, `_id` = Nonce, TTL bis
   `exp` + Toleranz) eingetragen; ein zweites Mal → 401. Gilt über alle Worker und Prozesse.

Einstellungen (Umgebung, Sekunden; ungültige Werte verhindern den Serverstart):

| Variable | Vorgabe | Bereich |
|---|---|---|
| `TICKET_CLOCK_SKEW_SECONDS` | 30 | 0–600 |
| `TICKET_MAX_TTL_SECONDS` | 900 | 10–86400 |
| `TICKET_ABHOL_FRIST_SECONDS` | 3600 | 60–2592000 |
| `TICKET_SWEEP_INTERVAL_SECONDS` | 60 | 5–3600 |

Referenz zum Unterschreiben (TypeScript, Node):

```ts
import { createHmac, randomBytes } from 'node:crypto'

const b64url = (b: Buffer) => b.toString('base64url') // Node liefert ohne Padding

function ticket(key: string, f: { lib: string; auftrag: string; pfad: string; maxBytes: number;
  keinCache: boolean; loeschen: boolean; ttlSeconds?: number }): string {
  const payload = b64url(Buffer.from(JSON.stringify({
    v: 1, lib: f.lib, auftrag: f.auftrag, pfad: f.pfad, max_bytes: f.maxBytes,
    exp: Math.floor(Date.now() / 1000) + (f.ttlSeconds ?? 300),
    nonce: randomBytes(18).toString('base64url'),
    kein_cache: f.keinCache, loeschen_nach_abholen: f.loeschen,
  }), 'utf8'))
  const sig = b64url(createHmac('sha256', key).update(payload, 'ascii').digest())
  return `${payload}.${sig}`
}
```

Python-Gegenstück: `src.core.tickets.ticket.sign_ticket(fields, key)`.

**Hinweis zu `max_bytes`:** Verglichen wird `Content-Length` der ganzen Anfrage, bei
`multipart/form-data` also Datei **plus** Formularfelder und Trenner. Die Web-Instanz sollte
Dateigröße + Puffer (z. B. 64 KiB) eintragen.

## 3. Routen, die Tickets annehmen

Alle `POST`, Formular wie bisher (ohne `callback_url`, ohne `wait_ms`):

| Pfad | Art | Antwort |
|---|---|---|
| `/api/pdf/process` | Job | 202, `job.id`, `abholschluessel` |
| `/api/pdf/process-mistral-ocr` | Job | 202, `job.id`, `abholschluessel` |
| `/api/office/process` | Job | 202, `job.id`, `abholschluessel` |
| `/api/audio/process` | synchron | Ergebnis-JSON wie bisher |
| `/api/video/process` | synchron | Ergebnis-JSON wie bisher |
| `/api/imageocr/process` | synchron | Ergebnis-JSON wie bisher |
| `/api/image-analyzer/process` | synchron | Ergebnis-JSON wie bisher |

Nicht (noch nicht) mit Ticket: `/api/transformer/*` (Text). Grund in Abschnitt 7.

Job-Antwort (Auszug):

```json
{"status": "accepted", "job": {"id": "job-…"}, "abholschluessel": "…43 Zeichen…", "webhook": null}
```

`job.id` ist die Job-Id des Secretary. Ein `jobId`-Formularfeld ist nicht nötig.

## 4. Abholen mit dem Abholschlüssel

Header `X-Secretary-Job-Key: <abholschluessel>`. Gespeichert wird nur der SHA-256-Prüfwert
(`ticket_jobs.key_hash`). Der Schlüssel öffnet **nur** diese Routen und **nur** für seinen Job:

| Methode, Pfad | Zweck |
|---|---|
| `GET /api/jobs/<id>` | Status; enthält `abholung` |
| `GET /api/jobs/<id>/stream` | SSE; das Endereignis enthält `abholung` |
| `GET /api/jobs/<id>/download-archive` | Bilder-/Office-Archiv |
| `GET /api/pdf/jobs/<id>/download-pages-archive` | Seitenbilder (Mistral-OCR mit Seiten) |
| `GET /api/pdf/jobs/<id>/mistral-ocr-raw` | Mistral-Rohdaten |
| `GET /api/pdf/jobs/<id>/mistral-ocr-images` | Mistral-Bilder |
| `GET /api/office/jobs/<id>/markdown` | Office-Markdown |
| `DELETE /api/jobs/<id>` | Job samt Dateien löschen |

Block `abholung` (in `GET /api/jobs/<id>` auf oberster Ebene, im SSE-Endereignis
`completed`/`error` neben `data`):

```json
"abholung": {"teile": ["/api/office/jobs/job-…/markdown", "/api/jobs/job-…/download-archive"],
             "loeschen_nach_abholen": true}
```

`teile` sind die Downloads, die es zu diesem Job **wirklich** gibt (Datei vorhanden), relativ
zur Secretary-Adresse; vor dem Ende ist die Liste leer. Die Download-Adressen im SSE-`data`
(z. B. `mistral_ocr_images_url`) können Dateien nennen, die es nicht gibt; maßgeblich für das
Löschen ist `abholung.teile`.

SSE: Der Stream endet nach 300 s (`event: timeout`); danach neu verbinden oder `GET` abfragen.

## 5. Kein Cache, Löschen

**`kein_cache: true`**
- Der Job bekommt `use_cache = false`.
- Für die Dauer des Auftrags (Request bzw. Worker-Lauf) ist ein Ticket-Bereich aktiv
  (`ContextVar`). `CacheableProcessor.is_cache_enabled()` und der Übersetzungsdienst liefern
  darin `false`: **kein** Prozessor liest oder schreibt einen Cache-Eintrag, auch
  verschachtelte (PDF → Bild-OCR → Transformer, Audio → Transformer, Video → Audio).
  `asyncio.run` und `asyncio.to_thread` übernehmen den Bereich.

**Eigener Arbeitsordner (immer bei Ticket):** Temp- und Cache-Ordner aller Prozessoren, die im
Bereich entstehen, liegen unter `<cache>/tickets/<id>` (`<id>` = `req-…` für eine Anfrage,
Job-Id für einen Job). Nichts wird mit anderen Aufträgen geteilt (heute teilen sich z. B.
Audio-Aufträge mit gleichem Dateinamen einen Ordner), und alles lässt sich gesammelt löschen.
Dort landen auch die LLM-Protokolle (`debug/llm/*.json` mit Prompts und Antworten).

**`loeschen_nach_abholen: true`**
- Synchron: nach dem Senden der Antwort wird der Arbeitsordner gelöscht; den Upload löschen
  die Routen schon heute im `finally`. Der Arbeitsordner einer Anfrage wird **auch** ohne
  `loeschen_nach_abholen` entfernt, weil nichts darin abholbar ist (Entscheidung T1).
- Job: abgeholt ist der Job, wenn sein **Endstatus** (completed/failed, per `GET` oder SSE)
  und **jeder Teil** aus `abholung.teile` einmal vollständig gesendet wurden. Dann löscht der
  Secretary: Upload (`parameters.filename`, samt leerem Upload-Unterordner), Ergebnisdateien
  (`results.markdown_file`, `asset_dir`, `target_dir`), den Arbeitsordner, den Job-Eintrag in
  `jobs` und den Eintrag in `ticket_jobs`. Danach antwortet der Abholschlüssel mit 401.
- Nie (vollständig) abgeholt: der Worker löscht alles `TICKET_ABHOL_FRIST_SECONDS` nach dem
  Job-Ende (Vorgabe 1 Stunde), Prüfung alle `TICKET_SWEEP_INTERVAL_SECONDS`.
- `DELETE /api/jobs/<id>` löscht sofort (auch ohne `loeschen_nach_abholen`); laufende Jobs: 409.
- Gelöscht wird nur innerhalb des Cache-Ordners; gemeinsame Wurzeln (`uploads`,
  `office/temp`) nie als Ganzes.
- Das Log nennt das Löschen ohne Inhalte: `Ticket-Auftrag geloescht` mit `job_id`, `grund`
  (`abgeholt`, `frist_abgelaufen`, `geloescht_vom_aufrufer`, `job_fehlt`), `lib`, `auftrag`,
  Anzahl entfernter Pfade.

Ohne `loeschen_nach_abholen` bleiben Job und Dateien wie bei Jobs mit Dienst-Schlüssel
(heute ohne automatisches Aufräumen, siehe Abschnitt 6).

## 6. Bestand vor T1 (Erhebung 08.12.2026)

**Routen, die KnowledgeScout nutzt:** PDF `/api/pdf/process` und `/api/pdf/process-mistral-ocr`
(Job, 202 + Job-Id; online per Webhook, offline per SSE), Office `/api/office/process` (Job),
Audio `/api/audio/process` und Video `/api/video/process` (synchron, mit `callback_url` als
Job), Bilder `/api/imageocr/process`, `/api/image-analyzer/process` (synchron), Text
`/api/transformer/template|text|chat` (synchron). Status `GET /api/jobs/<id>`, SSE
`/api/jobs/<id>/stream`, Downloads `/api/jobs/<id>/download-archive`,
`/api/pdf/jobs/<id>/{download-pages-archive,mistral-ocr-raw,mistral-ocr-images}`,
`/api/office/jobs/<id>/markdown`.

**Cache:** je Prozessor eine MongoDB-Sammlung über `CacheableProcessor`
(`pdf_cache`, `ocr_cache`, `image_analyzer_cache`, `audio_cache`, `video_cache`,
`transformer_cache`, …). Schlüssel aus Datei-Hash/Pfad und Parametern (`_create_cache_key`),
Lesen `get_from_cache`, Schreiben `save_to_cache`, beide hinter `is_cache_enabled()`.
Daneben Datei-Caches: Office `cache/office/temp/<md5>` (bei `use_cache`), Audio-Ordner
`cache/audio/temp/<md5(Dateiname)>` (Segmente, Transkript), LLM-Protokolle
`<temp>/debug/llm/` bei jedem Modellaufruf; Übersetzungs-Cache (nur Sitzungen/Tracks).

**Eingaben und Ergebnisse:** PDF-Upload `cache/uploads/upload_<uuid>.pdf`, Office
`cache/uploads/office/<id>/<name>`, Video-Job `cache/uploads/video/`; Ergebnisse PDF unter
`cache/pdf/temp/pdf/<md5(pfad)>/` (Bilder, ZIPs, `mistral_ocr_raw_<job>.json`), Office unter
`cache/office/temp/<job|hash>/` (`output.md`, Bilder, `office_<job>.zip`); der extrahierte
Text steht in MongoDB `jobs.results.structured_data`.

**Löschen heute:** Synchrone Routen löschen den Upload im `finally`. Bei Jobs werden weder
Upload noch Ergebnisdateien noch der Job-Eintrag automatisch gelöscht (kein TTL auf `jobs`;
`cleanup_old_files` von PDF/Bild-OCR wird nirgends aufgerufen). Cache-Einträge laufen je
Sammlung per TTL ab (z. B. Audio/Transformer 30 Tage).

## 7. Grenzen und offene Punkte

- **Text-Routen** (`/api/transformer/*`) nehmen kein Ticket an: Die Route hält
  Transformer-Instanzen über Anfragen hinweg (`_processor_cache`), deren Temp-Ordner (mit
  LLM-Protokollen) außerhalb des Ticket-Bereichs liegt. Der Cache-Schalter würde wirken, die
  Dateien nicht. Erst Instanzen je Anfrage, dann freischalten.
- **Hängende Jobs:** Ein Ticket-Job, der nie fertig wird, wird nicht weggeräumt (die Frist
  zählt ab Job-Ende).
- **Nicht abbrechbar:** `DELETE` auf einen laufenden Job → 409; Abbrechen gibt es nicht.
- **Anwendungslog:** Einzelne Routen protokollieren Formularfelder (z. B. Audio: Prompt,
  Schlagworte) und Dateinamen. Zugangs-Header maskiert die Audio-Route seit T1; Inhalte
  der Formularfelder stehen weiter im Log.
- **Fremd gestartete Threads** übernehmen den Ticket-Bereich nicht. In den Prozessoren der
  Ticket-Routen gibt es keine (nur `asyncio.to_thread`, das ihn übernimmt).
- **Ohne `loeschen_nach_abholen`** bleibt ein Ticket-Job wie jeder andere Job liegen.

## 8. Fehlercodes

Antwortform: `{"status": "error", "error": {"code": "…", "message": "…"}}`

| Status | Code | Bedeutung |
|---|---|---|
| 400 | `TICKET_MIXED_AUTH` | Ticket/Abholschlüssel zusammen mit Dienst-Schlüssel oder miteinander |
| 400 | `TICKET_OPTION_NOT_ALLOWED` | `callback_url` oder `wait_ms` mit Ticket |
| 401 | `TICKET_MALFORMED` | keine Form `<payload>.<signatur>`, kein base64url, kein JSON-Objekt |
| 401 | `TICKET_SIGNATURE_INVALID` | Signatur passt nicht |
| 401 | `TICKET_VERSION_UNKNOWN` | `v` ist nicht 1 |
| 401 | `TICKET_INVALID` | Feld fehlt, falscher Typ, unbekanntes Feld, unerlaubte Zeichen |
| 401 | `TICKET_EXPIRED` | `exp` vorbei (mit Toleranz) |
| 401 | `TICKET_TTL_TOO_LONG` | `exp` weiter als `TICKET_MAX_TTL_SECONDS` in der Zukunft |
| 401 | `TICKET_ROUTE_NOT_ALLOWED` | `pfad` nimmt keine Tickets an |
| 401 | `TICKET_PATH_MISMATCH` | `pfad` ist nicht der Pfad der Anfrage |
| 401 | `TICKET_REPLAYED` | Nonce schon verwendet |
| 405 | `TICKET_METHOD_NOT_ALLOWED` | nicht POST |
| 411 | `TICKET_LENGTH_REQUIRED` | keine `Content-Length` |
| 413 | `TICKET_TOO_LARGE` | `Content-Length > max_bytes` |
| 401 | `JOB_KEY_ROUTE_NOT_ALLOWED` | Abholschlüssel auf einer anderen Route |
| 401 | `JOB_KEY_INVALID` | falscher Schlüssel, fremder oder gelöschter Job |
| 404 | `NOT_A_TICKET_JOB` | `DELETE` auf einen Job ohne Ticket |
| 409 | `JOB_STILL_RUNNING` | `DELETE` auf einen laufenden Job |
| 503 | `SERVICE_TOKEN_NOT_CONFIGURED` | Secretary ohne Dienst-Schlüssel |
