# TTA Match Studio & Video Analyzer v2 — Architectural Roadmap

This document defines the agreed architecture and phased implementation roadmap for the desktop post-match analyst workbench (**Match Studio — Block 1**), the database foundation for **video-linked reports (Block 2)**, the resolution of open GitHub backlog issues, and the adaptation of `services/video-analyzer` for static full-pool filming with **Fujifilm X-M5 (6.2K) + Viltrox AF 9mm f/2.8 Air XF**.

> **North-Star Product Goal:** Reduce post-match breakdown of a water polo Super League game from **6–8 hours** of manual work (3–4 hours per team) down to **15–25 minutes on a desktop PC for both teams simultaneously**, using the official Ukrainian Water Polo Federation (FWP Ukraine) paper match sheet (printed header: `ПРОТОКОЛ ГРИ`) as authoritative beacons, an accelerated dead-time-skipped substitution pass, and instant active-7 player re-attribution backed by a native `6.2K Loupe`.

---

## 1. Target Workflow Architecture (Block 1 & Block 2 Foundation)

```mermaid
flowchart TD
    A["Step 1: Select Match + Period Video Clips + FWP Paper Protocol Scan"] --> B["Protocol OCR (Gemini Vision + 4 Checksums) & Goalkeeper Selection"]
    B --> C["Step 2 (Background): Stitch 1080p Proxy + Pass 1 (4 fps) + TimeAnchors + Protocol Alignment + 6.2K Crops"]
    C --> D["Step 3 (Analyst, 2x Dead-Time Skip): Fast Substitution Pass (Active 7 / Bench 8 + Protocol Warnings)"]
    D --> E["Step 4 (10-15s): Instant Re-Attribution of Open-Play TTAs Strictly Against Active 7"]
    E --> F["Step 5 (Analyst): Final Dual-Team Review with 6.2K Loupe -> Atomic Publish to .NET DB"]
    F --> G["Dual-Team Reports + videoTimeSec & reviewVideoUrl Persisted for Future Block 2"]
```

---

## 2. Engineering Standards & Architectural Contracts

### 2.1 Delivery & Quality Compliance
Every implementation PR follows the repository rules and workflows in [`.agents/workflows/dev-workflow.md`](../.agents/workflows/dev-workflow.md), [`.agents/workflows/implement-feature-workflow.md`](../.agents/workflows/implement-feature-workflow.md), [`.agents/rules/tta-backend.md`](../.agents/rules/tta-backend.md), and the corresponding `TTA-frontend/.agents/` rules:
- **Branching:** Always branch from up-to-date `dev` (`feat/<issue>-...`, `fix/<issue>-...`, `docs/...`). Never commit or push directly to `main` or `dev`.
- **Language:** All code, comments, XML docs, SQL scripts, tests, commits, PR descriptions, and repository documentation must be written strictly in English.
- **Architecture & Complexity:** Maintain SonarCloud cognitive complexity `< 15` per method/component. `.NET` features follow the full vertical slice (`PostgreSQL Routine` -> `SqlStatements` / `SqlParameters` -> `EntityRepositoryBase` -> `MediatR + FluentValidation` -> `Thin Controller` with end-to-end `CancellationToken`). Frontend follows feature-sliced architecture without `any`, reusing centralized `ModalDialog` with `inert` on sibling containers.
- **Verification before commit:**
  - `.NET`: `dotnet build TTA-backend.sln` and `dotnet test TTA-backend.sln`
  - `Python`: `pytest`, `ruff check`, and `ruff format --check` inside `services/video-analyzer`
  - `Frontend`: `pnpm lint`, `pnpm test` (or `pnpm test:coverage`), and `pnpm build`

### 2.2 Service URL Prefix Convention
- **`.NET` Backend (`TTA.WebAPI`):** Uses the `/api/...` route prefix (e.g., `GET /api/matches/{matchId}/studio-snapshot`).
- **Local Python Microservice (`services/video-analyzer`):** Already uses the versioned `/v1/...` prefix (see [`app.py`](../services/video-analyzer/src/video_analyzer/api/app.py), `/v1/analysis/jobs`), so all new Match Studio endpoints live under `/v1/studio/...`.

### 2.3 Clean Time vs. Dirty Video Time Contract
- In official water polo, the game clock stops on every referee whistle. In TTA, `TimeAnchors` track **dirty (real/video) time** only on major stoppages (`Goal`, `Penalty`, `Timeout`, technical referee pause), and `normalize_match_events_time` converts dirty timestamps into period-scoped clean `NormalizedMatchTime`.
- **Protocol-locked clean time:** Events imported from the confirmed paper protocol already carry authoritative clean time (`PeriodDuration - ProtocolClock`). Their `NormalizedMatchTime` is stored directly without an extra `protocolclockseconds` column, is flagged by `gameevents.isnormalizedtimelocked = TRUE`, and **must not be recalculated or overwritten** by `normalize_match_events_time`. Non-protocol events are interpolated monotonically between surrounding anchors and locked protocol events.
- **Video timecodes:** `videotimesec` (`gameevents`, `timeanchors`) and `timeinvideosec` / `timeoutvideosec` (`playerpresences`) store strictly **dirty video file seconds** relative to the stitched `match_review_1080p.mp4` timeline.

### 2.4 Unidentifiable Players Policy
- `public.gameevents.matchlineupid` remains `UUID NOT NULL` with no synthetic "Unassigned Player" slot.
- If an open-play (non-protocol) event's actor cannot be identified even on video via the `6.2K Loupe`, the event is deleted during review rather than persisted with a guess.
- Events recorded in the official paper protocol (`Goal`, `Exclusion`, `Red Card`, `Penalty`) receive exact player attribution from the confirmed protocol.

---

## 3. Open GitHub Issues Backlog Disposition (`#221`, `#233`–`#237`)

| Issue | Target Stage | Planned Resolution |
|---|---|---|
| **`#221`** | **Close now** | `"opentelemetry-api<1.46"` is already pinned in [`services/video-analyzer/pyproject.toml`](../services/video-analyzer/pyproject.toml) (merged via PR `#220`). Close on GitHub with no code changes. |
| **`#234`** | **Stage 1 (PR 1.1)** | Implement type-aware event matching and per-type recall/precision reporting in [`eval/full_match.py`](../services/video-analyzer/src/video_analyzer/eval/full_match.py) (`$0` API). |
| **`#233`** | **Stage 1 (PR 1.1)** | Sort `draft.events` chronologically by `(periodNumber, videoTimeSec)` and move the final goal-stoppage cross-check *after* `refine_segmented_anchors` in [`orchestrator.py`](../services/video-analyzer/src/video_analyzer/pipeline/orchestrator.py), accepting `StoppageStart` **or** `PeriodEnd` within `[-1s, +5s]` so buzzer-beater goals are preserved. |
| **`#235`** | **Stage 1 (PR 1.1)** | Block `needsReview = false` auto-confirmation in [`auto_confirm_gates.py`](../services/video-analyzer/src/video_analyzer/pass2/auto_confirm_gates.py) for `Sprint Lost` and ball-dependent events lacking `ballEvidence`. |
| **`#236`** | **Stage 1 + Stage 3** | *Standalone mode (no protocol):* `#233` post-refinement check + minimum goal-stoppage duration threshold (`< 11s` drop, `11–14.5s` review) + optional `runtimeHints.finalScore`. *Match Studio mode (with protocol):* 100% deterministic elimination since only confirmed protocol goals exist. |
| **`#237`** | **Defer / Freeze** | Avoid overfitting back-tracking prompts to a single legacy 1080p panning video. Exclusions and goals now arrive with 100% accuracy as protocol beacons, and Pass 1 moves to true `4 fps`. Re-evaluate only if gaps remain after validating the 3 December Super League matches. |

---

## 4. Phased Implementation Plan

### Stage 1 — `video-analyzer` Hygiene & Core Accuracy (2–3 days)

> **Goal:** Eliminate known pipeline bugs and restore the 75% of Pass 1 video frames currently discarded by default Gemini 1 fps sampling before building Studio features.

#### PR 1.1 — Close `#233`, `#234`, `#235`, and Non-Protocol `#236` Gate (`$0` API)
- Fix greedy time matching and add a per-type precision/recall breakdown in [`eval/full_match.py`](../services/video-analyzer/src/video_analyzer/eval/full_match.py) (`#234`).
- Run the final goal-stoppage consistency check *after* `refine_segmented_anchors` (allowing `StoppageStart` **or** `PeriodEnd` within `[-1s, +5s]`) and sort `draft.events` by `(periodNumber, videoTimeSec)` (`#233`).
- Enforce a minimum goal-stoppage duration gate and optional `runtimeHints.finalScore` (`#236`), and block auto-confirm on `Sprint Lost` or missing `ballEvidence` in [`auto_confirm_gates.py`](../services/video-analyzer/src/video_analyzer/pass2/auto_confirm_gates.py) (`#235`).
- Validate via offline replay against saved `v5` artifacts plus `pytest`, `ruff check`, and `ruff format --check`.

#### PR 1.2 — Pass 1 True `4 fps`, `Shot Blocked`, and Tiered Verifier
- Wrap the uploaded file reference in a `types.Part` with `video_metadata=types.VideoMetadata(fps=mezzanine_fps)` on the `generate_content` request in [`pass1/gemini_client.py`](../services/video-analyzer/src/video_analyzer/pass1/gemini_client.py) (following the verifier's `Part` pattern rather than `files.upload`) so Gemini samples at `4 fps` instead of defaulting to `1 fps`.
- Fix `_SHOT_OUTCOME_RULE` in [`sport/profile.py`](../services/video-analyzer/src/video_analyzer/sport/profile.py) to separate `Shot Blocked` (field-player block) from `Missed Shot` (off-target shot), and extend `_GOAL_SIDE_RULES` to `Field Block`, `Shot Blocked`, `Penalty Earned`, and `Penalty Committed`.
- Route routine anchors and non-conflicting single events in the Verifier to `gemini-3.8-flash` (`120 RPM`), keeping `gemini-4-hydrogen` for conflicting event clusters (~2x faster and ~50% lower Verifier cost).

---

### Stage 2 — PostgreSQL & `.NET` Backend Updates for Block 1 & Block 2 (3–4 days)

> **Goal:** Establish video timecode columns for both Match Studio and future Block 2 video-linked reports, streamline the system event catalog, and expose dual-team Studio endpoints.

#### PR 2.1 — System Event Catalog Update (`Red Card` & `Timeout`)
- **Single `Red Card` definition:** In [`03-Infrastructure-and-Seed.sql`](../TTA.DataAccess/SQLScripts/03-Infrastructure-and-Seed.sql), replace `Red Card (18s)`, `Red Card (4 Min)`, and `Red Card (Penalty)` with a single negative system event: **`Red Card` (`RC`, `isPositive = false`, `foulImpact = 2`, `penaltyDurationSeconds = NULL`)**. A red card accompanied by a penalty is recorded as two events (`Red Card` + `Penalty Committed`).
- **New default `Timeout` (`TA`) event:** Add `Timeout` (`TA`, `isPositive = true`, `isShot = false`, `score = 0`, `foulImpact = 0`) to the default system event catalog.
- **Sport-agnostic team-event flag:** Add `eventdefinitions.isteamevent BOOLEAN NOT NULL DEFAULT FALSE` in [`01-Tables.sql`](../TTA.DataAccess/SQLScripts/01-Tables.sql) and propagate it as `isTeamEvent` through the `.NET` DTOs and analysis snapshot and through `video-analyzer`. `Timeout (TA)` is the only water polo system definition with `isteamevent = TRUE`; custom definitions of any sport can set it on creation (default `false`).
- **Clean individual player metrics:** The SQL team/player report routines exclude every event with `isteamevent = TRUE` from individual player counters and personal action cards while retaining it on the match timeline.
- Sync UUID constants across [`water_polo_ids.py`](../services/video-analyzer/src/video_analyzer/sport/water_polo_ids.py), [`profile.py`](../services/video-analyzer/src/video_analyzer/sport/profile.py), and [`waterpolo_default_snapshot.json`](../services/video-analyzer/sample_snapshots/waterpolo_default_snapshot.json) (`test_seed_drift`).

#### PR 2.2 — Video Timecodes in PostgreSQL & Protocol-Locked Clean Time
- Update [`01-Tables.sql`](../TTA.DataAccess/SQLScripts/01-Tables.sql) (without adding an extra video metadata table):
  - `public.matches`: add `reviewvideourl TEXT NULL`
  - `public.gameevents`: add `isnormalizedtimelocked BOOLEAN NOT NULL DEFAULT FALSE` (marks protocol-locked clean time) and `videotimesec DOUBLE PRECISION NULL`
  - `public.timeanchors`: add `videotimesec DOUBLE PRECISION NULL`
  - `public.playerpresences`: add `timeinvideosec DOUBLE PRECISION NULL` and `timeoutvideosec DOUBLE PRECISION NULL`
- Propagate these nullable fields through [`02-Storage-procedures.sql`](../TTA.DataAccess/SQLScripts/02-Storage-procedures.sql), `SqlStatements` / `SqlParameters`, Dapper repositories, MediatR commands/queries, DTOs (`sync-batch`, event CRUD), and all report responses (timeline, player detailed report, field and shot spatial maps).
- Update `normalize_match_events_time` in [`02-Storage-procedures.sql`](../TTA.DataAccess/SQLScripts/02-Storage-procedures.sql) so protocol `NormalizedMatchTime` values flagged by `isnormalizedtimelocked` remain locked while remaining open-play events are interpolated monotonically between surrounding anchors and locked protocol events.

#### PR 2.3 — Dual-Team Studio Snapshot & Atomic Match Publish
- Add `GET /api/matches/{matchId}/studio-snapshot` (authorized for `Global Admin` or `X-Internal-Api-Key`) returning both teams' lineups (`homeLineup`, `guestLineup`), sport/pool configuration, and system `EventDefinitions`.
- Add atomic idempotent publish/replace support for Match Studio (clearing prior match/team draft records, running `sync_match_batch`, updating `HomeScore` / `GuestScore` and `ReviewVideoUrl`, and executing `normalize_match_events_time` for both teams within one database transaction).
- Verify with full xUnit coverage (`dotnet build TTA-backend.sln` and `dotnet test TTA-backend.sln`).

---

### Stage 3 — Local Python `Match Studio` Engine (`services/video-analyzer`, 1.5–2 weeks)

> **Goal:** Support multi-file period recordings, parse FWP Ukraine paper protocol scans with deterministic validation, analyze both teams in a single run, and instantaneously re-attribute players after substitutions are entered.

#### PR 3.1 — FWP Paper Protocol Scanner with 4 Checksums
- Add `POST /v1/studio/protocol/parse` accepting a protocol photo/scan and the match `studio-snapshot`.
- Use Gemini Vision to extract team cap colors (`White` / `Blue`), per-period and final scores, timeouts, and every chronological event row (`Clock`, `Cap`, `Color`, `Code`: `Г` [Goal], `В` [Exclusion], `ВЗ`/`БЗ` [Exclusion with/without substitution -> `Red Card`], `П` [Penalty] + `Г`/`НР` [Goal / Unrealized Penalty], `ТА` [Timeout], `Running Score`).
- Run 4 deterministic validators:
  1. Monotonically non-increasing clock within each period separated by `////////` (flags handwriting misreads such as `1:35` vs. `7:35`).
  2. Running score continuity (`1-0` to final score) against the bottom score summary table (`РЕЗУЛЬТАТ`).
  3. Per-player per-period goal tallies against roster goal columns.
  4. Per-player foul counts (`В` [Exclusion], `П` [Penalty]) against roster `X`/`П` foul marks.

#### PR 3.1b — `Penalty Missed`, Multi-Crop OCR & Secretary-Error Hints (`#275`)
- Add the default negative system event **`Penalty Missed` (`PM`, `isShot = true`, `score = 0`, `foulImpact = 0`)** and map protocol `НР` rows to it.
- Send three zoomed crops (left roster, right roster, lower center timeline) with the full sheet in the same single Gemini Vision request, and clarify the `ТАЙМ-АУТ` boxes, thin `|` tallies, `Фоли` ovals and cramped rows in the prompt.
- Return roster fouls without a timeline row as `unplacedRosterHints` for the video alignment of PR 3.3, accept `XXX` padding of disqualified players, and suggest `НР` (`suggestedActionCode`) for an unreadable row after an opposing `П`.

#### PR 3.2 — Multi-Clip Period Stitcher, Disk Project Store & `6.2K Loupe`
- Persist local project state on disk (`studio_project.json` inside the match workspace folder) so work survives restarts.
- Accept period-mapped video files (including multi-part or truncated period clips) and build a unified `match_review_1080p.mp4` (`H.264`, served with HTTP Range streaming) plus a `SegmentMap` mapping stitched `videoTimeSec` back to native source `.MOV` files and offsets.
- Add `GET /v1/studio/projects/{id}/native-crop`: extracts an uncompressed native `4K`/`6.2K` frame crop in `~0.2s` for the **`6.2K Loupe`** UI tool.

#### PR 3.3 — Dual-Team Run with Protocol Beacons & Instant Re-Attribution (`#279`)
- Cap the bitrate of `match_review_1080p.mp4` (`STUDIO_REVIEW_MAX_BITRATE_MBPS`, default `8`), so that glittering water no longer makes it larger than the source clips.
- Switch Pass 1 to a neutral physical representation (`white` / `blue` + `left` / `right` goal) projecting events simultaneously for **both teams** (including mirrored pairs: `Shot on Goal <-> Save`, `Shot Blocked <-> Field Block`, `Sprint Won <-> Sprint Lost`, `Penalty Committed <-> Penalty Earned`), with single-team fallback when opponent roster is absent.
- Elastically align confirmed protocol beacons to `videoTimeSec` via detected `TimeAnchors` while keeping protocol `NormalizedMatchTime` locked.
  - For `Timeout (TA)` events (which have no cap number in the protocol), assign the technical `matchLineupId` via deterministic fallback: *active goalkeeper in water -> team captain in water (if not DQ) -> lowest-number active non-disqualified field player in water*.
  - Tag protocol events outside truncated video coverage as `OUTSIDE_VIDEO_COVERAGE`.
  - Drop goals and goal stoppages that the protocol does not confirm (`#236`), and mark visual fouls that explain an `unplacedRosterHint`.
- Add `POST /v1/studio/projects/{id}/reattribute` (`< 0.2s`, `$0`, zero video re-decoding): takes confirmed `PlayerPresences`, per-period goalkeepers, captains, and protocol exclusion windows of `eventDefinitions.penaltyDurationSeconds` (`18s` default, with early release on opponent goal or explicit possession loss, `#282`), and re-scores the stored cap readings strictly against the **active 7 players in the water**. Only on request (`rescanUnresolvedCrops`) are the pre-cut `4K`/`6.2K` cap crops of unresolved events read again.
- Expose the draft and the crop sheets: `POST` / `DELETE /v1/studio/projects/{id}/analyze`, `GET .../draft`, `GET .../events/{eventId}/crop-sheet`, plus the `studio-analyze` and `studio-reattribute` CLI commands. Details: [`services/video-analyzer/README.md`](../services/video-analyzer/README.md#dual-team-analysis-279).

---

### Stage 4 — Desktop `Match Studio` in `TTA-frontend` (1.5–2 weeks)

> **Goal:** Deliver a desktop-only analyst workbench (initially gated to `isGlobalAdmin === true`) guiding the user through the 5-step dual-team workflow.

#### PR 4.1 — OpenAPI/Dexie Sync, `isTeamEvent`, Admin Navigation & Match/Protocol Setup (Steps 1–2)
- Sync `src/api/swagger.json` and regenerate `src/api/types.ts` with all Stage 2 contracts (`studio-snapshot`, `studio-publish`, `isTeamEvent`, `reviewVideoUrl`, `videoTimeSec`, `isNormalizedTimeLocked`, `timeInVideoSec`, `timeOutVideoSec`, `substitutionVideoSec`).
- Propagate `isTeamEvent` through Dexie (`EventDefinitionLookup`), `EventDefinitionsConfigurator` (display `Team` badge and add a `Team event` checkbox in custom action creation), and `ActionsLog` badges, and add optional video-timecode fields to Dexie entity interfaces without bumping the IndexedDB schema version.
- Extract a shared fail-closed `useCurrentUserRole` hook, and add `"MATCH_STUDIO"` to `src/store/slices/navigationSlice.ts`, `src/App.tsx`, and `MainDashboard.tsx` (visible only to `Global Admin`; rendered disabled with a `Desktop only` badge below `1024px`, switching to a full desktop layout at `>= 1024px` with a viewport guard inside `MatchStudioView`).
- Add `.NET` Studio service (`studio-snapshot`, `studio-publish`) and a dedicated local Python `studioEngineClient` (`http://127.0.0.1:8000` default) with an in-UI connection panel storing `X-Internal-Api-Key` in `sessionStorage` by default (plus an opt-in `"Remember on this device"` `localStorage` toggle and clear action — never embedded in `VITE_*` env vars), a connection health check, and an abortable long timeout for `POST /v1/studio/protocol/parse`. Local `services/video-analyzer/.env` must include `https://localhost:5173` in `STUDIO_ALLOWED_ORIGINS` to match Vite's `basicSsl` dev origin.
- Build the desktop workspace shell and Steps 1–2: saved Studio projects list (resume / delete via `ModalDialog`), Tournament/Match selector (`dual_team` default, `single_team` fallback), local `.MOV` period clip binding (multi-part periods, `Match Folder Path` + file-picker filename helper + automatic stripping of surrounding quotes from Windows *Copy as path*), paper protocol scan upload with interactive verification table (1-click `suggestedActionCode` acceptance, inline row editing, `unplacedRosterHints` banner, and instant client-side recalculation of the 4 deterministic checksums without re-calling Gemini), per-period goalkeeper and optional captain selectors, and background Stitch / Dual-Team Analysis triggers with live progress polling and cancellation.

#### PR 4.2 — Accelerated Substitution Pass UI (Step 3)
- `1080p` video player (`1x / 1.5x / 2x / 3x`) with a **"Skip Dead Time"** toggle driven by detected `TimeAnchors`: playback resumes **3 seconds before** each `StoppageEnd` (pre-restart buffer), and a manual-scrub guard keeps the toggle from skipping when the analyst seeks into dead time on purpose. Quick-jump controls cover period starts, post-goal restarts, and off-camera substitution warnings.
- **Period initialization:** the analyst selects the starting 7 of each team per period, with the period goalkeeper pre-filled and a `"Copy previous period's ending 7"` action. Period bounds come from `draft.timeAnchors`, with `segmentMap` as the fallback for partial or truncated clips.
- Dual-team cap boards (`Active [7]` / `Bench [8]`) with automatic `EX` and `DQ` badges.
- **Two substitution modes**, both storing dirty video time (`timeInVideoSec` / `timeOutVideoSec` and `videoStartUtc + videoTimeSec`); PostgreSQL strips the stoppages and computes the normalized `playpercentage`:
  1. **Fast 2-click swap (`Out -> In`, `outgoing.timeOut == incoming.timeIn`):** default for regular substitutions in live play and during stoppages (post-goal, timeout, penalty).
  2. **Separate `Out` / `In` (`outgoing.timeOut < incoming.timeIn`):** for man-down periods, so that the analyst marks the exact entry second of the substitute: 3rd personal foul (`DQ` badge + 1-click close at the `DQ` moment), `Red Card` (`ВЗ` 18s or `БЗ` 240s), and coach replacement of an excluded player.
- **Automatic `EX` status:** ordinary 1st/2nd exclusions after which the same player returns need no manual `Out` / `In`. The UI computes `EX` like `ActiveRoster` in `video-analyzer`: `eventDefinitions.penaltyDurationSeconds` (`18s` default) of active play time, with early release on opponent goal or explicit possession loss (`Steal` of the short-handed team; `Turnover`, `Offensive Foul`, `Bad Pass` or `Ball Under` of the opponent), but not on `Save`, `Shot Blocked` or `Missed Shot`.
- **Off-camera substitution detector:** alerts the analyst whenever a protocol event attributes a goal or foul to a player currently marked on the bench.
- **"Re-attribute TTAs from Active Lineups"** action triggering `/v1/studio/projects/{id}/reattribute`.
- **PR size:** keep PR 4.2 and PR 4.3 strictly under **80 changed files** each, to stay within CodeRabbit's 100-file limit per PR.

#### PR 4.3 — Final Dual-Team TTA Review with `4K/6.2K Loupe` & Publish (Steps 4–5)
- **Left pane:** `1080p` player with highlighted actor bounding box, interactive **`4K/6.2K Loupe`** (on-demand native zoom requested **only while paused** due to `0.8–1.7 s` HDR crop latency + persisted cap crop sheet viewer via `GET .../events/{eventId}/crop-sheet`), and embedded `InteractivePlayground` and `InteractiveShotMap`.
- **Right pane:** Unified chronological timeline for both teams (`TimeAnchors`, `Substitutions`, `TTAs`, with clean `isTeamEvent` badges on `Timeout` rows). Selecting any row seeks video to `videoTimeSec - 2s`; 1-click player attribution restricted to active players in the water; `Delete` removes unidentifiable non-protocol events; 1-click manual TTA creation at the current frame; **"Publish Match to TTA"** commits atomically to `.NET`.

#### Milestone 1 — End-to-End Validation
- Process all 3 real December Super League matches (`Match-1`, `Match-2`, `Match-3`) together with their 3 paper protocol scans end-to-end through `Match Studio`, verify both teams' generated reports, and measure actual analyst turnaround time per match.

---

### Stage 5 — Fujifilm X-M5 (6.2K) + Viltrox AF 9mm f/2.8 Calibration (1–1.5 weeks)

> **Goal:** Validate static full-pool filming at training and enable distortion-corrected geometry before the February 2027 Super League tour.

#### Step 5.0 — Pool Training Field Test
- **Camera position (MiKomp pool):** Row 6–7 stands + `+2.3 m` weighted tripod (`~8 m` height above water, `~25°` downward pitch) to capture 100% of the `25 m` pool and all 4 corners without spectator or referee obstruction; remote control via `FUJIFILM XApp`.
- **Camera settings:** `6.2K Open Gate (3:2, 6240x4160, 29.97p)`, **`10-bit 4:2:0` (`100 Mbps`)** for native GPU hardware decoding, **`Digital IS = OFF`**, manual focus and white balance, `1/500 s` shutter (plus brief `1/250 s` and `1/125 s` checks against pool LED flicker), external USB-PD power, and a 60-minute continuous thermal soak test.

#### PR 5.1 — Static 6.2K Pipeline, Lens Undistortion & Automatic `LocationX / LocationY`
- Calibrate and remove Viltrox 9mm `>8%` complex/mustache distortion (`undistort`) and support 4-corner pool homography in Match Studio to populate **`LocationX / LocationY` (`0..100%`)** automatically for open-play TTAs of both teams.
- Crop a tight `Pool ROI` directly inside FFmpeg before mezzanine encoding (`1920x640` water-only frame without ceiling/stands), disable `SparseOpticalFlowGMC` for tripod-mounted video, and introduce **2-tile (left/right half-pool) detector inference** to eliminate the `6240 -> 1280 -> 640` double downscale.

---

### Stage 6 — Future Queue (Post-February 2027 Tour)

1. **Block 2 — Video Playback in Coach & Player Reports:** Leverage `matches.reviewvideourl` and `videotimesec` already stored since Stage 2 to add a clickable `Play Video` button across `PlayerDetailedReportView`, `MatchSpatialReportView`, and shot maps, opening `ModalDialog` at `videoTimeSec - 2s` on the `1080p` review video.
2. **Fine-Tuned Local ONNX Detector (`YOLO11s/m`):** Train on 300–500 real Fujifilm X-M5 pool frames to eliminate external Roboflow API latency and cost.
