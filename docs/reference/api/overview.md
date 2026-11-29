# API Reference Overview

Complete API reference for Common Secretary Services. All endpoints require authentication via API key unless otherwise noted.

## Authentication

All API requests require authentication via one of the following methods:

- **Header**: `Authorization: Bearer <token>`
- **Alternative Header**: `X-Secretary-Api-Key: <token>`

The API key is configured via the `SECRETARY_SERVICE_API_KEY` environment variable.

### Exempt Paths

The following paths do not require authentication:
- `/api/doc` - Swagger UI documentation
- `/api/swagger.json` - OpenAPI specification
- `/api/health` - Health check endpoints

## Base URL

All endpoints are prefixed with `/api`. For example:
- Production: `https://commonsecretaryservices.bcommonslab.org/api`
- Local: `http://localhost:5001/api`

## Interactive Documentation

The complete interactive API documentation is available via **Swagger UI** at:
- `/api/doc` - Interactive API explorer

## API Endpoints by Category

### Audio Processing

**Namespace**: `/api/audio`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/audio/process` | Process audio file with transcription and optional template-based transformation (supports async via webhook) |
| POST | `/api/audio/process-diarized` | Transcription with speaker labels (`diarized_json`, chunks up to 20 min cut at pauses; prompt/keywords reported as dropped) |

**See**: [Audio Endpoints](endpoints/audio.md) for detailed documentation.

### Transcript (text steps on a transcript)

**Namespace**: `/api/transcript`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/transcript/korrekturvorschlag` | Suggest replacements (names, numbers, terms) and speaker-label assignments from accompanying texts; suggestions only, nothing is written |

**See**: [Transcript Endpoints](endpoints/transcript.md) for detailed documentation.

### Video Processing

**Namespace**: `/api/video`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/video/process` | Process video file with audio extraction and transcription |
| POST | `/api/video/youtube` | Process YouTube video with download and transcription |
| POST | `/api/video/frames` | Extract frames from video at specific timestamps |

**See**: [Video Endpoints](endpoints/video.md) for detailed documentation.

### Media (yt-dlp)

**Namespace**: `/api/media`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/media/resolve` | Resolve a page or player URL to the direct media URL, with yt-dlp metadata (description, date, channel, chapters, thumbnail) |
| POST | `/api/media/download` | Download the medium via yt-dlp (HLS/DASH through ffmpeg), audio track only by default |
| POST | `/api/media/playlist` | Flat list of a playlist's entries (YouTube, Vimeo, PeerTube); private or deleted entries are kept with a reason |
| POST | `/api/media/subtitles` | Ready-made subtitles of a video page as a transcript with timestamps, without downloading the medium; hand-made track first, else the automatic track in the original language |

All four accept an optional `cookies` field (Netscape cookies.txt content) for a per-call login; it is written to a temporary 0600 file, passed to yt-dlp, deleted afterwards, never logged, and takes precedence over `YTDLP_COOKIES_FILE`.

**See**: [Media Endpoints](endpoints/media.md) for detailed documentation.

### Metrics (usage: tokens and cost)

**Namespace**: `/api/metrics`

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/metrics` | Usage from `request_metrics` by caller ids (`library_id`, `job_id`), time range and processor: sums per processor and model (requests, tokens, cost, cost status), optionally the single entries with paging. Ids and numbers only; an unknown price is `null`, never `0` |

Callers attach ids to any `POST /api/...` via correlation headers (`X-Library-Id`, `X-Job-Id`, `X-Source-Item-Id`, ...). For jobs with a callback the ids of the start request are stored on the job and handed to the metric of the job run.

**See**: [Metrics Endpoints](endpoints/metrics.md) for detailed documentation.

### PDF Processing

**Namespace**: `/api/pdf`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/pdf/process` | Process PDF file with text extraction and OCR |
| POST | `/api/pdf/process-mistral-ocr` | Process PDF with Mistral OCR transformation and parallel image extraction |
| POST | `/api/pdf/process-url` | Process PDF from URL with text extraction and OCR |
| GET | `/api/pdf/text-content/<path:file_path>` | Retrieve text content of a file created by PDF processor |
| GET | `/api/pdf/jobs/<job_id>/download-pages-archive` | Download ZIP archive with PDF pages as images (Mistral OCR jobs only) |
| GET | `/api/pdf/jobs/<job_id>/mistral-ocr-raw` | Download full Mistral OCR raw data (JSON) |
| GET | `/api/pdf/jobs/<job_id>/mistral-ocr-images` | Download ZIP archive with Mistral OCR extracted images |

**See**: [PDF Endpoints](endpoints/pdf.md) for detailed documentation.

### Image OCR

**Namespace**: `/api/imageocr`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/imageocr/process` | Process image file with OCR |
| POST | `/api/imageocr/process-url` | Process image from URL with OCR |

**See**: [ImageOCR Endpoints](endpoints/imageocr.md) for detailed documentation.

### Text Transformation

**Namespace**: `/api/transformer`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/transformer/text` | Translate text between languages (with optional summarization) |
| POST | `/api/transformer/text/file` | Transform text file (TXT, MD) between languages |
| POST | `/api/transformer/template` | Transform text using template |
| POST | `/api/transformer/chat` | Chat completion endpoint for direct LLM chat interactions |
| POST | `/api/transformer/html-table` | Extract tables from HTML |
| POST | `/api/transformer/metadata` | Extract metadata from files (images, videos, PDFs, documents) |

**See**: [Transformer Endpoints](endpoints/transformer.md) for detailed documentation.

### RAG Embeddings

**Namespace**: `/api/rag`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/rag/embed-text` | Embed Markdown text and return chunks with embeddings (no backend storage) |

**See**: [RAG Endpoints](endpoints/rag.md) for detailed documentation.

### Session Processing

**Namespace**: `/api/session`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/session/process` | Process session with URL and associated media |
| POST | `/api/session/process-async` | Process session asynchronously with webhook |
| GET | `/api/session/cached` | Retrieve cached sessions |

**See**: [Session Endpoints](endpoints/session.md) for detailed documentation.

### Event Processing

**Namespace**: `/api/events`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/events/<event_name>/summary` | Generate event summary |

**See**: [Event Endpoints](endpoints/event.md) for detailed documentation.

### Track Processing

**Namespace**: `/api/tracks`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/tracks/<track_name>/summary` | Generate track summary |
| GET | `/api/tracks/available` | List all available tracks |
| POST | `/api/tracks/<track_name>/summarize_all` | Summarize all tracks |

**See**: [Track Endpoints](endpoints/track.md) for detailed documentation.

### Story Generation

**Namespace**: `/api/story`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/story/generate` | Generate story from topic |
| GET | `/api/story/topics` | List all available topics |
| GET | `/api/story/target-groups` | List all available target groups |

**See**: [Story Endpoints](endpoints/story.md) for detailed documentation.

### Job Management (Secretary Jobs)

**Namespace**: `/api/jobs`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/jobs/` | Create new job |
| POST | `/api/jobs/batch` | Create batch of jobs |
| GET | `/api/jobs/<job_id>` | Get job status and results |
| GET | `/api/jobs/<job_id>/stream` | SSE-Stream fuer Echtzeit-Job-Updates (Offline-Clients) |
| GET | `/api/jobs/batch/<batch_id>` | Get batch status |
| GET | `/api/jobs/<job_id>/download-archive` | Download job archive (ZIP) |

**See**: [Job Endpoints](endpoints/jobs.md) for detailed documentation.

### Booklet (Projektheft)

**Namespace**: `/api/booklet`

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/booklet/jobs` | Validate a page list and enqueue a `booklet` job (image preparation, later PDF) |
| GET | `/api/booklet/jobs/<job_id>/assets/<file>` | Download a produced file (`images/<page>.jpg`, `report.json`) |
| GET | `/api/booklet/themes` | Theme colours and page geometry |
| GET | `/api/booklet/schema` | JSON schema of the job parameters |

**See**: [Booklet Endpoints](endpoints/booklet.md) for detailed documentation.

### LLM Configuration

**Namespace**: `/api/llm-config`

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/llm-config` | Get current LLM configuration with providers and use cases |
| GET | `/api/llm-config/providers` | List all available providers |
| GET | `/api/llm-config/models` | Get available models for provider and use case |
| POST | `/api/llm-config/test` | Test connection to a provider |
| GET | `/api/llm-config/presets` | Get preset configurations |
| GET | `/api/llm-config/available-models` | Get overview of all available models per provider and use case |

**Note**: These endpoints are not documented in separate endpoint files yet.

### Common Endpoints

**Namespace**: `/api/common`

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/common/` | API home endpoint |
| POST | `/api/common/notion` | Process Notion blocks |
| GET | `/api/common/samples` | List sample files |
| GET | `/api/common/samples/<filename>` | Download sample file |

**See**: [Common Endpoints](endpoints/common.md) for detailed documentation.

### Root Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/` | API welcome message |
| GET | `/api/samples` | List sample files (alternative to `/api/common/samples`) |
| GET | `/api/samples/<filename>` | Download sample file (alternative to `/api/common/samples/<filename>`) |

## Response Format

All API responses follow a standardized format:

```json
{
  "status": "success" | "error",
  "request": {
    "id": "process-id",
    "timestamp": "2024-01-01T00:00:00Z"
  },
  "process": {
    "duration_ms": 1234,
    "llm_info": {
      "total_tokens": 1000,
      "total_cost": 0.01,
      "requests": [...]
    }
  },
  "data": {
    // Processor-specific data
  },
  "error": {
    "code": "ERROR_CODE",
    "message": "Error message",
    "details": {}
  }
}
```

## Error Handling

Errors are returned with HTTP status codes:

- `400` - Bad Request (validation errors)
- `401` - Unauthorized (authentication required)
- `403` - Forbidden (authentication failed)
- `404` - Not Found (resource not found)
- `500` - Internal Server Error (processing errors)

Error responses include:
- `code`: Error code identifier
- `message`: Human-readable error message
- `details`: Additional error information

## Rate Limiting

Rate limiting is configured via `config.yaml`:
- Default: 60 requests per minute per IP
- Configurable via `rate_limiting.requests_per_minute`

## Caching

Most processors support caching:
- Results are cached in MongoDB
- Cache TTL is configurable per processor
- Use `useCache=false` parameter to bypass cache

## Asynchronous Processing

Some endpoints support asynchronous processing:
- Jobs are created and processed in the background
- Status can be queried via job endpoints
- Webhooks can be configured for completion notifications

## Related Documentation

- [OpenAPI / Swagger](openapi.md) - Interactive API documentation
- [Data Models](../data-models/index.md) - Response data structures
- [Configuration](../configuration.md) - Configuration options

