# Block `usage`: Verbrauch in Antworten und Rückrufen

Seit Welle K3 trägt jede Antwort und jeder Rückruf denselben Block `usage`.
Er entsteht aus dem Tracker der laufenden Anfrage bzw. des laufenden Jobs —
derselben Quelle, aus der der Metrik-Eintrag (`request_metrics`,
[`GET /api/metrics`](metrics.md)) und die Kostenanzeige im Dashboard entstehen.
Die drei können deshalb nicht auseinanderlaufen
(`src/core/llm/usage_block.py`, Test `.tests/test_usage_block.py`).

## Wo er steht

| Ort | Feld |
|---|---|
| synchrone Antworten (alle Routen mit dem Aufbau `status` / `request` / `process` / `data`) | `usage` auf oberster Ebene |
| Abschluss-Rückruf (`phase: "completed"`) von PDF, Office, Office über PDF, Audio, Video, YouTube, Transformer, Booklet | `usage` auf oberster Ebene |
| Fehler-Rückruf (`phase: "error"`) der Handler und des Workers | `usage` mit dem bis dahin angefallenen Verbrauch |
| `POST /api/media/resolve`, `/playlist`, `/subtitles` | `usage` auf oberster Ebene (`cost_status: "free"`); `/download` liefert Binärdaten und trägt keinen Block |
| `POST /api/transformer/chat` | wie bisher die flachen Felder des einen Aufrufs (`model`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `cost`, `cost_currency`), dazu `cost_status`, `cost_incomplete`, `from_cache`, `process_id` und `requests` des gemeinsamen Blocks |

Der Block ist zusätzlich; an den übrigen Feldern ändert sich nichts.
Fortschritts-Rückrufe tragen ihn nicht.

## Aufbau

```json
"usage": {
  "total_tokens": 18234,
  "prompt_tokens": 17020,
  "completion_tokens": 1214,
  "cost": 0.0233,
  "cost_currency": "USD",
  "cost_status": "known",
  "cost_incomplete": false,
  "from_cache": false,
  "process_id": "job-6f1c…",
  "requests": [
    { "purpose": "mistral_ocr", "model": "mistral-ocr-latest", "unit": "pages",
      "tokens": 0, "prompt_tokens": null, "completion_tokens": null, "pages": 12, "cost": 0.012 },
    { "purpose": "transcription", "model": "gpt-transcribe", "unit": "seconds",
      "tokens": 0, "prompt_tokens": null, "completion_tokens": null, "seconds": 276.0, "cost": 0.0207 },
    { "purpose": "template_transform", "model": "google/gemini-2.5-flash", "unit": "tokens",
      "tokens": 18234, "prompt_tokens": 17020, "completion_tokens": 1214, "cost": 0.0113 }
  ]
}
```

| Feld | Bedeutung |
|---|---|
| `total_tokens` | Summe der Tokens aller Aufrufe (Aufrufe nach Seiten oder Dauer zählen 0) |
| `prompt_tokens`, `completion_tokens` | Summe über die Token-Aufrufe; `null`, sobald einer die Aufteilung nicht meldet |
| `cost` | Betrag in USD; `null`, wenn kein Preis bekannt ist |
| `cost_status` | `known`, `partial`, `unknown`, `cache`, `free` — dieselben Werte wie in `GET /api/metrics` |
| `cost_incomplete` | `true` bei `partial`: `cost` ist eine **Untergrenze**, ein Teil der Aufrufe hat keinen Preis |
| `from_cache` | `true`: das Ergebnis kam aus dem Speicher, kein Modell lief, `cost` ist `0` |
| `process_id` | Kennung des Laufs, dieselbe wie `process_id` am Eintrag in `GET /api/metrics`; daran erkennt der Aufrufer einen doppelt zugestellten Rückruf |
| `requests` | je Modell-Aufruf eine Zeile |

Je Zeile: `purpose` (Zweck), `model`, `unit` (`tokens`, `pages` oder `seconds`),
`tokens`, `prompt_tokens`, `completion_tokens`, `cost` (`null` = kein Preis),
dazu `pages` oder `seconds`, wenn der Aufruf so abgerechnet wird, und
`failed: true`, wenn er gescheitert ist.

## Regeln

- **Nichts wird geschätzt.** Der frühere Ersatzpreis von 0,0001 USD je Token
  (`PerformanceTracker.eval_result`) ist entfallen.
- **Kostenlos ist nicht unbekannt.** Wege ohne Modell melden `cost_status: "free"`
  und `cost: 0`.
- **Platzhalter entfallen.** Mistral-OCR meldet 0 Tokens und die Seiten in
  `pages` (vorher 1 Token); ein gescheiterter Transkriptions-Aufruf 0 Tokens.
- **Gescheiterte Aufrufe zählen.** Liefert das Modell eine leere Antwort oder
  kein gültiges JSON, steht der Aufruf mit Modell und Verbrauch im Block.

## Offen

- **Preis der Transkription mit Token-Abrechnung** (`gpt-4o-transcribe`,
  `gpt-4o-mini-transcribe`, `gpt-4o-transcribe-diarize`; die Route der
  Sprechererkennung ist seit 30.11.2026 entfernt, das Modell bleibt für
  `/audio/process` wählbar): Die Aufteilung der Tokens (Text-Eingabe, Audio-Eingabe,
  Ausgabe) wird gelesen und als `prompt_tokens` / `completion_tokens` gemeldet.
  Die Preistabelle `TRANSCRIPTION_USD_PER_MILLION_TOKENS`
  (`src/core/llm/transcription_cost.py`) ist leer, weil die Preisseite des
  Anbieters beim Bau nicht erreichbar war; bis sie gefüllt ist, bleiben diese
  Aufrufe `unknown`.
- Die älteren Session-Jobs (`worker_manager.py`) senden keinen Rückruf mit `usage`.
