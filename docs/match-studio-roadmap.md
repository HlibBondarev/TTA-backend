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

### 2.5 Spatial Coordinates & Mirrored-Pair Contract
This contract extends the canonical coordinate system of [`README.md`, Section 8.1](../README.md#81-canonical-field--shot-map-coordinate-contract) to the mirrored event pairs of a dual-team match.
- **Field coordinates (`LocationX / LocationY`, `0.00..100.00%`):** `X` runs along the pool length from the own goal line (`0%`) to the opponent goal line (`100%`), and `Y` runs left-to-right when facing the direction of attack (`0%..100%`). Because both teams attack in opposite directions, co-located mirrored pairs mirror their field coordinates as `(100 - X, 100 - Y)`.
- **Goal shot map coordinates (`ShotLocationX / ShotLocationY`, `0.00..100.00%`):** identical `(X, Y)` for both events of a shot pair, because both are viewed from the field facing into the goal.
  - **`Save` persistence prerequisite:** `sync_match_batch` stores `ShotLocationX / ShotLocationY` only for definitions with `isshot = true` and replaces them with `NULL` otherwise; `MatchShotMap` applies the same filter. The seeded `Save` (`ASV`, `6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55`) therefore has `isshot = true` since PR 4.5.1.
- **Pair rules come from the database:** the table `eventdefinitionpairs` (Section 2.6), returned in `studio-snapshot`, governs which pairs share their coordinates. Neither the frontend nor the analyzer may hardcode event IDs for this. `syncfieldmirrored` mirrors the field position, and `syncshotlocation` copies the shot map position; the UI keeps an opt-out toggle for both. PR 4.5.2a seeds these 9 water polo pairs:

  | Pair | `syncfieldmirrored` | `syncshotlocation` | `inferbyproximity` |
  |---|---|---|---|
  | `Goal (G) <-> Goal Conceded (GC)` | `true` | `true` | `false` |
  | `Shot on Goal (SOG) <-> Save (ASV)` | `true` | `true` | `false` |
  | `Weak Shot on Goal (WSG) <-> Save (ASV)` | `true` | `true` | `false` |
  | `Penalty Missed (PM) <-> Save (ASV)` | `true` | `true` | `false` |
  | `Penalty Committed (PC) <-> Penalty Earned (PE)` | `true` | `false` | `false` |
  | `Exclusion (E) <-> Exclusion Earned (EE)` | `true` | `false` | `false` |
  | `Sprint Won (SW) <-> Sprint Lost (SL)` | `true` | `false` | `false` |
  | `Turnover (TO) <-> Steal (ST)` | `true` | `false` | `true` |
  | `Shot Blocked (SB) <-> Field Block (FB)` | `false` | `false` | `false` |

  - **Saved shots:** `Shot on Goal`, `Weak Shot on Goal` (`WSG`, `isPositive = false`, `isShot = true`, `score = 0`), and `Penalty Missed` all pair with `Save`. `Penalty Missed` links to `Save` only when the goalkeeper saved the throw; a penalty that goes wide or hits the post has no `Save`.
  - **`Exclusion <-> Exclusion Earned`** applies only when the two events are linked and the exclusion is non-disciplinary.
  - **`Turnover <-> Steal`** is the only pair matched by proximity, because the video reports the two as separate actions without a link.
  - **`Shot Blocked <-> Field Block`** is seeded explicitly with all three flags `false`, so the UI knows that the two actions are paired while their field positions remain independent: a field block can happen near the `2 m` line while the shot is taken from `6 m`.
- **AI default for saved shots:** `video-analyzer` reports every saved open-play shot as the positive `Shot on Goal (SOG)`. Analysts and coaches can reclassify a poor shot (e.g., 1-on-1 straight into the goalkeeper) to the negative `Weak Shot on Goal (WSG)` during review or live tracking; both definitions pair with `Save`, so the coordinates stay in sync.
- **Deterministic automatic field coordinates (`$0` API):**
  - **Penalty goals (`П` + `Г`) and `Penalty Missed` (`П` + `НР`):** `5 m` from the center of the opponent's goal, i.e. `LocationX = ((fieldLength - 5) / fieldLength) * 100` (`80.00%` on a `25 m` pool) and `LocationY = 50.00%`. The mirrored `Goal Conceded` is at `LocationX = (5 / fieldLength) * 100` (`20.00%` on a `25 m` pool) and `LocationY = 50.00%`.
  - **`Sprint Won` / `Sprint Lost`:** the exact center of the pool, `(50.00%, 50.00%)`.

### 2.6 Multi-Sport Data-Driven Event Rules & Analyzer Architecture
TTA is a multi-sport platform, so the meaning of an event is data, not code. PR 4.5.2a and PR 4.5.2b (Stage 4.5) introduced this contract and replaced the universal rules that were hardcoded for water polo in `video-analyzer` and Match Studio with database metadata: paired coordinate sync, possession and exclusion release, scoring, and goalkeeper detection.

Two sport-specific parts intentionally stay in the code of the water polo sport plugin:
- **Projection of physical actions to events:** `ACTION_RULES` ([`physical_actions.py`](../services/video-analyzer/src/video_analyzer/studio/physical_actions.py)), applied by `project_action` ([`pass1_dual.py`](../services/video-analyzer/src/video_analyzer/studio/pass1_dual.py)), decides which events an action creates, e.g. `Penalty Committed` and `Penalty Earned`. The database pairs govern the coordinate sync separately and do not create these events.
- **Paper protocol mapping:** the action codes of the FWP Ukraine match sheet.

- **Core principle:** the `.NET` backend, the PostgreSQL routines, and `TTA-frontend` (including Match Studio UI logic) must **never** hardcode sport-specific event UUIDs or sport-specific event names (e.g., `'Goal'`, `Penalty Committed <-> Penalty Earned`, `Turnover <-> Steal`, `BALL_WINNING_TEAM`) for universal team-sport rules. All universal event semantics and inter-event pair rules belong in PostgreSQL and flow to clients via API contracts (`studio-snapshot` / `EventDefinitions`).

#### Event Definition Metadata (`eventdefinitions`)
- **Reuse the existing universal columns** of [`01-Tables.sql`](../TTA.DataAccess/SQLScripts/01-Tables.sql): `ispositive`, `isshot`, `score` (`>= 0`, never negative), `foulimpact` ([`TTA.DataAccess.Enums.FoulImpact`](../TTA.DataAccess/Enums/FoulImpact.cs): `0 = None`, `1 = PersonalFoul`, `2 = DisqualificationWithSub`, `3 = DisqualificationNoSub`), `penaltydurationseconds`, and `isteamevent`.
- **Add `possessionchange INT NOT NULL DEFAULT 0 CHECK (possessionchange BETWEEN 0 AND 2)`**, backed by the strongly-typed C# enum `TTA.DataAccess.Enums.PossessionChange` and mirrored in Python and OpenAPI/TypeScript. The value is told from the view of the team of the event:

  | `PossessionChange` | Water polo seed |
  |---|---|
  | `Gained = 1` | `Steal`, `Sprint Won` |
  | `Lost = 2` | `Turnover`, `Bad Pass`, `Offensive Foul`, `Ball Under`, `Sprint Lost` |
  | `None = 0` | All others, including `Save`, `Shot Blocked`, and `Missed Shot` |

- **Add `isowngoal BOOLEAN NOT NULL DEFAULT FALSE`** with `CHECK (NOT isowngoal OR (ispositive = FALSE AND score > 0))`. This keeps `score` non-negative everywhere and still tells the two negative goal events apart:

  | Event | `ispositive` | `score` | `isowngoal` | Effect on the score |
  |---|---|---|---|---|
  | Goal | `TRUE` | `> 0` | `FALSE` | Credits `+score` to the team of the event |
  | Conceded goal (passive) | `FALSE` | `> 0` | `FALSE` | None: the opponent's `Goal` event already counts |
  | Own goal (standalone) | `FALSE` | `> 0` | `TRUE` | Credits `+score` to the opponent, without an opponent `Goal` event |

- **Add the composite uniqueness `CONSTRAINT uix_eventdefinitions_id_sport UNIQUE (id, sportid)`**, which the same-sport foreign keys of `eventdefinitionpairs` reference.

#### Goalkeeper Position Metadata (`playerpositiondefinitions`)
- **Add `isgoalkeeper BOOLEAN NOT NULL DEFAULT FALSE`.** The water polo seed sets it for the position `Goalkeeper` (`GK`) only. No client may recognize a goalkeeper by a position UUID, name, or short name.
- **API contract:** both snapshot endpoints return the flag per player as `isGoalkeeper` (`MatchAnalysisLineupPlayerResponse.IsGoalkeeper`): in `lineup` of `analysis-snapshot`, and in `homeLineup` / `guestLineup` of `studio-snapshot`.
- **`video-analyzer`** decides by the flag first. The goalkeeper positions of its sport profile only count for an older snapshot without the flag.

#### Paired Event Rules (`eventdefinitionpairs`)
The table is many-to-many because one event can belong to several pairs: `Save` pairs with the positive `Shot on Goal`, the negative `Weak Shot on Goal`, and `Penalty Missed`.

```sql
CREATE TABLE IF NOT EXISTS eventdefinitionpairs (
    sportid UUID NOT NULL REFERENCES sports(id) ON DELETE CASCADE,
    firsteventdefinitionid UUID NOT NULL,
    secondeventdefinitionid UUID NOT NULL,
    syncfieldmirrored BOOLEAN NOT NULL DEFAULT FALSE,
    syncshotlocation BOOLEAN NOT NULL DEFAULT FALSE,
    inferbyproximity BOOLEAN NOT NULL DEFAULT FALSE,

    PRIMARY KEY (firsteventdefinitionid, secondeventdefinitionid),
    CHECK (firsteventdefinitionid < secondeventdefinitionid),
    FOREIGN KEY (firsteventdefinitionid, sportid) REFERENCES eventdefinitions (id, sportid) ON DELETE CASCADE,
    FOREIGN KEY (secondeventdefinitionid, sportid) REFERENCES eventdefinitions (id, sportid) ON DELETE CASCADE
);
```

- **Canonical order:** `firsteventdefinitionid < secondeventdefinitionid` guarantees that each unordered pair exists at most once. The order carries no meaning about which team acted.
- **Same-sport integrity:** both composite foreign keys share the `sportid` of the row, so PostgreSQL itself rejects a pair of events from different sports.
- **Deletion:** both composite foreign keys use `ON DELETE CASCADE`, like the foreign key to `sports`. Deleting an event definition or a whole sport therefore removes its pairs instead of failing on them. A soft-deleted definition keeps its rows, but the pairs of soft-deleted definitions are not returned.
- **`syncfieldmirrored` / `syncshotlocation`:** the coordinate sync rules of Section 2.5, which also lists the water polo seed.
- **`inferbyproximity`:** permits matching unlinked events of opposite teams in the same period within `<= 2.0 s` when `mirroredEventId` is absent (e.g., `Turnover <-> Steal`). Two events match only if each is the closest possible partner of the other, so an event never takes the closer partner of another one.
- **Allowed, not mandatory:** a row defines an allowed pair, not a 100% linkage requirement. A saved `Penalty Missed` pairs with `Save`, whereas a wide or post `Penalty Missed` stands alone; `Missed Shot` never pairs with `Save`.

#### `video-analyzer` Multi-Sport Boundary
Keep a single `services/video-analyzer` service, split cleanly into a sport-agnostic core and isolated sport plugins (profiles). Adding a second sport adds a new sport profile without duplicating the core service.

| Part | Share | Contents |
|---|---|---|
| **Sport-agnostic core** | ~70% | API, jobs, FFmpeg stitcher, native `4K/6.2K` Loupe, disk project store, Gemini/cost client, chunk cache, and the generic database-driven pair, possession, and foul rules |
| **Sport plugins / profiles** | ~30% | Water polo prompts, the cap-color HSV classifier, deterministic sport-specific spots (`5 m` penalty, center sprint), and federation-specific paper protocol OCR (e.g., FWP Ukraine `ПРОТОКОЛ ГРИ`) |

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

> **Status (January 2027):** Stages 1, 2, 3, 4, and 4.5 are completed and merged into `dev`. Two full real matches are validated and published end-to-end: `Match-1` (Milestone 1a) and `Match-2` (Milestone 1b). Stage 4.6 is next, before `Match-3` (Milestone 1c) and Stage 5.

### Stage 1 — `video-analyzer` Hygiene & Core Accuracy (2–3 days)

**Status: ✅ Completed** — PR 1.1 (`#262`, `#263`, `#264`) and PR 1.2 (`#266`) are merged.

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

**Status: ✅ Completed** — PR 2.1 (`#268`), PR 2.2 (`#270`), and PR 2.3 (`#272`) are merged.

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

**Status: ✅ Completed** — PR 3.1 (`#274`), PR 3.1b (`#276`), PR 3.2 (`#278`), and PR 3.3 (`#280`) are merged.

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

**Status: ✅ Completed** — `TTA-frontend` pull requests PR 4.1 (`#199` / `#198`), PR 4.2 (`#201`), and PR 4.3 (`#203`) are merged.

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

#### Milestone 1a — First Full Real Match Baseline (`Match-1`, ✅ Completed)
- **Match:** `SHVSM VC "Mariupol"` vs `Kharkiv Oblast Team`, `18-11`, `52:25` of video stitched into a `2.46 GB` `1080p` review file.
- **Result:** the end-to-end publish to PostgreSQL succeeded with `205` events, `120` anchors, and `141` presences; the reports show exactly `18` goals and `700%` total play time.
- **Measured baseline:**

  | Metric | `Match-1` result |
  |---|---|
  | Gemini analysis cost | `~$2.65` (`+$0.04` for the rescan of unresolved crops) |
  | Background analysis time | `~48 min`, dominated by 4K crop extraction |
  | Analyst time, Step 3 (`Substitutions`) | `~90 min` |
  | Analyst time, Step 4 (`Final Review & Publish`) | `~60 min` |
  | Analyst time, total | `~150 min` vs. the `15–25 min` target |

- **Root causes observed:**
  - (a) 4 real goals and their goal stoppages in P2 and P4 were falsely lost. [`protocol_aligner.py`](../services/video-analyzer/src/video_analyzer/studio/protocol_aligner.py) dropped the 4 goals and pruned 3 of the 4 stoppages; the 4th stoppage (`1374.0 s`) had already been dropped earlier as an unpaired `StoppageStart`.
  - (b) [`team_classifier.py`](../services/video-analyzer/src/video_analyzer/pass2/team_classifier.py) over-excluded `188` blue-cap (`Guest`) tracklets, because the detector frequently labels blue caps as `"White team"`.
  - (c) Linear interpolation shifted `ESTIMATED TIME` exclusions and penalties by up to `~17 s`.
  - (d) Step 3 lacked the `4K/6.2K Loupe` and substitution hints.
  - (e) Pass 2 4K crop extraction took `~20 min` due to per-frame cold seeks, and Pass 1 did not checkpoint completed chunks.

---

### Stage 4.5 — Post-Match #1 Optimization & Block 2 Video Reports (5 PRs)

**Status: ✅ Completed** — PR 4.5.1 (`TTA-backend` `#286`), PR 4.5.2 (`TTA-frontend` `#205`), PR 4.5.2a (`TTA-backend` `#289`), PR 4.5.2b (`TTA-frontend` `#207`), and PR 4.5.3 (`TTA-frontend` `#209`) are merged, and Milestone 1b is complete.

> **Goal:** Remove the root causes measured in Milestone 1a, bring analyst time down toward the `15–25 min` target, move sport-specific event rules into PostgreSQL (Section 2.6), and deliver video-linked coach and player reports (Block 2) before the next two matches are processed.

#### PR 4.5.1 — `video-analyzer` Accuracy, Spatial Proposals & Speed (`TTA-backend`)
**Status: ✅ Completed** — `TTA-backend` PR `#286` (Issue `#285`) is merged into `dev`.

- **Goal alignment:** harden the order-preserving (DP) protocol goal alignment in [`protocol_aligner.py`](../services/video-analyzer/src/video_analyzer/studio/protocol_aligner.py) so that real goals and goal stoppages are never falsely pruned.
- **Unpaired goal-stoppage recovery:** recover goal stoppages whose `StoppageStart` has no matching `StoppageEnd` (such as `1374.0 s` in `Match-1`) instead of dropping them in [`anchor_reconciler.py`](../services/video-analyzer/src/video_analyzer/pass1/anchor_reconciler.py) before the protocol alignment runs.
- **Blue-cap attribution:** fix the over-exclusion of blue-cap (`Guest`) tracklets in [`team_classifier.py`](../services/video-analyzer/src/video_analyzer/pass2/team_classifier.py) when the detector mislabels blue caps as `"White team"`.
- **Timestamp refinement:** refine `ESTIMATED TIME` protocol exclusions and penalties within a targeted local window (`±25 s`) to eliminate the `±15–17 s` drift.
- **Spatial proposals:** set the deterministic coordinates of Section 2.5 (`5 m` penalty and `(50%, 50%)` sprint), and add editable approximate `LocationX/Y` and `ShotLocationX/Y` proposals from Pass 1 for open play and shots.
- **`Save` shot-map persistence:** change the seeded `Save` (`ASV`, `6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55`) system definition from `isshot = false` to `isshot = true` in [`03-Infrastructure-and-Seed.sql`](../TTA.DataAccess/SQLScripts/03-Infrastructure-and-Seed.sql), and sync [`WaterpoloSeedDataTests.cs`](../TTA.Tests.Integration/Repository/WaterpoloSeedDataTests.cs), [`waterpolo_default_snapshot.json`](../services/video-analyzer/sample_snapshots/waterpolo_default_snapshot.json), the shot definitions in [`profile.py`](../services/video-analyzer/src/video_analyzer/sport/profile.py), and [`test_system_catalog_ids.py`](../services/video-analyzer/tests/test_system_catalog_ids.py). `sync_match_batch` then retains `ShotLocationX / ShotLocationY` on synced `Save` events, and `MatchShotMap` displays goalkeeper saves alongside conceded goals.
- **Soft substitution hints for Step 3:** surface confident Pass 2 visual cap readings of players currently marked on the bench (and optional Pass 1 visible re-entry hints).
- **Speed and resilience:** batch Pass 2 4K crop extraction (a single seek per event window instead of per-frame seeks), and checkpoint completed Pass 1 chunks to disk so that a run can resume after transient `429` or network failures without losing progress.

#### PR 4.5.2 — Step 3 Speedups, Step 4 Spatial Sync & UX Polish (`TTA-frontend`, `< 80` changed files)
**Status: ✅ Completed** — `TTA-frontend` PR `#205` (Issue `#204`) is merged into `dev`.

- **Step 3 (`Substitutions`):**
  - Embed the pause-only `4K/6.2K Loupe` (`Select Loupe Area`, plus an optional saved 1-click re-entry corner box).
  - Add protocol-goal and timeout fallback jump buttons to `QuickJumpStrip`, available even when stoppages are unpaired.
  - Show soft `"Seen in video while on bench"` hints from confident Pass 2 cap sightings alongside the protocol `MISSED SUBSTITUTIONS`.
- **Step 4 (`Final Review & Publish`):**
  - Auto-sync mirrored coordinates per Section 2.5 with an opt-out toggle; never auto-sync `Shot Blocked <-> Field Block` on the field.
  - Add a quick confirm / accept-top-candidate shortcut and clear keycap hints. `usePlayerShortcuts.ts` already falls back to `event.code` (`BracketLeft` / `BracketRight`) for both UA and EN keyboard layouts, so only audit any remaining focus or UA-layout edge case.
  - Show clear `401` Auth0 session-expired guidance in `PublishDialog`, reassuring the analyst that edits remain safely persisted in `localStorage`.
- **Report polish:** format clean timestamps concisely (`MM:SS` / `HH:MM:SS`) in `PlayerDetailedReportView` instead of raw 7-digit fractional ticks.

#### PR 4.5.2a — Multi-Sport Data-Driven Event Rules & `Weak Shot on Goal` (`TTA-backend`)
**Status: ✅ Completed** — `TTA-backend` PR `#289` (Issue `#288`) is merged into `dev`.

- **Schema ([`01-Tables.sql`](../TTA.DataAccess/SQLScripts/01-Tables.sql)):** implement the contract of Section 2.6.
  - Add the `TTA.DataAccess.Enums.PossessionChange` enum (`None = 0`, `Gained = 1`, `Lost = 2`).
  - Add `possessionchange`, `isowngoal` (with its `CHECK` invariant), and `uix_eventdefinitions_id_sport` to `eventdefinitions`.
  - Add the `eventdefinitionpairs` table with `ON DELETE CASCADE` on both composite foreign keys.
  - Add `isgoalkeeper` to `playerpositiondefinitions`.
- **Seed ([`03-Infrastructure-and-Seed.sql`](../TTA.DataAccess/SQLScripts/03-Infrastructure-and-Seed.sql)):**
  - Add the negative system event `Weak Shot on Goal` (`WSG`, `isShot = true`, `score = 0`).
  - Add all 9 water polo pairs of Section 2.5, including `Weak Shot on Goal <-> Save`, `Shot Blocked <-> Field Block` (`false / false / false`), and `Turnover <-> Steal` (`inferbyproximity = true`).
  - Populate `possessionchange` (`Gained`: `Steal`, `Sprint Won`; `Lost`: `Turnover`, `Bad Pass`, `Offensive Foul`, `Ball Under`, `Sprint Lost`) and `isowngoal` (`Own Goal`).
  - Set `isgoalkeeper` for the position `Goalkeeper`.
- **`.NET` propagation:** carry `possessionChange`, `isOwnGoal`, `eventDefinitionPairs`, and `isGoalkeeper` (`MatchAnalysisLineupPlayerResponse.IsGoalkeeper`) through [`02-Storage-procedures.sql`](../TTA.DataAccess/SQLScripts/02-Storage-procedures.sql), `SqlStatements` / `SqlParameters`, repositories, MediatR handlers and validators, the EventDefinition DTOs, `GET /api/matches/{matchId}/teams/{teamId}/analysis-snapshot`, and `GET /api/matches/{matchId}/studio-snapshot`.
- **`video-analyzer`:**
  - Consume `eventDefinitionPairs`, `possessionChange`, and `isOwnGoal` from `studioSnapshot` in [`spatial_coords.py`](../services/video-analyzer/src/video_analyzer/studio/spatial_coords.py), [`active_roster.py`](../services/video-analyzer/src/video_analyzer/studio/active_roster.py) together with its caller [`attribution.py`](../services/video-analyzer/src/video_analyzer/studio/attribution.py) (which holds the hardcoded possession and own-goal rules today), and [`sport/events.py`](../services/video-analyzer/src/video_analyzer/sport/events.py).
  - Recognize goalkeepers by `isGoalkeeper` of the lineup before the sport profile is asked.
  - Take the timed exclusion from `penaltyDurationSeconds`: an event that has it and does not disqualify removes its player for that time.
  - Sync `Weak Shot on Goal` (`WSG`) in [`waterpolo_default_snapshot.json`](../services/video-analyzer/sample_snapshots/waterpolo_default_snapshot.json) and [`test_system_catalog_ids.py`](../services/video-analyzer/tests/test_system_catalog_ids.py), keeping the AI default on the positive `Shot on Goal`.

#### PR 4.5.2b — Remove Sport-Specific Hardcoding from Match Studio (`TTA-frontend`, `< 80` changed files)
**Status: ✅ Completed** — `TTA-frontend` PR `#207` (Issue `#206`) is merged into `dev`.

- Sync `src/api/swagger.json` and regenerate `src/api/types.ts` with `PossessionChange`, `isOwnGoal`, `eventDefinitionPairs`, `isGoalkeeper`, and `Weak Shot on Goal`.
- Update `StudioEventDefinition`, `StudioSnapshot`, and the Dexie and EventDefinition configurator types as needed.
- Replace the hardcoded `WATER_POLO_EVENT_IDS` logic in `spatialSyncUtils.ts`, `rosterStatusUtils.ts`, `deadTimeSkipUtils.ts`, `publishReadinessUtils.ts`, `reviewEditUtils.ts`, `EventInspector.tsx`, and `eventDefinitionIds.ts` with database-driven metadata: `eventDefinitionPairs`, `possessionChange`, `isOwnGoal`, `isGoalkeeper` (instead of a goalkeeper position ID or name), `score`, `isPositive`, `foulImpact`, `penaltyDurationSeconds`, and `isTeamEvent`.
- Leave only the federation-specific FWP Ukraine paper protocol code mapping in `protocolConstants.ts`.

#### PR 4.5.3 — Block 2: Video-Linked Coach & Player Reports (`TTA-frontend`, `< 80` changed files)
**Status: ✅ Completed** — `TTA-frontend` PR `#209` (Issue `#208`) is merged into `dev`. Live browser playback is verified for local Match Studio engine URLs and for unlisted YouTube links, across `PlayerDetailedReportView`, `MatchSpatialMap`, and `MatchShotMap`.

- Add a reusable `VideoClipModal` (built on `ModalDialog` with `inert` on the background) supporting all three `reviewVideoUrl` sources:
  1. Unlisted YouTube links (`youtube.com` / `youtu.be`).
  2. Direct `.mp4` / Cloudflare R2 / CDN URLs (HTML5 `<video>` with speed and `±5 s` controls).
  3. Local Match Studio engine URLs.
- Add a clickable **Play Video** trigger (starting at `videoTimeSec - 2 s`) to every timed event in `PlayerDetailedReportView`, `MatchSpatialReportView`, and `MatchShotMap`.
- Check the `.NET` report DTOs and extend them only if an endpoint omits `reviewVideoUrl`.

#### Milestone 1b — `Match-2` Baseline (✅ Completed)
- **Match:** `Kharkiv Oblast Team` vs `VC "Kharkiv"`, `12-10`, `51:00` of video stitched into one `1080p` review file.
- **Result:** the end-to-end publish succeeded with `182` events, `112` time anchors, `90` presences, and the final score `12:10`. Block 2 clip playback is verified in Chrome for the unlisted YouTube link and for the local engine URL.
- **Measured against `Match-1`:**

  | Metric | `Match-1` | `Match-2` |
  |---|---|---|
  | Stitched review video | `52:25` | `51:00` |
  | Background analysis time | `~48 min` | `31 min` (`-35%`) |
  | Gemini cost | `~$2.72` (`$2.69` in the draft diagnostics, at the prices of `config.py`) | `$3.62` (total spend, at the 2027 prices) |
  | Published events / time anchors / presences | `205` / `120` / `141` | `182` / `112` / `90` |
  | Players resolved, Home (white caps) | `60%` (`62` resolved / `42` unresolved) | `60%` (`53` / `35`) |
  | Players resolved, Guest (blue caps) | `64%` (`63` / `35`) | `69%` (`58` / `26`) |
  | Analyst time, Step 3 (`Substitutions`) | `~90 min` | `~60 min`, thanks to the `4K` Loupe |
  | Analyst time, Step 4 (`Final Review & Publish`) | `~60 min` | `~60 min` |
  | Analyst time, total (estimated) | `~150 min` | `~120 min` vs. the `15–25 min` target |

- **Why `Match-2` cost more:** the introductory 50% discount expired on `2026-12-31`. Since `2027-01-01`, both `gemini-4-hydrogen` and `gemini-3.8-flash` cost `$1.50 / $7.50` per 1M input / output tokens on the [official price list](https://ai.google.dev/gemini-api/docs/pricing).
  - **Pass 1 (`gemini-4-hydrogen`) is not the difference:** [`config.py`](../services/video-analyzer/src/video_analyzer/config.py) already prices it at `$1.50 / $7.50`, which gives `$2.49` for each match.
  - **Price (`~$0.72`):** `config.py` still holds `$0.50 / $3.00` for `gemini-3.8-flash`, so the local estimate for `Match-2` was only `$2.90`.
  - **Usage (`~$0.21` at the prices of `config.py`):** mostly the new `±25 s` timestamp refinement of PR 4.5.1. At the 2027 prices, the tokens of `Match-1` would cost `~$3.03`.
- **Blue-cap attribution fix confirmed:** Guest blue caps now outperform Home white caps (`69%` vs. `60%`). Among the events that only the video reports (without protocol rows), the Guest share rose from `33%` to `45%`, while Home stayed at `34–35%`. All protocol goals and timeouts are preserved across P1–P4.
- **Root causes observed:**
  - (a) **Price:** the standard interactive price of `$1.50 / $7.50` for both models makes a run cost `~$3.62`, and the outdated `gemini-3.8-flash` price makes the local estimates too low.
  - (b) **Missing earned fouls:** `20` of the `21` protocol exclusions and penalties had no `Exclusion Earned` / `Penalty Earned` partner.
    - [`draft_assembly.py`](../services/video-analyzer/src/video_analyzer/studio/draft_assembly.py) mirrors a protocol foul only if the video shows it too (`placed.event is not None`).
    - For exclusions, [`physical_actions.py`](../services/video-analyzer/src/video_analyzer/studio/physical_actions.py) also requires the fouled player to be seen (`mirror_needs_secondary=True`, `secondary_bbox`).
    - Earned fouls added by hand have no `mirroredEventId`, so their field coordinates were not mirrored automatically.
  - (c) **Manual search for substitutions:** Step 3 still required scrubbing through the match video (`~60 min`), because no local re-entry zone activity hints exist yet.
  - (d) **Secretary errors:** genuine mistakes of the paper protocol (e.g., a roster foul mark for a player who never entered the water) cannot be dismissed, so their warnings persist in Steps 1, 2, and 4 and in the publish readiness check.
  - (e) **Repeated paid rescans:** another cap-crop rescan queries unreadable crops again even if the same active 7 were already tried. Step 3 shows neither how many crops were rescanned nor how many unresolved events already have candidate suggestions.

---

### Stage 4.6 — `-50%` Batch API, Default Paired Fouls, Secretary-Error Dismissal & `$0` Re-entry Zone Detection (2 PRs, before `Match-3`)

**Status: ⏭️ Next**

> **Goal:** Remove the root causes measured in Milestone 1b: halve the Gemini cost without changing the models, stop adding earned fouls by hand, and shorten the substitution pass before `Match-3` is processed.

**Model selection decision:**

| Slot | Model | Decision |
|---|---|---|
| Pass 1 and Protocol OCR | `gemini-4-hydrogen` | Keep |
| Pass 2 cap OCR and fast Verifier tier | `gemini-3.8-flash` | Keep |

- **Reason for `gemini-3.8-flash`:** the benchmark of Issue `#209` measured `0` confident-wrong cap reads, `46/46` cap colors, and a higher recall than `gemini-4-hydrogen`. Its configured rate limit is `120 RPM` instead of `10 RPM`.
- **Do not regress to `gemini-3.5-flash-lite`** to save cost.
- **Cost reduction:** the same models through the **Gemini Batch API** at `$0.75 / $3.75` per 1M tokens, i.e. 50% off without a loss of model quality. The fast **Interactive** mode stays selectable whenever a quick turnaround is needed.

#### PR 4.6.1 — `video-analyzer` Batch API (`-50%`), Default Removable Paired Fouls, Dismissable Roster Hints & `$0` Re-entry Activity Scanner (`TTA-backend`)
- **Price sync:** set `gemini-3.8-flash` to `$1.50 / $7.50` in `DEFAULT_GEMINI_MODEL_PRICING_USD_PER_1M` ([`config.py`](../services/video-analyzer/src/video_analyzer/config.py)) and add a `0.5x` multiplier for the Batch tier, so that the estimated costs match Google AI Studio.
- **Gemini Batch API mode (`executionMode: "interactive" | "batch"`):**
  - Use it for Pass 1, and for Pass 2 and the Verifier where beneficial. Interactive mode remains available.
  - Persist `batchJobName` on disk, so that a batch run in flight survives a restart of the service or the PC.
  - **Expected cost of a full match:** `~$1.80` instead of `~$3.62` if all stages run as batches, or `~$2.37` if only Pass 1 does.
  - **Turnaround:** Google targets `24 h` per batch job, although most finish much sooner. The stages depend on each other, so every batched stage adds its own wait.
  - Before building on it, confirm with one real chunk that a batch request honors the uploaded video file and its `4 fps` sampling (`video_metadata`).
- **Default-generated removable paired protocol fouls:**
  - Generate a linked `Exclusion Earned` / `Penalty Earned` candidate (`mirroredEventId`, `needsReview = true`) by default for every protocol `Exclusion` (`В`) and `Penalty Committed` (`П`), with field coordinates mirrored through `eventDefinitionPairs`.
  - Disciplinary or technical exclusions and penalties have **no fouled opponent**. The generated partner is therefore **not** locked as a protocol row: the analyst can delete it with 1 click in Step 4, which does not affect the protocol foul itself.
- **Idempotent cap-crop rescan:** skip a crop only if its `evidence.rescan` already ran with the same configured cap-OCR model for the same `allowed_caps` or a superset of them. Persist the model on `StudioCapReading` for this check, so that a change of the configured model still rescans the unresolved crops. Return `rescannedCropCount` in the re-attribution diagnostics.
- **Secretary-error dismissal (`dismissedRosterHints`):** persist dismissed `unplacedRosterHints` in `studio_project.json`, and exclude them from the protocol alignment and the warnings.
- **`$0` Re-entry Box Activity Detector:** add a local OpenCV/FFmpeg scanner (`POST /v1/studio/projects/{id}/detect-reentry`, target `~15 s`, no paid API calls). It scans `match_review_1080p.mp4` inside the Home and Guest re-entry zones selected by the analyst and returns candidate substitution timestamps (`reentryActivityHints`) for Step 3.

#### PR 4.6.2 — Studio Batch Toggle, Secretary-Error Ignore, Re-entry Scan & Map UX Polish (`TTA-frontend`, `< 80` changed files)
- **Step 1:** add an **"Ignore (secretary error)"** / **"Restore"** action to each `unplacedRosterHint`. Ignoring a hint clears the `Player Fouls` error and the warnings of Step 2, Step 4, and the publish readiness check.
- **Step 2:** add an **Interactive (Fast)** vs. **Batch API (-50%)** selector with the persisted batch job status and the estimated cost.
- **Step 3:**
  - Support separate Home and Guest `Re-entry Box` regions.
  - Add **"Scan Re-entry Zones ($0)"** with quick-jump controls over the detected re-entry activity moments.
  - Show an informative re-attribution summary (`N crops rescanned · M unresolved events have candidate suggestions`).
- **Step 4:**
  - Display the field map without unnecessary vertical scrolling, and persist the open/collapsed state of `Spatial Maps`.
  - Ensure that the 1-click deletion of a default-generated `Exclusion Earned` / `Penalty Earned` never removes its linked protocol foul.
  - Fix the missing punctuation between `Failed to fetch` and `TTA may have stored...` in `PublishDialog` / `useMatchPublish`.

#### Milestone 1c — Upgraded Validation on `Match-3` (`22-8`)
- Process `Match-3` (`SHVSM VC "Mariupol"` vs `VC "Kharkiv"`, 5 clips) end-to-end with the `-50%` Batch API, `$0` re-entry zone scanning, and default paired fouls.
- Measure the turnaround time (background and analyst) and the cost against Milestones 1a and 1b before Stage 5 starts.

---

### Stage 5 — Fujifilm X-M5 (6.2K) + Viltrox AF 9mm f/2.8 Calibration (1–1.5 weeks)

> **Goal:** Validate static full-pool filming at training and enable distortion-corrected geometry before the February 2027 Super League tour.

#### Step 5.0 — Pool Training Field Test
- **Camera position (MiKomp pool):** Row 6–7 stands + `+2.3 m` weighted tripod (`~8 m` height above water, `~25°` downward pitch) to capture 100% of the `25 m` pool and all 4 corners without spectator or referee obstruction; remote control via `FUJIFILM XApp`.
- **Camera settings:** `6.2K Open Gate (3:2, 6240x4160, 29.97p)`, **`10-bit 4:2:0` (`100 Mbps`)** for native GPU hardware decoding, **`Digital IS = OFF`**, manual focus and white balance, `1/500 s` shutter (plus brief `1/250 s` and `1/125 s` checks against pool LED flicker), external USB-PD power, and a 60-minute continuous thermal soak test.

#### PR 5.1 — Static 6.2K Pipeline, Lens Undistortion & Automatic `LocationX / LocationY`
- Calibrate and remove Viltrox 9mm `>8%` complex/mustache distortion (`undistort`) and support 4-corner pool homography in Match Studio to populate **`LocationX / LocationY` (`0..100%`)** automatically for open-play TTAs of both teams.
- Crop a tight `Pool ROI` directly inside FFmpeg before mezzanine encoding (`1920x640` water-only frame without ceiling/stands), disable `SparseOpticalFlowGMC` for tripod-mounted video, and introduce **2-tile (left/right half-pool) detector inference** to eliminate the `6240 -> 1280 -> 640` double downscale.
- Add motion/player detection in a static re-entry corner ROI for automatic `$0` substitution hints on tripod-mounted 6.2K footage. This adapts and sharpens the `$0` re-entry activity detector of PR 4.6.1 for static `6.2K` footage.

---

### Stage 6 — Future Queue (Post-February 2027 Tour)

1. **Fine-Tuned Local ONNX Detector (`YOLO11s/m`):** Train on 300–500 real Fujifilm X-M5 pool frames to eliminate external Roboflow API latency and cost.
2. **Deferred `#237` Re-Evaluation:** Revisit conceded-goal and center-feed assist back-tracking recall only if gaps remain after Milestone 1c (see Section 3).
