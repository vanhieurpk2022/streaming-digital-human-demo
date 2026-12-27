# LiveTalking API Documentation

Base URL: `http://<host>:<listenport>`

Except for WebRTC signaling (`/offer`, `/whep`) and file downloads (`/record/{sessionid}`), all endpoints return a unified JSON response format:

```json
{ "code": 0, "msg": "ok", "data": {} }
```

A `code` of `0` indicates success; any non-zero value indicates an error.

---

## 1. WebRTC Offer (JSON)

Exchanges SDP to establish a WebRTC connection, with extra parameters passed in the JSON body.

```
POST /offer
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `sdp` | Yes | string | — | WebRTC Offer SDP |
| `type` | Yes | string | — | Must be `offer` |
| `avatar` | No | string | Startup arg | Target avatar ID (directory name under `data/avatars`) |
| `refaudio` | No | string | — | Reference audio |
| `reftext` | No | string | — | Reference text |
| `custom_config` | No | string | — | Custom action orchestration config JSON string |

> The model (`--model`) is fixed at server startup and cannot be switched per session.

**Response** (200):

```json
{
  "sdp": "v=0\r\n...",
  "type": "answer",
  "sessionid": "session-uuid"
}
```

> If the client wants to receive server-pushed events such as subtitles, create a DataChannel before creating the offer. See [11. DataChannel Event Push (Subtitles)](#11-datachannel-event-push-subtitles).

---

## 2. WebRTC Offer (WHEP)

Conforms to the [WHEP protocol](https://datatracker.ietf.org/doc/draft-ietf-wish-whep/) (WebRTC HTTP Egress Protocol).
The SDP offer is sent as raw `application/sdp` text, and extra parameters are passed via the query string.

```
POST /whep
```

**Content-Type**: `application/sdp`

**Query Parameters**:

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `avatar` | No | string | Startup arg | Target avatar ID (directory name under `data/avatars`) |
| `refaudio` | No | string | — | Reference audio |
| `reftext` | No | string | — | Reference text |
| `custom_config` | No | string | — | Custom action orchestration config JSON string |

**Body**: Raw SDP offer text, for example:

```
v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\n...
```

**Response** (201):

- `Content-Type`: `application/sdp`
- `X-Session-ID`: Generated session ID (UUID)

The response body is the raw SDP answer text:

```
v=0\r\no=- ...\r\n...
```

**Client Example**:

```javascript
const params = new URLSearchParams({
  avatar: 'wav2lip256_avatar1',
  refaudio: 'zh-CN-YunxiaNeural',
});

const res = await fetch('/whep?' + params.toString(), {
  method: 'POST',
  headers: { 'Content-Type': 'application/sdp' },
  body: pc.localDescription.sdp,
});

const answerSdp = await res.text();
const sessionid = res.headers.get('X-Session-ID');
await pc.setRemoteDescription({ type: 'answer', sdp: answerSdp });
```

---

## 3. Text-Driven Speech (Human)

Sends text to drive the digital human to speak, supporting direct echo or LLM chat.

```
POST /human
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `sessionid` | Yes | string | — | Session ID |
| `text` | Yes | string | — | Input text |
| `type` | Yes | string | — | `echo`: speak text directly; `chat`: trigger an LLM response |
| `interrupt` | No | bool | false | Whether to interrupt current playback |
| `tts` | No | object | — | Pass-through TTS options (e.g., `voice`, `emotion`) |

**Response**:

```json
{ "code": 0, "msg": "ok" }
```

---

## 4. Audio-Driven Speech (Human Audio)

Uploads an audio file to drive the digital human.

```
POST /humanaudio
```

**Content-Type**: `multipart/form-data`

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Session ID |
| `file` | Yes | file | Audio file |

**Response**:

```json
{ "code": 0, "msg": "ok" }
```

---

## 5. Interrupt Speech

Immediately clears the audio queue of the current session.

```
POST /interrupt_talk
```

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Session ID |

**Response**:

```json
{ "code": 0, "msg": "ok" }
```

---

## 6. Check Speaking Status

```
POST /is_speaking
```

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Session ID |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": true
}
```

---

## 7. Recording Control

Controls server-side rendering recording.

```
POST /record
```

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Session ID |
| `type` | Yes | string | `start_record`: start recording; `end_record`: stop and finalize |

**Response**:

```json
{ "code": 0, "msg": "ok" }
```

---

## 8. Download Recording

Downloads the recorded MP4 file.

```
GET /record/{sessionid}
```

**Path Parameter**: `sessionid` — Session ID

**Response**: MP4 file stream. Returns 404 if the file does not exist.

---

## 9. Set Custom Action (Audiotype)

```
POST /set_audiotype
```

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Session ID |
| `audiotype` | Yes | int | Predefined action/state index |

**Response**:

```json
{ "code": 0, "msg": "ok" }
```

---

## 10. SSE Event Stream

```
GET /sse?sessionid=<sessionid>
```

**Protocol**: Server-Sent Events (SSE)

Used to receive asynchronous **server -> client** status push events (speech events, state changes, etc.).

**Query Parameters**:

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Session ID |

**Response Format**: `Content-Type: text/event-stream`

Each event is one line of JSON in the format:

```
data: {"status": "start"}

```

**Client Example**:

```javascript
const es = new EventSource(`/sse?sessionid=${sessionid}`);
es.onmessage = (event) => {
    const data = JSON.parse(event.data);
    // data contains speech status/events pushed by the server
};
es.onerror = () => {
    // On connection error or server disconnect, EventSource reconnects automatically
};

// When disconnecting
es.close();
```

> SSE and DataChannel push from the same message queue — you only need to use one of them.

---

## 11. DataChannel Event Push (Subtitles)

Receives real-time **server -> client** events (subtitles, speech status) over a WebRTC DataChannel as an alternative to SSE.

**Setup**: Before creating the offer, the client creates a data channel with the fixed label `chat`:

```javascript
pc = new RTCPeerConnection(config);

dc = pc.createDataChannel('chat');
dc.addEventListener('message', (evt) => {
    const data = JSON.parse(evt.data);   // Subtitle / status event
});
dc.addEventListener('open',  () => console.log('datachannel open'));
dc.addEventListener('close', () => console.log('datachannel close'));

negotiate();   // Then POST /offer as usual
```

When the server receives the `datachannel`, it creates a message queue for that channel and pushes all `avatar_session` events as JSON strings.

**Server -> Client Messages**:

```json
{ "status": "start", "text": "Hello, welcome to LiveTalking" }
{ "status": "end",   "text": "Hello, welcome to LiveTalking" }
```

| Field | Type | Description |
|-------|------|-------------|
| `status` | string | `start`: sentence playback started; `end`: sentence playback finished |
| `text` | string | Spoken text (can be used to display subtitles) |

> Each sentence emits both `start` and `end` messages; use only `start` when displaying subtitles to avoid duplicates.
> Messages may also include a pass-through `tts` field; if speech recognition is connected, user-side text will include `from: "user"`.

**Client -> Server Messages**:

| Message | Description |
|---------|-------------|
| `ping` | Heartbeat; the server replies with `pong` (echoing any payload after `ping`) |

**Lifecycle**: When the data channel closes, the server cancels the push coroutine and removes the queue from the list without leaking resources. Multiple channels do not interfere with each other.

`web/index.html` and `web/index-en.html` already include this logic — once connected, subtitles scroll automatically in the "Subtitles (DataChannel)" area on the page.

---

## 12. Get WebRTC ICE Servers (STUN / TURN)

Returns the list of STUN and optional TURN servers configured on the backend so browser clients can pass them directly into `new RTCPeerConnection({ iceServers })`.

```
GET /api/ice-servers
```

**Environment Variables** (in `.env`):

| Variable | Description |
|----------|-------------|
| `TURN_URLS` | Comma-separated TURN/TURNS URLs (e.g., `turn:global.relay.metered.ca:80,turn:global.relay.metered.ca:443?transport=tcp`) |
| `TURN_USERNAME` | TURN username |
| `TURN_CREDENTIAL` | TURN password / credential |
| `ICE_SERVERS_JSON` | Optional JSON array of `RTCIceServer` objects (overrides `TURN_*`) |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "iceServers": [
      { "urls": ["stun:stun.freeswitch.org:3478"] },
      { "urls": ["stun:stun.l.google.com:19302"] },
      {
        "urls": ["turn:global.relay.metered.ca:80", "turn:global.relay.metered.ca:443?transport=tcp"],
        "username": "your_username",
        "credential": "your_credential"
      }
    ]
  }
}
```

---

## 13. Start On-Demand RTMP Stream

Creates a new digital human session and starts pushing an H.264 + AAC FLV stream over RTMP on demand (instead of auto-pushing at server startup). Any omitted field falls back to `config.yaml` / CLI defaults.

```
POST /api/rtmp/start
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `avatar` | No | string | `config.yaml` (`avatar_id`) | Target avatar ID under `data/avatars` |
| `refaudio` | No | string | `config.yaml` (`REF_FILE`) | Voice name (e.g., VieNeu-TTS preset `Hải Đăng`) or reference audio path |
| `reftext` | No | string | `config.yaml` (`REF_TEXT`) | Reference text (if required by TTS engine) |
| `push_url` | No | string | `config.yaml` (`push_url`) | Target RTMP ingest URL (e.g., `rtmp://127.0.0.1:1935/live/livestream`) |
| `bitrate` | No | int | `1500000` | Video encoding bitrate in bps |
| `tts` | No | string | `config.yaml` (`tts`) | Override TTS plugin (e.g., `vieneutts`, `pipertts`, `edgetts`) |
| `tts_server` | No | string | `config.yaml` (`TTS_SERVER`) | Override TTS server URL |
| `custom_config` | No | string | — | Custom action orchestration config JSON string |
| `sessionid` | No | string | Auto UUID | Optional client-specified session ID |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "sessionid": "session-uuid",
    "transport": "rtmp",
    "push_url": "rtmp://127.0.0.1:1935/live/livestream",
    "avatar_id": "custom_avatar1",
    "ref_file": "Hải Đăng",
    "tts": "vieneutts",
    "status": "running"
  }
}
```

> Use the returned `sessionid` with `POST /human`, `POST /set_audiotype`, `POST /interrupt_talk`, and `POST /api/products/speak` to control the live RTMP avatar.
> To restore legacy auto-start behavior when launching `app.py` with `transport: rtmp`, set `RTMP_AUTOSTART=1`.

---

## 14. Stop RTMP Stream

Stops an active RTMP session, closes the RTMP muxer, and releases all background threads.

```
POST /api/rtmp/stop
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | RTMP session ID returned by `POST /api/rtmp/start` |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "sessionid": "session-uuid",
    "status": "stopped"
  }
}
```

---

## 15. Check RTMP Stream Status

Returns status details for active RTMP session(s).

```
GET /api/rtmp/status
GET /api/rtmp/status?sessionid=<sessionid>
```

**Query Parameters**:

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | No | string | Filter to a single RTMP session ID |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "sessions": [
      {
        "sessionid": "session-uuid",
        "avatar_id": "custom_avatar1",
        "ref_file": "Hải Đăng",
        "push_url": "rtmp://127.0.0.1:1935/live/livestream",
        "speaking": false,
        "connected": true,
        "init_failed": false
      }
    ]
  }
}
```

---

## 16. Product Store CRUD (SQLite `data/admin.db`)

Persistent product catalog stored in SQLite (`products` table in `data/admin.db`, auto-seeded with 5 sample products `001`–`005` on first startup). Any product added or updated here is immediately available to `POST /api/products/speak` and `PlaybackTrack`.

### List Products
```
GET /api/products
GET /api/products?active_only=false
```

### Get Single Product
```
GET /api/products/{code}
```

### Add / Import Product(s)
```
POST /api/products
```
**Content-Type**: `application/json`

Supports **single product** (`{ "name": "...", "brand": "...", "price": 299000, "description": "..." }`), **JSON array** (`[...]`), or **bulk object** (`{ "products": [...], "replace_all": false }`).

| Field | Required | Type | Default | Description |
|-------|----------|------|---------|-------------|
| `code` | No | string | Auto (`006`, `007`…) | Unique product code (upserts if already exists) |
| `name` | Yes | string | — | Product name |
| `brand` | No | string | `""` | Brand / manufacturer |
| `price` | No | int | `0` | Numeric price in VND (e.g. `299000`) |
| `price_display` | No | string | Auto-formatted (`299.000đ`) | Display price text |
| `description` | No | string | `""` | Key features, specs, sizes, colors |
| `base_script` | No | string | Auto-generated | Base pitch script (used for LLM paraphrase & fallback) |
| `action_audiotype` | No | int | `4` | Gesture audiotype while pitching (`4` = `EXPLAIN`) |
| `sort_order` | No | int | Auto increment | Playback order in `PlaybackTrack` |
| `is_active` | No | bool | `true` | Include in active catalog & `PlaybackTrack` |

### Update Product
```
PUT /api/products/{code}
```
Body: partial or full JSON fields to update for `{code}`.

### Delete Product
```
DELETE /api/products/{code}
```

**List Response Example**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "products": [
      {
        "code": "001",
        "name": "Áo Polo Cotton Pique Cao Cấp",
        "brand": "CoolMate",
        "price": 299000,
        "price_display": "299.000đ",
        "description": "...",
        "base_script": "...",
        "action_audiotype": 4,
        "sort_order": 1,
        "is_active": true
      }
    ]
  }
}
```

---

## 17. Paraphrase & Speak Product Script (LLM → Echo)

Lightly paraphrases a product pitch script using the configured LLM at low temperature (`0.3`–`0.5`) while strictly preserving the product code, brand, price, and key description facts (with automatic guardrail fallback to `base_script`), and optionally triggers the `EXPLAIN` action and speaks the result immediately via echo mode.

```
POST /api/products/speak
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `product_code` | Conditional | string | — | Sample product code (e.g., `001`–`005`); required unless `product` object is provided |
| `product` | Conditional | object | — | Custom product object (`code`, `name`, `brand`, `price_display`, `description`, `base_script`) |
| `sessionid` | No | string | `""` | Active WebRTC/RTMP session ID (required when `speak=true`) |
| `temperature` | No | float | `0.4` | LLM sampling temperature (clamped to `[0.3, 0.5]`) |
| `use_llm` | No | bool | `true` | `true`: lightly vary with LLM; `false`: use `base_script` directly |
| `speak` | No | bool | `true` | `true`: speak immediately via echo; `false`: preview generated script only |
| `trigger_action` | No | bool | `true` | Trigger `action_audiotype` (default `4` = `EXPLAIN`) while speaking |
| `interrupt` | No | bool | `true` | Interrupt current speech before speaking the product pitch |
| `tts` | No | object | — | Optional per-request TTS overrides (e.g., `{"voice": "Trúc Ly"}`) |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "product": { "code": "001", "name": "...", "brand": "CoolMate", "price_display": "299.000đ" },
    "script": "Mã sản phẩm 001 là áo Polo Cotton Pique cao cấp của nhãn hàng CoolMate...",
    "used_fallback": false,
    "temperature": 0.4,
    "spoken": true
  }
}
```

---

## 18. Start Playback Track (Auto Product Loop + Priority Queue)

Starts an automated livestream broadcast scheduler for an active session. The avatar cycles through the product playlist (`001`–`005`) using LLM light paraphrasing (`echo`) + `EXPLAIN` gestures, while **never interrupting** an in-progress product pitch when viewer comments arrive (comments wait in the Priority Queue and are answered right after the current item finishes).

```
POST /api/track/start
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `sessionid` | Yes | string | — | Active WebRTC or RTMP session ID |
| `product_codes` | No | string[] | All (`001`–`005`) | Subset/order of product codes to loop |
| `temperature` | No | float | `0.4` | LLM paraphrase temperature (`0.3`–`0.5`) |
| `use_llm` | No | bool | `true` | Lightly vary product scripts with LLM |
| `max_comments_per_cycle` | No | int | `2` | Max consecutive comments answered before pitching the next product (fairness) |
| `comment_ttl` | No | float | `60` | Drop queued comments older than this many seconds |
| `pause_between_items` | No | float | `0.8` | Natural pause (seconds) between consecutive track items |

**Response**: Returns the initial track status object (same shape as `GET /api/track/status`).

---

## 19. Stop Playback Track

Stops the automated Playback Track loop for a session.

```
POST /api/track/stop
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `sessionid` | Yes | string | — | Session ID |
| `interrupt` | No | bool | `false` | `true` to also flush the sentence currently being spoken |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": { "sessionid": "session-uuid", "stopped": true }
}
```

---

## 20. Enqueue Viewer Comment (Priority Queue)

Pushes a live viewer comment into the session's **Priority Queue** without interrupting the current product pitch (use instead of `POST /human` during live product broadcasts). Uses **2-layer semantic deduplication**:
- **Layer 1 (Entity Guard)**: prevents merging comments that mention different product codes (e.g. `001` vs `002`) or different sizes (e.g. `M` vs `XL`).
- **Layer 2 (Ollama Embedding Cosine)**: calls Ollama `/api/embed` (`OLLAMA_EMBED_MODEL`, default `bge-m3`) and merges semantically similar comments with `cosine >= COMMENT_COSINE_THRESHOLD` (default `0.82`); falls back cleanly to exact normalized match if Ollama embedding is unavailable.

```
POST /api/track/comment
```

**Content-Type**: `application/json`

| Parameter | Required | Type | Default | Description |
|-----------|----------|------|---------|-------------|
| `sessionid` | Yes | string | — | Active session ID |
| `text` | Yes | string | — | Viewer comment text |
| `username` | No | string | `""` | Viewer display name |
| `priority` | No | int | Auto | Omit for automatic keyword classification (`1` = `P1_HOT` purchase/price/size/code intent, `2` = `P2_NORMAL`). `0` = `P0_EMERGENCY` (interrupts immediately). |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "item": { "id": "a1b2c3d4e5", "type": "comment", "priority": 1, "priority_label": "P1_HOT", "text": "Mã 001 giá bao nhiêu?", "count": 2, "last_similarity": 0.9124 },
    "merged": true,
    "merge_method": "cosine",
    "similarity": 0.9124,
    "priority_label": "P1_HOT",
    "queue_size": 1,
    "current_item": { "type": "product", "product_code": "001", "text": "[001] Áo Polo Cotton Pique Cao Cấp (299.000đ)" }
  }
}
```

---

## 21. Get Playback Track Status & Queue

Returns what the avatar is currently speaking (`current_item`), the ordered Priority Queue (`queue`), next scheduled product (`next_product_code`), recent history, and counters for live monitoring on the frontend.

```
GET /api/track/status?sessionid=<sessionid>
```

**Query Parameters**:

| Parameter | Required | Type | Description |
|-----------|----------|------|-------------|
| `sessionid` | Yes | string | Active session ID |

**Response**:

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "sessionid": "session-uuid",
    "running": true,
    "current_item": { "type": "product", "priority_label": "P3_PRODUCT", "product_code": "001", "script": "..." },
    "queue": [
      { "id": "a1b2c3d4e5", "type": "comment", "priority": 1, "priority_label": "P1_HOT", "username": "Minh", "text": "Mã 001 còn size L không?", "count": 1 }
    ],
    "queue_size": 1,
    "next_product_code": "002",
    "playlist_codes": ["001", "002", "003", "004", "005"],
    "stats": { "products_spoken": 1, "comments_replied": 0, "comments_enqueued": 1, "comments_merged": 0, "dropped_expired": 0 },
    "history": []
  }
}
```
