CREATE SCHEMA IF NOT EXISTS auth;

-- ==========================================
-- 1. GEOGRAPHY & USERS
-- ==========================================

CREATE TABLE countries (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    code VARCHAR(3) NOT NULL UNIQUE,
    createdat TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE regions (
    id SERIAL PRIMARY KEY,
    countryid INT NOT NULL REFERENCES countries(id) ON DELETE RESTRICT,
    name VARCHAR(100) NOT NULL,
    UNIQUE(countryid, name)
);

CREATE INDEX ix_regions_countryid ON regions (countryid);

CREATE TABLE cities (
    id UUID PRIMARY KEY,
    regionid INT NOT NULL REFERENCES regions(id),
    name VARCHAR(100) NOT NULL,
    UNIQUE(regionid, name)
);

CREATE TABLE users (
    id VARCHAR(64) PRIMARY KEY,
    email VARCHAR(255) NOT NULL UNIQUE,
    displayname VARCHAR(50) NOT NULL CHECK (char_length(displayname) >= 3),
    createdat TIMESTAMPTZ NOT NULL
);

-- ==========================================
-- 2. SPORT DEFINITIONS
-- ==========================================

CREATE TABLE sports (
    id UUID PRIMARY KEY,
    name VARCHAR(50) NOT NULL UNIQUE,
    shortname VARCHAR(10) NOT NULL,
    defaultconfigid UUID NOT NULL
);

CREATE TABLE playerpositiondefinitions (
    id UUID PRIMARY KEY,
    sportid UUID NOT NULL REFERENCES sports(id) ON DELETE CASCADE,
    name VARCHAR(50) NOT NULL,
    shortname VARCHAR(5) NOT NULL,
    -- Marks the goalkeeper position of a sport, so that no client has to know its identifier or name
    isgoalkeeper BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE sportconfigurations (
    id UUID PRIMARY KEY,
    sportid UUID NOT NULL REFERENCES sports(id) ON DELETE CASCADE,
    usescleantime BOOLEAN NOT NULL,
    periodscount INT NOT NULL,
    perioddurationminutes INT NOT NULL,
    fieldsize VARCHAR(50) NOT NULL,
    rosterlimit INT NOT NULL,
    lineuplimit INT NOT NULL,
    activeplayerslimit INT NOT NULL,
    playground TEXT NOT NULL,
    shotmap TEXT NULL,
    fieldlength NUMERIC(5,2) NOT NULL,
    fieldwidth NUMERIC(5,2) NOT NULL,
    maxpersonalfouls INT NULL CHECK (maxpersonalfouls IS NULL OR maxpersonalfouls > 0),
    UNIQUE (sportid, id)
);

-- Deferred Foreign Key allows circular seeding within a single transaction/block
ALTER TABLE sports 
ADD CONSTRAINT fk_sports_default_config 
FOREIGN KEY (id, defaultconfigid) 
REFERENCES sportconfigurations (sportid, id)
DEFERRABLE INITIALLY DEFERRED;

-- ==========================================
-- 3. ORGANIZATIONS (CLUBS) & TEAMS
-- ==========================================

CREATE TABLE clubs (
    id UUID PRIMARY KEY,
    cityid UUID NOT NULL REFERENCES public.cities(id),
    name VARCHAR(100) NOT NULL,
    createdat TIMESTAMPTZ NOT NULL
);
CREATE INDEX ix_clubs_cityid ON clubs (cityid);

CREATE TABLE teams (
    id UUID PRIMARY KEY,
    clubid UUID NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
    sportid UUID NOT NULL REFERENCES sports(id),
    name VARCHAR(100) NOT NULL,
    minbirthyear INT NULL, 
    gender INT NOT NULL, -- 0: Male, 1: Female
    createdat TIMESTAMPTZ NOT NULL,
    CONSTRAINT chk_teams_gender CHECK (gender IN (0, 1))
);

CREATE INDEX ix_teams_clubid ON teams (clubid);
CREATE INDEX ix_teams_sportid ON teams (sportid);
CREATE INDEX ix_teams_gender ON teams (gender);
CREATE INDEX ix_teams_club_sport ON teams (clubid, sportid);

CREATE TABLE teammemberships (
    id UUID PRIMARY KEY,
    userid VARCHAR(64) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    teamid UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    roleinteam INT NOT NULL, -- Maps to TeamRole Enum
    joinedat TIMESTAMPTZ NOT NULL,
    leftat TIMESTAMPTZ NULL,
    isprimary BOOLEAN NOT NULL,
    CONSTRAINT chk_teammemberships_left_after_joined 
        CHECK (leftat IS NULL OR leftat >= joinedat),
    -- 0:HeadCoach, 1:AssistantCoach, 2:ClubDirector, 3:TeamManager, 4:Analyst, 5:Player, 6:Captain
    CONSTRAINT chk_teammemberships_role CHECK (roleinteam BETWEEN 0 AND 6)
);
-- Create a partial unique index to ensure a user has ONLY ONE active primary membership.
-- This prevents race conditions where a user could end up with multiple isprimary=TRUE 
-- records across different teams.
CREATE UNIQUE INDEX IF NOT EXISTS uix_teammemberships_active_primary_per_user 
ON teammemberships (userid) 
WHERE (isprimary = TRUE AND leftat IS NULL);

-- ==========================================
-- 4. TOURNAMENTS & MATCHES
-- ==========================================

CREATE TABLE public.tournaments (
    id UUID PRIMARY KEY,
    sportid UUID NOT NULL,
    configurationid UUID NOT NULL,
    cityid UUID NOT NULL REFERENCES public.cities(id),
    ownerid VARCHAR(64) NOT NULL REFERENCES public.users(id),
    name VARCHAR(200) NOT NULL,
    isjit BOOLEAN NOT NULL DEFAULT FALSE, -- System flag to identify JIT Quick Match tournaments
    startdate TIMESTAMPTZ NOT NULL,
    enddate TIMESTAMPTZ NULL,
    createdat TIMESTAMPTZ NOT NULL,
    
    -- Mandatory constraint: Ensures the configuration belongs to the selected sport
    CONSTRAINT fk_tournaments_sport_config
        FOREIGN KEY (sportid, configurationid) 
        REFERENCES public.sportconfigurations (sportid, id),
        
    -- Date integrity check
    CONSTRAINT chk_tournaments_end_after_start 
        CHECK (enddate IS NULL OR enddate >= startdate)
);

-- Essential indexes for performance
CREATE INDEX ix_tournaments_cityid ON public.tournaments (cityid);
CREATE INDEX ix_tournaments_sportid ON public.tournaments (sportid);
CREATE INDEX ix_tournaments_ownerid ON public.tournaments (ownerid);
CREATE INDEX ix_tournaments_isjit ON public.tournaments (isjit);

-- Guarantees at most one JIT Quick Match sandbox tournament per sport configuration
CREATE UNIQUE INDEX IF NOT EXISTS uix_tournaments_jit_configuration
    ON public.tournaments (configurationid) WHERE (isjit = TRUE);

CREATE TABLE matches (
    id UUID PRIMARY KEY,
    tournamentid UUID NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    hometeamid UUID NOT NULL REFERENCES teams(id),
    guestteamid UUID NOT NULL REFERENCES teams(id),
    scheduledat TIMESTAMPTZ NOT NULL,
    matchnumber VARCHAR(50) NULL,
    venue VARCHAR(200) NULL,
    temperature FLOAT NULL,
    homescore INT NULL,
    guestscore INT NULL,
    createdat TIMESTAMPTZ NOT NULL,
    -- Creator of a JIT Quick Match (NULL for scheduled matches). Grants write access to that Quick Match only;
    -- reset to NULL when the user is deleted, which leaves the match manageable by Global Admins only (fail closed).
    createdbyuserid VARCHAR(64) NULL REFERENCES public.users(id) ON DELETE SET NULL,
    -- Location of the stitched review video. All *videosec / videotimesec columns are offsets on its timeline
    reviewvideourl TEXT NULL
);

-- Supports creator-scoped Quick Match lookups and the users(id) foreign key
CREATE INDEX IF NOT EXISTS ix_matches_createdbyuserid ON public.matches (createdbyuserid);

-- ==========================================
-- USER TRACKED MATCHES (QUICK MATCH CATCHING)
-- ==========================================

CREATE TABLE public.usertrackedmatches (
    userid VARCHAR(64) NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    matchid UUID NOT NULL REFERENCES public.matches(id) ON DELETE CASCADE,
    teamid UUID NOT NULL REFERENCES public.teams(id) ON DELETE CASCADE,
    PRIMARY KEY (userid, matchid, teamid)
);

CREATE INDEX ix_usertrackedmatches_userid ON public.usertrackedmatches(userid);
CREATE INDEX ix_usertrackedmatches_matchid ON public.usertrackedmatches(matchid);

-- ==========================================
-- 5. PLAYERS & ROSTERS
-- ==========================================

CREATE TABLE players (
    id UUID PRIMARY KEY,
    homeclubid UUID NOT NULL REFERENCES clubs(id),
    firstname VARCHAR(100) NOT NULL,
    lastname VARCHAR(100) NOT NULL,
    birthdate DATE NOT NULL,
    gender INT NOT NULL, -- 0: Male, 1: Female
    createdat TIMESTAMPTZ NOT NULL,
    CONSTRAINT chk_players_gender CHECK (gender IN (0, 1))
);

CREATE TABLE playermetrics (
    id UUID PRIMARY KEY,
    playerid UUID NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    weight FLOAT NULL,
    height FLOAT NULL,
    measuredat TIMESTAMPTZ NOT NULL
);

CREATE TABLE playerrosters (
    id UUID PRIMARY KEY,
    playerid UUID NOT NULL REFERENCES players(id),
    tournamentid UUID NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    teamid UUID NOT NULL REFERENCES teams(id),
    number INT NOT NULL,
    positionid UUID NOT NULL REFERENCES playerpositiondefinitions(id),
    createdat TIMESTAMPTZ NOT NULL,
    
    -- CONSTRAINT 1: Ensures a player is registered ONLY ONCE per tournament (across all teams).
    -- This prevents the same player from representing different teams in one tournament.
    CONSTRAINT uix_playerrosters_tournament_player UNIQUE (tournamentid, playerid),
    
    -- CONSTRAINT 2: Ensures jersey numbers are unique within a single team for a specific tournament.
    -- This handles the race-condition duplicate issue identified by the analysis.
    CONSTRAINT uix_playerrosters_tournament_team_number UNIQUE (tournamentid, teamid, number)
);

-- Indexes to speed up searches
CREATE INDEX ix_playerrosters_tournament ON playerrosters (tournamentid);
CREATE INDEX ix_playerrosters_team ON playerrosters (teamid);

CREATE TABLE matchlineups (
    id UUID PRIMARY KEY,
    matchid UUID NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    playerrosterid UUID NOT NULL REFERENCES playerrosters(id) ON DELETE CASCADE,
    number INT NOT NULL,
    positionid UUID NOT NULL REFERENCES playerpositiondefinitions(id),

    -- Uniqueness constraint ensuring a player is registered only once per match protocol
    CONSTRAINT uix_matchlineups_match_player
        UNIQUE (matchid, playerrosterid),

    -- Composite PK/FK target to link (matchlineup, match) tuples in foreign keys
    CONSTRAINT uix_matchlineups_id_match UNIQUE (id, matchid)
);

-- Index for fast lookup of all players in a specific match
CREATE INDEX ix_matchlineups_matchid ON public.matchlineups (matchid);

-- Index for checking player participation across different matches
CREATE INDEX ix_matchlineups_playerrosterid ON public.matchlineups (playerrosterid);

-- ==========================================
-- 6. TTA ENGINE (EVENTS & TIME)
-- ==========================================

CREATE TABLE eventdefinitions (
    id UUID PRIMARY KEY,
    sportid UUID NOT NULL REFERENCES sports(id) ON DELETE CASCADE,
    ownerid VARCHAR(64) NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    name VARCHAR(50) NOT NULL,
    shortname VARCHAR(10) NOT NULL,
    ispositive BOOLEAN NOT NULL,
    isshot BOOLEAN NOT NULL DEFAULT FALSE,
    score INT NOT NULL DEFAULT 0 CHECK (score >= 0),
    defaultposition INT NULL,
    foulimpact INT NOT NULL DEFAULT 0 CHECK (foulimpact BETWEEN 0 AND 3),
    penaltydurationseconds INT NULL CHECK (penaltydurationseconds IS NULL OR penaltydurationseconds > 0),
    -- Team-level events (e.g., team timeouts) remain visible on the match timeline but are excluded
    -- from individual player statistics and personal action cards
    isteamevent BOOLEAN NOT NULL DEFAULT FALSE,
    issoftdeleted BOOLEAN NOT NULL DEFAULT FALSE,
    createdat TIMESTAMPTZ NOT NULL,
    -- Ball possession after the event, from the view of the team of the event (PossessionChange Enum):
    -- 0:None, 1:Gained, 2:Lost
    possessionchange INT NOT NULL DEFAULT 0
        CONSTRAINT chk_eventdefinitions_possessionchange CHECK (possessionchange BETWEEN 0 AND 2),
    -- TRUE for a standalone own goal: its score counts for the opponent, who records no goal event.
    -- A passive conceded goal keeps FALSE, because the goal event of the opponent already counts
    isowngoal BOOLEAN NOT NULL DEFAULT FALSE,

    CONSTRAINT chk_eventdefinitions_owngoal_negative_score
        CHECK (NOT isowngoal OR (ispositive = FALSE AND score > 0)),

    -- Target of the same-sport composite foreign keys of eventdefinitionpairs
    CONSTRAINT uix_eventdefinitions_id_sport UNIQUE (id, sportid)
);

-- Partial unique index for active system event definitions (per sport and positivity)
CREATE UNIQUE INDEX uix_eventdefinitions_system_active_name 
ON eventdefinitions (sportid, name, ispositive) 
WHERE (ownerid IS NULL AND issoftdeleted = FALSE);

-- Partial unique index for active custom user event definitions (per sport, owner, and positivity)
CREATE UNIQUE INDEX uix_eventdefinitions_custom_active_name 
ON eventdefinitions (sportid, ownerid, name, ispositive) 
WHERE (ownerid IS NOT NULL AND issoftdeleted = FALSE);

-- Index to optimize lookups by owner and soft-delete state
CREATE INDEX ix_eventdefinitions_owner_active 
ON eventdefinitions (sportid, ownerid) 
WHERE (issoftdeleted = FALSE);

-- Allowed pairs of event definitions that describe one action from the view of both teams.
-- Many-to-many: one definition may belong to several pairs. A row allows a pair, it does not require one.
CREATE TABLE IF NOT EXISTS eventdefinitionpairs (
    sportid UUID NOT NULL REFERENCES sports(id) ON DELETE CASCADE,
    firsteventdefinitionid UUID NOT NULL,
    secondeventdefinitionid UUID NOT NULL,
    -- Both events share one field position, mirrored as (100 - X, 100 - Y)
    syncfieldmirrored BOOLEAN NOT NULL DEFAULT FALSE,
    -- Both events share one shot map position, copied unchanged
    syncshotlocation BOOLEAN NOT NULL DEFAULT FALSE,
    -- Events without a link may be matched when they are close to each other in time
    inferbyproximity BOOLEAN NOT NULL DEFAULT FALSE,

    PRIMARY KEY (firsteventdefinitionid, secondeventdefinitionid),

    -- Stores every unordered pair at most once; the order does not tell which team acted
    CONSTRAINT chk_eventdefinitionpairs_canonical_order
        CHECK (firsteventdefinitionid < secondeventdefinitionid),

    -- Both keys share the sportid of the row, which rejects pairs of different sports
    CONSTRAINT fk_eventdefinitionpairs_first
        FOREIGN KEY (firsteventdefinitionid, sportid)
        REFERENCES eventdefinitions (id, sportid) ON DELETE CASCADE,

    CONSTRAINT fk_eventdefinitionpairs_second
        FOREIGN KEY (secondeventdefinitionid, sportid)
        REFERENCES eventdefinitions (id, sportid) ON DELETE CASCADE
);

-- Supports loading all pairs of a sport and the sports(id) foreign key
CREATE INDEX IF NOT EXISTS ix_eventdefinitionpairs_sportid ON eventdefinitionpairs (sportid);

-- Table storing active enabled TTA choices and custom layout order per user
CREATE TABLE usereventpresets (
    userid VARCHAR(64) NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    eventdefinitionid UUID NOT NULL REFERENCES public.eventdefinitions(id) ON DELETE CASCADE,
    sortorder INT NOT NULL DEFAULT 0,
    createdat TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    
    PRIMARY KEY (userid, eventdefinitionid)
);

-- Performance index for rapid user preset lookups
CREATE INDEX ix_usereventpresets_userid ON usereventpresets (userid);

CREATE TABLE timeanchors (
    id UUID PRIMARY KEY,
    matchid UUID NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    -- Team perspective the anchor was recorded for (home or guest team of the match)
    teamid UUID NOT NULL REFERENCES public.teams(id) ON DELETE CASCADE,
    periodnumber INT NOT NULL,
    type INT NOT NULL, -- Maps to TimeAnchorType Enum
    timestamp TIMESTAMPTZ NOT NULL,
    -- Dirty offset of the anchor in seconds on the review video (matches.reviewvideourl)
    videotimesec DOUBLE PRECISION NULL,
    -- 0:PeriodStart, 1:PeriodEnd, 2:StoppageStart, 3:StoppageEnd
    CONSTRAINT chk_timeanchors_type CHECK (type BETWEEN 0 AND 3),
    CONSTRAINT chk_timeanchors_videotimesec_non_negative
        CHECK (videotimesec IS NULL OR videotimesec >= 0)
);

-- Composite index for team-scoped anchor timelines (per match, team and period, ordered by time)
CREATE INDEX IF NOT EXISTS ix_timeanchors_match_team
    ON public.timeanchors (matchid, teamid, periodnumber, timestamp);

CREATE TABLE gameevents (
    id UUID PRIMARY KEY,
    matchlineupid UUID NOT NULL, 
    eventdefinitionid UUID NOT NULL REFERENCES eventdefinitions(id),
    periodnumber INT NOT NULL,
    eventtimestamp TIMESTAMPTZ NOT NULL,
    normalizedmatchtime INTERVAL NULL,
    isleadtogoal BOOLEAN NOT NULL DEFAULT FALSE, 
    locationx NUMERIC(5,2) NULL,
    locationy NUMERIC(5,2) NULL,
    shotlocationx NUMERIC(5,2) NULL,
    shotlocationy NUMERIC(5,2) NULL,
    createdat TIMESTAMPTZ NOT NULL,
    -- TRUE when normalizedmatchtime is authoritative (taken from the official protocol):
    -- normalize_match_events_time never overwrites it and uses it as a clean-time control knot
    isnormalizedtimelocked BOOLEAN NOT NULL DEFAULT FALSE,
    -- Dirty offset of the event in seconds on the review video (matches.reviewvideourl)
    videotimesec DOUBLE PRECISION NULL,

    CONSTRAINT chk_gameevents_videotimesec_non_negative
        CHECK (videotimesec IS NULL OR videotimesec >= 0),

    CONSTRAINT chk_gameevents_normalized_time_non_negative
        CHECK (normalizedmatchtime IS NULL OR normalizedmatchtime >= INTERVAL '0 seconds'),

    CONSTRAINT chk_gameevents_locked_requires_normalized_time
        CHECK (NOT isnormalizedtimelocked OR normalizedmatchtime IS NOT NULL),

    CONSTRAINT fk_gameevents_matchlineup
        FOREIGN KEY (matchlineupid)
        REFERENCES public.matchlineups (id) ON DELETE CASCADE
);

CREATE TABLE playerpresences (
    id UUID PRIMARY KEY,
    -- matchid REMOVED: redundant data
    matchlineupid UUID NOT NULL,
    periodnumber INT NOT NULL,
    timein TIMESTAMPTZ NOT NULL,
    timeout TIMESTAMPTZ NULL,
    -- Dirty entry and exit offsets in seconds on the review video (matches.reviewvideourl)
    timeinvideosec DOUBLE PRECISION NULL,
    timeoutvideosec DOUBLE PRECISION NULL,

    CONSTRAINT chk_playerpresences_timeout_after_timein 
        CHECK (timeout IS NULL OR timeout >= timein),

    CONSTRAINT chk_playerpresences_timeinvideosec_non_negative
        CHECK (timeinvideosec IS NULL OR timeinvideosec >= 0),

    CONSTRAINT chk_playerpresences_timeoutvideosec_non_negative
        CHECK (timeoutvideosec IS NULL OR timeoutvideosec >= 0),

    CONSTRAINT chk_playerpresences_timeoutvideosec_after_timeinvideosec
        CHECK (timeinvideosec IS NULL OR timeoutvideosec IS NULL OR timeoutvideosec >= timeinvideosec),

    CONSTRAINT fk_playerpresences_matchlineup
        FOREIGN KEY (matchlineupid)
        REFERENCES public.matchlineups (id) ON DELETE CASCADE
);

-- Indices for playerpresences to optimize joins and integrity checks
CREATE INDEX ix_playerpresences_matchlineupid ON playerpresences(matchlineupid);

CREATE INDEX ix_gameevents_matchlineupid ON gameevents(matchlineupid);

CREATE TABLE auth.accesspolicies (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(), 
    userid VARCHAR(64) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role INT NOT NULL, -- 0: FullControl, 1: Editor, 2: Viewer
    targettype INT NOT NULL, -- 0: Global, 1: Club, 2: Team
    targetid UUID NULL,                
    createdat TIMESTAMPTZ NOT NULL,
    expiresat TIMESTAMPTZ NULL,
    
    -- Updated unique constraint to treat multiple NULLs in targetid as the same value.
    -- This ensures a user cannot have duplicate 'Global' policies.
    CONSTRAINT uix_accesspolicies_user_target 
        UNIQUE NULLS NOT DISTINCT (userid, targettype, targetid),

    -- Constraints for data integrity
    CONSTRAINT chk_accesspolicy_role 
        CHECK (role IN (0, 1, 2)),
    CONSTRAINT chk_accesspolicy_targettype 
        CHECK (targettype IN (0, 1, 2)),
        
    -- Logic: Global (0) must have NULL targetid, others (1, 2) must have a value
    CONSTRAINT chk_accesspolicy_targetid_scope_logic CHECK (
        (targettype = 0 AND targetid IS NULL) OR 
        (targettype IN (1, 2) AND targetid IS NOT NULL)
    ),
    CONSTRAINT chk_accesspolicies_expires_after_created 
        CHECK (expiresat IS NULL OR expiresat >= createdat)
);

-- Performance indexes for lookups
CREATE INDEX ix_accesspolicies_userid ON auth.accesspolicies(userid);
CREATE INDEX ix_accesspolicies_scope ON auth.accesspolicies(targettype, targetid);

-- Partial Unique Index for active Club Owners (Business logic constraint)
CREATE UNIQUE INDEX uix_accesspolicies_club_owner 
ON auth.accesspolicies (userid) 
WHERE targettype = 1 -- 1: Club
  AND role = 0 -- 0: FullControl
  AND expiresat IS NULL;