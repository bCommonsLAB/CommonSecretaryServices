# Metrics API Endpoints

Verbrauch der Verarbeitung lesen: Tokens und Kosten aus der Sammlung
`request_metrics`, zugeordnet über die Kennungen des Aufrufers.

Zwei Regeln gelten durchgehend:

- **Nur Kennungen und Zahlen.** Die Route gibt keine Dateinamen, Texte,
  Fehlermeldungen oder IP-Adressen heraus.
- **Kein Preis wird geschätzt.** Ist kein Preis bekannt, ist `cost` `null`, nie `0`.

## Kennungen des Aufrufers (Korrelations-Header)

Optional, an jedem `POST /api/...`. Der Dienst legt sie am Metrik-Eintrag unter
`request_metrics.correlation.<feld>` ab (`src/utils/correlation.py`):

| Header | Feld | Bedeutung |
|---|---|---|
| `X-Library-Id` | `library_id` | Library des Aufrufers |
| `X-Job-Id` | `job_id` | Job des **Aufrufers** (bei KnowledgeScout der External-Job), nicht die Job-ID des Secretary |
| `X-Source-Item-Id` | `source_item_id` | Quelldatei im Speicher des Aufrufers |
| `X-Query-Id` | `query_id` | Frage (Chat) |
| `X-Chat-Id` | `chat_id` | laufender Chat |
| `X-Worker-Id` | `worker_id` | Worker des Aufrufers |
| `X-Start-Request-Id` | `start_request_id` | Start-Anfrage des Aufrufers |

Nur Kennungen: 1 bis 128 Zeichen aus `A-Z a-z 0-9 . _ : -`; `X-Source-Item-Id` darf
bis 512 Zeichen lang sein. Speicher-Ids, die andere Zeichen enthalten (Base64 eines
Pfads mit `/`, `+`, `=`), sendet der Aufrufer als `b64u:<base64url ohne Füllzeichen>`,
und wenn auch das zu lang wäre als `sha256:<hex>` (seit Welle K3). Ein anderer Wert wird
verworfen (Warnung im Log mit dem Header-Namen, ohne den Wert). Fehlen die Header,
ist `correlation` ein leeres Objekt.

### Jobs mit Rückruf

Routen, die einen Job anlegen und mit `202` antworten (PDF, Office, Audio, Video,
Transformer mit `callback_url`, Booklet, `POST /api/jobs`), schreiben für die
Start-Anfrage **keine** Metrik; die Metrik entsteht erst im Worker, wenn der Job
läuft. Damit die Kennungen dort ankommen:

1. `SecretaryJobRepository.create_job` legt die Kennungen der Start-Anfrage am Job
   ab (`jobs.correlation`). Trägt der Job schon eine Korrelation (z. B. per
   `POST /api/jobs` im Body), hat sie Vorrang; sie wird wie die Header gefiltert.
2. Der Worker (`SecretaryWorkerManager`) gibt `job.correlation` an den Tracker des
   Job-Laufs.

Der Eintrag eines Job-Laufs trägt als `process_id` die Job-ID des Secretary und
unter `correlation.job_id` die Job-Kennung des Aufrufers. Vor dieser Änderung
(Welle K1, 29.11.2026) war `correlation` bei Job-Läufen leer.

Nicht erfasst: Session-Jobs des älteren Event-Workers (`worker_manager.py`).

## GET /api/metrics

Geschützt wie alle API-Routen (`SECRETARY_SERVICE_API_KEY`, `Authorization: Bearer …`
oder `X-Secretary-Api-Key`). Erreichbar als `/api/metrics` und `/api/metrics/`.

### Query-Parameter

| Parameter | Bedeutung |
|---|---|
| `library_id` | `correlation.library_id` |
| `job_id` | `correlation.job_id` (Job des Aufrufers) |
| `from` | ISO-8601, einschließlich; z. B. `2026-11-01` oder `2026-11-01T00:00:00Z`. Ohne Zeitzone gilt UTC |
| `to` | ISO-8601, ausschließlich |
| `processor` | Prozessor des Eintrags, z. B. `pdf`, `office`, `audio`, `video`, `transformer`, `rag`, `image-analyzer`, `media` |
| `include_entries` | `true`: zusätzlich die einzelnen Einträge, neueste zuerst |
| `limit` | Einträge je Seite, 1–500, Standard 100 (nur mit `include_entries`) |
| `offset` | übersprungene Einträge, Standard 0 (nur mit `include_entries`) |

`from`/`to` filtern auf den Zeitpunkt der Speicherung (`created_at`, UTC) — bei
einem Job ist das sein Ende. **Mindestens einer** der Filter `library_id`, `job_id`
oder `from` ist Pflicht.

### Antwort

```json
{
  "status": "success",
  "data": {
    "filter": { "library_id": "lib-1", "job_id": null, "from": "2026-11-01T00:00:00+00:00", "to": null, "processor": null },
    "totals": {
      "requests": 3, "total_tokens": 18234, "cost": 0.0333, "cost_currency": "USD",
      "cost_status": "partial",
      "cost_status_counts": { "known": 2, "partial": 0, "unknown": 1, "cache": 0, "free": 0 }
    },
    "groups": [
      { "processor": "pdf", "models": ["mistral-ocr-latest"], "requests": 1, "total_tokens": 0,
        "cost": 0.012, "cost_currency": "USD", "cost_status": "known",
        "cost_status_counts": { "known": 1, "partial": 0, "unknown": 0, "cache": 0, "free": 0 } },
      { "processor": "rag", "models": ["voyage-3-large"], "requests": 1, "total_tokens": 9114,
        "cost": null, "cost_currency": "USD", "cost_status": "unknown",
        "cost_status_counts": { "known": 0, "partial": 0, "unknown": 1, "cache": 0, "free": 0 } }
    ],
    "entries": [
      { "timestamp": "2026-11-29T10:15:02.114000+00:00", "process_id": "job-6f1c…", "processor": "pdf",
        "endpoint": "/jobs/pdf", "status": "success", "async_processing": false, "from_cache": false,
        "duration_seconds": 41.207, "models": ["mistral-ocr-latest"], "total_tokens": 0,
        "cost": 0.012, "cost_currency": "USD", "cost_status": "known",
        "priced_requests": 1, "unpriced_requests": 0,
        "requests": [ { "purpose": "mistral_ocr", "model": "mistral-ocr-latest", "unit": "pages", "tokens": 0,
                        "prompt_tokens": null, "completion_tokens": null, "pages": 12, "cost": 0.012 } ],
        "correlation": { "library_id": "lib-1", "job_id": "3b0e…", "source_item_id": "item-9" } }
    ],
    "paging": { "offset": 0, "limit": 100, "next_offset": null }
  }
}
```

`entries` und `paging` gibt es nur mit `include_entries=true`. Die Summen gelten
immer für **alle** Treffer des Filters, nicht für die gezeigte Seite.

### Gruppen

Eine Gruppe ist ein Prozessor mit der Menge der Modelle eines Eintrags. Ein Eintrag
ist ein Aufruf bzw. ein Job-Lauf; nutzt er mehrere Modelle, sind seine Tokens und
Kosten nicht je Modell getrennt gespeichert. Solche Einträge bilden eine eigene
Gruppe mit allen beteiligten Modellen — aufgeteilt wird nichts.

### Kostenstatus

Je Eintrag (wie im Dashboard, `cost_status` in `metrics_repository.py`):

| Wert | Bedeutung |
|---|---|
| `known` | alle Modellaufrufe trugen einen Preis |
| `partial` | einige ja, einige nicht: `cost` ist eine Untergrenze |
| `unknown` | kein Preis bekannt: `cost` ist `null` |
| `cache` | Ergebnis aus dem Cache, kein Modell lief: `cost` ist `0` |
| `free` | der Weg arbeitet ohne Modell und hat das gemeldet (Office, PDF nativ/Tesseract, `/api/media/*`): `cost` ist `0` |

`free` gibt es seit Welle K3. Ein Eintrag ohne Modell-Aufruf ist nur dann `free`,
wenn der Weg es ausdrücklich meldet (`no_model` am Eintrag); sonst bleibt er
`unknown`, weil ein nicht erfasstes Modell genauso aussähe. Ältere Einträge
dieser Wege bleiben `unknown`.

Je Summe (`totals`, `groups`):

| Wert | Bedeutung |
|---|---|
| `known` | jeder Eintrag ist `known`, `cache` oder `free`, mindestens einer `known` |
| `free` | nur `free` (und `cache`) |
| `cache` | nur Cache-Treffer |
| `unknown` | kein Eintrag hat einen Preis: `cost` ist `null` (auch `free` neben `unknown`) |
| `partial` | gemischt: `cost` ist eine Untergrenze; `cost_status_counts` nennt die Anteile |
| `null` | keine Einträge zum Filter; `cost` ist `null` |

`priced_requests` und `unpriced_requests` sind `null` bei alten Einträgen, die
diese Zählung noch nicht tragen.

`requests` nennt je Modell-Aufruf Zweck, Modell, Einheit (`tokens`, `pages`,
`seconds`), Menge und Kosten — dieselben Zeilen wie im Block
[`usage`](usage.md). `null` bei Einträgen vor Welle K3.

Ein Eintrag, dessen Route mit 4xx/5xx geantwortet hat, trägt seit K3 `status`
`error`, auch wenn keine Ausnahme durchschlug (z. B. Transformation mit leerer
Modell-Antwort: HTTP 400). Der gescheiterte Aufruf steht mit `failed: true`,
Modell und Verbrauch in `requests`.

`async_processing` wird ausgegeben, wie es gespeichert ist; der Worker setzt es
nicht. Einen Job-Lauf erkennt man an `endpoint` `/jobs/<job_type>`.

### Fehler

| Status | `error.code` | Anlass |
|---|---|---|
| 400 | `FILTER_REQUIRED` | weder `library_id` noch `job_id` noch `from` |
| 400 | `INVALID_ID` | `library_id`, `job_id` oder `processor` ist keine Kennung |
| 400 | `INVALID_TIME` | `from`/`to` ist kein ISO-8601-Zeitpunkt |
| 400 | `INVALID_RANGE` | `from` liegt nicht vor `to` |
| 400 | `INVALID_NUMBER` | `limit`/`offset` außerhalb des Bereichs |
| 400 | `INVALID_FLAG` | `include_entries` ist weder `true` noch `false` |
| 401 / 503 | `UNAUTHORIZED` / `SERVICE_TOKEN_NOT_CONFIGURED` | wie alle API-Routen |
| 503 | `METRICS_UNAVAILABLE` | die Datenbank ist nicht lesbar — wird nicht als leere Summe ausgegeben |

### Grenzen

- Einträge werden nach der Aufbewahrungsdauer gelöscht (`METRICS_TTL_SECONDS`,
  TTL-Index auf `created_at`).
- Ein Aufruf ohne Kennungen ist keiner Library zuzuordnen und erscheint unter
  `library_id` nicht.
- Synchrone `GET`-Aufrufe erzeugen keine Metrik.

### Beispiel

```bash
curl -H "Authorization: Bearer $SECRETARY_SERVICE_API_KEY" \
  "http://localhost:5001/api/metrics?library_id=lib-1&from=2026-11-01&include_entries=true"
```
