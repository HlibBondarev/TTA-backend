# TTA Video Analyzer (Phase 1 MVP)

Isolated Python microservice (`FastAPI` + `FFmpeg` + pluggable object detector + `BoT-SORT` + `Gemini API`) implementing hybrid two-pass post-match video analysis for TTA Water Polo.

## Architecture Overview

1. **Pass 1 — Global Event & Timing Detection (Gemini VLM)**:
   - Transcodes the source **once** into a 720p, 4 fps (`mezzanineFps`) H.264 mezzanine (hardware-accelerated when available, mono 16 kHz AAC audio kept for whistles and period buzzers) with a forced keyframe interval (1-5 s) that evenly divides the chunk duration, the overlap and the chunk step. Overlapping chunks are then cut from the mezzanine with `-c copy`, so the 4K source is never re-decoded per chunk. Pass 1 sends each uploaded chunk with `VideoMetadata(fps=mezzanineFps)`, so Gemini samples every mezzanine frame instead of its default 1 fps (#265). A trailing window shorter than half a chunk is folded into the previous window (a 240.24 s clip yields `[0, 120]` and `[105, 240.24]`) instead of adding a heavily overlapping chunk. Prompts tell the model to return times relative to the start of the clip; if a chunk nevertheless comes back on the global timeline it is normalized (with a warning) before deduplication and anchor reconciliation.
   - Analyzes chunks in parallel (`PASS1_MAX_CONCURRENCY`) and merges results by chunk index, so output order is deterministic.
   - Prompts Gemini with deterministic, Python-generated internal `promptCode` values (e.g. `EVT_01_G_POS`) mapped one-to-one to the system `eventDefinitions[].id`, so duplicate names (e.g. positive `Goal` `G` vs. negative `Goal` `GC`) never collide. `.NET` does not send `promptCode` in the snapshot input; the serialized draft output does include it (per event) for downstream consumers.
   - Deduplicates overlap-zone detections (dropping opponent-team events except conceded goals) and reconciles period/stoppage anchors (`PeriodStart`, `PeriodEnd`, paired `StoppageStart`/`StoppageEnd`; a trailing unpaired `StoppageStart` with no later `StoppageEnd`/`PeriodEnd` is kept and flagged for review). Cross-chunk candidates that overlap in time but disagree on the label are reported as conflict groups.
   - Sport-specific wording and rules (goal orientation, goalkeeper cap color, label disambiguation, dead time) come from the `SportProfile`, not from the core pipeline.
1b. **Verification — clip-based Gemini verifier** (`VERIFIER_ENABLED`): every candidate (bounded by `VERIFIER_MAX_CANDIDATES`) is re-checked on a short 4 fps clip cut from the mezzanine (`[t-3s, t+2s]` for events, `[t-2s, t+3s]` for anchors) and sent inline (`video/mp4`, `VideoMetadata(fps=4)`) in batches of `VERIFIER_BATCH_SIZE` (3-5) clips per call. The verifier is **tiered** (#265): time anchors and non-goal, non-conflicting events go to `GEMINI_VERIFIER_FAST_MODEL`, while goals (scored and conceded), label-conflict groups and goal back-tracking stay on `GEMINI_VERIFIER_MODEL`. Within one verification phase (anchors first, then events) every strong-model batch finishes before the first fast-model batch starts, so goals have first claim on the remaining job budget. The verdict is `keep`, `drop` or `relabel` (only inside the profile's confusable sets, e.g. `Shot on Goal`/`Shot Blocked`/`Missed Shot`, `Steal`/`Save`, `Goal` positive/negative) plus acting team, live-play flag and cap color. The stage **fails open**: when a breaker or budget limit stops it, candidates are kept with `needsReview = true` and the review reason `UNVERIFIED`. A deterministic dead-time filter then drops gameplay events inside `[StoppageStart + grace, StoppageEnd)` (goal events keep a longer post-goal grace window) before Pass 2.
2. **Pass 2 — Targeted 4K Tracking & Cap Number Resolution**:
   - **Phase A** (`PASS2_PHASE_A_MAX_CONCURRENCY`): for every Pass 1 event, streams a narrow window (`±2.5 s` at `4 fps`, about 20 frames) through an ffmpeg `rawvideo` pipe (no temp JPEGs), runs a pluggable object detector (`roboflow`, `local_yolo`, or `onnx`) on frames downscaled to `DETECTOR_INPUT_WIDTH` (boxes are rescaled to native pixels), tracks players with `BoT-SORT` + sparse optical-flow camera motion compensation, and selects the top-K sharpest **native-resolution** cap crops. Native frames are kept only as compact in-memory JPEG copies and decoded on demand for cap crops. Per-frame `BALL` and `GOAL` detections are preserved in the tracker output. Remote detector calls share one global `DETECTOR_MAX_CONCURRENCY` semaphore across all Phase A tasks; local providers run serially.
   - **Phase B** (`PASS2_PHASE_B_MAX_CONCURRENCY`): resolves the cap number from the prepared items via Gemini Vision (`gemini_crop_grid`) or optional local OCR (`local_ocr`), constrained by `matchSnapshot.lineup`. If the Gemini circuit breaker opens, Phase A results are kept: remaining events use the local OCR fallback when `easyocr` is installed, otherwise they are marked with an explicit review reason.
   - Leaves `matchLineupId = null` with ranked `candidateLineupIds` whenever confidence is below threshold (`minCapConfidence`) or duplicate jersey numbers exist.
   - **Cap OCR defaults (#210, from the #209 benchmark).** Pass 2 reads caps with `gemini-3.8-flash`, `GEMINI_PASS2_THINKING_LEVEL=LOW` and the strict null-abstention prompt (`PASS2_CAP_OCR_PROMPT_MODE=strict`; `default` keeps the earlier prompt). On 52 labelled v4 sheets this cut confident-wrong readings (>= 0.80) from 20 to 0, read the cap color on 46/46 sheets and cost about $0.114 per full match at the rates of 2026 (the 2027 rate of the model is three times as high for input and 2.5 times for output tokens). `minCapConfidence = 0.80` stays: after calibration the readings at `>= 0.80` were 6/6 correct, those at `>= 0.70` 9/9, and the only two wrong readings of the match sat at 0.52. The crop-quality filter is **not** enabled (it dropped 43 of 52 sheets on 1080p footage: median cap crop 58 px).
   - **Event-role cap roster (#210).** The roster a cap reading may resolve to depends on the event (`pass2/roster_filter.py`). Goalkeeper events that run OCR (`Goalkeeper Error`) are offered the goalkeeper caps only; every other event is offered the field players only, so a goalkeeper cap such as `#13` can no longer become the actor of a `Sprint Won`. The same roster feeds the OCR prompt, the Gemini and local OCR resolvers (primary, fallback and the #208 retry) and the lineup matcher (resolution and candidate lists). An out-of-role cap never resolves a lineup entry. The Gemini and local OCR resolvers drop out-of-roster caps before consensus, so such an event goes to review with `LOW_CAP_CONFIDENCE` and role-valid candidates. If a resolver still returns an out-of-role cap to the lineup matcher, its defense-in-depth guard refuses to resolve it and emits `CAP_OUTSIDE_EVENT_ROLE` (or the specific `GOALKEEPER_ACTOR_ON_FIELD_ONLY_EVENT` / `GOALKEEPER_EVENT_NON_GOALKEEPER_ACTOR`). If the filter would leave no one (a lineup without goalkeepers, or only goalkeepers) the full lineup is used. Exclusion-class events (`Exclusion`, Red Cards) keep the full lineup, because a goalkeeper can be excluded and the goalkeeper attribution depends on resolving that exclusion. `Save` and `Goal Conceded` skip OCR (goalkeeper attribution).

---

## Local Windows Setup (Python 3.12 + PowerShell)

### Prerequisites
- **Python 3.12** (installed at `%LOCALAPPDATA%\Programs\Python\Python312\python.exe`)
- **FFmpeg & FFprobe** on `PATH` (or set `FFMPEG_BIN` and `FFPROBE_BIN` in `.env`)
- `GEMINI_API_KEY` and `ROBOFLOW_API_KEY` (when using the default `roboflow` provider)

### Installation

```powershell
cd C:\Users\HlibBondarev\source\repos\TTA-backend\services\video-analyzer

# Create and activate virtual environment using Python 3.12
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install core package + dev test dependencies
python -m pip install --upgrade pip
pip install -e ".[dev]"

# Optional extras depending on which local providers you want to switch to:
# pip install -e ".[yolo]"   # For DETECTOR_PROVIDER=local_yolo (ultralytics)
# pip install -e ".[onnx]"   # For DETECTOR_PROVIDER=onnx (onnxruntime)
# pip install -e ".[ocr]"    # For CAP_RESOLVER_PROVIDER=local_ocr (easyocr)
```

### Configure `.env`

```powershell
Copy-Item .env.example .env
# Edit .env and set a unique INTERNAL_API_KEY (required for API server mode),
# GEMINI_API_KEY, and ROBOFLOW_API_KEY
```

Five Gemini model slots are configured independently: `GEMINI_PASS1_MODEL` (default `gemini-4-hydrogen`), `GEMINI_VERIFIER_MODEL` (default `gemini-4-hydrogen`, used by the clip verifier and sharing the Pass 1 model's rate limit pacer), `GEMINI_VERIFIER_FAST_MODEL` (default `gemini-3.8-flash`, the fast verifier tier on its own pacer; empty, `none` or the verifier model disables it), `GEMINI_PASS2_MODEL` (default `gemini-3.8-flash`) and `GEMINI_PROTOCOL_MODEL` (default `gemini-4-hydrogen`, the [paper protocol scanner](#paper-protocol-scanner-273)). Each completed draft includes aggregated Gemini token counters (`promptTokens`, `candidatesTokens`, `thoughtsTokens`, `cachedContentTokens`, `totalTokens`) and an estimated USD cost breakdown (`diagnostics.geminiUsage`); the verifier cost is the sum of both tiers, each at its own model's rates. `modelMetadata.verifierFastModel` names the fast model, or is `null` when the verifier uses one model or is off. The default rates are those of the standard paid tier in 2027: $1.50 per 1M input and $7.50 per 1M output tokens for both `gemini-4-hydrogen` and `gemini-3.8-flash`. Requests of the [Batch API](#batch-mode-291) cost half of that. `pricingTier` of an estimate tells which rate it has: `standard`, `batch`, or `mixed` for a sum of both; it is `null` in drafts of older versions. You can override or extend per-1M-token USD pricing estimates via `GEMINI_MODEL_PRICING_USD_PER_1M` (JSON object or path to a JSON file); enter the standard rates, the batch discount is applied to them.

### Match Snapshot Contract

The analyzer consumes the response of the `.NET` endpoint `GET api/matches/{matchId}/teams/{teamId}/analysis-snapshot` unchanged: `match`, `teams` (`home`, `guest`, `tracked`, `opponent`), `sport`, `sportConfiguration` (including the `playground` / `shotMap` SVG strings, kept on the model for future coordinate mapping and **never** sent to Gemini), the tracked-team-only `lineup` (`id`, `playerRosterId`, `number`, `positionId`, `positionName`, `positionShortName`, `isGoalkeeper`), the active system `eventDefinitions` (including `possessionChange` and `isOwnGoal`) and the `eventDefinitionPairs`. The snapshot carries no visual hints: cap colors are optional runtime hints (`runtimeHints.trackedCapColorHint` / `opponentCapColorHint` in the job payload, `--tracked-cap-color` / `--opponent-cap-color` in the CLI).

- `matchLineupId` in the draft output is the snapshot's `lineup[].id`.
- A snapshot with `lineup: []` parses, but analysis fails fast: `POST /v1/analysis/jobs` returns `422`, and `analyze` exits with code `2` and a clear message before any ffmpeg or Gemini work.
- Sport-specific behavior lives in a `SportProfile` resolved from `sport.id` (`WaterPoloProfile` for the seeded water polo sport). No role check reads a name. A goalkeeper is a player with `lineup[].isGoalkeeper`; the goalkeeper `positionId` of the profile only counts for an older snapshot without that flag. All other checks are keyed by system UUIDs: goalkeeper / conceded / field-only / confusable events by `eventDefinitions[].id`. Names and short names appear only in logs and prompt text. Event, sport and position ids are distinct types because the seed reuses some UUIDs across kinds (for example `...4f64` is both the Driver position and the Turnover event).
- Only system snapshots are accepted. An unknown `sport.id`, or any `eventDefinitions[*].id` outside the sport profile's system allowlist (custom definitions), is rejected: `POST /v1/analysis/jobs` returns `422` and the CLI snapshot loaders raise `SnapshotSourceError` naming the offending ids. This is defense in depth alongside `.NET`, which already serves system definitions only.
- `Weak Shot on Goal` is a judgement of the reviewer. The analyzer knows it, but never offers it to Gemini and never reports it: every saved shot from open play is a `Shot on Goal`.

### Run CLI Analysis on a Local 4K Match Video

```powershell
tta-video-analyzer analyze `
  --video "C:\Users\HlibBondarev\TTA\TTA-tests\4 min(4k).mov" `
  --snapshot ".\sample_snapshots\waterpolo_default_snapshot.json" `
  --out ".\output\4min_draft.json" `
  --debug-dir ".\debug\4min"
```

Instead of a saved snapshot file you can fetch the snapshot directly from the `.NET` API (mutually exclusive with `--snapshot`):

```powershell
tta-video-analyzer analyze `
  --video ".\match.mov" `
  --match-id "<matchId>" --team-id "<trackedTeamId>" `
  --api-base-url "http://127.0.0.1:5000" `
  --out ".\output\draft.json"
```

`--api-base-url` defaults to `TTA_API_BASE_URL` (timeout `TTA_API_TIMEOUT_SEC`). HTTP and contract errors exit with code `2` and a one-line message.
When `INTERNAL_API_KEY` is set it is sent as the `X-Internal-Api-Key` header, only over HTTPS or to a loopback host; set `TTA_API_ALLOW_INSECURE_HTTP=true` to opt in to plain HTTP for another host during development.

Useful optional flags:
- `--tracked-cap-color white` / `--opponent-cap-color blue`: Optional cap-color runtime hints (not part of the snapshot).
- `--period1-defended-side left|right`: Optional runtime hint (`runtimeHints.period1DefendedSide` in the job payload): the goal the tracked team defends in period 1. It is authoritative for the match orientation; see [Match orientation](#match-orientation-and-polarity-repair).
- `--starting-gk-cap 13`: Optional runtime hint (`runtimeHints.startingGoalkeeperCapNumber`): the cap of the goalkeeper who starts the match. With two or more goalkeepers it ranks that goalkeeper first among the candidates of conceded goals and saves and resolves it, always in review (`STARTING_GOALKEEPER_ASSUMED`); see [Goalkeeper attribution](#goalkeeper-attribution). A cap that matches no goalkeeper lineup entry is rejected.
- `--pool-roi "0,0.42;1,0.42;1,1;0,1"`: Optional runtime hint (`runtimeHints.poolRoi`): the pool polygon as normalized `x,y` points (at least 3, each within `[0, 1]`). It replaces the automatic water mask of the [Pass 2 scene filter](#pass-2-scene-filter-204) when the colour mask fails (unusual lighting, a covered pool).
- `--final-score 5-7` (or `5:7`): Optional runtime hint (`runtimeHints.finalScore`, `{"tracked": 5, "opponent": 7}`): the known final score, tracked team first. When more goals of one team are detected than the score allows, all of that team's goals are sent to review (`FINAL_SCORE_MISMATCH`) and the draft gets a warning with the detected and expected score. No goal is ever dropped by it; see [Post-refinement goal check](#post-refinement-goal-check-233-236).
- `--video-start-utc "2026-11-23T15:00:00Z"`: Align timestamps to a known recording start UTC time. If omitted, the pipeline automatically selects a safe past `T0` so `T0 + duration <= UtcNow`.
- `--skip-pass2`: Quickly validate Pass 1 Gemini event detection and time anchors only.
- `--generate-presences`: Opt in to emitting closed (`timeOut > timeIn`) player presence intervals for resolved players (disabled by default: `playerPresences: []`).
- `--debug-dir <dir>`: Write debug artifacts. Besides the Pass 2 per-event dumps, this writes replayable JSON artifacts, each carrying `artifactSchemaVersion`:
  - `pass1/chunk_NNN_raw.json`: the parsed Gemini Pass 1 response per chunk, before timeline normalization. Includes `tracked_attack_direction`, each event's `acting_team`, the model name, the prompt SHA-256 and token usage.
  - `pass1/merged_candidates.json`: the deduplicated candidates (`candNNN`) with merge provenance (source chunks and raw event ids) and label-conflict groups.
  - `pass1/anchor_reconciliation.json`: the input and output anchors, plus one decision per input anchor with its time, type and reason. Input and output anchors carry `stoppageReason` (#211; absent in older artifacts). Decisions are `kept`, `paired`, `collapsed`, `ignored_out_of_range`, `ignored_low_confidence`, `ignored_non_clock_stopping` (#211) or `orphaned` (`ignored_out_of_bounds` only appears in artifacts from earlier versions: stoppages are now discarded after verification, in `pipeline/period_segmentation.json`).
  - `verifier/verdicts.json`: one record per verified item. Each record has the clip window and fps, the status (`verdict` / `missing` / `skipped`), the verdict, the relabel target, the confidence and rationale, the reported `stoppageReason` (#211; absent in older artifacts), the verifier model the item was routed to (`modelName`, #265; `null` for skipped items), and whether the item survived.
  - `pipeline/period_segmentation.json`: the chronological periods (observed or inferred boundaries, active play seconds), each anchor's and event's period before and after segmentation, and the discarded anchors with their reason.
  - `pipeline/stages.json`: the ids and counts entering and leaving each stage (dedup, reconcile, verifier, period segmentation, anchor refinement, post-refinement goal check, dead-time filter, Pass 2), and the links from candidates to draft event ids.

  `video_analyzer.debug.load_replay_bundle(debug_dir)` loads these artifacts into typed models. The artifacts never contain API keys or uploaded file URIs. Lineup names are redacted from free text. The draft is byte-identical with and without `--debug-dir`.

### Start the Internal FastAPI Server

Configure a unique, non-placeholder `INTERNAL_API_KEY` in `.env` (or environment variables) before starting the server. Local runs bind strictly to `127.0.0.1` by default:

```powershell
tta-video-analyzer serve --host 127.0.0.1 --port 8000
```

If remote access is needed over a trusted private network, configure a strong unique `INTERNAL_API_KEY` first (plus `CALLBACK_ALLOWED_ORIGINS` and `CALLBACK_API_KEY` when using webhook callbacks) before binding `--host 0.0.0.0`.

Verify health:

```powershell
Invoke-RestMethod http://localhost:8000/health
```

### Paper Protocol Scanner (#273)

Reads a photo or scan of the handwritten FWP Ukraine score sheet (`ПРОТОКОЛ ГРИ`) with one Gemini Vision request, then checks the reading with deterministic Python rules. The result is a draft for a person to correct: mistakes on the sheet or in the reading never fail the request, they are listed in `validation` and mark the affected rows with `needsReview`.

A landscape image at least 600 px wide is sent together with three zoomed crops in the same request: the left roster, the right roster and the lower center of the chronological table (#275). They make thin tally strokes and cramped bottom rows readable. The EXIF rotation of phone photos is applied before cropping. Smaller and portrait images are sent alone.

`POST /v1/studio/protocol/parse` (synchronous, JSON body, `X-Internal-Api-Key` header):

| Field | Meaning |
|---|---|
| `studioSnapshot` | The unchanged response of `GET api/matches/{matchId}/studio-snapshot`. Either lineup may be empty. The project keeps this copy: after a change of the event rules in TTA, send the new response with `PATCH`. A snapshot from before `eventDefinitionPairs` and `possessionChange` has no such rules. |
| `imageBase64` | JPEG, PNG or WebP as raw base64 or a `data:` URI, at most 15 MiB decoded. |
| `imageMimeType` | Optional, default `image/jpeg`; taken from the `data:` URI when omitted. Must match the image content. |
| `homeCapColorHint` | Optional `white` or `blue`. Without it the colors are detected from the team names, then the player names; if neither is conclusive, home is assumed white with a warning. |

Status codes: `400` unusable image, `401` missing or wrong key, `422` invalid request or unsupported snapshot, `502` Gemini rejected the request or returned no usable reading, `503` Gemini is unavailable or not configured.

The same scan from the terminal, with a saved snapshot or fetched by match id:

```powershell
tta-video-analyzer parse-protocol --image .\protocol.jpg --snapshot .\studio_snapshot.json --json-out .\output\protocol.json
tta-video-analyzer parse-protocol --image .\protocol.jpg --match-id "<matchId>" --api-base-url "http://127.0.0.1:5000" --home-cap-color white
```

It prints the cap colors, scores, checksums, issues, rows to review and unplaced roster hints. Exit codes: `0` the protocol was read (also when checksums fail), `1` Gemini failed, `2` unusable input.

The four checksums (`validation.checksums`):

| Checksum | Rule |
|---|---|
| `clock_monotonic` | The clock counts down within each period, stays between `0:00` and the period duration, and periods never go back. Only the rows that break the order are flagged. |
| `running_score_continuity` | Every goal raises the running score (always White-Blue) by one for the scoring team, and the period and final totals agree with the `РЕЗУЛЬТАТ` table. |
| `player_goal_tallies` | Goals per player and period agree with the roster table. |
| `player_foul_counts` | Personal fouls per player agree with the roster marks. A different total is an error, a different type (`X` / `П`) a warning. The boxes of a disqualified player (`ВЗ`, `БЗ`, `ЧК`) may be padded with marks up to `maxPersonalFouls` when the penalty fouls agree. If the penalty counts differ in such a filled row (`XXX`), the checksum reports a `PLAYER_FOUL_TYPE_MISMATCH` warning instead of a count error and keeps the surplus as an unplaced roster hint. |

Other checks cover missing action codes, caps or colors, penalties without an outcome, actions after a disqualification, timeouts and caps missing from the lineup. A cap on several roster rows (`DUPLICATE_ROSTER_CAP`) fails both roster checksums. `validation.isValid` is `true` when there are no errors; warnings do not change it.

Two fields help the reviewer with mistakes of the secretary. Neither changes the timeline or `validation`:

- `unplacedRosterHints` lists players with more foul marks on the roster than foul rows on the timeline: `teamSide`, `capColor`, `capNumber`, `matchLineupId`, `kind` (`exclusion`, `penalty`, `disqualification`, or `foul` for mixed or illegible marks), `count` and `reason`. Such a foul has no period and no clock, so it never becomes an event. Duplicate roster caps and accepted padding give no hint.
- `events[].suggestedActionCode` is `НР` for a row with an unreadable code and no score that directly follows a `П` row of the other team at the same clock. `actionCode` stays `UNKNOWN`, and the row keeps its error and `needsReview`.

`НР` rows map to the system event `Penalty Missed` (`PM`).

### Match Studio Workspace (#277)

A Match Studio project lives on the local disk of the service: the match snapshot, the source clips of each period, the corrected protocol and the goalkeepers who start each period. The service stitches the clips into one 1080p review video that a browser can seek in. For any moment of that video, the Loupe returns a crop of the original 4K or 6.2K frame.

| Endpoint | Result |
|---|---|
| `POST /v1/studio/projects` | `201`. Needs `studioSnapshot`; optional `periodClips`, `mode`, `singleTeamSide`, `protocol`, `goalkeepersByPeriod`, `homeCaptainLineupId`, `guestCaptainLineupId`, `presences`, `notes`, `dismissedRosterHints`, `reentryZones`. An omitted `mode` is derived from the lineups. |
| `GET /v1/studio/projects` | Short summaries, the latest change first. |
| `GET /v1/studio/projects/{projectId}` | The whole project, including `stitchState` with the progress and the `segmentMap`, and `analysisState`. |
| `PATCH /v1/studio/projects/{projectId}` | Changes only the fields in the body; `null` clears `protocol`, `notes`, `singleTeamSide` and the captains. `409` for `periodClips` during a stitch. |
| `DELETE /v1/studio/projects/{projectId}` | `204`. Deletes the project with its review video and its analysis, never the source clips. `409` during a stitch or an analysis, while a player keeps the video open (Windows), or if the project folder contains other files, e.g. a source clip. |
| `POST /v1/studio/projects/{projectId}/stitch` | `202`. `400` without clips or with a missing source file, `409` during a stitch or an analysis, or if a source clip lies in `_stitch_tmp` or `_analysis_tmp` of the project, which the service empties. |
| `DELETE /v1/studio/projects/{projectId}/stitch` | `204`. Cancels the stitch, if there is one. `409` if it was started with `studio-stitch` (stop it there), if it has not stopped within 10 seconds, or if it was completed in that very moment. |
| `POST /v1/studio/projects/{projectId}/media-token` | `token` and `expiresAt` for the media endpoints: the two below and the crop sheets of the [analysis](#dual-team-analysis-279). |
| `GET /v1/studio/projects/{projectId}/review-video` | The MP4 file, with `Range` support (`206`, `416`). `404` before the first stitch. |
| `GET /v1/studio/projects/{projectId}/native-crop` | A JPEG or PNG crop of the original frame. |
| `POST /v1/studio/projects/{projectId}/detect-reentry` | `200` with the moments at which somebody moves in a [re-entry zone](#re-entry-activity-291). `404` for an unknown project, `409` without a review video or during a stitch, `422` for an impossible zone, `503` if too many scans or crops run at once. |

Every endpoint needs the `X-Internal-Api-Key` header. `<video>` and `<img>` cannot send it, so the media endpoints also accept `?token=...`. A token is signed with the API key but does not contain it, opens the media of one project only, expires, and is masked in the logs of the service.

`localPath` is a path on the machine that runs the service:

```json
{
  "studioSnapshot": { "...": "the unchanged response of GET api/matches/{matchId}/studio-snapshot" },
  "periodClips": [
    { "periodNumber": 1, "orderInPeriod": 0, "localPath": "D:\\Матч\\1-період.MOV" },
    { "periodNumber": 3, "orderInPeriod": 0, "localPath": "D:\\Матч\\3-період(ч-1).MOV" },
    { "periodNumber": 3, "orderInPeriod": 1, "localPath": "D:\\Матч\\3-період(ч-2).MOV" }
  ]
}
```

**Stitching**

- A period can have any number of clips, or none. Clips may differ in size, frame rate and sound.
- The review video is 8-bit SDR H.264 with a constant frame rate of at most 30 fps and a keyframe every 2 seconds. The first clip sets the frame size: at most 1080 pixels high and never upscaled. Clips of another shape get black bars.
- HDR clips (HLG and PQ, e.g. from an iPhone) are tone-mapped to SDR. This needs an FFmpeg build with the `zscale` and `tonemap` filters; without them stitching still works, but HDR clips look washed out.
- `segmentMap` lists where each clip starts and ends in the review video, and `contentBoxNormalized` where it lies between the black bars.
- One stitch runs at a time, other projects wait in the queue. A 4K60 HDR clip takes about 1.5 times its own length on a laptop with Intel graphics.
- `STUDIO_REVIEW_MAX_BITRATE_MBPS` limits the size of the review video. With the default of 8 Mbit/s a 50-minute match takes at most about 3 GB, even with glittering water. Stitching needs about twice as much free space while it runs.
- The old review video stays playable until the new one is complete, and also after a failed or cancelled stitch. `isStale` tells that the clips have changed since.
- On Windows a video player can keep the old file open. The new video is used anyway. It has a unique name (`reviewVideoFilename`) until the next stitch or start of the service, which also deletes the old file.
- A stitch interrupted by a restart is reported as `failed` and has to be started again.

**Native crop (Loupe)**

| Parameter | Meaning |
|---|---|
| `videoTimeSec` | Time in the review video. |
| `x`, `y`, `w`, `h` | Region as fractions of the review frame; default `0`, `0`, `1`, `1`. |
| `maxOutputSize` | Longest side of the image, 64-2048, default `1024`. Smaller crops keep their native pixels. |
| `format`, `quality` | `jpeg` (default) or `png`; JPEG quality 50-100, default `92`. |

The headers `X-Studio-Source-Offset-Sec`, `X-Studio-Period-Number` and `X-Studio-Native-Crop-Rect` (`x,y,width,height` in source pixels) tell where the crop comes from. Status codes: `400` time after the end of the video, `404` no review video or the source clip is not on disk, `500` the frame cannot be decoded, `503` too many crops at once.

Each crop decodes the source clip, which takes 1-2 seconds for 4K60 HDR on the same laptop. Request it when the video is paused, not during playback.

#### Re-entry activity (#291)

`POST /v1/studio/projects/{projectId}/detect-reentry` looks for movement in the corners of the pool where substitutes enter the water, so a reviewer does not have to search the whole video for substitutions. It runs on the machine of the service with FFmpeg and OpenCV, without any model, and costs nothing.

```json
{
  "zones": [
    { "teamSide": "home", "x": 0.02, "y": 0.55, "w": 0.12, "h": 0.25, "periodNumbers": [1, 2] },
    { "teamSide": "home", "x": 0.86, "y": 0.55, "w": 0.12, "h": 0.25, "periodNumbers": [3, 4] }
  ],
  "sampleFps": 1.0,
  "minGapSec": 10.0,
  "sensitivity": 0.5,
  "saveToProject": true
}
```

| Field | Meaning |
|---|---|
| `zones` | At least one box in fractions of the review frame, with its team. `periodNumbers` limits it to some periods, because the teams change ends; without it the zone counts in all of them. |
| `sampleFps` | Frames to look at per second, 0.5-4, default `1`. |
| `minGapSec` | Shortest time between two hints of one team, 2-120, default `10`. |
| `sensitivity` | `1` reports the faintest activity, `0` only the clearest, default `0.5`. |
| `saveToProject` | `true` (default) saves `reentryZones` and `reentryActivityHints` in the project. |

The answer has `reentryActivityHints` with `teamSide`, `periodNumber`, `videoTimeSec`, `startSec`, `endSec`, a `score` of 0-1, and `duringStoppage` if play stood still by the `timeAnchors` of the draft of this review video. A hint never creates an event or a presence. `reentryZones` can also be saved with `PATCH`; neither field makes the review video or the draft stale, and a new review video deletes the hints.

- **The camera has to stand still.** Movement in a zone counts only as far as it exceeds the movement of the whole picture. While the camera pans or is held in the hand, nothing is reported, so footage from a moving camera gives few hints or none.
- The 1.5 seconds before and after every cut between two clips are ignored.
- The scan decodes the video once for all zones. It shares the decoders with the Loupe. On a laptop with 12 threads, a 50-minute review video takes about one to two minutes at 1 fps and half a minute at `sampleFps` `0.5`, for which the keyframes are enough.

**Settings**

| Variable | Default | Meaning |
|---|---|---|
| `STUDIO_PROJECTS_DIR` | `WORK_DIR/studio_projects`, or `./studio_projects` without `WORK_DIR` | One folder per project with `studio_project.json` and `match_review_1080p.mp4`, and after an analysis `studio_draft.json` and `analysis_crops`. `batch_state.json` exists while an analysis waits for Gemini batch jobs. |
| `STUDIO_REVIEW_MAX_BITRATE_MBPS` | `8` | Bitrate ceiling of the review video, 2-25 Mbit/s. It applies to the next stitch and does not change what the models see at 720p. |
| `STUDIO_PROTOCOL_REFINEMENT_ENABLED` | `true` | Look again for protocol rows whose time in the video is only estimated. |
| `STUDIO_PROTOCOL_REFINEMENT_HALF_WINDOW_SEC` | `25` | How far before and after the estimate the clip reaches, 2-60 seconds. |
| `STUDIO_PROTOCOL_REFINEMENT_MAX_ROWS` | `30` | Most rows to look for in one match, 0-200. Each one is a paid request. |
| `STUDIO_PROTOCOL_REFINEMENT_MIN_CONFIDENCE` | `0.65` | Less certain answers are ignored. |
| `STUDIO_BATCH_POLL_INTERVAL_SEC` | `30` | How often an analysis with `executionMode` `batch` asks whether its batch job has ended, 1-300 seconds. |
| `STUDIO_ALLOWED_ORIGINS` | empty, CORS is off | Browser origins that may call the service, e.g. `http://localhost:5173,https://tta-frontend.vercel.app`. `*` is rejected, and international host names must be in punycode (`https://xn--...`). |
| `STUDIO_MEDIA_TOKEN_TTL_SEC` | `14400` | Lifetime of media tokens, 60-86400 seconds. |

Only one service process may use a projects folder, so run the server with a single worker.

**From the terminal**

```powershell
# Create a project and stitch it; repeat --clip in playing order
tta-video-analyzer studio-stitch --snapshot .\studio_snapshot.json `
  --clip "1=D:\Матч\1-період.MOV" `
  --clip "3=D:\Матч\3-період(ч-1).MOV" `
  --clip "3=D:\Матч\3-період(ч-2).MOV"

# Save a native crop of a moment of the review video
tta-video-analyzer studio-crop --project-id "<projectId>" --time-sec 754.2 --box 0.4,0.4,0.2,0.2 --out .\crop.png
```

`studio-stitch` also takes `--match-id` with `--api-base-url` instead of `--snapshot`, and `--protocol-json` for a `parse-protocol` result. With the `--project-id` of an existing project it applies the given arguments to that project and stitches it again. The CLI can work next to a running server if the two never change the same project at the same time. Do not start the server while `studio-stitch` or `studio-analyze` runs: a starting server marks all unfinished stitches and analyses in the folder as interrupted. Exit codes: `0` success, `1` the stitch or the crop failed, `2` unusable input.

### Dual-Team Analysis (#279)

Analyzes the review video of a [Match Studio project](#match-studio-workspace-277) once for both teams, places the events of the paper protocol on the video, and finds the players. After the substitutions have been entered, the players can be attributed again at once, without the video.

| Endpoint | Result |
|---|---|
| `POST /v1/studio/projects/{projectId}/analyze` | `202`. Queues the analysis; `analysisState` of the project shows the progress. `409` without a review video, during a stitch, an analysis or a re-attribution, or if a source clip lies in a temp folder as above. `503` if an API key is missing. |
| `DELETE /v1/studio/projects/{projectId}/analyze` | `204`. Cancels the analysis, if there is one; the previous draft stays. `409` if it was started with `studio-analyze`, if it has not stopped within 10 seconds, or if its draft was saved in that very moment. |
| `GET /v1/studio/projects/{projectId}/draft` | The draft with the events of both teams. `404` before the first analysis. |
| `POST /v1/studio/projects/{projectId}/reattribute` | `200` with the updated draft. `404` without a draft, `409` during an analysis, if the players were changed meanwhile, or if the draft does not fit the project any more. |
| `GET /v1/studio/projects/{projectId}/events/{eventId}/crop-sheet` | JPEG with the numbered cap crops of the player, for `<img>` with `?token=...`. `?retry=true` returns the crops of the second player that was tried. `404` if there are none, see `hasCropSheet` and `hasRetryCropSheet`. |

The body of `/analyze` is optional, and so are its fields:

| Field | Meaning |
|---|---|
| `skipPass2` | `true` finds the events but not the players of the open play. |
| `homeCapColorHint` | `white` (default) or `blue`. Only used without a protocol, which knows the cap colors itself. |
| `period1HomeDefendedSide` | `left` or `right`: the goal that the home team defends in period 1. It reveals mistaken teams, because the model recognizes the goal of a shot better than the cap color. Without the field the line-ups at the swim-offs tell the side. |
| `executionMode` | `interactive` (default) or `batch`: half the price, but the answers may take hours, see [Batch mode](#batch-mode-291). |

**How the analysis works**

1. Gemini watches the review video once, in 720p chunks at 4 fps, and reports physical actions by cap color (`white` or `blue`), with no team in mind.
2. The cap colors turn every action into events of the two teams. Five pairs count for both: `Goal` and `Goal Conceded`, `Shot on Goal` and `Save` (only when the goalkeeper stopped the ball, not the post), `Shot Blocked` and `Field Block`, `Sprint Won` and `Sprint Lost`, `Penalty Committed` and `Penalty Earned`. The two events refer to each other with `mirroredEventId`. A `single_team` project only gets the events of `singleTeamSide`.
3. The rows of the protocol are placed on the video, see below. A fast model looks again for the exclusions, penalties and timeouts whose time is only estimated.
4. The detector tracks the player of every open-play event in the review video. The cap crops are cut from the original 4K or 6.2K clip, all crops of one player with a single FFmpeg call, or from the review video if the clip is not on disk.
5. The cap readings are matched with the players who were in the water.

An action at a goal that does not fit its cap color gets the review reason `ACTING_TEAM_UNCERTAIN`. If the cap color was not recognized, the goal tells the team (`ACTING_TEAM_DERIVED_FROM_GOAL_SIDE`).

There is no verification pass as in the single-team analysis: with a protocol the disputed goals are already decided. The settings of the detector, the cap resolver and the Gemini budget are the same as for the single-team analysis.

**Events of the protocol**

- Every confirmed row becomes an event with its exact clean time (`normalizedMatchTimeSec`, `isNormalizedTimeLocked = true`) and its player. Neither is ever changed by a re-attribution. A row with an unreadable clock has no clean time; it lies between its neighbors and gets `PROTOCOL_CLOCK_UNREADABLE`.
- The rows are matched with the video in their order, by what was seen, by the whistles, and by how fast the clean time runs between them. A row that was not clearly recognized gets an estimated time and the review reason `PROTOCOL_TIME_INTERPOLATED`.
- For estimated exclusions, penalty fouls, missed penalties, red cards and timeouts, `GEMINI_VERIFIER_FAST_MODEL` (or `GEMINI_PASS2_MODEL`) then watches a short clip with sound around the estimate. The clip never reaches a neighboring row whose time is known, so the order of the protocol stays. A confident answer gives the row its exact time and removes `PROTOCOL_TIME_INTERPOLATED`; otherwise, and after any error, the estimate stays. `diagnostics.protocolRefinedCount` counts the found rows, and `diagnostics.geminiUsage.verifier` has the cost.
- A protocol names the player who fouled, never the one who earned the foul. Every exclusion and penalty foul of a dual-team project therefore also gets its `Exclusion Earned` or `Penalty Earned` for the other team, at the same moment and the mirrored place. The two events refer to each other with `mirroredEventId`. The second one needs a review. It is not an event of the protocol (`source` is `visual`, without `protocolRowIndex`), so it can be deleted on its own. If the video did not show who was fouled, it has the review reason `PROTOCOL_EARNED_FOUL_DEFAULT`. Rows outside the video get no second event.
- A goal stoppage that Pass 1 reported without its end is kept: it ends at the first play after it, and the end needs a review. It stays dropped when play goes on too soon for a stoppage.
- A row that the recording does not show gets `videoTimeSec = null` and `OUTSIDE_VIDEO_COVERAGE`. Its `eventTimestamp` still keeps the order of the match.
- A goal that only the video shows is dropped, together with its stoppage (`protocolDroppedFalseGoals`, `prunedGoalStoppages`). The same applies to exclusions, penalties, red cards and timeouts (`protocolDroppedVisualEvents`), except when a mark on the roster may explain them: such a foul stays with `MATCHES_UNPLACED_ROSTER_HINT`, and the player with the mark comes first among its candidates.
- The goals of the protocol also show which team defends which goal. If they clearly contradict `period1HomeDefendedSide` or the line-ups, they win, and `diagnostics.warnings` reports `ORIENTATION_CORRECTED`.
- `unplacedRosterHints` of the protocol are repeated in the draft. They never create an event. If such a mark is an error of the secretary, save its player in the project: `"dismissedRosterHints": [{ "capColor": "blue", "capNumber": 7, "reason": "..." }]`. The hint is then ignored by the next analysis and leaves the draft with the next re-attribution. A dismissal does not make the draft stale.

Without a protocol the draft only has the events that were seen, and doubtful goals are marked for review.

**Places on the field and in the goal**

- `locationX` / `locationY` and `shotLocationX` / `shotLocationY` follow the [coordinate contract](../../README.md#81-canonical-field--shot-map-coordinate-contract) of TTA. They are rough proposals of Pass 1 for the reviewer, or `null` if the model could not tell. Only events with `isShot` have a place on the shot map.
- Some places follow from the rules and replace what was seen: a penalty throw is taken 5 m from the goal (`80`, `50` on a field of 25 m, and `20`, `50` for the other team), and a swim-off ends in the middle (`50`, `50`).
- The other team sees the same place as `(100 - x, 100 - y)`, and the place on the shot map is the same for both teams. The `eventDefinitionPairs` of the snapshot tell which events share their places: `syncFieldMirrored` for the field and `syncShotLocation` for the shot map. In water polo `Field Block` and `Shot Blocked` share neither, because the blocking player may be far from the shooter.
- The video reports a `Turnover` and the `Steal` behind it as two actions without a link. Events of a pair with `inferByProximity` share their place on the field if they belong to different teams and are at most 2 s apart. Each must be the closest possible partner of the other.

**Players in the water**

- A player is in the water while one of the project's `presences` covers the moment. If a team has no presences in a period, its whole lineup counts.
- A foul with `penaltyDurationSeconds` in the snapshot's `eventDefinitions` keeps its player out for that long, measured in active play time. In water polo this is the `Exclusion`. A foul without that value keeps nobody out.
- The player may return earlier: after a goal of the other team, or as soon as the player's own team wins the ball. A goal of the other team is its positive event with a `score`, or a negative one of the player's team (`Goal Conceded`, `Own Goal`). The ball is won by an event of the player's team with `possessionChange` `Gained` (`Steal`, `Sprint Won`), or by one of the other team with `Lost` (`Turnover`, `Offensive Foul`, `Bad Pass`, `Ball Under`, `Sprint Lost`), in the same period and later than the exclusion. An event with the same timestamp as the exclusion does not end it. A `Save`, `Shot Blocked` or `Missed Shot` does not end it either, because the attackers often keep the ball with a corner throw or a rebound.
- A player with a red card, or with the maximum of personal fouls, does not return.
- The cap reading only confirms a player who was in the water and may play the role of the event. All others stay in review with up to seven candidates.
- `Goal Conceded` and `Save` go to the goalkeeper of the period (`goalkeepersByPeriod`). If that player was excluded or disqualified, the event gets `GOALKEEPER_EXCLUDED_OR_DQ` and the other goalkeeper in the water, if there is one. Without an entry for the period the lineup decides, as in [Goalkeeper attribution](#goalkeeper-attribution).
- A timeout has no player in the protocol, but TTA needs a `matchLineupId`: it is the goalkeeper in the water, else the captain, else the field player with the lowest cap number.
- `offCameraSubstitutionWarnings` lists protocol events of players who were on the bench (`ON_BENCH`), excluded or disqualified at that moment. Usually the camera missed a substitution.
- `visualSubstitutionHints` lists events in which the video clearly shows a cap of the team that was on the bench by the entered presences (`VISUAL_CAP_ON_BENCH`, confidence of at least 0.85). A cap number that two players of the lineup share gives no hint. It is only a hint: the event stays open until somebody corrects the presences. Every re-attribution brings the list up to date.

**Re-attribution**

```json
{
  "presences": [ { "...": "as in the project" } ],
  "goalkeepersByPeriod": { "1": { "homeGoalkeeperLineupId": "...", "guestGoalkeeperLineupId": "..." } },
  "homeCaptainLineupId": "...",
  "guestCaptainLineupId": "...",
  "rescanUnresolvedCrops": false
}
```

The fields in the body are saved in the project first, as with `PATCH`; the whole body is optional. Then all events are attributed again from the stored cap readings. This takes a fraction of a second, costs nothing and never opens a video. Every call increments the `revision` of the draft.

With `rescanUnresolvedCrops` the cap resolver also reads the saved crops again (paid Gemini requests), with only the players in mind who were in the water. It skips events of the protocol and events whose stored reading already names one of these players with confidence. A crop is not read twice: if the same model has read it before with at least the same players in mind, that reading stays (`modelName` of the reading). Another model, a player who was not considered then, or a reading of an older version leads to a new request. `diagnostics.rescannedCropCount` is the number of crops read by the last call. Both readings are kept, so the first one counts again if a presence is corrected later. Crops that cannot be read are listed in `diagnostics.attributionWarnings`. If somebody changes the presences, the goalkeepers or the captains while the crops are read, the draft stays as it is and the answer is `409`: send the request again.

`diagnostics.geminiUsage` adds the requests of every rescan to those of the analysis. `diagnostics.pass2Runs` lists them one by one, each with its own model and the price at that time.

#### Batch mode (#291)

With `"executionMode": "batch"` all Gemini requests of the analysis go through the Batch API, which costs half as much. Google answers within 24 hours, often much sooner. The results are made in the same way as in an interactive analysis.

1. **Pass 1:** the chunks without a stored answer are uploaded and become one batch job. Every good answer is stored at once in `_pass1_cache`.
2. **Protocol rows with an estimated time:** the clips of all rows become one job. If it fails, the estimates stay.
3. **Cap numbers** (only with `CAP_RESOLVER_PROVIDER=gemini_crop_grid`): first the players of both teams are tracked, then all their crops are read together, in jobs of at most 10 MB. Players whose cap has the wrong color are replaced, and the crops of the replacements become one more job.

`analysisState` tells what the analysis waits for: `executionMode`, `batchStage` (`pass1`, `protocol_refiner`, `pass2` or `pass2_retry`), `batchJobName`, `batchJobState` (the state at Google, e.g. `JOB_STATE_RUNNING`), `batchSubmittedAt` and `batchLastPolledAt`.

- **Restarts:** the jobs are remembered in `batch_state.json` of the project. After a restart of the service the analysis goes on with the same jobs, and nothing is paid for twice. The same happens if an analysis has failed and is started again in batch mode, as long as the review video, the models and the prompts are the same. There is one exception: if the creation of a job fails without a clear answer, such as a timeout of `batches.create`, Google may have accepted the job although its name never arrived here. The service does not repeat such a request by itself. Before you start the analysis again, look for that job at Google (`client.batches.list()` of the Gemini API) and cancel it, or the same work may be charged twice.
- **Failures:** nothing is ever asked again at the full price. If some chunks have no usable answer, the analysis fails, and the next one only asks for these. Crops without an answer are read by the local OCR if it is installed as the fallback; otherwise their events stay in review.
- **Cancelling** also cancels the job at Google and deletes the uploaded videos. What Google had answered by then is charged. If Google does not confirm the cancellation, the job stays in `batch_state.json`, and the next cancellation or batch analysis tries again. An analysis in `interactive` mode gives up the batch jobs of an earlier one as well.
- The worker waits for the jobs, so the analyses of other projects stay in the queue until then.
- The budget `GEMINI_MAX_CALLS_PER_JOB` is checked before a job is submitted. The costs are only known when it has ended.

**Good to know**

- `analysisState.isStale` tells that the protocol, the match data, the team mode or the review video have changed since the analysis. The draft can still be read and re-attributed; only another team mode, other teams or missing event definitions need a new analysis (`409`).
- One analysis runs at a time, other projects wait in the queue. Presences, goalkeepers and captains can be entered meanwhile and are used at the end.
- A running Gemini request cannot be interrupted. Cancelling may therefore answer `409` first; the state becomes `cancelled` when the answer has arrived.
- An analysis interrupted by a restart is reported as `failed` and has to be started again, unless it waits for [batch jobs](#batch-mode-291). The previous draft stays.
- The answers of Pass 1 are kept in `_pass1_cache` until the draft is saved. After a failure, a cancellation or a restart the next analysis only pays for the missing ones (`diagnostics.pass1CachedChunks`). They count as long as the review video, the model, its thinking level, the chunks and the prompts are the same. A new review video deletes them.
- A new draft or revision replaces the old one only when everything that belongs to it is saved. If the drive is full, for example, the old one stays in use.
- API keys never appear in the error messages or the logs.

**From the terminal**

```powershell
# Analyze a stitched project (paid Gemini requests, and Roboflow unless a local detector is set)
tta-video-analyzer studio-analyze --project-id "<projectId>" --period1-home-defended-side left --json-out .\draft.json

# Attribute the players again; the presences are a JSON array, or an object with "presences"
tta-video-analyzer studio-reattribute --project-id "<projectId>" --presences-json .\presences.json --rescan-unresolved-crops
```

`studio-analyze` also takes `--skip-pass2`, `--home-cap-color` and `--execution-mode batch`; Ctrl+C cancels it, together with its batch jobs. A command that was killed goes on with its batch jobs when it is started again in batch mode. Both commands accept `--projects-dir` and `--env-file`, print a summary, and refuse a `--json-out` inside the project folder, over a source clip, or over a clip that the current review video was made of. Exit codes: `0` success, `1` the analysis failed or was cancelled, `2` unusable input or a missing API key.

---

## Performance, Resilience & Gemini Configuration

All values are environment variables (see `.env.example`). Defaults target a single 60-75 minute 4K match on **Gemini Paid Tier 1**; the last column lists the suggested **Free Tier** values.

| Variable | Default | Free Tier note |
|---|---|---|
| `GEMINI_PASS1_MODEL` / `GEMINI_VERIFIER_MODEL` / `GEMINI_PASS2_MODEL` | `gemini-4-hydrogen` / `gemini-4-hydrogen` / `gemini-3.8-flash` | same |
| `GEMINI_VERIFIER_FAST_MODEL` (anchors and non-goal, non-conflicting events; empty / `none` / same as `GEMINI_VERIFIER_MODEL` = single-model verifier) | `gemini-3.8-flash` | same |
| `GEMINI_PASS1_THINKING_LEVEL` | `LOW` | unset if the model has no thinking field |
| `GEMINI_VERIFIER_THINKING_LEVEL` | `LOW` (unset = model default budget, ~10k thought tokens per batch) | same |
| `GEMINI_VERIFIER_FAST_THINKING_LEVEL` | `LOW`; resolves to none when unset with `GEMINI_VERIFIER_FAST_MODEL=gemini-3.5-flash-lite` | same |
| `GEMINI_PASS2_THINKING_LEVEL` | `LOW` (`gemini-3.8-flash` rejects `MINIMAL`); resolves to none when unset with `GEMINI_PASS2_MODEL=gemini-3.5-flash-lite`; an explicit value, including `none`, is kept | same |
| `GEMINI_PROTOCOL_MODEL` (paper protocol scanner; uses the RPM of the enabled slots with the same model, otherwise `GEMINI_PASS1_RPM`) | `gemini-4-hydrogen` | same |
| `GEMINI_PROTOCOL_THINKING_LEVEL` | `LOW`; resolves to none when unset with `GEMINI_PROTOCOL_MODEL=gemini-3.5-flash-lite` | same |
| `PASS2_CAP_OCR_PROMPT_MODE` | `strict` (null abstention instead of guessing; `default` restores the pre-#210 prompt) | same |
| `GEMINI_PASS1_RPM` (shared by Pass 1 and the verifier) / `GEMINI_VERIFIER_FAST_RPM` / `GEMINI_PASS2_RPM` (one pacer per model: the lowest rate of the slots sharing a model applies) | `10` / `120` / `120` | `5` / `15` / `15` |
| `GEMINI_MAX_RETRIES`, `GEMINI_RETRY_BASE_SEC` | `6`, `5.0` | same |
| `GEMINI_MAX_CALLS_PER_JOB` (floor; see duration scaling) | `120` | `20` |
| `GEMINI_MAX_ESTIMATED_COST_USD` (floor; see duration scaling) | `3.00` | `0.50` (or empty = unlimited) |
| `GEMINI_MAX_CALLS_PER_VIDEO_MINUTE` | `6.0` | `0` (no scaling) |
| `GEMINI_MAX_COST_USD_PER_VIDEO_MINUTE` | `0.12` | `0` (no scaling) |
| `PASS1_MAX_CONCURRENCY` | `3` | `1` |
| `VERIFIER_ENABLED` | `true` | `false` to save calls |
| `VERIFIER_MAX_CANDIDATES` (events + anchors verified per job; the rest stay `UNVERIFIED`; floor) | `80` | `20` |
| `VERIFIER_MAX_CANDIDATES_PER_VIDEO_MINUTE` | `5.0` | `0` (no scaling) |
| `VERIFIER_BATCH_SIZE` (clips per Gemini call, 3-5) | `4` | `5` |
| `VERIFIER_MAX_CONCURRENCY` (batches of both tiers; the strong tier shares the Pass 1 RPM pacer; 2 overlaps clip cutting with network waits) | `2` | `1` |
| `PASS2_PHASE_A_MAX_CONCURRENCY` / `PASS2_PHASE_B_MAX_CONCURRENCY` | `4` / `4` | `1` / `1` |
| `PASS2_BATCH_SIZE` (events per Phase A -> Phase B batch) | `48` | `48` |
| `PASS2_MIN_ACTOR_MARGIN` (optional `LOW_ACTOR_MARGIN` auto-confirm gate; empty = off) | off | `0.035` |
| `PASS2_REFINED_ACTOR_MATCHING` (#183 multi-frame actor matching with event-time refinement and ball-carrier evidence; on by default after the OCR Rerun #2 confirmed zero false auto-confirms; `false` restores single-frame matching) | `true` | same |
| `PASS2_SCENE_FILTER` (#204 water mask, world-static ball suppression and temporal ball selection; thresholds live in the sport profile) | `true` | same |
| `PASS2_TIME_ANCHORING` (#205 ball-release time anchoring before actor matching; independent of `PASS2_REFINED_ACTOR_MATCHING`) | `true` | same |
| `DETECTOR_MAX_CONCURRENCY` (global semaphore across all Phase A tasks) | `4` | `1` |
| `DETECTOR_INPUT_WIDTH` | `1280` | same |
| `ROBOFLOW_MAX_RETRIES`, `ROBOFLOW_RETRY_BASE_SEC` | `3`, `1.0` | same |
| `FFMPEG_HWACCEL`, `FFMPEG_VIDEO_ENCODER` (Pass 1 mezzanine) | `auto`, `auto` | `none` for CI |
| `FFMPEG_EXTRACTION_MAX_CONCURRENCY` (simultaneous 4K Pass 2 decoders) | `2` | `1` |
| `FFMPEG_EXTRACTION_THREADS` (`-threads` per Pass 2 decoder, `0` = ffmpeg default) | `2` | same |
| `FFMPEG_EXTRACTION_HWACCEL` (Pass 2 hardware decode) | `none` | `none` |

**Thinking control.** A thinking level (`MINIMAL`, `LOW`, `MEDIUM`, `HIGH`) is sent per slot as `thinking_level`. When a level is unset (Pass 2: unset with `gemini-3.5-flash-lite`) the whole `thinking_config` is omitted from the request (some models, such as `gemini-3.5-flash-lite`, reject the field with HTTP 400; others reject a level: `gemini-3.8-flash` answers `MINIMAL` with HTTP 400, so Pass 2 defaults to `LOW`). `thinking_budget` is never sent and `include_thoughts` is never enabled. Automatic function calling is disabled on every `generate_content` call.

**Encoder selection.** With `FFMPEG_VIDEO_ENCODER=auto` the mezzanine encoder candidates come from `ffmpeg -encoders` in the order `h264_nvenc`, `h264_qsv`, `h264_amf`, `libx264`. An encoder that fails at runtime (a listed encoder may have no matching GPU) is dropped and the **next** candidate is tried, ending with `libx264`; failed encoders are not retried for the life of the process. The selected encoder and the mezzanine build time are logged at `INFO`.

**Keyframe-exact Pass 1 chunks.** Every encoder is asked to emit the forced keyframes as **IDR** frames (`-forced-idr 1` for `h264_nvenc`/`libx264`, `-forced_idr 1` for `h264_qsv`/`h264_amf`); without it QSV writes non-IDR I-frames that MP4 does not mark as sync samples, so `-c copy` chunks started up to a whole GOP early. As a defensive invariant, each stream-copied chunk's real video duration is probed: a chunk more than `1.0 s` longer than its nominal window is logged at `WARNING` and re-cut accurately (`libx264 -preset ultrafast`, 16 kHz mono AAC). An encoder whose mezzanine needed any re-cut is dropped for later jobs (`libx264` is never dropped). If the duration probe fails the copy cut is kept with a warning.

**Duration-scaled budgets.** Right after probing, each job's limits become `max(floor, rate x video minutes)`: calls `max(GEMINI_MAX_CALLS_PER_JOB, ceil(6.0 x min))`, cost `max(GEMINI_MAX_ESTIMATED_COST_USD, 0.12 x min)`, verifier candidates `max(VERIFIER_MAX_CANDIDATES, ceil(5.0 x min))`. A 4-minute clip keeps `120` / `$3.00` / `80`; a ~40-minute match gets about `242` / `$4.84` / `202`; a 70-minute match `420` / `$8.40` / `350`. An empty (unlimited) static limit stays unlimited. Set a rate to `0` to disable its scaling.

**Pass 1 transcode speed.** The mezzanine filter is `fps=...,scale=...` (decimate first, then downscale): on a 4K 30 fps HEVC clip, scaling every frame before dropping ~93% of them was about 4x slower. At 2 fps the encoder is never the bottleneck, so the cost is dominated by decoding the 4K source; on the 4-minute Clip 1 the mezzanine takes about 60 s on a laptop with only an Intel iGPU (QSV is picked after NVENC fails).

**Pass 2 memory.** Each concurrent 4K decoder holds roughly 1-1.7 GB with default threading and hardware surface pools, so they are throttled by their own semaphore (`FFMPEG_EXTRACTION_MAX_CONCURRENCY`) rather than by `PASS2_PHASE_A_MAX_CONCURRENCY`, which can stay higher to overlap remote detector latency. An analysis of Match Studio shares this limit between the windows of the review video and the crops of the original clips. With the defaults (2 decoders, 2 threads each, software decode) the 14-window Clip 1 benchmark peaks at about 1.2 GB for Python plus all ffmpeg processes (previously about 7 GB) with the same wall-clock time. Raw frames are read one at a time into a single reusable buffer, downscaled immediately, and only compact JPEG copies of native frames are kept until Phase A for that event finishes. Events are processed in batches of `PASS2_BATCH_SIZE`: Phase A and Phase B run per batch and each cap-crop bundle (crops plus contact sheet) is released as soon as its cap number is resolved, so peak crop memory is bounded by the batch size instead of the match length.

**Error handling (shared by Pass 1 and Pass 2).**
- Transient failures (HTTP 500/502/503/504, timeouts) and short per-minute `429`s (`retryDelay <= 60 s`, honoring the server delay) are retried with jittered exponential backoff.
- Every retry is logged at `WARNING` and a final give-up at `ERROR`, both with the slot, operation (`files.upload` or `generate_content`), HTTP status, error kind, server `retryDelay` (or `none`), and the error detail truncated to 300 characters.
- HTTP 400/401/403, daily (`PerDay`) `429 RESOURCE_EXHAUSTED`, or a `retryDelay > 60 s` get **zero retries** and open that slot's circuit breaker; later calls fail fast without touching the API.
- `GEMINI_MAX_CALLS_PER_JOB` and `GEMINI_MAX_ESTIMATED_COST_USD` are enforced per job across all slots (every attempt counts; cost is estimated from `usage_metadata` and the pricing table, and unpriced models never trip the cost limit).
- Each RPM pacer is per model and process-wide; breaker state and budget are per job.

**Pass 2 failure reasons.** Events without a cap reading carry one explicit entry in `reviewReasons` instead of a blanket `NO_PLAYER_TRACKLET_MATCHED`:

| Reason | Meaning |
|---|---|
| `NO_FRAMES_EXTRACTED` | ffmpeg returned no frames for the event window |
| `NO_PLAYER_TRACKLET_MATCHED` | no tracked player matched the Pass 1 actor hint |
| `NO_USABLE_CAP_CROPS` | the matched player had no usable cap crop |
| `CAP_RESOLUTION_API_ERROR` | the cap resolver call or response failed |
| `CAP_RESOLUTION_QUOTA_EXHAUSTED` | the Gemini quota breaker was open |
| `CAP_RESOLUTION_BUDGET_EXCEEDED` | the per-job call/cost budget was reached |

**Timers.** `diagnostics.timingsSec` keeps all earlier keys and adds `pass1Mezzanine`, `pass1ChunkSlicing`, `pass2FrameExtraction`, `pass2DetectorInference`, `pass2Tracking`, `pass2CropSelection` and `pass2CapOcr`. Pass 2 sub-stage values are cumulative seconds summed across events, so with parallel tasks they can exceed wall-clock time. `pass2DetectorInference` includes time queued on the global detector semaphore.

---

## Offline Evaluation Harness

Score a generated draft against coach-provided ground truth without any network or paid API calls:

```powershell
tta-video-analyzer evaluate --draft .\output\clip1_draft.json --labels .\eval_labels\clip1.json --tolerance-sec 5
```

Metrics (events are matched one-to-one by time within `--tolerance-sec`, closest pair first):
- **Event precision / recall**: matched events / predicted events and / labeled events.
- **Label accuracy**: matched pairs with the same `eventDefinitionId` (the canonical system event id; names and internal prompt codes are never used) / matched pairs.
- **Anchor accuracy**: labeled anchors matched by type (and period when both are known) within the tolerance / labeled anchors.
- **Cap resolution accuracy**: matched pairs whose `resolvedCapNumber` equals the label's `capNumber` / matched pairs with a labeled `capNumber` (an unresolved cap counts as wrong).

A ratio with a zero denominator is shown as `n/a`.

**Label file schema** (`GroundTruthLabels`, camelCase JSON): `clipId` (required), optional `description`, `events[]` (`timeSec`, `eventDefinitionId`, optional `periodNumber`, `capNumber`, `notes`) and `anchors[]` (`timeSec`, `type` = `PeriodStart | PeriodEnd | StoppageStart | StoppageEnd`, optional `periodNumber`). `eval_labels/sample_labels.example.json` is a documented template with placeholder values.

**Dev / holdout workflow.**
1. Copy the template to `eval_labels/clip1.json` (dev clip) and `eval_labels/clip2.json` (unseen holdout clip) and fill in the coach's labels. `eval_labels/*` is git-ignored except the example, so real labels never enter the repository.
2. Run `analyze` on each clip, then `evaluate` on each draft.
3. Tune prompts, thinking levels and thresholds against the **dev** clip only; use the **holdout** clip to confirm the changes generalize and to catch overfitting.

The default `--tolerance-sec` is **5.0 s** (the canonical tolerance).

### Full-match ground truth

Labels with `schemaVersion: "1.0-ground-truth"` (`periods`, `groundTruthEvents`, `groundTruthTimeAnchors`, `v3FalsePositiveTimeAnchors`, `v3ModelComparisons`) are scored by `video_analyzer.eval.full_match`. Unknown keys fail validation, so a renamed key never parses zero labels. Anchor `evidence` and `coachNote` text are never validated or scored.

The local (gitignored) full-match labels live at `eval_labels/full_match_ground_truth.json`, a version-independent name kept up to date after each run's review. The `v3*` keys are legacy names. `v3ModelComparisons` still drives `mapped` mode and is validated at parse time, so these keys are kept as they are.

```powershell
tta-video-analyzer evaluate --draft .\output\full_match_v3_draft.json --labels .\eval_labels\full_match_ground_truth.json
```

Optional arguments:
- `--tolerance-sec 5`: time tolerance in seconds (default `5`).
- `--match-mode mapped` or `--match-mode time`: score a single mode (default: both when the mapping resolves, else `time`).
- `--json-out .\output\full_match_v3_eval.json`: also write the full JSON report. The path must differ from `--draft` and `--labels`.

For example:

```powershell
tta-video-analyzer evaluate --draft .\output\full_match_v3_draft.json --labels .\eval_labels\full_match_ground_truth.json --match-mode mapped --json-out .\output\full_match_v3_eval.json
```

- **Match modes**: `mapped` pairs draft events through the coach's `v3ModelComparisons[].draftEventId`; `time` matches greedily by time within the tolerance, pairing same-`eventDefinitionId` events first and only then the leftovers by time alone (since #234; earlier `time` reports let a closer wrong-type neighbour steal an exact match, so re-score old drafts for apples-to-apples numbers). Each report also lists exact-type precision and recall per event type. Without `--match-mode`, both are reported when the mapping resolves against the draft, else only `time`.
- **Events**: exact type at row level and strict (`abs(dt) <= tolerance`), exact recall, real-event precision, any-label recall, exact type per ground-truth period, and period-label accuracy.
- **Auto-confirm precision** over **all** auto-confirmed draft events (unmatched ones count as wrong); **cap accuracy** accepts any value in `capNumberCandidates`.
- **Candidate cap top-1 / top-3** score what a reviewer sees on the same denominator as cap accuracy. They use the resolved cap when there is one, plus the ranked `candidateLineupIds`. A candidate counts as top-k only when at most k candidates score at least as high, so a tie across the cut-off (for example the whole roster at the fallback score) is never a hit. Cap accuracy alone stays near zero while most events are in review.
- **`isLeadToGoal`** precision and recall, plus a count of `isLeadToGoal=true` on Goal definitions (`...4f57`, `...4f72`).
- **Back-tracked causes**: events flagged `GOAL_CAUSE_BACKTRACKED`, their precision (matched to a label of the same definition) and their recall of labelled `isLeadToGoal` causes.
- **Anchors** are paired by type and time (period is a separate metric); `PeriodStart` is scored against `firstBallTouchVideoTimeSec` with the whistle offset reported separately. The report shows anchors within 0.5 s, signed offsets per type (mean, max), and the counts of missed and false anchors. Every false and missed anchor is also listed with its time, type, period and, for false anchors, the pipeline provenance tags found in its evidence (`STOPPAGE_END_INFERRED`, `VERIFIER_RETIMED`, `STOPPAGE_END_POSSIBLY_EARLY`, …).
- **Review reasons**: how many draft events carry each review reason.

### Period segmentation replay

Period numbers are assigned chronologically after verification: the surviving `PeriodStart`/`PeriodEnd` anchors are ordered by time (raw Gemini period labels are ignored), a missing boundary is inferred from its neighbouring period and flagged `PERIOD_BOUNDARY_INFERRED`, and no emitted period can have zero active play time. `replay-periods` re-runs that stage on an existing draft, fully offline:

```powershell
# Draft anchors as they survived verification.
tta-video-analyzer replay-periods --draft .\output\full_match_v3_draft.json --labels .\eval_labels\full_match_ground_truth.json --draft-out .\output\full_match_v3_replayed.json
# Oracle: the labelled PeriodStart/PeriodEnd pairs replace the draft anchors.
tta-video-analyzer replay-periods --draft .\output\full_match_v3_draft.json --labels .\eval_labels\full_match_ground_truth.json --oracle --draft-out .\output\full_match_v3_oracle.json
```

It prints observed versus inferred boundaries and each period's active time and clean-time factor `K` (`--json-out` writes the summary). Score the written draft with `evaluate`. `--periods-count` (default `4`) and `--period-minutes` (default `8`) describe the match.

### Match orientation and polarity repair

Teams change ends at half-time (water polo: `endsSwapAfterPeriod = 2`), so the analyzer resolves ONE match-level bit, the goal the tracked team defends in period 1, and derives every period from it. Resolution order:

1. The runtime hint `period1DefendedSide` (`--period1-defended-side`), authoritative and free.
2. Sprint line-up detection: the frames at +3/+5/+7 s after every `PeriodStart` are read from the local mezzanine by accurate seek (ffmpeg, no API call); tracked versus opponent cap-color pixel mass in the left and right water strips gives a score per period, and the periods are combined under the swap rule, weighted by score.
3. Per-chunk Pass 1 directions break a line-up tie only; they never decide alone (a label vote picks the wrong side on v3).

The verifier prompt states the resolved defended and attacked goal for each event's period, and the Pass 2 goalkeeper side gate uses it. After verification, period segmentation and the dead-time filter (which judges the verified labels, since its grace depends on the event type), an event whose absolute `poolZoneHint` (`left_goal`, `right_attack_zone`) contradicts the orientation is repaired: `Save` <-> `Shot on Goal`, `Goal` <-> `Goal` conceded, `Field Block` <-> `Shot Blocked`, `Penalty Earned` <-> `Penalty Committed` (#265), and a `Missed Shot` or `Penalty Missed` (#275) at the tracked team's own goal is dropped. Opposite-polarity goal twins within 1 s keep the twin consistent with the orientation. Each repair is listed in `diagnostics.orientation.repairs` and the repaired event carries `ORIENTATION_POLARITY_REPAIRED`. Without a resolved orientation, the draft warns `ORIENTATION_UNRESOLVED`, side-dependent logic keeps the Pass 1 behaviour and side-dependent events with an absolute zone are flagged for review.

`replay-orientation` re-applies the orientation to an existing draft, fully offline:

```powershell
# Oracle: labelled periods, then the labelled period-1 side.
tta-video-analyzer replay-orientation --draft .\output\full_match_v3_draft.json --labels .\eval_labels\full_match_ground_truth.json --oracle-periods --oracle-orientation --draft-out .\output\full_match_v3_oriented.json
# A known side, on a draft whose periods are already chronological.
tta-video-analyzer replay-orientation --draft .\output\full_match_v3_oracle.json --period1-defended-side left --draft-out .\output\full_match_v3_oriented.json
```

Pass `--snapshot <MatchSnapshot.json>` to take relabel targets from the full snapshot catalog, as the live pipeline does; without it only definitions already present in the draft can be relabel targets, and an event whose counterpart is missing is flagged `ORIENTATION_COUNTERPART_MISSING` instead. A relabel that changes the acting player (for example scored <-> conceded goal) clears the event's lineup attribution. The anchors are verified before the events, so each event's verifier prompt states the resolved side of its period placed on the verified anchors (it is withheld only when keeping or dropping the candidate events as boundary evidence would change the period, or while the orientation is unresolved); the per-chunk Pass 1 direction is never stated. If the provisional starts are closer than a nominal period (a likely false start), line-ups are not read.

### Verifier relabel policy, clip windows and goal-stoppage cross-check

The clip verifier runs in two phases: the anchors first, then (after a period segmentation of the verified anchors) the events with the resolved side of their own period.

* **Relabel over drop.** The prompt asks for `relabel` whenever an allowed confusable counterpart fits the clip, and a `drop` that still names an allowed target is applied as that relabel. Confusable sets (UUID-keyed): `Shot on Goal` <-> `Shot Blocked` <-> `Missed Shot` <-> `Penalty Missed`, `Steal` <-> `Save`, `Goal` <-> `Goal` conceded, `Sprint Won` <-> `Sprint Lost`.
* **Per-role clip windows** (sport profile constants): goals t-3..t+12 s (the centre restart is visible), Steal / Save / Turnover / Bad Pass / Ball Under / Counter-attack Stopped / Sprint Won / Sprint Lost t-3..t+4 s, other events t-3..t+2 s; `PeriodStart` t-2..t+12 s, `StoppageStart` t-2..t+8 s (#211: the verifier sees whether play continues), `StoppageEnd` t-3..t+15 s, other anchors t-2..t+3 s. The logged clip budget lists the extra seconds of each anchor type against the generic window (`Anchor window deltas: StoppageStart N x +5.0s = ...`).
* **Anchor re-timing.** A `StoppageEnd` or `PeriodStart` may get a `retime` verdict with a forward `retime_offset_sec`: at most 30 s, inside the clip and 0.5 s before the next anchor. An out-of-bounds retime keeps the anchor at its time, unverified and flagged (`VERIFIER_RETIME_REJECTED`). Stoppage ends of pairs shorter than 15 s (`STOPPAGE_END_POSSIBLY_EARLY`) are always sent, even above `VERIFIER_MAX_CANDIDATES`.
* **Stoppage clock rule (#211).** The game clock stops only on a referee whistle for a goal, a team timeout, a penalty award, a technical delay (injury, lost cap, goal or equipment fix, referee review) or the end of a period. Free throws, corner throws, goal throws and exclusions never stop it. The rule is the profile's `StoppageClockRule`, rendered into both the Pass 1 and the verifier prompts. Those prompts also tell the real restart whistle (the ball put back in play) apart from call-back, substitution-hurry and premature whistles, and list the penalty and timeout cues. Every `StoppageStart` carries a `stoppage_reason` from one enum (`goal`, `timeout`, `penalty`, `technical`, `period_end`, `exclusion`, `free_throw`, `corner_throw`, `goal_throw`, `other_whistle`). A `StoppageStart` whose Pass 1 reason never stops the clock is ignored before pairing (`STOPPAGE_REASON_NOT_CLOCK_STOPPING`). One whose verifier reason never stops the clock is dropped even on a `keep` verdict, and its orphaned `StoppageEnd` is pruned. A kept start takes the verified reason. A missing reason (results from before #211) changes nothing.
* **Goal-stoppage cross-check.** A goal's own stoppage starts within 1 s before to 5 s after the goal. When the verifier dropped that `StoppageStart` or its `StoppageEnd`, or kept the start with a `stoppage_reason` that never stops the clock (#211), the goal is dropped (rejection confidence >= 0.8) or sent to review (`GOAL_WITHOUT_STOPPAGE`).
* **Orphaned stoppage starts.** A `StoppageStart` whose `StoppageEnd` was dropped is normally closed with an inferred end 15 s later (`STOPPAGE_END_INFERRED`). When the verifier saw live play at that dropped end (`isLivePlay = true`, confidence >= 0.8, within the 15 s of the start), the stoppage never happened: the start is dropped instead (`STOPPAGE_START_CONTRADICTED_BY_LIVE_PLAY`), so no fake interval removes events as dead time or blocks goal links. A low-confidence or later live-play end keeps the inference.
* **Clip budget.** Before verification the expected clip seconds, tokens and cost are logged (`Verifier clip budget: ...`); a draft warning `VERIFIER_CLIP_BUDGET_EXCEEDED` is added only when the estimate exceeds the remaining job budget. Both tiers are priced at their own model; `replay-goal-stoppages` does the same for drafts that name a `verifierFastModel`.

#### Post-refinement goal check (#233, #236)

The cross-check runs before the anchor refinement, which drops stoppages shorter than 7 s (`STOPPAGE_TOO_SHORT`). Every goal is therefore checked once more against the refined anchors of its period, before the dead-time filter, goal linking and Pass 2. In the same window (1 s before to 5 s after the goal), the first match decides:

| What is in the goal window | Goal | Reason |
|---|---|---|
| A `PeriodEnd` (buzzer-beater) | kept | – |
| A stoppage of at least 15 s, or one still open | kept | – |
| A stoppage of 11 s to under 15 s | kept, sent to review | `SHORT_GOAL_STOPPAGE` |
| Only stoppages under 11 s | dropped | `GOAL_WITHOUT_STOPPAGE` warning naming `SHORT_GOAL_STOPPAGE` |
| Only stoppages the refinement dropped | dropped | `GOAL_WITHOUT_STOPPAGE` warning naming `STOPPAGE_TOO_SHORT` |
| Nothing, while the match has other stoppages | kept, sent to review | `GOAL_WITHOUT_STOPPAGE` |

With several stoppages in the window, the longest decides. A goal dropped for a stoppage under 11 s takes that stoppage with it only when its `stoppage_reason` is `goal` and no surviving goal shares it (`REJECTED_GOAL_STOPPAGE_DROPPED`). The two durations are the profile's `GoalStoppageRules.min_goal_stoppage_sec` and `suspect_goal_stoppage_sec`; `0` disables a rule, which is the default for other sports.

A short or refinement-dropped stoppage drops its goal only when the verifier confirmed the stoppage end (a `keep` or an accepted `retime`); otherwise (`VERIFIER_ENABLED=false`, a skipped clip or a failed verification) the goal is kept and sent to review with `SHORT_GOAL_STOPPAGE` or `GOAL_WITHOUT_STOPPAGE`, and no stoppage is removed.

After the match orientation is final, the optional `--final-score` is compared with the remaining goals (`FINAL_SCORE_MISMATCH`). Replaying a draft with a corrected score removes that reason where it no longer applies, but never clears `needsReview`. The draft's `events` are then sorted by video time, and the `event_NNN` debug files follow that order.

`replay-goal-stoppages` applies the cross-check, the post-refinement check, the optional final-score check and the event order to an existing draft, estimates its clip budget and scores the goals against a full-match ground truth, fully offline:

```powershell
tta-video-analyzer replay-goal-stoppages --draft .\output\full_match_v5_draft.json --debug-dir .\debug\full_match_v5 --labels .\eval_labels\full_match_ground_truth.json --final-score 5-7 --draft-out .\output\full_match_v5_goal_stoppages.json
```

With the run's `--debug-dir`, the judgements and their confidences come from `verifier/verdicts.json`. Older drafts have no verdict artifact, so the judgements are rebuilt from the draft's stoppage anchors and verifier warnings; a dropped anchor's confidence was not recorded there, so it is the explicit `--assumed-drop-confidence` (default `1.0`) and is reported in the summary. The verdicts also supply the stoppage reasons, which the draft does not carry: without them, or with verdicts from before #211, the stoppage of a dropped goal stays in the draft. They also tell which stoppage ends were confirmed, so the post-refinement check drops goals only with a `--debug-dir` that holds `verifier/verdicts.json`; without it, that check keeps those goals and sends them to review. Stoppages dropped as `STOPPAGE_TOO_SHORT` are rebuilt from the draft's warnings. When a goal or a stoppage is removed, `isLeadToGoal` is linked again on what is left.

`replay-anchors` re-applies the post-segmentation anchor refinement (stoppage plausibility, first-touch `PeriodStart`); with the run's `--debug-dir`, it first removes every inferred stoppage whose dropped end `verifier/verdicts.json` judged live play, fully offline:

```powershell
tta-video-analyzer replay-anchors --draft .\output\full_match_v4_draft.json --debug-dir .\debug\full_match_v4 --labels .\eval_labels\full_match_ground_truth.json --draft-out .\output\full_match_v4_anchors.json
```

The live-play contradiction is replayed only from saved verifier verdicts: without `--debug-dir`, or when it holds no `verifier/verdicts.json`, `replay-anchors` skips it and keeps every inferred stoppage.

### Post-verification near-duplicate suppression (#203)

Pass 1 deduplication merges only cross-chunk events with the same label and matching hints. Two cases therefore reach the draft twice: the same action seen twice in one chunk, and an action reported once with a relative zone (`opponent_goal_area`) and once with an absolute one (`right_goal_area`). A step after the goal-stoppage cross-check, and before goal back-tracking and goal linking, removes these duplicates:

* **Same definition.** Two verified events of the same definition within 1.5 s are one action, across or within chunks.
* **Shot outcomes.** `Shot on Goal` / `Shot Blocked` / `Missed Shot` / `Penalty Missed` within 1.5 s collapse to the better verdict.
* **Save / Steal guard.** A goalkeeper `Save` and a field player's `Steal` of the rebound about 1 s later are two real actions. The pair collapses only when both events are in the same Pass 1 label-conflict group and at most 0.5 s apart. No other pair of different definitions is ever merged.
* **Zones.** Relative zones are resolved through the side the tracked team defends in the event's period: `opponent_goal_*` is the attacked goal and `tracked_goal_*` the defended one. Events at different goals never merge. A relative zone whose side is unresolved matches only the same relative zone.

The event with the higher verifier confidence is kept, then the earlier one. `UNVERIFIED` events are never touched. Each removal adds a `DUPLICATE_SUPPRESSED` warning with the kept event's draft id. The windows and pairs live in the sport profile (`duplicate_suppression_rules`), keyed by system definition ids.

`replay-duplicates` re-applies the step to an existing draft, fully offline. The period sides come from the draft's `diagnostics.orientation`, or from `--period1-defended-side`. With `--debug-dir`, the run's label-conflict groups gate the Save / Steal pair, and each event gets back the goal side Pass 1 observed, which the draft does not carry. Without it, every Save / Steal pair is kept and only zone hints place events at a goal; the replay prints this limitation. Events created by goal back-tracking are skipped: in the pipeline they appear after the step.

```powershell
tta-video-analyzer replay-duplicates --draft .\output\full_match_v4_draft.json --debug-dir .\debug\full_match_v4 --draft-out .\output\full_match_v4_dedup.json --json-out .\output\full_match_v4_dedup_summary.json
tta-video-analyzer evaluate --draft .\output\full_match_v4_dedup.json --labels .\eval_labels\full_match_ground_truth.json --match-mode time
```

### Pass 1 prompt rules, clip context and goal back-tracking

* **Prompt rules (water polo).** An `Exclusions` block describes the long whistle, the arm signal toward the re-entry corner and the excluded player swimming to the re-entry area; it separates `Exclusion` (tracked player excluded) from `Exclusion Earned` (opponent excluded), and says that an exclusion is never a `Save` or a goal and never a stoppage pair. An opponent shot that misses the tracked team's goal is never a `Save`, conceded `Goal` or `Steal` unless a tracked player touches the ball; it is reported with `acting_team = "opponent"`, which the deduplicator drops. The anchor cues say that the period clock starts at the first ball touch (Pass 1 still reports the sprint whistle, which the #177 resolver moves) and that `StoppageEnd` is the restart whistle that resumes play, not the first whistle after a goal.
* **Absolute `goal_side`.** Every Pass 1 event reports the goal nearest the action, `left` / `right` / null (any other value fails schema validation). The polarity repair, the `GOAL_SIDE_INCONSISTENT` gate and the goalkeeper side check use it before an absolute `pool_zone_hint`; relative zones never name a side. `goal_side` is internal and not part of the draft contract.
* **Clip context.** Each chunk prompt states the chunk's absolute time range (context only, `time_sec` stays clip-relative), the period that the #175 segmentation of earlier chunks' anchors places it in, and, with a `period1DefendedSide` runtime hint, the defended goal per period. Chunks run in parallel, so chunk *i* only sees chunks `0 .. i - PASS1_MAX_CONCURRENCY` and the prompt says "this period or a later one" when they end before the chunk starts. The prompts therefore depend only on the concurrency setting, never on thread timing. Pass 1 no longer re-detects the direction in every clip when an orientation is stated.
* **Goal back-tracking.** After event verification and the goal-stoppage cross-check, every surviving goal gets one clip (t-10..t+1 s) asking which tracked-team action caused it. The answer must be one of the goal's #178 eligible causes (same polarity) with a time before the goal. A candidate with that label within 2 s is confirmed; otherwise a tracked-team candidate is created and flagged `GOAL_CAUSE_BACKTRACKED`. Answers below 0.6 confidence, outside the list or not before the goal change nothing. The #178 linker then decides the link as usual. The cost is part of the logged clip budget (`Plus N goal back-tracking clip(s) ...`), logged again before the clips run, and they are skipped with `GOAL_BACKTRACK_BUDGET_EXCEEDED` when they do not fit the remaining budget. Outcomes are written to `verifier/goal_causes.json` under `--debug-dir`.
* **Null-first back-tracking prompt (#213).** `cause_prompt_code: null` is the default answer: a cause is named only when a clear, directly visible eligible tracked-team action caused the goal. The prompt lists the null cases (for a scored goal, a solo 1v1 drive with no setup pass; a direct free-throw shot, a rebound put back in, no visible eligible action). Each clip header keeps the goal's full eligible list and adds the profile's visual criteria for its causes (`SportProfile.goal_cause_guidance`). Because the eligible causes share the goal's polarity, scored-goal criteria (`Assist`, `Exclusion Earned`) only reach scored goals and conceded-goal criteria (`Exclusion`, `Player Beaten`, `Turnover` / `Bad Pass`) only conceded goals.
* **Actor boxes from the verifier (#213).** Verifier verdicts and back-tracking answers may return `actor_bbox_normalized` and a clip-relative `actor_time_sec`. A malformed box is discarded (`pass1/bbox.py`). An actor-changing relabel (for example `Save` -> `Steal`) replaces the stale Pass 1 box with the verifier's box, or with none; a same-actor verdict only fills a missing box. A created back-tracked cause gets the answer's box, and a confirmed one without a box is backfilled. The absolute `actor_time_sec` is kept on the candidate, and Pass 2 compares the box with the tracklets at that time when it lies inside the Pass 2 window (else at the anchored time, as before).

`replay-goal-causes` scores a run's `verifier/goal_causes.json` against the full-match ground truth, fully offline: status counts, the precision of the `created` causes (same definition within `--tolerance`, default 5 s), the recall of the `isLeadToGoal` labels by `created` and `confirmed` causes, `Assist` recall, how many `created` causes carry an actor box, and a per-goal breakdown. `--json` prints the report as JSON; unreadable or invalid inputs exit with status 2.

```powershell
tta-video-analyzer replay-goal-causes --debug-dir .\debug\full_match_v4 --labels .\eval_labels\full_match_ground_truth.json
```

### `isLeadToGoal` goal links

Gemini no longer reports `isLeadToGoal`. After the polarity repair and before Pass 2, `pass1/goal_linker.py` links each goal to **at most one** tracked-team cause. The cause is the nearest preceding event of the same period, after the previous goal, whose definition can cause a goal of that polarity: positive definitions for a scored goal, negative ones for a conceded goal. That cause is accepted only when it fits its class window, measured in active play time (stoppage intervals subtracted); otherwise the goal gets no link.

| Cause class | Definitions | Max active time | Stoppage in between |
|---|---|---|---|
| Live play | Player Beaten, Turnover, Bad Pass, Ball Under, Goalkeeper Error, Assist, Key Pass, Steal | 12 s | Blocks the link |
| Disciplinary | Exclusion, Exclusion Earned, Penalty Committed, Penalty Earned, Red Card | 25 s | Allowed |

`Timeout` is a team event and never a cause, so it cannot take over the link of an `Exclusion -> Timeout -> Goal` sequence.

A stoppage that starts less than 1 s before the goal, or after it, is the goal's own stoppage and never counts as intervening. Goals (`...4f57`, `...4f72`) are never flagged: a draft event that tries it fails validation with `GOAL_FLAGGED_AS_LEAD_TO_GOAL`. With `--debug-dir`, every decision is written to `pipeline/goal_links.json`.

`replay-goal-links` re-derives the flags of a draft whose periods are already chronological, and/or replays the linker on the ground-truth events and anchors, fully offline:

```powershell
tta-video-analyzer replay-goal-links --draft .\output\full_match_v3_anchors.json --labels .\eval_labels\full_match_ground_truth.json --draft-out .\output\full_match_v3_linked.json
```

The draft does not record which `StoppageStart` anchors were verified, and the pipeline ignores an unverified trailing start. Pass the run's `--debug-dir` so the replay reads `verifier/verdicts.json`; without it, every trailing start is replayed as unverified. Ground-truth events without `isPositive` take the polarity of their system definition, and events whose polarity is still unknown are left out of the linking.

### Pass 2 auto-confirm gates

Spatial actor matching reads the cap of the chosen tracklet correctly but often chooses the wrong teammate. A cap reading therefore only auto-confirms a lineup entry when none of these gates blocks it; a blocked event keeps its ranked candidates and gets `needsReview = true` with the reason below:

| Reason | Blocks when |
|---|---|
| `SHOT_ACTOR_AMBIGUOUS` | The snapshot definition has `isShot = true`, or the profile lists the event as a shot action (`Shot Blocked`, seeded with `isShot = false`; #265) |
| `CONFLICTING_EVENT_NEARBY` | Another verified event lies within 1.0 s (both events go to review) |
| `GOAL_SIDE_INCONSISTENT` | The event's absolute goal (`poolZoneHint`) contradicts the resolved match orientation; the per-chunk Pass 1 direction never decides |
| `LOW_ACTOR_MARGIN` | Optional (`PASS2_MIN_ACTOR_MARGIN`, default off): the top-2 actor scores are closer than the threshold |
| `BALL_EVIDENCE_MISSING` | Ball-action events (Turnover, Assist and the profile's other ball actions): the chosen tracklet was never near the ball (`ballBonus` 0) and, with refined matching, never held or released it (#207) |
| `NON_POSSESSION_ACTOR_AMBIGUOUS` | The event's actor neither holds nor wins the ball (`non_possession_actor_event_ids`: Sprint Lost, Player Beaten, Field Block, exclusions, penalties, offensive fouls, `Red Card` and the team-level `Timeout`), so the ball cannot tell the actor from a nearby teammate (#235). Sprint Won and Steal are not affected |

Goalkeeper-role events (Save, Goal conceded, Goalkeeper error) bypass these gates; they keep the goalkeeper side and role checks. `replay-actor-gates` re-evaluates the gates on a draft's auto-confirms from its Pass 2 debug records and scores them against a full-match ground truth, fully offline:

```powershell
tta-video-analyzer replay-actor-gates --draft .\output\full_match_v3_draft.json --debug-dir .\debug\full_match_v3 --labels .\eval_labels\full_match_ground_truth.json --oracle-orientation
```

To enable the `LOW_ACTOR_MARGIN` gate, append `--min-actor-margin 0.035`; the option is off by default. An auto-confirm whose `event_NNN_pass2.json` record is missing is reported as not evaluated, and the replay warns that it is incomplete.

### Refined actor matching (#183)

The default actor matcher scores every tracklet on the single frame nearest the Pass 1 time. `pass2/refined_matching.py` adds a re-ranking that is **on by default** (`PASS2_REFINED_ACTOR_MATCHING=true`; set it to `false` to restore single-frame matching; see [Phase 2 result and defaults](#refined-matching-phase-2-result-and-defaults)).

- **Event-time refinement:** for shot-class events, the profile's shot actions (`shot_action_event_ids`: `Shot Blocked`) and its possession events (`ball_action_event_ids`), the action time moves to the ball's motion onset or release. Since #205 the search spans the event's Pass 2 role window (see [Pass 2 role windows and time anchoring](#pass-2-role-windows-and-time-anchoring-205)), whatever the Pass 1 confidence. Two consecutive ball samples that imply more than `MAX_BALL_SPEED` (1 frame diagonal per second) are not one flight: the detection jumped to another ball-like object, so the link is cut like a sampling gap and the jump can never be an onset. Because the #205 time anchoring runs the same search, this bound applies to it as well, whether or not the flag is on.
- **Multi-frame matching:** spatial evidence is averaged over the frames in `[t - 1.0 s, t + 0.5 s]` around the refined time, instead of being read from one frame.
- **Ball-carrier evidence:** possession before release and the trajectory origin. For shots it is weighted above box proximity. Opponent tracklets are never eligible, and goalkeeper events need goalkeeper evidence. Role-attributed goalkeeper events (#180) never reach the matcher.
- **Scoring (phase 2):** the spatial and carrier weights are renormalised over the evidence channels that exist (no Pass 1 box: no spatial channel; no tracklet holds the ball: no carrier channel). The team bonus adds to a tracklet's own evidence and scales with it (full at `TEAM_BONUS_FULL_EVIDENCE`), so a tracklet with neither spatial nor carrier evidence scores exactly 0 and can never win, or clear `MIN_REFINED_SCORE`, on its team class alone. Track coverage is no longer a score: an event without a Pass 1 box is ranked by carrier evidence only, and when nothing holds the ball the refinement makes no pick and the single-frame result stands. A low spatial score is only a lower term: it never excludes a ball carrier (the single-frame matcher keeps its `LOW_SPATIAL_SCORE` gate and its scoring rule, which are unchanged).

With the flag off, the single-frame scoring rule and the draft's event times are unchanged, but live results can still differ from earlier runs: the `MAX_BALL_SPEED` bound also applies to the #205 time anchoring (`PASS2_TIME_ANCHORING`, on by default), which re-centres the single-frame matcher's nearest frame, its ball sub-window and the crop selection, so the selected track and the OCR crops of a new run can change. Set `PASS2_TIME_ANCHORING=false` to keep every step on the Pass 1 time. The auto-confirm gates are unchanged in both modes: `SHOT_ACTOR_AMBIGUOUS` still blocks every shot, and `carrierDecisive` is only reported.

Whenever `--debug-dir` is set, each `event_NNN_pass2.json` record gets a `frameEvidence` block. It holds the Pass 1 hint, the per-frame tracklet boxes with team evidence, and the ball boxes, at full precision so a replay reproduces the live decisions. Since #204 the block is `schemaVersion: 2` (see [Pass 2 scene filter](#pass-2-scene-filter-204)); version 1 blocks of older runs are still read. With the flag on, the record also gets a `refinedMatch` block and a `singleFrameTrackId`: `matchedTracklet` and `ocr` then describe the refined pick, and `singleFrameTrackId` keeps the single-frame pick apart. `replay-actor-refinement` re-runs the refinement on those blocks fully offline and compares it with the single-frame picks:

```powershell
tta-video-analyzer replay-actor-refinement --draft .\output\full_match_v4_draft.json --debug-dir .\debug\full_match_v4 --labels .\eval_labels\full_match_ground_truth.json
```

How the replay scores each event:

- **Baseline top-1:** the OCR cap of the single-frame pick is in `capNumber` / `capNumberCandidates` of a same-definition label within the tolerance. A missing cap read (OCR ran but resolved no cap) and a missing pick count as wrong. A single-frame pick that was never OCR'd (`ocr` is `null`, e.g. no usable crops, or refinement replaced it live) is unscored.
- **Refined top-1:** uses the live acceptance rule (a best score below `MIN_REFINED_SCORE` keeps the single-frame pick) and is known only where the refined tracklet is the one that was OCR'd. Any other pick has no offline OCR, so it is listed as unscored.
- **Labels without a cap** (no `capNumber` or `capNumberCandidates`) leave both picks unscored.
- **Event-time error:** reported both before and after refinement, including for cap-less labels.

Records written before #183 have no `frameEvidence`. Those events are reported as `NO_FRAME_EVIDENCE` and the replay warns that it is incomplete. The replay never overwrites the draft, the labels or a consumed record, including through a symlink or hard link.

#### Refined matching: phase 2 result and defaults

Measured offline (`$0`, no model or detector call) on the persisted Pass 2 evidence of Rerun #1 (#206) and its OCR-free actor-track labels: 24 events whose true actor has a track, 13 more are labelled untracked and excluded.

| Metric | Single-frame baseline | Phase 1 (provisional) | Phase 2 |
| --- | --- | --- | --- |
| OCR-free top-1 | 29.2% (7/24) | 50.0% (12/24) | **58.3% (14/24)** |
| Mean event-time error vs the label | 1.00 s (Pass 1) | 1.05 s | **0.99 s** |

The 14 correct picks include `event_024`'s scorer (T3), the wrong-teammate cases `event_046` and `event_065`, and the two phase 1 regressions (`event_007`, `event_008`), which came from a ball-position spike taken for the release. `event_004` stays wrong (the shooter has no ball evidence) and `event_034`'s actor is untracked.

Thresholds were swept one at a time on that run. The result is flat across the carrier and spatial weights, the aggregation window, the carrier window (0.5-2.0 s), `MIN_REFINED_SCORE` (0.05-0.30) and `TEAM_BONUS_FULL_EVIDENCE`, so they are unchanged: the gain comes from the scoring rules above, not from tuned values. Where a value does matter it sits on a plateau: `MAX_BALL_SPEED` 0.9-1.25 (identical results; 0.75 starts clipping real shots, 1.5 lets spikes back in), `CARRIER_RADIUS_BOX_HEIGHTS` 1.0-1.5, `MIN_RELEASE_SPEED` 0.25. A forward bound on the release after the Pass 1 time, and letting opponents contest the possession vote, changed no pick and were not added.

**Defaults (decided):**

- `PASS2_REFINED_ACTOR_MATCHING` is **on by default**. The OCR-free phase 2 run could not measure the auto-confirm precision, so the flag stayed off until a live OCR run. Pass 2 Rerun #2 (`replay-pass2` on `FULL_MATCH.mp4` with the #210 `gemini-3.8-flash` / `LOW` / `strict` OCR defaults and the flag on, job `ce62670c-7a63-4efd-9ddc-255aec6c8150`) showed zero auto-confirm regressions against `v4`:

  | Metric | `v4` (single-frame) | Rerun #2 (refined) |
  | --- | --- | --- |
  | Cap accuracy (resolved) | 0.0% (0/51) | 17.6% (9/51) |
  | Candidate cap top-1 | 17.6% (9/51) | 25.5% (13/51) (field events 0/42 -> 4/42) |
  | Candidate cap top-3 | 17.6% (9/51) | 37.2% (19/51) (field events 0/42 -> 10/42) |
  | Auto-confirm precision | 0.0% (0/1, wrong `event_034` #7) | n/a (0/0, no false auto-confirms) |
  | `NO_PLAYER_TRACKLET_MATCHED` | 4 | 1 |

  Set `PASS2_REFINED_ACTOR_MATCHING=false` to restore single-frame actor matching. `ActorMatcher(refinement_enabled=...)` still defaults to `False`, so direct matcher use stays explicit.
- `carrierDecisive` does **not** lift `SHOT_ACTOR_AMBIGUOUS`: the decisive shot picks are right 9 times in 13 (the wrong ones still have a carrier score of 0.72-1.00 and a margin of 0.36-0.68), so a lift would lower the auto-confirm precision.

Known limits, left as follow-ups: a short gentle pass is below `MIN_RELEASE_SPEED`, so the next, faster action is taken for the release (`event_023`, a hintless assist); a Pass 1 time more than the role window away from the action (`event_001`, `event_016`) puts the true actor outside the evidence.

### Pass 2 role windows and time anchoring (#205)

Pass 1 times shots and goals 1.5-2.0 s late, at the impact, rebound or save rather than the ball release.

- **Role windows.** The sport profile gives event definitions a Pass 2 window `Pass2Window(before_sec, after_sec)`, keyed by definition like the verifier `ClipWindow`s. In water polo, Shot on Goal, Shot Blocked, Missed Shot, Penalty Missed, Goal (scored and conceded) and Own Goal use `[t - 4.0 s, t + 1.5 s]`; every other event keeps `+-pass2WindowHalfSec`. Each role window logs the frames it extracted and the delta to the default window.
- **Time anchoring.** Before actor matching, `pass2/time_anchoring.py` searches the role window for the ball release, using only the kept ball detections and the Pass 1 hint (the same `refine_event_time` the #183 re-ranking and the replay use). The anchored time re-centres the single-frame matcher's nearest frame and time penalty, its ball sub-window (`[t - 1.0 s, t + 0.5 s]`), the crop selection window and the debug overlay. Without a detectable release everything stays on the Pass 1 time. Ball samples that imply more than `MAX_BALL_SPEED` (1 frame diagonal per second) are detection jumps: they are never linked into a motion segment, so a spike can no longer be taken for the release. `PASS2_TIME_ANCHORING` (on by default) is independent of `PASS2_REFINED_ACTOR_MATCHING`. The draft's event times are unchanged.
- **Full-window team classification.** Each tracklet is classified once from all its observations in the window (a cap colour cannot change within it), so the class no longer depends on the event time. The single-frame matcher and `frameEvidence` share that one result. Every frame is decoded at most once per window. The vote shares (`trackedShare`, `opponentShare`) are recorded, and a split vote (tracked share 0.3-0.7 over at least two observations) adds `TEAM_VOTE_MIXED` to the candidate's `team.diagnostics`, the track's `diagnostics` in `frameEvidence` and `matchedTracklet.teamDiagnostics`. It is a debug hint of a tracker ID switch, never a decision.
- **Debug output.** `frameEvidence` records `pass2Window`, `pass1TimeSec`, `anchoredTimeSec` and `timeSource` (`BALL_RELEASE` or `PASS1`). These are optional keys of the version 2 block.

`replay-actor-refinement` searches the role window too. A block written before #205 has no `pass2Window`, so the replay takes the role window of the draft event's definition from the sport profile; such a block only holds frames from its own +-2.5 s window, so the search cannot reach further back than that.

### Pass 2 scene filter (#204)

Ball and player detections that cannot be in play are filtered before tracking and actor matching (`pass2/scene_filter.py`, on by default; `PASS2_SCENE_FILTER=false` restores the previous behaviour). Thresholds are part of the sport profile (`WaterMaskSpec`, `BallFilterSpec`); only water polo defines a water mask.

- **Water mask.** One mask per Pass 2 window from the HSV colour of the water: strong-saturation seeds grow into connected low-saturation glare, a pixel is water when most frames agree, and each large component in the lower half of the frame (which drops a blue sky) is replaced by its convex hull, so players and lane ropes inside the pool count as water. A window with less than 10% water gets no mask. `runtimeHints.poolRoi` / `--pool-roi` replaces the colour mask with a polygon.
- **Players** whose bottom band (the lower 25% of the box) is less than 25% water are `OUTSIDE_WATER`: spectators, coaches and referees on the deck are never tracked.
- **Balls are never rejected for being outside the water alone:** a ball in flight is often seen over the deck, the stands or the sky. A ball is rejected when it stays at the same **world** position (camera motion compensated with the tracker's affine warps): `WORLD_STATIC` on 4 or more frames, or on 2 frames at least 2 s apart, anywhere; `OUTSIDE_WATER` on 2 or more frames when its surroundings are not water. This removes cones, trees, floats and spare balls on the deck. A ball held perfectly still for about a second (4 frames) is removed too; the replay below measures that risk.
- **Temporal ball selection.** The remaining candidates of a frame are ranked by confidence weighted by their consistency with the previously kept ball: full weight at the same place, down to half weight at the distance a ball covers at 1 frame diagonal per second. A previous ball older than 1 s is ignored, so the first ball of a sequence is still the most confident one. A candidate whose ring is not water is ranked lower (`outside_water_rank_factor`, 0.5, provisional until #206) but never rejected on one frame, so a deck cone no longer beats the real ball in the water, while a lone ball in flight is still kept.

Rejected detections stay in the debug overlay in gray with their reason (`WORLD_STATIC`, `OUTSIDE_WATER`, `NOT_SELECTED`), and the water mask is outlined in cyan. `frameEvidence` version 2 replaces `ball` with `ballCandidates` (every ball detection with its `rejectReason`, `null` for kept balls) and adds `frameWarps` (per-frame affine to the previous frame), `excludedPlayers` and `waterMask` (`source`: `FRAMES` or `POOL_ROI`, and `coverage`). The reader accepts version 1 blocks (kept balls only, no warps), so `replay-*` commands keep working on older debug directories.

`replay-actor-refinement --ball-filter static` applies the world-static rule to the persisted ball samples of each record, fully offline, then prints the removed samples per event (clustered positions) and the #183 metrics before and after the removal. It only removes samples. Version 1 blocks carry no camera warps, so their positions are compared in raw pixels; version 2 blocks use their warps. The water test needs frames and never runs offline.

```powershell
tta-video-analyzer replay-actor-refinement --draft .\output\full_match_v4_draft.json --debug-dir .\debug\full_match_v4 --labels .\eval_labels\full_match_ground_truth.json --ball-filter static
```

### Pass 2-only rerun, track overlays and actor-track labels (#206)

`replay-pass2` re-runs only Pass 2 from a finished run's saved artifacts (no Pass 1 or verifier video calls). It rebuilds the candidates Pass 2 received from the draft, `pass1/merged_candidates.json`, `verifier/verdicts.json`, `verifier/goal_causes.json` and `pipeline/stages.json`, copies the time anchors and verified stoppages verbatim, and runs the live Pass 2 stage: Roboflow detection, scene filter (#204), tracking, time anchoring (#205), actor matching and crop selection. The free-text `evidence` of a candidate is not restored (the artifacts hold it redacted and Pass 2 never reads it).

`--skip-ocr` makes no cap OCR call at all (the cap resolver is replaced by a stub that raises), so actors, team evidence and `frameEvidence` are regenerated and caps stay unresolved. The command refuses to start unless `--debug-dir` is new or empty and separate from `--replay-debug-dir`, and `--draft-out` does not overwrite the draft or any consumed artifact. It prints the number of detector (Roboflow) calls and, without `--skip-ocr`, the Gemini OCR usage and cost.

```powershell
tta-video-analyzer replay-pass2 --draft .\output\full_match_v4_draft.json --replay-debug-dir .\debug\full_match_v4 --video <match.mp4> --snapshot <snapshot.json> --debug-dir .\debug\full_match_rerun1 --draft-out .\output\full_match_rerun1_draft.json --skip-ocr
```

Every rerun gets a new `jobId`, written to the draft and to `pass2_run.json` in its `--debug-dir`. Track ids are only meaningful inside one run, so the labels are bound to that `jobId`.

`render-frame-evidence` draws every track id with its team class, every ball candidate (kept, or rejected with its reason) and the Pass 1 and anchored times of a debug dir's `frameEvidence` (fully offline; `--video` draws on the real frames through local ffmpeg, otherwise on a blank canvas). Its `--out-dir` must be outside the debug dir.

```powershell
tta-video-analyzer render-frame-evidence --debug-dir .\debug\full_match_rerun1 --out-dir .\output\rerun1_overlays --video <match.mp4>
```

Label the true actor's track id per event in the local, gitignored `eval_labels/full_match_actor_tracks.json`: `{"schemaVersion": 1, "jobId": "<rerun jobId>", "labels": {"1": 12, "2": null}}` (`null`: the true actor has no track). `replay-actor-refinement --actor-labels` then reports the OCR-free baseline and refined top-1, and refuses labels whose `jobId` is not the draft's (or the debug dir's `pass2_run.json`).

### Pass 2 guardrails (#207)

Besides the auto-confirm gates, two guardrails flag any Pass 2 event, auto-confirmed or not, and send it to review. Their thresholds live in the sport profile (`Pass2GuardrailSpec`), and every decision is recorded in the event's `event_NNN_pass2.json` under `guardrails`; the ball evidence of the pick is under `matchedTracklet.ballEvidence`.

| Reason | Flags when |
|---|---|
| `SHOT_DIRECTION_INCONSISTENT` | A shot anchored on a ball release whose last sustained flight (>= 2 linked ball segments in one x direction, >= 0.25 frame diagonals/s) starting between the release and the Pass 1 time moves away from the goal it attacks at >= 0.15 diagonals/s. Shots without a release, an orientation or such a flight are not judged |
| `ASSIST_SAME_AS_SCORER` | An `isLeadToGoal` Assist resolved to the scorer of its linked goal: the same confident cap, else the same box (IoU >= 0.5) on >= 50 % of >= 4 shared frames. The scorer is the goal's pick, else the refined ball carrier of its per-frame evidence. The assist falls back to its runner-up tracked tracklet (ties go to the lower track id) and loses the scorer's cap from its candidates |

`replay-guardrails` re-evaluates both guardrails from a draft and its Pass 2 debug records, fully offline, and lists the flagged labelled real shots. `--refined` uses the #183 refined picks and `--ball-filter static` the #204 world-static filter (for pre-#204 debug dirs):

```powershell
tta-video-analyzer replay-guardrails --draft .\output\full_match_rerun1_draft.json --debug-dir .\debug\full_match_rerun1 --labels .\eval_labels\full_match_ground_truth.json --oracle-orientation
```

### Cap color masking and the cap color retry (#208)

The HSV half of the team vote samples a small zone at the top of each player box, and in real footage that zone also holds water: shaded water reads as a navy cap and bright ripples as a white one. Under the water polo profile (`CapColorVoteSpec`) two kinds of zone pixel are ignored before the color shares are computed:

- **Specular glare**: bright (V >= 230), unsaturated (S <= 30) pixels, only while they are at most 25% of the zone; a zone mostly that bright is an overexposed white cap and is kept.
- **Local water**: the median HSV of the #204 water-colored pixels on a ring around the player box (half a box size per side, at least 30% water) is the local water color; zone pixels within hue 8, saturation 40 and value 30 of it are ignored. A zone with less than 15% of its pixels left casts no HSV vote.

When at least 2 observations cast a team HSV vote and one team holds at least 75% of them, the detector label votes for the other team are down-weighted to 25% of their weight. Each event's `event_NNN_pass2.json` records `maskedPixelShares` (`specular`, `water`; mean share of the zone pixels removed) and `downWeightedLabel` in every candidate's `team` evidence.

When the cap color guard rejects the pick's OCR reading (`OCR_CAP_COLOR_MISMATCH`), the runner-up eligible tracked tracklet of the same ranking (ties go to the lower track id) gets its own crops, selected in Phase A, and **one** more OCR call (`PASS2_CAP_COLOR_RETRY`, on by default). The runner-up bundle is released after that call, so an event never makes more than one retry, and `--skip-ocr` never prepares or runs one. An accepted retry only ranks the lineup candidates and goes to review under `OCR_CAP_COLOR_RETRY`; a rejected or failed retry keeps the `OCR_CAP_COLOR_MISMATCH` outcome. The retry is logged and recorded under `capColorRetry` in the event's debug JSON, and `pass2_summary.json` counts `capColorRetries` per status (`ACCEPTED`, `REJECTED`, `FAILED`).

### Offline cap-OCR benchmark (#209)

`benchmark-cap-ocr` replays the cap OCR on the `event_NNN_crops.jpg` contact sheets a Pass 2 run saved, and scores every reading against the cap that is actually **visible** on the sheet (not the event's ground truth, which would punish the OCR whenever Pass 2 cropped the wrong player). No video or detector is needed.

1. Create the local, gitignored label file (free) and fill it in: `visibleCap` is a positive integer, `"unreadable"` or `null` (not labelled yet); `capColor` is optional.

```powershell
tta-video-analyzer benchmark-cap-ocr --debug-dir .\debug\full_match_v4 --crop-labels .\eval_labels\full_match_v4_crop_labels.json --init-labels --list-unlabelled
```

2. Score variants. `recorded` re-scores the persisted `ocr` block (free); the Gemini variants are paid, need `--snapshot` for the roster, and are limited by `--max-cost` (default `1.0` USD, an estimated limit). Before every call the run adds a conservative estimate of that call to the spend so far and stops cleanly, flagging `stoppedByBudget`, when the sum would pass the limit; one admitted call that uses more tokens than estimated can still exceed it, and later calls are then blocked. `--json-out` must not be one of the input files. Partial results are still printed and written to `--json-out`. Models without a configured price are refused.

```powershell
tta-video-analyzer benchmark-cap-ocr --list-variants
tta-video-analyzer benchmark-cap-ocr --debug-dir .\debug\full_match_v4 --crop-labels .\eval_labels\full_match_v4_crop_labels.json --snapshot <snapshot.json> --variant recorded --variant flash_lite_strict --max-cost 1.0 --json-out .\output\cap_ocr_benchmark.json
```

Per variant the report gives readable accuracy, the abstention rate on unreadable sheets, the confident-wrong rate (confidence >= 0.8 and different from the visible cap), cap-color accuracy, a fixed-bin confidence calibration table, tokens and estimated cost. The `*_filtered` variants first drop tiles below a cap-crop height floor (the native height when the event's `pass2.json` has `frameEvidence` for the matched track, otherwise the height of the content in the resized tile) and a sharpness floor, keep the sharpest few and re-pack a freshly numbered sheet; a sheet with no surviving tile abstains locally without an API call. On `gemini-3.5-flash-lite` the thinking level is omitted (the model rejects it); on the other models `MINIMAL` is thinking off and `LOW` is light thinking. The OCR keeps its production roster constraint, so a `visibleCap` outside the `--snapshot` roster (for example an opponent's cap) is rejected for Gemini variants: label such sheets `unreadable`. The presets do not read the production settings; #210 adopted `flash38_low_strict` as the production default. `gemini-3.8-flash` rejects `MINIMAL` with HTTP 400, so there is no `flash38_minimal_strict` preset. `--tracked-cap-color` and `--opponent-cap-color` override the colors recorded in each event's `ocr` block (and fill them in for `--skip-ocr` runs).

`replay-ocr-roster` re-parses the persisted `ocr.rawResponse` of every `event_NNN_pass2.json` of a debug directory twice, with the whole lineup as the roster and with the event-role roster of the snapshot, and prints which readings change (resolved cap, confident resolutions at `--min-cap-confidence`, re-ranked candidates). It is fully offline (no API calls, nothing written next to the inputs); `--json-out` writes the full before/after rows. The recorded readings came from a prompt that listed the whole lineup, so the "after" column is a floor, not a prediction of a new OCR run.

```powershell
tta-video-analyzer replay-ocr-roster --debug-dir .\debug\full_match_v4 --snapshot .\sample_snapshots\waterpolo_default_snapshot.json
```

### Goalkeeper attribution

A conceded goal and a save are always credited to the tracked team's goalkeeper (the rare goal-line save by a field player is ignored). `pass2/goalkeeper_attribution.py` attributes them from the lineup role (`positionId` of the goalkeeper position), after every other event of the job, so they skip frame extraction, tracking, crops, cap OCR and the auto-confirm gates. Goalkeeper Error keeps the spatial matcher.

| Goalkeepers in the lineup | Result |
|---|---|
| One | Auto-confirmed to that goalkeeper, unless an Exclusion or Red Card attributed to that goalkeeper lies within the exclusion duration (see below) of active play time before the event (verified stoppages subtracted, same period): `needsReview = true`, `GOALKEEPER_RECENTLY_EXCLUDED` |
| Two or more, no hint | Goalkeeper-only candidates in lineup order, no cap resolved, `needsReview = true`, `MULTIPLE_GOALKEEPERS_IN_LINEUP` |
| Two or more, `--starting-gk-cap` | The hinted goalkeeper is ranked first and resolved (`matchLineupId`, `resolvedCapNumber`), the others stay as lower-ranked candidates, `needsReview = true`, `STARTING_GOALKEEPER_ASSUMED` + `MULTIPLE_GOALKEEPERS_IN_LINEUP`. Not resolved when the hinted goalkeeper was recently excluded (same rule as above, `GOALKEEPER_RECENTLY_EXCLUDED`) or on an `OPPONENT_GOALKEEPER_SIDE` violation |
| None | `needsReview = true`, `NO_GOALKEEPER_IN_LINEUP`, no candidates |

The exclusion duration is `eventDefinitions.penaltyDurationSeconds` of the `Exclusion` in the snapshot, or 18 s (water polo) when the snapshot has no value. `analyze`, Match Studio and `replay-goalkeepers` all use it. This check only sends an event to review, so it always looks back over the full duration, even if a goal or a change of possession ended the exclusion early.

With two or more goalkeepers the event is never auto-confirmed: the lineup has no starter flag and goalkeepers may rotate, so the hinted starter is only an assumption for the reviewer. Event-level review reasons (low event confidence, verifier notes) and the `OPPONENT_GOALKEEPER_SIDE` check still apply. The per-event debug JSON carries the decision under `goalkeeperAttribution`.

`replay-goalkeepers` re-attributes the conceded goals and saves of an existing draft with the snapshot lineup, fully offline, prints the cap each row resolves to (`review resolved #1` for the hinted starter) with the count of rows resolved to the starting goalkeeper, and reports for every labelled goalkeeper event whether the paired row ranks the labelled cap first (coach mapping and ±5.0 s time pairing):

```powershell
tta-video-analyzer replay-goalkeepers --draft .\output\full_match_v3_oriented.json --snapshot .\sample_snapshots\waterpolo_default_snapshot.json --labels .\eval_labels\full_match_ground_truth.json --starting-gk-cap 1 --draft-out .\output\full_match_v3_goalkeepers.json
```

---

## Zero-Code Provider & Model Switching

Change `.env` or environment variables without modifying any Python code:

### Switch to Local Ultralytics YOLO (`yolo11m.pt`)
```env
DETECTOR_PROVIDER=local_yolo
DETECTOR_MODEL_PATH_OR_ID=yolo11m.pt
DETECTOR_CLASS_MAP={"person":"player","sports ball":"ball"}
```

### Switch to Local ONNX Runtime Model
```env
DETECTOR_PROVIDER=onnx
DETECTOR_MODEL_PATH_OR_ID=C:\models\waterpolo-yolo11m.onnx
DETECTOR_CLASS_MAP={"0":"player","1":"ball","2":"goal"}
```

### Switch Cap Resolver to Local OCR Fallback
```env
CAP_RESOLVER_PROVIDER=local_ocr
```

---

## Docker Usage

```powershell
cd C:\Users\HlibBondarev\source\repos\TTA-backend\services\video-analyzer
docker build -t tta-video-analyzer:dev .

# Run CLI against a mounted Windows folder
docker run --rm --env-file .env `
  -v "C:\Users\HlibBondarev\TTA\TTA-tests:/videos:ro" `
  -v "${PWD}\output:/output" `
  -v "${PWD}\debug:/debug" `
  tta-video-analyzer:dev `
  tta-video-analyzer analyze `
    --video "/videos/4 min(4k).mov" `
    --snapshot "/app/sample_snapshots/waterpolo_default_snapshot.json" `
    --out "/output/4min_draft.json" `
    --debug-dir "/debug/4min"
```

The image runs as an unprivileged `app` user and installs only hash-pinned wheels from
`requirements/<extras>.txt` (`onnx` by default). `--build-arg INSTALL_EXTRAS=yolo,onnx` (or
`onnx,yolo`) selects `requirements/yolo-onnx.txt` and `--build-arg INSTALL_EXTRAS=yolo` selects
`requirements/yolo.txt`; any other value fails the build. Regenerate the lock files after changing
`pyproject.toml`:

```powershell
uv pip compile pyproject.toml --extra onnx --python-version 3.12 --python-platform linux `
  --generate-hashes --only-binary :all: --no-header -o requirements/onnx.txt
uv pip compile pyproject.toml --extra yolo --python-version 3.12 --python-platform linux `
  --generate-hashes --only-binary :all: --no-header -o requirements/yolo.txt
uv pip compile pyproject.toml --extra yolo --extra onnx --python-version 3.12 --python-platform linux `
  --generate-hashes --only-binary :all: --no-header -o requirements/yolo-onnx.txt
```

For the [Match Studio workspace](#match-studio-workspace-277), mount the footage and a writable projects
folder, and use the container paths in `localPath`:

```powershell
docker run --rm -p 127.0.0.1:8000:8000 --env-file .env `
  -e STUDIO_PROJECTS_DIR=/studio `
  -v "${PWD}\studio_projects:/studio" `
  -v "D:\Матч:/videos:ro" `
  tta-video-analyzer:dev
```

**Linux hosts:** the container user has UID/GID 10001 (not root), so bind-mounted output folders must be
writable by it. Create them before `docker run`:

```bash
mkdir -p output debug studio_projects && sudo chown 10001:10001 output debug studio_projects
```

---

## Running Tests

```powershell
cd C:\Users\HlibBondarev\source\repos\TTA-backend\services\video-analyzer
.\.venv\Scripts\Activate.ps1
pytest -v
ruff check
ruff format --check
```

All automated tests are fully offline: Gemini and Roboflow are replaced with mocks and fakes, so no API keys or network access are needed. FFmpeg is faked as well, except in `tests/test_studio_end_to_end.py`, which stitches tiny generated clips with the real FFmpeg and is skipped when `ffmpeg` or `ffprobe` is not on `PATH`.