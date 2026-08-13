# Android Phone Web UI for xiaoai-phone-bridge

| Field | Value |
|-------|--------|
| **Author** | TBD |
| **Date** | 2026-07-23 |
| **Status** | Draft (rev 3 — re-review lock/Silero fixes) |
| **Workspace** | `<项目根目录>` |
| **Related** | `phone.html`, `phone_server3.py`, `PHONE_INTEGRATION.md`, `core/external_conversation.py`, `core/wakeup_session.py`, `core/services/audio/vad/__init__.py` |

---

## Overview

This design adds an Android phone Web UI that mirrors the existing speaker-side wakeup and continuous-conversation flow for xiaoai-phone-bridge. The phone microphone replaces the speaker mic for keyword spotting (KWS) and speech capture; all prompts, TTS, and agent replies still play on the **XiaoAI speaker**.

The core requirement is a **two-layer keyword architecture**:

1. **Layer 1 (IDLE)** — mic is open only for wake-word detection (`你好小助手`, `小秘书`, …). On wake, play a wake prompt on the speaker and open the conversation recording channel.
2. **Layer 2 (CONV)** — recording channel is open; keyword detection is **switched** to exit/interrupt only (`再见`, `退出`, `停止`). Wake words are **not** re-detected. On exit, close the channel, play goodbye on the speaker, return to Layer 1.

Conversation turns reuse the **turn orchestration** of `ExternalConversationController` (`core/external_conversation.py`) but with a **dedicated phone audio path**: PhoneVAD (not the GlobalStream VAD singleton) → `ASRService` → OpenClaw/OpenAI → TTS on speaker. Phone path **always** uses phone-mic local VAD/ASR and **never** selects `openclaw.input_mode` / `xiaoai_asr`.

Prototypes (`phone.html` + `phone_server3.py`) already prove HTTPS + WSS mic capture and server-side Sherpa KWS, but are incomplete: not integrated with `MainApp`, always-on full KWS during CONV, and no full VAD/ASR/backend/TTS loop.

---

## Background & Motivation

### Current speaker-side flow

```mermaid
sequenceDiagram
    participant Mic as Speaker mic (arecord)
    participant GS as GlobalStream
    participant KWS as KWS (sherpa thread)
    participant WSM as WakeupSessionManager
    participant BW as before_wakeup (config.py)
    participant ECC as ExternalConversationController<br/>(OpenClaw or OpenAI)
    participant Spk as SpeakerManager / TTS

    Mic->>GS: PCM 16k mono
    GS->>KWS: frames (VAD-gated)
    KWS->>WSM: wakeup(text, "kws")
    Note over WSM: kws.pause() around before_wakeup
    WSM->>BW: route by wake word
    BW-->>WSM: "openclaw" / "openai" / "xiaozhi"
    Note over KWS: remains paused during conversation
    alt openclaw
        WSM->>ECC: OpenClawConversationController.start()
    else openai
        WSM->>ECC: OpenAIConversationController.start()
    else xiaozhi
        WSM->>WSM: on_wakeup() XiaoZhi session
    end
    loop each turn (local_asr)
        ECC->>ECC: get_vad() singleton + EventManager hooks
        ECC->>ECC: ASR → exit_keywords?
        ECC->>ECC: backend.send
        ECC->>Spk: stop_recording → TTS → notify → start_recording
    end
    ECC->>BW: after_wakeup(source=backend, session_key=...)
    Note over KWS: kws.resume() in WSM finally
```

Nuances implementers must preserve:

1. `WakeupSessionManager.wakeup` wraps `before_wakeup` with `kws.pause()` / `kws.resume()` (lines 139–148 of `wakeup_session.py`). The temporary **resume before conversation start** creates a double-fire window — fixed by **handoff-only** lock + explicit pause for continuous owners (D12). Existing code resets sessions only when `should_wakeup is not None` — preserve for xiaoai one-shots.
2. OpenClaw and OpenAI controllers are symmetric (`_openclaw_controller` / `_openai_controller`).
3. Speaker VAD (`core/services/audio/vad/__init__.py`) is a **GlobalStream-bound singleton**; ECC monkey-patches `EventManager.on_speech` / `on_silence` and frame handlers — **phone must not use this path**. Process-wide `Silero` in `silero.py` is **stateful** — phone must use a private `OnnxWrapper`.
4. `after_wakeup` receives backend source (`openclaw` / `openai` / `xiaozhi`), not the wake input source.

Key existing pieces:

| Component | Path | Role |
|-----------|------|------|
| KWS | `core/services/audio/kws/__init__.py` + `sherpa.py` | KeywordSpotter on `GlobalStream` (daemon thread); dispatches `EventManager.wakeup` |
| Keywords file | `core/models/keywords.txt` (from `wakeup.keywords` via `keywords.py`) | Tokenized wake words |
| Routing | `config.py` `before_wakeup` / `after_wakeup` | 小助手→OpenClaw, 小秘书→nekomomo session + sounds, 小精灵→openai, 小智→xiaozhi |
| Conversation | `core/external_conversation.py` → OpenClaw/OpenAI controllers | VAD/ASR loop, exit_keywords, echo protection via `stop_recording` |
| Playback | `core/services/speaker.py` | `play(text/url/buffer/server_file)`; `stop_device_audio()` stops playback only |
| HTTP API | `core/services/api_server.py` | `/api/play/*`, `/api/status` → `{success, data: {status}}`, `/api/interrupt`, `/api/tts/doubao` |
| Device state | `core/app.py` `MainApp` | Single source of truth for lifecycle |

### Pain points with the prototype

| Issue | Evidence | Impact |
|-------|----------|--------|
| Sidecar process | `phone_server3.py` standalone on 8766/8767 | No access to `OpenClawManager`, `MainApp.loop`, session_key, TTS agent routing |
| Always-on KWS | Client always sends `kws_audio`; server always feeds same spotter | Wake words can re-fire mid-conversation; two-layer rule not server-enforced |
| No conversation loop | `audio_done` only writes `/tmp/phone_recording.wav` | No VAD/ASR/OpenClaw/TTS |
| Base64 JSON audio | Every 2048 samples base64-encoded | ~33% bandwidth overhead; GC pressure on Android Chrome |
| Client-only state | IDLE/WAIT_SPEAKER/CONV only in `phone.html` | Server cannot reject invalid transitions or coordinate with speaker sessions |
| No mutual exclusion | Independent of `WakeupSessionManager` | Phone + speaker can both start OpenClaw sessions |
| Assumed 16 kHz | `AudioContext({sampleRate:16000})` without resample | Android Chrome often delivers 48 kHz; KWS/VAD/ASR all assume 16 kHz |

### Why a phone input path

- User may be away from the speaker but still want hands-free agent access.
- Phone mic quality is often better than far-field speaker mic for short-form commands.
- Same agent routing and speaker playback UX as local KWS, without re-implementing OpenClaw auth/TTS.

---

## Goals & Non-Goals

### Goals

1. **Android Chrome Web UI** that, over HTTPS, captures mic audio and streams it to the bridge (correct **16 kHz mono s16le** after client-side resample).
2. **Two-layer keyword mode enforced server-side**:
   - Layer 1: wake keywords only → wake sound on speaker → enter Layer 2.
   - Layer 2: exit keywords only + speech pipeline; no wake re-detection.
3. **Full conversation pipeline** on phone audio: **PhoneVAD** → ASR → backend → TTS on speaker. Always phone-mic local VAD/ASR (**independent of** `openclaw.input_mode` / `openai.input_mode`). Turn orchestration parity with ECC local_asr path, not shared VAD singleton.
4. **Multi-agent routing** via existing `before_wakeup` for **小助手 / 小秘书 / 小精灵** (OpenClaw + OpenAI). 小智 returns spoken fallback in v1 (see Non-Goals).
5. **Integrate with MainApp** behind a feature flag; reuse OpenClaw/OpenAI/Speaker/config hooks.
6. **Coexist with speaker KWS** without breaking speaker-side path; single-flight mutual exclusion when a conversation is active.
7. **Interrupt during TTS (v1)**: UI button only (`interrupt` / `bye`). Hard mute phone uplink during TTS; voice barge-in is post-v1.

### Non-Goals

- Native Android app / APK (Web UI only for v1).
- Client-side WASM KWS as the primary path (optional future optimization).
- Replacing speaker KWS or XiaoAI native interrupt (“小爱同学”).
- Multi-phone concurrent conversations (v1: single active phone session).
- Changing OpenClaw protocol or device identity.
- Playing prompts/TTS on the phone speaker (all audio UX stays on the XiaoAI speaker).
- Perfect acoustic echo cancellation between speaker and phone mic.
- **Voice barge-in / exit-KWS during TTS in v1** (hard mute + UI interrupt only).
- **XiaoZhi continuous conversation over phone mic in v1** — if `before_wakeup` returns `"xiaozhi"`, play a short spoken fallback (“请用音箱唤醒小智”) and remain IDLE; full XiaoZhi phone path is a later PR.

---

## Key Decisions

| # | Decision | Rationale |
|---|----------|-----------|
| D1 | **Server-side KWS** (Sherpa ONNX on bridge), not client WASM | Reuses `core/models/*`, same thresholds as speaker path, single source of truth for two-layer keyword sets |
| D2 | **One loaded KeywordSpotter model preferred; two streams or mode-swap** | Dual full instances ≈ **230 MB+ RSS** (encoder 101 MB + decoder 14 MB + joiner 3.1 MB × 2). Prefer: one spotter + two streams if API allows; else one spotter + recreate stream and swap `keywords_file` on layer change. Dual full instances only if measured necessary — severity **High** on small hosts |
| D3 | **Integrate into MainApp** as `PhoneGateway` + phone conversation path, not a permanent sidecar | Direct access to managers, hooks, `MainApp.loop`; feature-flagged |
| D4 | **WebSocket binary PCM** (16 kHz mono s16le) + JSON control frames | Lower bandwidth/CPU than prototype base64 JSON |
| D5 | **Phone audio never enters GlobalStream** | Separate ring buffer + PhoneVAD + PhoneKWS; no contamination of speaker KWS/VAD |
| D6 | **Mutual exclusion** via handoff-scoped single-flight lock + conditional `reset_all_sessions()` | Serialize concurrent speaker/phone wakes; new wake wins after cancel completes **without** holding the lock across the conversation |
| D7 | **Hard mute phone uplink during speaker TTS/notify** | Prevents TTS echo into phone mic (same class of bug as speaker echo in AGENTS.md) |
| D8 | **`before_wakeup` gets `source="phone_kws"`; `after_wakeup` gets backend source** | Wake routing can branch on input source; exit sounds use `openclaw`/`openai` + `session_key` (nekomomo vs lobster) |
| D9 | **Feature flags: `PHONE_ENABLE` + single-port TLS** | Default off; HTTPS required for `getUserMedia` |
| D10 | **v1 single phone session** | Simplifies state machine and TTS token ownership |
| D11 | **Phone always forces local phone VAD+ASR** | Never read `openclaw.input_mode` / `openai.input_mode`; never use XiaoAI native ASR for phone turns |
| D12 | **Handoff-only `asyncio.Lock` + `session_owner`** | Lock covers: optional KWS pause → `before_wakeup` → **if continuous target** then reset + set owner + `create_task` + **explicit `kws.pause()` for phone**. Conversation `await` is **outside** the lock (or fire-and-forget). Never reset when `before_wakeup` returns `None` (preserves xiaoai one-shots) |
| D13 | **CPU-bound PhoneKWS / PhoneVAD / ASR off MainApp loop** | Dedicated audio worker thread (or executor); control coroutines only on `MainApp.loop` |
| D14 | **v1 interrupt = UI only during TTS** | No `kws_during_tts`; voice barge-in deferred until AEC measured |
| D15 | **Single HTTPS port with WebSocket upgrade (`/ws`)** | Default config; dual-port prototype is deprecated interim only |
| D16 | **Dedicated `PhoneVAD`** — not `get_vad()`; **private Silero `OnnxWrapper`** | Accepts PCM from phone ring buffer; 512-sample frames; own speech/silence futures; no EventManager hooks; **never** call process-wide `Silero.vad` (stateful `_state`/`_context`) |
| D17 | **Prefer factoring ECC audio source over greenfield drift** | Subclass or extract shared turn runner; phone overrides speech wait / record mute only |
| D18 | **v1 exit-KWS file = exit keywords only** | Do **not** merge `interrupt_keywords` into `exit_keywords.txt` in v1; “打断/停下” are UI labels only so voice during listen does not full-exit |

---

## Proposed Design

### High-level architecture

```mermaid
flowchart TB
    subgraph Phone["Android Chrome"]
        UI[phone UI static assets]
        Mic[getUserMedia → resample 16k mono]
        SM[Client state machine]
        Mic --> SM
        SM -->|WSS binary PCM + JSON| PG
    end

    subgraph Bridge["MainApp process"]
        PG[PhoneGateway<br/>HTTPS + WSS /ws]
        Worker[PhoneAudioWorker thread]
        PKWS[PhoneKWS]
        PVAD[PhoneVAD]
        PCC[Phone conversation<br/>ECC subclass or shared runner]
        WSM[WakeupSessionManager<br/>single-flight lock]
        BW[before_wakeup / after_wakeup]
        SpkECC[Speaker OpenClaw/OpenAI ECC]
        Spk[SpeakerManager]
        ASR[ASRService in executor]
        OC[OpenClawManager / OpenAIManager]

        PG --> Worker
        Worker --> PKWS
        Worker --> PVAD
        PKWS -->|wake hit Layer1| WSM
        WSM --> BW
        BW -->|openclaw/openai| PCC
        PCC --> PVAD
        PCC --> ASR
        PCC --> OC
        PCC --> Spk
        PKWS -->|exit hit Layer2| PCC
        SpkECC -.->|mutual exclusion| WSM
    end

    subgraph Device["XiaoAI Speaker"]
        Play[PCM / TTS / miplayer]
    end

    Spk --> Play
```

### Module layout (new / changed)

```
core/
  phone/
    __init__.py
    gateway.py          # HTTPS static + WSS /ws, session registry
    session.py          # PhoneSession: layer, ring buffer, WS handle, force_idle
    kws.py              # PhoneKWS (mode wake|exit, VAD-gated feed)
    vad.py              # PhoneVAD (512-sample Silero pump, no GlobalStream)
    conversation.py     # Phone conversation controller (ECC subclass preferred)
    audio_worker.py     # Thread: demux PCM → KWS + VAD buffer
    protocol.py         # Message types, constants
  assets/phone/
    index.html
    worklet-processor.js  # optional; resampling may live in main script first
    styles.css
config.py               # phone section; before_wakeup handles phone_kws
main.py / core/app.py   # PHONE_ENABLE bootstrap; ASR warmup; audio-input guards
core/wakeup_session.py  # single-flight lock, phone owner, stop APIs
core/services/api_server.py  # data.phone on /api/status
core/services/audio/kws/keywords.py  # keywords.txt + exit_keywords.txt; PHONE_ENABLE
```

Prototype files (`phone.html`, `phone_server*.py`) remain reference until PR6 retirement.

### Two-layer state machine

```mermaid
stateDiagram-v2
    [*] --> IDLE: phone WS connected

    IDLE --> WAIT_SPEAKER: wake KWS hit → schedule wakeup
    note right of IDLE
      Layer 1
      feed wake KWS only (VAD-gated)
      no ASR / no conversation buffer
      inactive exit spotter not fed
    end note

    WAIT_SPEAKER --> CONV: before_wakeup routes openclaw/openai
    WAIT_SPEAKER --> IDLE: routing None / xiaozhi fallback / error

    CONV --> THINKING: utterance finalized → backend
    THINKING --> TTS_PLAYING: reply ready
    TTS_PLAYING --> CONV: TTS + notify done, uplink unmuted
    CONV --> EXITING: exit KWS or ASR exit_keywords or UI bye
    TTS_PLAYING --> EXITING: UI bye
    TTS_PLAYING --> CONV: UI interrupt → re-listen

    EXITING --> IDLE: after_wakeup(backend source) + force_idle

    note right of CONV
      Layer 2
      feed exit KWS only (VAD-gated)
      PhoneVAD + ASR on speech buffer
      hard mute uplink in TTS_PLAYING
    end note
```

#### Layer 1 — IDLE (keyword only)

| Item | Behavior |
|------|----------|
| Uplink | Continuous PCM for wake KWS only |
| Spotter | Wake keyword set only |
| On hit | Log at INFO with `layer=wake`; schedule `EventManager.wakeup(text, source="phone_kws")` **without blocking** the WS read loop (fire-and-forget task, same pattern as speaker KWS `run_coroutine_threadsafe`) |
| Side effects | Handoff lock → `before_wakeup` → **if continuous target** then `reset_all_sessions()` + `kws.pause()` + `create_task(phone conv)` (lock released before multi-turn await) |
| Does not | Buffer for ASR; run full conversation; reset sessions when routing returns `None` |

#### Layer 2 — CONV (recording channel open)

| Item | Behavior |
|------|----------|
| Uplink | PCM for exit-KWS **and** PhoneVAD/ASR (except TTS hard mute) |
| Spotter | Exit keyword set only |
| On exit hit | Log `layer=exit`; stop conversation, stop TTS if any, `after_wakeup(backend_source, session_key)`, return Layer 1 |
| On speech | PhoneVAD segment → `ASRService.asr` (executor) → exit_keywords text check → backend → TTS |
| Does not | Feed wake keywords; call `before_wakeup` for mid-session speech |

**Server is authoritative.** Binary frames always go only to the **active** mode’s KWS (+ VAD when CONV and unmuted). During `EXITING` / `WAIT_SPEAKER` / `TTS_PLAYING`, server ignores PCM for KWS/VAD as specified below (still may accept WS control messages).

Client state is a UX mirror; server rejects out-of-order control messages (e.g. `bye` while IDLE → `error` / no-op).

### PhoneVAD design

**Do not call `get_vad()` or patch `EventManager.on_speech` / `on_silence` for phone turns.**

Speaker `_VAD` (`core/services/audio/vad/__init__.py`):

- Opens `MyAudio` on GlobalStream (speaker mic).
- Detection thread + `speech_frames` / silence counts.
- ECC hooks those callbacks.
- Uses process-wide `Silero = _Silero()` in `silero.py` whose `OnnxWrapper` keeps mutable `_state` / `_context`.

Phone requires a **frame-pumpable** component with **isolated Silero state**:

#### Silero isolation (mandatory)

`Silero.vad()` is **not thread-safe and not multi-consumer safe**. Concurrent speaker VAD thread + PhoneAudioWorker would corrupt temporal state. Feeding the same frame twice through one wrapper for “KWS gate” then “PhoneVAD” double-advances state.

**Required v1 approach (preferred):**

1. Phone worker owns a private `PhoneSilero` = new `OnnxWrapper(silero_vad.onnx)` (or construct a private `_Silero()` instance — **never** import and call the module-level `Silero` singleton from phone code).
2. For each 512-sample frame, compute **one** speech probability.
3. **Fan-out** that probability to:
   - PhoneKWS VAD gate (boolean / threshold), and
   - PhoneVAD speech/silence state machine.
4. Speaker path continues using its existing instance; do not share wrappers across threads.

**Acceptable alternative:** two private wrappers on the phone worker (gate vs VAD) + never touch global `Silero` — wastes a small amount of ONNX state memory; still correct.

PR1 must include a concurrency note/test: speaker VAD feed + phone feed concurrent without cross-talk (separate wrappers).

```python
# core/phone/vad.py (conceptual)

class PhoneSilero:
    """Private OnnxWrapper — never the process-wide Silero singleton."""
    def __init__(self):
        self.model = OnnxWrapper(path=get_model_file_path("silero_vad.onnx"))

    def prob(self, frames_512_s16le: bytes, sample_rate: int = 16000) -> float:
        ...

class PhoneVAD:
    """Silero VAD over phone ring-buffer PCM. No GlobalStream / EventManager."""

    FRAME_SAMPLES = 512  # silero.py requirement @ 16 kHz
    FRAME_BYTES = FRAME_SAMPLES * 2

    def __init__(self, silero: PhoneSilero):
        self._silero = silero  # shared with PhoneKWS gate on same worker only
        self._remainder = bytearray()
        self.threshold = config vad.threshold
        self.min_speech_ms = config vad.min_speech_duration
        self.min_silence_ms = config vad.min_silence_duration
        self._reset_state()

    def reset(self) -> None:
        """Mandatory on mute, layer change, force_idle."""
        self._remainder.clear()
        self._reset_state()
        self._silero.model.reset_states()

    def feed_frame_prob(self, prob: float, frame: bytes) -> None:
        """Consume one pre-scored frame (fan-out from worker)."""
        ...

    async def wait_speech(self, timeout: float) -> bytes | None:
        """Accumulate until speech start + silence end; return utterance PCM or None."""
        ...

    async def wait_silence(self, timeout: float) -> bool:
        """Post-TTS residual check (optional; phone hard-mute reduces need)."""
        ...
```

| Requirement | Spec |
|-------------|------|
| Input | Phone session ring buffer only |
| Framing | Re-frame arbitrary WS chunks to **512 samples @ 16 kHz** before Silero |
| Config | Read `config.vad` thresholds / min speech / min silence — same knobs as speaker |
| Isolation | Own speech/silence counters; **no** `EventManager` hooks; **private OnnxWrapper** (D16) |
| Fan-out | One speech-prob per frame → KWS gate + PhoneVAD (same worker thread) |
| Ownership | Futures owned by phone conversation controller; cancel on `stop()` / `force_idle` |
| Reset | On hard mute start, unmute start, layer change, session teardown |

Optional refactor: extract pure “frame state machine” from `_VAD` into a shared helper used by speaker thread and PhoneVAD — **not required for v1** if PhoneVAD is a focused copy of the counting logic.

### PhoneKWS design (Issues 4, 11)

#### Memory strategy (measure, then choose)

In-repo model sizes (verified):

| File | Size |
|------|------|
| `core/models/encoder.onnx` | **101 MB** |
| `core/models/decoder.onnx` | **14 MB** |
| `core/models/joiner.onnx` | **3.1 MB** |
| **One KeywordSpotter load** | **~118 MB weights** (+ runtime RSS overhead) |
| **Naïve dual instances** | **~230 MB+ weights alone** |

**Order of preference:**

1. **One `KeywordSpotter` + two streams** (wake stream / exit stream) if sherpa-onnx allows two streams per spotter with different keyword files — **unlikely** if keywords are baked into the spotter at construct time; verify in PR1 spike.
2. **One spotter, mode-swap on layer change**: destroy stream, rebuild KeywordSpotter with the other `keywords_file` (or recreate stream after re-init). Accept **mode-switch latency** (target &lt; 100 ms if model stays warm; if full re-load, document as High cost and keep both files memory-mapped if possible).
3. **Two full KeywordSpotter instances** — only if (1)(2) fail or mode-swap is too slow. Treat RSS impact as **High** severity on ≤2 GB hosts; document measured RSS in PR1 notes.

PR1 must record: RSS before/after one load, after two loads, and mode-swap latency on the target bridge host.

#### VAD-gated feed (match speaker KWS)

Speaker KWS only calls `SherpaOnnx.kws(frames)` when Silero says speech (`kws/__init__.py`). PhoneKWS **must** do the same:

- Use the **same phone-worker `PhoneSilero` speech-prob** as PhoneVAD (fan-out), not a second pass through the wrapper and not the global `Silero` singleton.
- Gate `accept_waveform` on `prob >= threshold`.
- Reduces false positives on short exit keywords (`停止`, `再见`).
- Separate exit-list score/threshold overrides allowed via `phone.exit_keywords_score` / `phone.exit_keywords_threshold` if needed.

#### Mode switch (mandatory)

```python
def set_mode(self, mode: str) -> None:
    self.mode = mode  # "wake" | "exit"
    # Always create_stream() / reset; never leave partial tokens across layers
    self._rebind_active_spotter_and_stream()
```

#### Keyword files and non-overlap validation

- **Wake file**: `core/models/keywords.txt` from `wakeup.keywords` (existing).
- **Exit file**: `core/models/exit_keywords.txt` from de-duped union of:
  - `openclaw.exit_keywords`
  - `openai.exit_keywords`
  - **v1: do NOT include `phone.interrupt_keywords`** (D18). Words like `打断` / `停下` are **UI button labels only**; if spoken during Layer2 listen they must **not** full-exit the session via exit-KWS.
  - Post-v1 voice barge-in may add a separate interrupt allowlist / mode, not conflated with exit.

**Generation-time validation** (`keywords.py`):

- De-dupe exit list.
- If `wake ∩ exit` non-empty → **warn and drop from exit** (or fail hard in CI tests); never put wake phrases in exit file.
- `should_generate_keywords()` returns true if **any** of `XIAOZHI_ENABLE`, `OPENCLAW_ENABLE`, `OPENAI_ENABLE`, **`PHONE_ENABLE`** is set.
- PR1 tests: PHONE-only generation; exit tokenization; intersection empty; interrupt keywords **absent** from exit file.

### Audio transport

#### WebSocket framing

| Frame | Direction | Format | Purpose |
|-------|-----------|--------|---------|
| Binary | Client → Server | raw PCM s16le, mono, **16 kHz**, 20–40 ms chunks | Continuous uplink |
| Text JSON | Client → Server | control | `hello`, `bye`, `interrupt`, `ping` |
| Text JSON | Server → Client | events | `hello_ack`, `state`, `kws_detect`, `asr_final`, `tts_start`/`tts_end`, `error`, `pong` |

One binary uplink; server demuxes by session layer + mute flag.

#### v1 mute / interrupt protocol (Issue 5 — Option A closed)

| Phase | Client uplink | Server KWS | Server VAD/ASR | Interrupt path |
|-------|---------------|------------|----------------|----------------|
| IDLE | PCM on | wake only | off | — |
| CONV listening | PCM on | exit only | on | exit KWS / ASR / UI bye |
| TTS_PLAYING | **Hard mute: stop PCM** (or silence not processed) | **off** | **off** | **UI only**: `interrupt` → re-listen; `bye` → exit |
| EXITING | ignored | off | off | — |

No `kws_during_tts` in v1 config. Voice barge-in is a future flag after AEC measurement.

#### Client capture (Android) — resampling in PR2 (Issue 6)

- `getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } })`.
- **Mandatory in PR2:** resample device rate (often **48 kHz**) → **16 kHz** before send. Do **not** rely on `AudioContext({ sampleRate: 16000 })` alone (Chrome frequently ignores it).
- Acceptable PR2 approach: ScriptProcessor/AudioWorklet with linear or simple polyphase downsample; AudioWorklet preferred if low-cost, but **resampler correctness &gt; Worklet migration**.
- `hello` reports `{"type":"hello","client":"android-web","version":1,"capture_rate":48000,"stream_rate":16000}`.
- Server assumes stream is 16 kHz; optional reject if `stream_rate != 16000`.
- On `tts_start`: stop sending PCM until `tts_end`.
- HTTPS mandatory; self-signed requires one-time Android trust.
- AudioContext suspend: show “点按开启麦克风” user gesture.

### PhoneGateway integration

```python
# Boot sequence in MainApp.run (conceptual)

if phone_enabled:
    from core.phone.gateway import PhoneGateway
    self.phone_gateway = PhoneGateway.from_config()
    # ASR warmup even if AUDIO_INPUT_ENABLE=0
    asyncio.run_coroutine_threadsafe(self.phone_gateway.start(), self.loop)
```

Responsibilities:

1. Serve static UI over **single** HTTPS port; WSS at path `/ws`.
2. Accept **one** session (`max_sessions=1`); second connection → close with `{"type":"error","code":"busy"}` (or close previous — **v1: reject second**, keep first).
3. Own `PhoneSession` lifecycle; on WS close → `force_idle(reason="disconnect")`.
4. Hand PCM to **PhoneAudioWorker** thread (not MainApp loop).
5. Schedule wake/conversation control on `MainApp.loop` only.

**TLS:** self-signed out of the box via `phone.tls_cert` / `phone.tls_key`; reverse proxy / mkcert optional.

#### MainApp bootstrap matrix (Issue 3)

| PHONE_ENABLE | AUDIO_INPUT_ENABLE | OPENCLAW/OPENAI input_mode | Expected startup |
|--------------|--------------------|----------------------------|------------------|
| 0 | 0 | local_asr | **Fail** (existing guard) |
| 0 | 0 | xiaoai_asr | OK (speaker ECC uses native ASR) |
| 0 | 1 | any | OK; speaker VAD/KWS start; ASR warmup if local_asr |
| 1 | 0 | local_asr or xiaoai_asr | **OK**: speaker VAD/KWS **not** started; phone loads models; **ASR warmup for phone** |
| 1 | 1 | any | OK: both paths; mutual exclusion at session time |

Changes in `core/app.py`:

```text
# Pseudo
need_speaker_audio = audio_input_enabled and (xiaozhi or openclaw or openai)
need_phone = phone_enabled
need_asr = need_phone or (audio_input_enabled and any local_asr backend)

if not audio_input_enabled and not need_phone:
    # existing raise if local_asr backends need speaker mic
    ...
if need_phone and not audio_input_enabled:
    # skip raise even if openclaw.input_mode == local_asr
    # (phone supplies its own audio; speaker ECC won't use local_asr without mic)
if need_speaker_audio:
    VAD.start(); KWS.start()
if need_asr:
    thread ASRService.ensure_loaded()
if need_phone:
    PhoneGateway.start()  # loads PhoneKWS models on worker
```

Note: if `PHONE_ENABLE=1`, `AUDIO_INPUT_ENABLE=0`, and user later starts a **speaker** OpenClaw session via XiaoAI command with `input_mode=local_asr`, that path remains broken by design until audio input is enabled — document this. Phone conversation is unaffected (D11).

### Threading model (Issue 8 / D13)

```mermaid
flowchart LR
    WS[aiohttp WSS on MainApp.loop] -->|enqueue PCM| Q[thread-safe queue]
    Q --> W[PhoneAudioWorker thread]
    W --> KWS[PhoneKWS feed]
    W --> VAD[PhoneVAD feed]
    KWS -->|wake/exit event| Loop[call_soon_threadsafe → MainApp.loop]
    VAD -->|speech ready| Loop
    Loop --> PCC[conversation coroutines]
    PCC -->|ASRService.asr| Exec[asyncio.to_thread / executor]
    PCC --> OC[OpenClaw await]
    PCC --> Spk[Speaker TTS await]
```

- **Never** run Sherpa decode or ONNX ASR on `MainApp.loop`.
- WS handlers only enqueue bytes / handle JSON control.
- Worker uses **one** private `PhoneSilero` per frame; fan-out to KWS gate + PhoneVAD (never global `Silero`).

### Phone conversation controller (D11, D17)

**Preferred structure:** subclass `ExternalConversationController` (or extract `ConversationTurnRunner`) with overrides:

| Method / concern | Speaker ECC | Phone override |
|------------------|-------------|----------------|
| Input mode | reads `openclaw.input_mode` | **Force local phone path**; `uses_xiaoai_asr()` always False; **do not call** `_run_one_turn_with_xiaoai_asr` |
| `_wait_for_speech` | `get_vad()` + EventManager hooks | `PhoneVAD.wait_speech()` on session buffer |
| `_stop_recording` / `_start_recording` | `open_xiaoai_server.stop/start_recording` | Client mute signaling (`tts_start`/`tts_end`) + optional speaker arecord stop for speaker-KWS quiet; PhoneVAD.reset on mute |
| Exit KWS | ASR text only | ASR text **and** PhoneKWS exit mode |
| TTS token | `playback_token` on controller | Same — only PCC calls `stop_tts_playback(token)` |
| `after_wakeup` | `source=self.WAKEUP_SOURCE` (`openclaw`/`openai`) | **Unchanged** — never pass `phone_kws` |
| rule_prompt / send sound / timeouts | config via CONFIG_PREFIX | Reuse |

If a separate class is chosen instead of subclassing, the methods above **must** stay behavior-compatible (same exit keyword semantics, same rule_prompt append, same token ownership, same after_wakeup args).

**Forced local ASR (explicit):**

```python
class PhoneOpenClawConversationController(OpenClawConversationController):
    def uses_xiaoai_asr(self) -> bool:
        return False  # ignore config openclaw.input_mode

    async def _run_one_turn_with_local_asr(self) -> str:
        # uses PhoneVAD + session PCM, not get_vad()
        ...
```

Unit/integration test: with `openclaw.input_mode="xiaoai_asr"` in config, phone turn still calls `ASRService.asr` and never `speaker.wake_up` for ASR.

### Interrupt during TTS (v1)

```mermaid
sequenceDiagram
    participant U as User phone
    participant PCC as Phone conversation
    participant Spk as Speaker / Rust TTS
    participant G as PhoneGateway

    PCC->>G: state=speaking, tts_start
    G-->>U: tts_start (client hard-mutes uplink)
    PCC->>Spk: begin_playback_session + TTS
    alt UI 打断
        U->>G: {"type":"interrupt"}
        G->>PCC: interrupt
        PCC->>Spk: stop_tts_playback(token) + stop_device_audio
        PCC->>G: tts_end, state=listening
        Note over PCC: stay Layer 2, re-listen
    else UI 再见
        U->>G: {"type":"bye"}
        G->>PCC: exit
        PCC->>Spk: stop TTS + after_wakeup(openclaw/openai, session_key)
        PCC->>G: force_idle
    end
```

### Wakeup routing (Issue 9)

Phone wake hits:

```python
# Fire-and-forget from gateway / worker event
asyncio.create_task(EventManager.wakeup(text, source="phone_kws"))
# Must not await full conversation on the WS task
```

Update `before_wakeup` contract:

```text
source:
  'kws'       — speaker local keyword
  'phone_kws' — phone Web UI keyword   ← wake path only
  'xiaoai'    — XiaoAI ASR command

after_wakeup source (unchanged):
  'openclaw' | 'openai' | 'xiaozhi'   ← backend id, never phone_kws
```

`config.py` change:

```python
if source in ("kws", "phone_kws"):
    if "小助手" in text:
        ...
        return "openclaw"
    if "小秘书" in text:
        app.set_openclaw_session_key("agent:nekomomo:...")
        ...
        return "openclaw"
    if "小精灵" in text:
        return "openai"
    if "小智" in text:
        # v1 phone: spoken fallback handled in WSM when source==phone_kws
        # speaker kws may still return "xiaozhi"
        if source == "phone_kws":
            await speaker.play(text="请用音箱唤醒小智")
            return None
        await speaker.play(text="小智来了")
        return "xiaozhi"
    return None
```

`after_wakeup` for phone exit: controller calls with `source="openclaw"` (or openai) and current `session_key` so nekomomo/lobster exit wavs work — **identical to speaker ECC**.

### Single-flight wakeup lock (D12) — handoff only

**Critical:** the lock must **not** be held across the multi-turn conversation await. Holding it for the whole session would queue a second `wakeup()` until the first ends, contradicting “new wake always wins,” and would block `on_interrupt`-driven cleanup that needs to stop TTS promptly.

Also critical: **`reset_all_sessions()` runs only when taking continuous ownership** (`before_wakeup` returns a non-`None` target). Always-reset-first would kill an active continuous session when a xiaoai **one-shot** (“让小助手…”, “让小秘书…”) returns `None` after handling send/TTS itself — a speaker-path regression. Today’s WSM already resets only when `should_wakeup is not None`; preserve that.

```python
# WakeupSessionManager (conceptual) — CORRECT handoff scope

class WakeupSessionManager:
    def __init__(self):
        self._wakeup_lock = asyncio.Lock()  # bound to MainApp.loop
        self._session_owner: Literal["none", "speaker", "phone"] = "none"
        self._phone_controller = None
        self._phone_task: asyncio.Task | None = None
        self._openclaw_controller = None
        self._openclaw_task: asyncio.Task | None = None
        # ... openai similarly

    async def wakeup(self, text, source):
        # --- Phase A: handoff under lock (short) ---
        async with self._wakeup_lock:
            kws = get_kws()
            # Optional: pause KWS only for the duration of before_wakeup to reduce
            # double-fire noise; do NOT reset continuous sessions yet.
            if kws:
                kws.pause()

            should = await before_wakeup(get_speaker(), text, source, get_app())

            if should is None:
                # One-shot paths (e.g. xiaoai "让小助手…") already handled inside hook.
                # Do NOT reset_all_sessions — active continuous sessions keep running.
                # Resume speaker KWS only if we do not currently own a continuous session.
                if kws and self._session_owner == "none":
                    kws.resume()
                return

            # Continuous takeover: cancel previous owner, then claim ownership
            await self.reset_all_sessions()  # stops phone/speaker controllers + TTS tokens

            if source == "phone_kws":
                self._session_owner = "phone"
                # Explicit pause for entire phone session (AUDIO_INPUT may be off:
                # pause/resume are flag no-ops if KWS never started — still safe)
                if kws:
                    kws.pause()
                self._phone_controller = make_phone_controller(should)
                self._phone_task = asyncio.create_task(
                    self._phone_controller.start(),
                    name="phone-conversation",
                )
                task = self._phone_task
            elif should == "openclaw":
                self._session_owner = "speaker"
                if kws:
                    kws.pause()
                self._openclaw_controller = OpenClawConversationController()
                self._openclaw_task = asyncio.create_task(
                    self._openclaw_controller.start()
                )
                task = self._openclaw_task
            elif should == "openai":
                ...  # same pattern, speaker owner
            elif should == "xiaozhi":
                self._session_owner = "speaker"
                if kws:
                    kws.pause()
                # existing on_wakeup / start_wakeup_session pattern
                task = None
            else:
                self._session_owner = "none"
                if kws:
                    kws.resume()
                return

            def _clear_owner(done: asyncio.Task):
                # Runs when conversation ends naturally or is cancelled
                if self._phone_task is done:
                    self._phone_task = None
                    self._phone_controller = None
                if self._openclaw_task is done:
                    self._openclaw_task = None
                    self._openclaw_controller = None
                # Only clear owner / resume KWS if no newer handoff replaced us
                if not self._any_conv_task():
                    self._session_owner = "none"
                    k = get_kws()
                    if k and audio_input_enabled():
                        k.resume()

            if task is not None:
                # wakeup runs on MainApp.loop — done callback is fine directly
                task.add_done_callback(_clear_owner)
            # *** LOCK RELEASED HERE — do not await multi-turn inside the lock ***

        # --- Phase B: optional await OUTSIDE lock (or omit await entirely) ---
        # Prefer fire-and-forget + done callback (matches speaker KWS dispatch).
        # If wakeup() historically awaited speaker ECC, move that await here:
        #   if task: await task
        # A contending wakeup can now acquire the lock, cancel task, start new owner.

    def on_interrupt(self):
        # Synchronous entry from XiaoAI thread — must NOT wait on a long-held lock.
        # Idempotent stop: controllers stop() + cancel tasks without awaiting wakeup().
        # Optionally schedule a short lock-protected owner clear on the loop:
        #   call_soon_threadsafe(lambda: create_task(self._interrupt_async()))
        if self._phone_controller:
            self._phone_controller.stop()  # token-scoped TTS stop
        if self._phone_task and not self._phone_task.done():
            self._phone_task.cancel()
        # ... same for openclaw/openai ...
        # force_idle phone gateway; stop_device_audio + start_recording (existing)
```

#### Handoff rules

| Rule | Behavior |
|------|----------|
| Lock scope | `before_wakeup` + conditional reset + set owner + `create_task` only |
| `should is None` | **No** `reset_all_sessions`; leave continuous sessions alone; resume KWS only if `session_owner == "none"` |
| `should` continuous | `reset_all_sessions` then start new owner; **new wake wins** |
| Phone owner enter | **`kws.pause()` explicit** for whole session |
| Phone/speaker owner exit | done callback or `force_idle` → owner `none` → `kws.resume()` if audio input enabled |
| Contending wake | Acquires lock quickly (previous conv not holding it), cancels active controller/task inside `reset_all_sessions`, starts new owner |
| `on_interrupt` | Stops controllers/tasks **idempotently without awaiting multi-turn**; does not need to hold the handoff lock for long |
| Gateway | `create_task(EventManager.wakeup(...))` — never block WS read loop |

Phone gateway schedules `wakeup` as a task; never holds the WS read loop.

### Coexistence with speaker KWS

```mermaid
flowchart LR
    subgraph Idle
      SK[Speaker KWS thread]
      PK[Phone wake KWS worker]
    end
    SK -->|wakeup kws| Lock[single-flight lock]
    PK -->|wakeup phone_kws| Lock
    Lock --> SpkConv[Speaker ECC]
    Lock --> PhConv[Phone conversation]
    SpkConv -->|exit| Idle
    PhConv -->|exit| Idle
    XiaoAI[小爱同学 on_interrupt] --> Lock
```

Rules:

1. Both KWS may run in global IDLE (when speaker audio input enabled).
2. Continuous wakes serialize through the **handoff** lock; `reset_all_sessions()` runs **only** when `before_wakeup` returns a continuous target.
3. On phone owner enter: **`kws.pause()` explicitly** (not merely “skip resume”). Pause/resume are safe no-ops if KWS was never `start()`’d (`AUDIO_INPUT_ENABLE=0`).
4. While **phone** conversation active: speaker KWS stays paused for the whole session.
5. While **speaker** conversation active: phone Layer 1 may still detect wake → contending `wakeup` acquires handoff lock, cancels active task, new owner wins.
6. One-shot `source=="xiaoai"` with `before_wakeup → None`: **does not** tear down phone/speaker continuous sessions.
7. `on_interrupt()` (小爱同学): see stop APIs below; then `start_recording` for speaker KWS recovery (existing WSM `_stop_device_playback` behavior).

### Phone stop / cleanup APIs

```python
# PhoneSession / PhoneGateway
async def force_idle(self, reason: str) -> None:
    """WS close, interrupt, reset, second-session policy.
    - stop_conversation()
    - PhoneKWS.set_mode(WAKE); reset streams
    - PhoneVAD.reset(); clear ring buffer
    - notify client state=idle
    - ask WSM to clear phone owner; resume speaker KWS if owner becomes none
      and audio_input_enabled
    """

def stop_conversation(self) -> None:
    """If PCC active: controller.stop() which stops TTS via its playback_token only."""
```

`WakeupSessionManager` phone lifecycle:

| Entry | Phone cleanup | Speaker KWS |
|-------|----------------|-------------|
| Phone handoff start (`owner=phone`) | create controller/task | **`kws.pause()`** (explicit) |
| `on_interrupt()` | `_phone_controller.stop()` (token TTS); cancel `_phone_task`; `force_idle("xiaoai_interrupt")`; playback stop + `start_recording` | resume when owner → none (if audio input on) |
| `reset_all_sessions()` (only on continuous takeover) | stop phone + force_idle | left paused if new owner is phone/speaker |
| Phone natural exit | PCC `after_wakeup` then force_idle; owner clear via done callback | **`kws.resume()`** if owner none and audio input on |

**Playback token:** only the phone controller that called `begin_playback_session` may `stop_tts_playback(token)`. Outer layers call `controller.stop()`, not bare global stop.

### Disconnect / reconnect (Issue 15)

| Event | Behavior |
|-------|----------|
| WS close mid-listen | `stop_conversation()`; if conv was active and `phone.exit_sound_on_disconnect`: `after_wakeup(backend, session_key)`; `force_idle("disconnect")`; resume speaker KWS when owner none |
| WS close mid-TTS | `controller.stop()` (stops token TTS) + `stop_device_audio()`; same exit-sound flag; force_idle |
| Network flap / client reconnect | New WS = new session; previous force_idle must complete; `max_sessions=1` rejects if old socket half-open until timeout |
| Second phone connects | **Reject** with `error code=busy`; keep first session |
| Browser AudioContext suspended | Client shows gesture prompt; server stays in last layer; no auto-exit until timeout or disconnect |

### Config sketch

```python
"phone": {
    "enable": False,  # PHONE_ENABLE env overrides
    "host": "0.0.0.0",
    "port": 8767,  # single HTTPS+WSS port (D15)
    # deprecated interim: "wss_port" — do not use in new deploys
    "tls_cert": "",
    "tls_key": "",
    "sample_rate": 16000,
    "path_ws": "/ws",
    "max_sessions": 1,
    # Optional shared secret; if non-empty, hello must include matching token
    "auth_token": "",
    # UI button labels only in v1 — NOT merged into exit_keywords.txt (D18)
    "interrupt_keywords": ["打断", "停下"],
    # Play after_wakeup on WS disconnect if a conversation was active
    "exit_sound_on_disconnect": True,
    # exit KWS sensitivity overrides (optional)
    # "exit_keywords_score": 2.0,
    # "exit_keywords_threshold": 0.2,
},
```

### Client UI

| UI state | Server state | Visual |
|----------|--------------|--------|
| Connecting | — | spinner |
| IDLE | idle | “说「你好小助手」或「小秘书」唤醒” |
| WAIT_SPEAKER | wait_speaker | “音箱提示音播放中…” |
| LISTENING | listening | pulse; level meter |
| THINKING | thinking | after utterance sent |
| SPEAKING | speaking | red pulse; uplink muted; show **打断** + **再见** |
| EXITING | exiting | brief |

Controls: hands-free KWS; **再见** → `bye`; **打断** (SPEAKING only) → `interrupt`.

### Data flow: one full turn

```mermaid
sequenceDiagram
    participant P as Phone UI
    participant G as PhoneGateway
    participant W as AudioWorker
    participant K as PhoneKWS
    participant WM as WakeupSessionManager
    participant C as Phone conversation
    participant V as PhoneVAD
    participant A as ASRService
    participant O as OpenClawManager
    participant S as SpeakerManager

    P->>G: binary PCM (Layer1)
    G->>W: enqueue
    W->>K: VAD-gated wake feed
    K-->>WM: schedule wakeup("你好小助手","phone_kws")
    WM->>S: before_wakeup → wake wav
    WM->>C: start phone openclaw session
    G-->>P: state=listening
    Note over K: set_mode(exit)

    P->>G: binary PCM (Layer2)
    W->>K: exit feed
    W->>V: feed frames
    V-->>C: utterance PCM
    C->>A: to_thread asr(pcm)
    A-->>C: "今天天气怎么样"
    C->>O: send + rule_prompt
    G-->>P: state=thinking / tts_start
    Note over P: hard mute uplink
    C->>S: TTS play reply
    G-->>P: tts_end, state=listening

    P->>G: PCM "再见"
    K-->>C: exit hit
    C->>S: after_wakeup(source=openclaw, session_key)
    G-->>P: state=idle
    Note over K: set_mode(wake)
```

### Performance targets (LAN)

| Metric | Target | Notes |
|--------|--------|-------|
| KWS wake latency | &lt; 800 ms from end of word | Worker-thread KWS |
| Mode-swap latency | &lt; 100 ms preferred | If full dual-load avoided |
| Dual-load RSS | measure in PR1 | ~230 MB+ weights if dual instance |
| Binary uplink | ~256 kbps | 16k × 16-bit mono |
| Chunk size | 20–40 ms | Re-frame to 32 ms / 512 samples for Silero |
| ASR (SenseVoice INT8) | 200–800 ms short utt | executor |
| Concurrent phone sessions | 1 | v1 |

---

## API / Interface Changes

### WebSocket protocol

**Client → Server**

```json
{"type": "hello", "client": "android-web", "version": 1, "capture_rate": 48000, "stream_rate": 16000, "token": ""}
{"type": "bye"}
{"type": "interrupt"}
{"type": "ping", "t": 1710000000}
```

Binary: PCM s16le mono 16 kHz (post-resample).

**Server → Client**

```json
{"type": "hello_ack", "session_id": "...", "sample_rate": 16000}
{"type": "state", "value": "idle|wait_speaker|listening|thinking|speaking|exiting"}
{"type": "kws_detect", "text": "小秘书", "layer": "wake|exit"}
{"type": "asr_final", "text": "今天天气怎么样"}
{"type": "tts_start"}
{"type": "tts_end"}
{"type": "error", "code": "busy|unauthorized|unsupported_rate|internal", "message": "..."}
{"type": "pong", "t": 1710000000}
```

If `phone.auth_token` is non-empty and hello token mismatches → close with `unauthorized`.

### Config / env

| Env | Effect |
|-----|--------|
| `PHONE_ENABLE=1` | Start PhoneGateway; allow keyword generation; relax speaker-mic guard |
| `PHONE_PORT` | Override single HTTPS port (default 8767) |
| `PHONE_TLS_CERT` / `PHONE_TLS_KEY` | TLS material |
| `PHONE_AUTH_TOKEN` | Optional hello shared secret |
| Existing backend flags | OpenClaw/OpenAI availability for routing |

### Status API (Issue 17)

Extend existing shape — phone under **`data`**:

```json
{
  "success": true,
  "data": {
    "status": "idle",
    "phone": {
      "enabled": true,
      "connected": true,
      "layer": "idle",
      "session_owner": "none",
      "agent_session_key": null
    }
  }
}
```

### `keywords.py`

- Generate `keywords.txt` and `exit_keywords.txt`.
- Honor `PHONE_ENABLE`.
- Validate non-overlap; de-dupe exit list.

---

## Data Model Changes

No durable DB. Ephemeral:

| Store | Lifetime |
|-------|----------|
| PhoneSession | WS lifetime |
| PhoneKWS streams | reset on layer change |
| PhoneVAD remainder + counters | reset on mute / layer / idle |
| PCM queue / ring buffer | cleared per utterance / force_idle |
| `exit_keywords.txt` | generated at start |

Production path **must not** write `/tmp/phone_recording.wav`.

---

## Alternatives Considered

### A1. Keep standalone `phone_server3.py` sidecar

| Pros | Cons |
|------|------|
| Zero risk to MainApp | No in-process OpenClawManager; routing/TTS drift |

**Reject for production path.**

### A2. Client-side WASM KWS

| Pros | Cons |
|------|------|
| Lower server CPU | Dual maintenance; large download; weaker two-layer enforcement |

**Defer.**

### A3. Phone KWS only; conversation on speaker mic

**Reject** — violates “通过手机录音采集用户语音”.

### A4. On-device Web Speech API ASR

**Reject** for primary path.

### A5. Multiplex phone PCM into `GlobalStream`

**Reject** (D5) — contaminates speaker VAD/KWS.

### A6. Subclass / extend ECC with PhoneAudioSource (preferred factoring)

| Pros | Cons |
|------|------|
| Single place for exit keywords, rule_prompt, TTS token, after_wakeup | Requires careful overrides so `input_mode` and `get_vad()` never leak |
| Prevents logic drift between speaker and phone | Slightly larger first PR surface |

**Accept as preferred implementation strategy (D17).** Greenfield `PhoneConversationController` only if subclassing proves too coupled; then list compatible methods (see controller section).

### A7. Single KeywordSpotter with both keyword classes + server-side layer filter

| Pros | Cons |
|------|------|
| One model load (~118 MB weights) | In CONV, model can still **internally** fire wake phrases; filter must drop them — if filter bugs, isolation fails |
| Simple mode switch | Short exit words compete with wake vocabulary in one graph |

**Accept as fallback if dual-stream / dual-instance is too heavy**, with mandatory: (1) server drops any result not in the active layer’s allowlist; (2) tests that wake text during CONV is discarded; (3) prefer separate exit-only spotter when RSS allows. **Not preferred over true exit-only keywords_file** when memory permits.

---

## Security & Privacy Considerations

| Risk | Severity | Mitigation |
|------|----------|------------|
| LAN exposure of always-on mic | High | LAN deploy docs; optional `auth_token` in hello (**implement in PR2**, cheap); `max_sessions=1` reject second |
| Missing TLS | High | Require HTTPS/WSS |
| Self-signed UX | Medium | Document mkcert / trust steps |
| Unauthorized agent wake | Medium | Optional token; default LAN trust |
| Audio on disk | Low | Memory-only PCM |
| Bind `0.0.0.0` | Medium | Document; prefer firewall; token recommended when not airgapped |

Threat model: **trusted home LAN**, same class as bridge API.

---

## Observability

| Module tag | Events |
|------------|--------|
| `Phone` | connect/disconnect, layer transitions, force_idle reason |
| `PhoneKWS` | mode switch, detect at **INFO** with `layer=` |
| `PhoneVAD` | speech/silence (DEBUG), reset |
| `Phone Conv` | turn start, ASR text, exit reason, TTS token |
| `Wakeup` | `source=phone_kws`, lock wait, owner changes |

Counters (log-based v1): wake/exit totals, asr_empty, tts_interrupt (UI), disconnect_mid_conv, busy_reject.

---

## Rollout Plan

### Feature flags

1. `PHONE_ENABLE=0` default.
2. Dev bridge + self-signed cert; Android trust once.
3. `OPENCLAW_ENABLE=1` (or openai) for useful conversation.

### Stages

| Stage | Scope | Success criteria |
|-------|-------|------------------|
| S0 | PhoneKWS memory spike + PhoneVAD unit tests | Mode isolation; RSS numbers recorded |
| S1 | Gateway + binary uplink + dual-mode KWS events | Android 16 kHz validated |
| S2 | WSM lock + wake/exit sounds + mutual exclusion | No double sessions |
| S3 | VAD/ASR loop + stub backend echo | Mute during TTS works |
| S4 | Real OpenClaw/OpenAI | Multi-turn agent replies |
| S5 | Status API + polish + retire prototypes | Docs complete |

### Rollback

`PHONE_ENABLE=0` + restart. Additive modules only.

### Risks

| Risk | Severity | Mitigation |
|------|----------|------------|
| Dual KeywordSpotter ~230 MB+ RSS | **High** on small hosts | Prefer one model (D2); measure PR1 |
| Concurrent wakeup race | High if unfixed | Handoff-only lock (D12); never hold across conv await |
| Silero state cross-talk | High if shared singleton | Private PhoneSilero + one-prob fan-out (D16) |
| xiaoai one-shot kills continuous | High if reset-before-hook | Reset only when `should` continuous (D12) |
| Wrong sample rate on Android | High | Resample in PR2 |
| TTS echo → ghost exit/ASR | High | Hard mute (D7/D14) |
| `input_mode=xiaoai_asr` misuse | High | Force local phone ASR (D11) |
| Audio worker lag | Med | Queue bounds; drop oldest if overflow with log |
| XiaoZhi phone incomplete | Low | Spoken fallback |

---

## Open Questions

Resolved into Key Decisions where possible:

| # | Question | Resolution |
|---|----------|------------|
| 1 | XiaoZhi over phone v1? | **No** — spoken fallback (Non-Goals, D goal #4) |
| 2 | Auth token? | **Optional in PR2** if `auth_token` set; empty = LAN open |
| 3 | Single vs dual port? | **Single port default** (D15) |
| 4 | Pause speaker arecord during phone session? | Pause **speaker KWS** whole session; arecord stop only as needed for device noise — not required for phone VAD |
| 5 | Barge-in vs exit during TTS? | **UI only in v1** (D14) |
| 6 | Agent sound packs? | Existing `play_random_sound` / `server_file` paths in config |

Remaining (true open):

1. **sherpa-onnx multi-stream vs re-init:** confirm in PR1 spike which single-model strategy works.
2. ~~Disconnect exit sound~~ → closed: `phone.exit_sound_on_disconnect: true` default in config sketch.

---

## References

- Project architecture: `AGENTS.md`, `README.md`
- Prototypes: `phone.html`, `phone_server.py`, `phone_server2.py`, `phone_server3.py`
- Integration notes: `PHONE_INTEGRATION.md`
- Speaker conversation: `core/external_conversation.py`, `core/openclaw_conversation.py`, `core/openai_conversation.py`
- Wake routing: `core/wakeup_session.py`, `config.py`
- KWS: `core/services/audio/kws/__init__.py`, `sherpa.py`, `keywords.py`
- VAD: `core/services/audio/vad/__init__.py`, `silero.py` (512-sample frames)
- ASR: `core/services/audio/asr/service.py`
- Playback: `core/services/speaker.py`, `core/services/api_server.py`
- Related: [open-xiaoai#36](https://github.com/idootop/open-xiaoai/issues/36)

---

## PR Plan

Each PR is independently reviewable, `PHONE_ENABLE=0` is a required regression check, and each has a short manual test checklist.

### PR1 — PhoneKWS, PhoneVAD core, keyword generation

- **Title:** `feat(phone): PhoneKWS mode switch, PhoneVAD framing, exit keyword generation`
- **Files:** `core/phone/kws.py`, `core/phone/vad.py`, `core/phone/protocol.py`, `core/services/audio/kws/keywords.py`, `config.py` (`phone` stub), `tests/test_phone_kws_mode.py`, `tests/test_phone_vad.py`, `tests/test_keywords_phone_enable.py`
- **Dependencies:** none
- **Description:** Dual-mode KWS with preferred single-model strategy; RSS measurement notes; PhoneVAD 512-frame pump + wait_speech; **private PhoneSilero** (never global singleton) with one-prob fan-out to KWS gate; generate `keywords.txt` + `exit_keywords.txt` (**without** interrupt_keywords); PHONE_ENABLE generation; wake∩exit validation; no network.
- **Manual test:** unit tests only; log RSS one vs two spotter loads; concurrent fake speaker+phone Silero feeds without shared state; confirm 打断 not in exit file.

### PR2 — HTTPS gateway, binary uplink, 16 kHz resample UI, dual KWS events

- **Title:** `feat(phone): single-port TLS gateway and Android 16k uplink`
- **Files:** `core/phone/gateway.py`, `core/phone/session.py`, `core/phone/audio_worker.py`, `core/assets/phone/*` (resample mandatory; Worklet optional), `core/app.py`, `main.py`
- **Dependencies:** PR1
- **Description:** Single HTTPS port + `/ws`; binary PCM; audio worker thread; Layer1/Layer2 **KWS events only** (JSON `kws_detect` + client state). **No `before_wakeup`, no conversation, no OpenClaw.** Optional `auth_token`. Reject second session. Client hard-mute hooks ready (`tts_start` no-op until later).
- **Manual test:** Android Chrome trust cert → allow mic → say wake word → UI shows detect → say 再见 in forced Layer2 test toggle → exit detect. Confirm with `arecord`-style dump or server log that sample rate is 16 kHz (duration matches wall clock).
- **Regression:** `PHONE_ENABLE=0` normal bridge start.

### PR3 — WakeupSessionManager handoff lock + phone owner + armed Layer2 sounds

- **Title:** `feat(phone): handoff-only wakeup lock and phone armed session`
- **Files:** `core/wakeup_session.py`, `config.py` (`phone_kws` branch), `core/phone/gateway.py` / `session.py` (`force_idle`, schedule wakeup)
- **Dependencies:** PR2
- **Description:** Implement **handoff-only** `asyncio.Lock` (D12): never await multi-turn under lock; `reset_all_sessions` **only** when `before_wakeup` returns continuous target (preserve xiaoai one-shots); on phone owner enter call **`kws.pause()`** explicitly; `on_interrupt` / `reset_all_sessions` phone stop APIs. **Default PR3 demo path:** after successful phone wake routing, enter **armed Layer2 (exit-KWS only)** — no ASR/backend — listen for exit keyword or UI bye, then `after_wakeup` + `force_idle`. This exercises mode-switch, owner, and cleanup before PR4a. 小智 phone → spoken fallback + idle.
- **Manual test:** phone wake 小秘书 → nekomomo wake wav → armed listen → say 再见 → exit wav; concurrent xiaoai one-shot “让小助手…” does **not** kill armed/ continuous session when hook returns None; during armed session speaker KWS stays paused; 小爱 interrupt returns idle + speaker recording restored; second phone wake cancels first armed session (new wake wins without waiting for exit).
- **Regression:** speaker-only OpenClaw path + xiaoai one-shots unchanged with `PHONE_ENABLE=0` and with phone idle.

### PR4a — Phone listen loop with stub backend (echo)

- **Title:** `feat(phone): PhoneVAD/ASR conversation loop with echo backend`
- **Files:** `core/phone/conversation.py` (ECC subclass/overrides), WSM `_start_phone_conversation`, client UI listening/thinking/speaking + hard mute on `tts_start`
- **Dependencies:** PR3
- **Description:** Full Layer2 loop: PhoneVAD → ASR (executor) → exit_keywords → **stub backend** returns fixed or echo text → TTS on speaker via existing play path. Hard mute uplink during TTS; UI interrupt/bye. Assert ignores `openclaw.input_mode=xiaoai_asr`.
- **Manual test:** multi-turn echo on speaker; 再见 KWS and button; interrupt mid-TTS stops playback and re-listens; no ghost ASR from TTS.
- **Regression:** `PHONE_ENABLE=0`.

### PR4b — Real OpenClaw / OpenAI backends

- **Title:** `feat(phone): wire phone conversation to OpenClaw and OpenAI managers`
- **Files:** `core/phone/conversation.py`, WSM routing, reuse rule_prompt / agent TTS speakers / session_key from before_wakeup
- **Dependencies:** PR4a
- **Description:** Replace stub with `OpenClawManager` / `OpenAIManager`; `after_wakeup` with backend source + session_key; multi-agent 小助手/小秘书/小精灵.
- **Manual test:** 你好小助手 → agent reply TTS; 小秘书 → nekomomo session + custom TTS if configured; timeout exit sound.
- **Regression:** speaker continuous conversation still works.

### PR5 — Status API, disconnect polish, docs

- **Title:** `feat(phone): status.phone, disconnect teardown, operator docs`
- **Files:** `core/services/api_server.py` (`data.phone`), disconnect/`force_idle` edge cases, `PHONE_INTEGRATION.md` rewrite, `AGENTS.md` phone module blurb
- **Dependencies:** PR4b
- **Description:** Status shape under `data`; document bootstrap matrix; no voice barge-in (still UI-only). Optional: metrics counters.
- **Manual test:** kill browser mid-TTS → speaker stops, exit sound optional per flag, speaker KWS resumes; `/api/status` shows phone block.
- **Regression:** `/api/status` clients still read `data.status`.

### PR6 — Hardening and prototype retirement

- **Title:** `chore(phone): AudioWorklet cleanup and remove sidecar prototypes`
- **Files:** `core/assets/phone/*`, remove `phone_server.py` / `phone_server2.py` / `phone_server3.py` / root `phone.html`, extra protocol tests
- **Dependencies:** PR5
- **Description:** Prefer AudioWorklet if not done in PR2; delete dual sources of truth; final docs.
- **Manual test:** full golden path on Android; `PHONE_ENABLE=0` smoke.

---

## Appendix A — Mapping prototype → target

| Prototype | Target |
|-----------|--------|
| `phone_server3` WSS JSON base64 | PhoneGateway binary PCM on single TLS port |
| Dual send `kws_audio` + `audio` | Single uplink; worker demux by layer |
| Client filters wake in IDLE | Server PhoneKWS modes + non-overlapping files |
| Always-on one spotter | Layer-gated; inactive set not fed |
| `play_spk` curl `/api/play/file` | In-process `speaker.play(server_file=...)` |
| WAV dump | In-memory PhoneVAD → ASRService |
| No OpenClaw | PR4b managers |
| Assumed 16 kHz context | Explicit resample in PR2 |

## Appendix B — Operator checklist

1. Models under `core/models/` (KWS encoder/decoder/joiner, tokens, silero, ASR).
2. `PHONE_ENABLE=1 OPENCLAW_ENABLE=1` (+ optional `AUDIO_INPUT_ENABLE=0` for phone-only mic).
3. TLS cert/key; open **single** HTTPS port on LAN; optional `PHONE_AUTH_TOKEN`.
4. Android Chrome → `https://<bridge-ip>:8767/`, trust cert, allow mic, tap if AudioContext suspended.
5. Wake → speaker wake sound → speak → speaker TTS (uplink muted) → UI 打断 or 再见 / voice 再见 while listening → exit sound.
6. Confirm speaker-only path still works with `PHONE_ENABLE=0`.

## Appendix C — Revision history

| Rev | Date | Notes |
|-----|------|-------|
| 1 | 2026-07-23 | Initial draft |
| 2 | 2026-07-23 | Design review: PhoneVAD, force local ASR, MainApp bootstrap, KWS memory, UI-only TTS interrupt, 16 kHz in PR2, single-flight lock, audio worker, after_wakeup backend source, re-sliced PRs, D11–D17, A6/A7 |
| 3 | 2026-07-23 | Re-review: handoff-only lock (no hold across conv); reset only when continuous; explicit kws.pause for phone; private PhoneSilero fan-out; D18 interrupt keywords not in exit file; exit_sound_on_disconnect in config; PR3 armed Layer2 default |
