# Tickets einer Web-Instanz (Wellen T1, T1b, T1c)

Stand: 09.12.2026 (T1c). Gegenseite in KnowledgeScout: Welle T2.

**Neu mit T1c** (Format des Tickets unverändert):
- `POST /api/rag/embed-text` nimmt Tickets an (sofort): Das Gerät rechnet die Einbettungen für
  den Suchindex. Antwort wie ohne Ticket (Abschnitt 3, „Einbettungen“).
- Mit Ticket stehen weder Text noch `document_id` im Anwendungslog.

**Neu mit T1b** (Format des Tickets unverändert):
- Text-Routen `/api/transformer/template`, `/chat`, `/text` nehmen Tickets an (sofort).
- **Audio und Video laufen mit Ticket als Job** (202 + `abholschluessel`), nicht mehr synchron.
  Ohne Ticket bleibt alles wie bisher.
- Hängende Ticket-Jobs werden nach `TICKET_MAX_LAUFZEIT_SECONDS` abgebrochen.
- `DELETE /api/jobs/<id>` bricht einen laufenden Ticket-Job ab und löscht ihn (statt 409).
- Mit Ticket keine Feldinhalte im Anwendungslog, nichts in `LLM_JSON_DEBUG_DIR`.

Desktop-Geräte im Büro-Modus schicken Dateien direkt an den Secretary, ohne den
Dienst-Schlüssel `SECRETARY_SERVICE_API_KEY` zu kennen. Die Web-Instanz von
KnowledgeScout hält den Schlüssel, prüft die Rechte und stellt je Auftrag ein
kurzlebiges, unterschriebenes **Ticket** aus. Der Secretary vertraut nur Tickets, die mit
dem Dienst-Schlüssel unterschrieben sind. Ergebnisse holt das Gerät ab (Status-Abfrage oder
SSE); einen Rückruf an das Gerät gibt es nicht.

Der Dienst-Schlüssel funktioniert unverändert weiter.

Code: `src/core/tickets/` (Format, Bereich, Speicher, Abholen, Abbruch, Log-Schutz),
`src/api/ticket_auth.py` (Anmeldung im API-Blueprint), Tests: `.tests/test_tickets.py`,
`.tests/test_tickets_t1b.py`, `.tests/test_tickets_t1c.py`.

---

## 1. Ablauf

```
Gerät ──(1) Auftrag──▶ Web-Instanz: prüft Rechte, stellt Ticket aus
Gerät ──(2) POST <pfad> + X-Secretary-Ticket──▶ Secretary
        ◀── sofort: Ergebnis-JSON         (Bild-OCR, Bildanalyse, Text, Einbettungen)
        ◀── Job: 202 + job.id + abholschluessel   (PDF, Mistral-OCR, Office, Audio, Video)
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
7. Kein `callback_url`, kein `wait_ms > 0`, kein `url` in Abfrage, Formular oder JSON. Mit Ticket schickt das Gerät die Datei selbst; eine Adresse zum Abrufen würde den Dienst beliebige, auch interne Adressen holen lassen.
8. Nonce zuletzt: sie wird atomar in MongoDB (`ticket_nonces`, `_id` = Nonce, TTL bis
   `exp` + Toleranz) eingetragen; ein zweites Mal → 401. Gilt über alle Worker und Prozesse.

Einstellungen (Umgebung, Sekunden; ungültige Werte verhindern den Serverstart):

| Variable | Vorgabe | Bereich |
|---|---|---|
| `TICKET_CLOCK_SKEW_SECONDS` | 30 | 0–600 |
| `TICKET_MAX_TTL_SECONDS` | 900 | 10–86400 |
| `TICKET_ABHOL_FRIST_SECONDS` | 3600 | 60–2592000 |
| `TICKET_SWEEP_INTERVAL_SECONDS` | 60 | 5–3600 |
| `TICKET_MAX_LAUFZEIT_SECONDS` | 14400 (4 Stunden) | 60–604800 |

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

Alle `POST`, Formular wie bisher (ohne `callback_url`, ohne `wait_ms`, ohne `url`):

| Pfad | Art | Antwort |
|---|---|---|
| `/api/pdf/process` | Job | 202, `job.id`, `abholschluessel` |
| `/api/pdf/process-mistral-ocr` | Job | 202, `job.id`, `abholschluessel` |
| `/api/office/process` | Job | 202, `job.id`, `abholschluessel` |
| `/api/audio/process` | Job (seit T1b) | 202, `job.id`, `abholschluessel` |
| `/api/video/process` | Job (seit T1b) | 202, `job.id`, `abholschluessel` |
| `/api/imageocr/process` | sofort | Ergebnis-JSON wie bisher |
| `/api/image-analyzer/process` | sofort | Ergebnis-JSON wie bisher |
| `/api/transformer/template` | sofort (seit T1b) | Ergebnis-JSON wie bisher |
| `/api/transformer/chat` | sofort (seit T1b) | Ergebnis-JSON wie bisher |
| `/api/transformer/text` | sofort (seit T1b) | Ergebnis-JSON wie bisher |
| `/api/rag/embed-text` | sofort (seit T1c) | Abschnitte mit Vektoren wie bisher |

**Sofort** heißt: Das Ergebnis steht in der Antwort, kein `abholschluessel`, nichts abzuholen;
der Arbeitsordner der Anfrage wird nach dem Senden der Antwort gelöscht.

**Text-Routen:** Formular bzw. JSON wie bisher (Chat nur JSON). `max_bytes` gilt für den ganzen
Körper, also Text, Vorlage, Kontext und Nachrichten zusammen. `wait_ms > 0` und `callback_url`
sind auch hier nicht erlaubt, ebenso `url` (seit T1b gesperrt, 400 `TICKET_OPTION_NOT_ALLOWED`):
`/template` braucht mit Ticket `text`.

### Einbettungen mit Ticket (T1c)

`POST /api/rag/embed-text`, JSON (`Content-Type: application/json`) oder Formular, Felder wie
ohne Ticket: `markdown` (Pflicht, nicht leer), optional `document_id`, `chunk_size`,
`chunk_overlap`, `embedding_model`, `embedding_dimensions`, `metadata` (Objekt bzw. JSON-Text).
`max_bytes` gilt für den ganzen Körper. Der Secretary zerlegt den Text in Abschnitte, lässt sie
beim Einbettungs-Anbieter (Voyage) einbetten und gibt alles zurück; er speichert nichts, es gibt
keinen Cache und keine Dateien. `callback_url`, `wait_ms` und `url` sind wie überall gesperrt.

Antwort (200, Auszug):

```json
{"status": "success",
 "request": {"processor": "rag", "parameters": {"endpoint": "embed_text", "document_id": "…", …}},
 "process": {"id": "…", "main_processor": "RAGProcessor", "llm_info": {"requests": […], "total_tokens": …, "total_cost": …}, …},
 "data": {"document_id": "…",
          "chunks": [{"text": "…", "chunk_index": 0, "document_id": "…",
                      "embedding": [0.01, …], "heading_context": "…",
                      "start_char": 0, "end_char": 812, "metadata": {…}}],
          "total_chunks": 1, "embedding_model": "voyage-3-large", "embedding_dimensions": 2048,
          "created_at": "…", "metadata": {…}},
 "error": null}
```

`embedding_dimensions` ist die Länge der gelieferten Vektoren (bei Abweichung von der
Anforderung gilt die gelieferte). Ohne `embedding_model`/`embedding_dimensions` gelten die
Vorgaben des Secretary (`processors.rag`, heute `voyage-3-large`, 2048). Fehler: 400 mit
`error.code` `MISSING_MARKDOWN` bzw. `ProcessingError`, 500 `INTERNAL_ERROR`.

Weitere `/api/transformer/*`-Routen nehmen **kein** Ticket an:

| Pfad | Warum nicht |
|---|---|
| `/text/file` | Datei-Upload mit eigenem Ablauf; nicht geprüft, KnowledgeScout nutzt ihn nicht |
| `/xxl-text` | lange Zusammenfassung in vielen Teilen; nicht geprüft, für eine Sofort-Antwort zu lang |
| `/metadata` | eigener Prozessor (`MetadataProcessor`), der je Prozess-Id über Anfragen hinweg gehalten wird |
| `/html-table` | holt nur eine öffentliche Webseite, keine Daten des Geräts |

Job-Antwort (Auszug, gleich für PDF, Office, Audio, Video):

```json
{"status": "accepted", "worker": "secretary",
 "process": {"id": "…", "main_processor": "audio", "started": "…", "is_from_cache": false},
 "job": {"id": "job-…"}, "abholschluessel": "…43 Zeichen…", "webhook": null, "error": null}
```

`job.id` ist die Job-Id des Secretary. Ein `jobId`-Formularfeld ist nicht nötig; ist es gesetzt,
wird es mit Ticket nicht zurückgegeben (der Abholschlüssel gilt nur für die Job-Id des Secretary).
`process.id` ist eine Kennung der Anfrage, nicht des Jobs.

### Audio und Video mit Ticket

Formular wie bisher (`file`, `source_language`, `target_language`, `template`, `useCache`,
`translate`, bei Audio `prompt`, `keywords`, `languages`; Video auch `url` statt `file`).
Der Upload liegt bis zum Löschen unter `cache/uploads/` (Audio) bzw. `cache/uploads/video/`.

**Teile:** Audio- und Video-Jobs haben **keine** Downloads. `abholung.teile` ist immer `[]`. Das
ganze Ergebnis steht in der Status-Antwort bzw. im SSE-Endereignis; abgeholt (und bei
`loeschen_nach_abholen` gelöscht) ist der Job also, sobald sein Endstatus einmal ausgeliefert ist.

`GET /api/jobs/<id>` (fertig, Auszug):

```json
{"status": "success",
 "data": {"job_id": "job-…", "job_type": "audio", "status": "completed",
          "results": {"markdown_content": "<Transkript>",
                      "video_transcript": null,
                      "structured_data": {"status": "success", "data": {"transcription": {"text": "<Transkript>", "segments": […]}, …}}}},
 "abholung": {"teile": [], "loeschen_nach_abholen": true}}
```

Bei Video ist `job_type` = `video`, `results.video_transcript` = `results.markdown_content` = Transkript,
`structured_data` die Video-Antwort wie bisher bei der synchronen Route.

SSE-Endereignis `completed` (`data` wie beim Webhook ohne Ticket):

```
Audio: {"phase": "completed", "job": {"id": "job-…"}, "data": {"transcription": {"text": "…"},
        "output_text": "…", "segments": […], "language": "de"}, "abholung": {"teile": [], …}}
Video: {"phase": "completed", "job": {"id": "job-…"}, "data": {"transcription": {"text": "…"},
        "result": {<Video-Antwort>}}, "abholung": {"teile": [], …}}
```

`segments`, `language`, `translated_chunks` (Audio) stehen nur darin, wenn der Prozessor sie
geliefert hat. Gescheitert: `event: error`, `data: null`, `error: {code, message}`.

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
| `DELETE /api/jobs/<id>` | Job samt Dateien löschen; läuft er noch, vorher abbrechen (Abschnitt 5a) |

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

**Text-Routen (T1b):** Die Route hielt Transformer-Instanzen über Anfragen hinweg
(`_processor_cache`). Mit Ticket entsteht je Anfrage eine eigene Instanz im Ticket-Bereich, die
nirgends aufbewahrt wird; ihre Temp- und Debug-Ordner liegen im Arbeitsordner der Anfrage. Der
Cache bleibt durch `kein_cache` gesperrt wie bei allen Prozessoren.

**`LLM_JSON_DEBUG_DIR` (T1b):** Im Ticket-Bereich legt die JSON-Reparatur keine Rohantworten
ab, auch wenn die Variable gesetzt ist (der Ordner liegt außerhalb des Arbeitsordners).

**Anwendungslog (T1b):** Bei einer Anfrage mit Ticket protokollieren die Ticket-Routen von
Formularfeldern nur die Namen, nicht die Inhalte; Dateinamen, Adressen, Vorlagen, Kontext und
Schema erscheinen als `<ticket: verborgen>` (`src/core/tickets/log_schutz.py`). Ohne Ticket
bleibt das Log wie bisher.

**`loeschen_nach_abholen: true`**
- Sofort-Routen: nach dem Senden der Antwort wird der Arbeitsordner gelöscht; den Upload löschen
  die Routen schon heute im `finally`. Der Arbeitsordner einer Anfrage wird **auch** ohne
  `loeschen_nach_abholen` entfernt, weil nichts darin abholbar ist (Entscheidung T1).
- Job: abgeholt ist der Job, wenn sein **Endstatus** (completed/failed, per `GET` oder SSE)
  und **jeder Teil** aus `abholung.teile` einmal vollständig gesendet wurden. Dann löscht der
  Secretary: Upload (`parameters.filename`, samt leerem Upload-Unterordner), Ergebnisdateien
  (`results.markdown_file`, `asset_dir`, `target_dir`), den Arbeitsordner, den Job-Eintrag in
  `jobs` und den Eintrag in `ticket_jobs`. Danach antwortet der Abholschlüssel mit 401.
- Nie (vollständig) abgeholt: der Worker löscht alles `TICKET_ABHOL_FRIST_SECONDS` nach dem
  Job-Ende (Vorgabe 1 Stunde), Prüfung alle `TICKET_SWEEP_INTERVAL_SECONDS`.
- `DELETE /api/jobs/<id>` löscht sofort (auch ohne `loeschen_nach_abholen`). Läuft der Job
  noch, wird er vorher abgebrochen (Abschnitt 5a). Antwort:
  `{"status": "success", "data": {"job_id": "job-…", "geloescht": true, "abgebrochen": <bool>}}`.
- Gelöscht wird nur innerhalb des Cache-Ordners; gemeinsame Wurzeln (`uploads`,
  `office/temp`) nie als Ganzes.
- Das Log nennt das Löschen ohne Inhalte: `Ticket-Auftrag geloescht` mit `job_id`, `grund`
  (`abgeholt`, `frist_abgelaufen`, `geloescht_vom_aufrufer`, `abgebrochen_vom_aufrufer`,
  `job_fehlt`), `lib`, `auftrag`, Anzahl entfernter Pfade.

Ohne `loeschen_nach_abholen` bleiben Job und Dateien wie bei Jobs mit Dienst-Schlüssel
(heute ohne automatisches Aufräumen, siehe Abschnitt 6).

## 5a. Abbrechen und hängende Aufträge (T1b)

Ein Ticket-Job wird **abgebrochen**, wenn

- er länger als `TICKET_MAX_LAUFZEIT_SECONDS` (Vorgabe 4 Stunden) **ab dem Anlegen** wartet oder
  läuft; der Worker prüft das alle `TICKET_SWEEP_INTERVAL_SECONDS` (Fehlercode im Job
  `TICKET_JOB_TIMEOUT`), oder
- das Gerät `DELETE /api/jobs/<id>` schickt, solange er wartet oder läuft
  (`TICKET_JOB_CANCELLED`; danach wird er sofort ganz gelöscht).

Abbrechen heißt: Der Job steht auf `failed` mit `error.code` wie oben und der Markierung
`ticket_abbruch` (`grund`, Zeit) im Job-Eintrag; sein Arbeitsordner wird gelöscht. Danach ändert
der Secretary diesen Job nicht mehr: kein Fortschritt, kein Ergebnis, kein `completed`.

Grenze: Ein Worker-Thread, der schon rechnet, lässt sich in Python nicht von außen beenden. Er
läuft bis zum Ende seines Schritts weiter (ein laufender Modellaufruf wird noch bezahlt), sein
Ergebnis wird verworfen, und am Ende seines Laufs löscht der Worker den Arbeitsordner noch
einmal. Wartende Jobs laufen nach dem Abbruch gar nicht mehr an.

Ein durch Zeitüberschreitung abgebrochener Job ist danach ein gescheiterter Ticket-Job wie jeder
andere: Endstatus abholen löscht ihn (bei `loeschen_nach_abholen`), sonst die Abholfrist ab dem
Abbruch.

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

Erledigt mit T1b: Text-Routen mit Ticket (Abschnitt 3 und 5), hängende Jobs und Abbrechen
(Abschnitt 5a), Feldinhalte im Anwendungslog und `LLM_JSON_DEBUG_DIR` (Abschnitt 5).
Erledigt mit T1c: Einbettungen (`/api/rag/embed-text`) mit Ticket (Abschnitt 3).

Weiter offen:

- **Abbrechen hält einen laufenden Schritt nicht an** (Abschnitt 5a): Der Thread rechnet zu Ende,
  nur sein Ergebnis wird verworfen.
- **Anwendungslog unterhalb der Routen:** Der Log-Schutz gilt für die Protokollzeilen der
  Ticket-Routen. Prozessoren und Anbieter-Klassen protokollieren Längen, Zeiten, Modelle und
  Fehlermeldungen; geprüft wurde, dass sie keine Formularinhalte schreiben (Stand T1b). Eine
  Fehlermeldung eines Anbieters kann aber Teile der Eingabe zitieren.
- **Job-Log in MongoDB** (`jobs.logs`) und Metrik (`request_metrics`) enthalten Kennungen,
  Modelle, Tokens und Kosten, keine Inhalte. Das Job-Log wird mit dem Job gelöscht, die Metrik
  bleibt.
- **Fremd gestartete Threads** übernehmen den Ticket-Bereich nicht. In den Prozessoren der
  Ticket-Routen gibt es einen: die Transkription ruft den Anbieter je Abschnitt in einem eigenen
  `threading.Thread` (Zeitlimit). Dieser Thread ruft nur den Anbieter; Cache und Arbeitsordner
  liest oder schreibt er nicht. `/api/transformer/xxl-text` nutzt einen `ThreadPoolExecutor`
  und nimmt deshalb kein Ticket an.
- **Ohne `loeschen_nach_abholen`** bleibt ein Ticket-Job wie jeder andere Job liegen.

## 7a. Was das Ticket nicht abdeckt

Das Ticket regelt, **wer** den Secretary aufrufen darf und was der **Secretary** mit den Daten
tut: kein Zwischenspeicher, eigener Arbeitsordner, Löschen nach dem Abholen. Es regelt nicht,
was die **Sprachmodell-Anbieter** damit tun, an die der Secretary die Daten für die eigentliche
Arbeit schickt:

- **Texterkennung (OCR):** PDF-Seiten bzw. die ganze Datei gehen bei Mistral-OCR an Mistral,
  Bilder bei Bild-OCR und Bildanalyse an das eingestellte Bildmodell.
- **Transkription:** Audio-Abschnitte (auch die Tonspur von Videos) gehen an den eingestellten
  Transkriptions-Anbieter (z. B. OpenAI), samt Kontext aus `prompt` und `keywords`.
- **Einbettungen (T1c):** die Textabschnitte gehen an den Einbettungs-Anbieter (Voyage).
- **Text-Routen, Vorlagen, Übersetzung:** Text, Vorlage, Kontext und Chat-Nachrichten gehen an
  den eingestellten Chat-Anbieter (z. B. OpenAI, Mistral, OpenRouter).

Welcher Anbieter das ist, steht in der LLM-Konfiguration des Secretary (`llm_config`), nicht im
Ticket. Ob und wie lange ein Anbieter Eingaben speichert oder für Training nutzt, richtet sich
nach dessen Bedingungen und dem Vertrag des Betreibers. `kein_cache` und
`loeschen_nach_abholen` wirken dort nicht. Wer das ausschließen muss, braucht einen Secretary,
der auf lokale Modelle eingestellt ist.

Ebenfalls nicht abgedeckt: Bei `url` (Video, `/transformer/template`) holt der Secretary die
Quelle selbst aus dem Netz; die Gegenstelle sieht den Abruf.

## 8. Fehlercodes

Antwortform: `{"status": "error", "error": {"code": "…", "message": "…"}}`

| Status | Code | Bedeutung |
|---|---|---|
| 400 | `TICKET_MIXED_AUTH` | Ticket/Abholschlüssel zusammen mit Dienst-Schlüssel oder miteinander |
| 400 | `TICKET_OPTION_NOT_ALLOWED` | `callback_url`, `wait_ms` oder `url` mit Ticket |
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
| 503 | `SERVICE_TOKEN_NOT_CONFIGURED` | Secretary ohne Dienst-Schlüssel |

`409 JOB_STILL_RUNNING` gibt es seit T1b nicht mehr: `DELETE` bricht einen laufenden Job ab.

Fehlercodes im Job (`error.code` in Status und SSE-`error`, kein HTTP-Status):

| Code | Bedeutung |
|---|---|
| `TICKET_JOB_TIMEOUT` | länger als `TICKET_MAX_LAUFZEIT_SECONDS` ab dem Anlegen, abgebrochen |
| `TICKET_JOB_CANCELLED` | vom Aufrufer abgebrochen (`DELETE` während des Laufs) |
