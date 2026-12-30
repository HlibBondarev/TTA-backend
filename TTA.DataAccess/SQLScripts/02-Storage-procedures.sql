-- =============================================================
-- AUTHENTICATION & AUTHORIZATION STORED FUNCTIONS & PROCEDURES
-- =============================================================
/**********************************************************************************
 * Retrieves the effective user role for a specific target or global scope.
 * Returns an INTEGER mapping to C# AppRole (0: FullControl, 1: Editor, 2: Viewer).
 * Logic: Checks direct policies first, then derives team-level access
 **********************************************************************************/
CREATE OR REPLACE FUNCTION auth.get_user_permission(
    p_user_id VARCHAR(64),
    p_target_type INT, -- 0: Global, 1: Club, 2: Team
    p_target_id UUID DEFAULT NULL
)
RETURNS INT AS $$
DECLARE
    v_role INT;
    v_club_id UUID;
BEGIN
    -- 1. Check direct top-level policies (Global or Direct Club level)
    -- Logic: Returns the most permissive role if a Global or direct Club policy exists.
    SELECT role INTO v_role
    FROM auth.accesspolicies 
    WHERE userid = p_user_id 
      AND (
          (targettype = 0) -- Global level
          OR 
          (targettype = 1 AND p_target_type = 1 AND targetid = p_target_id) -- Direct Club level
      )
      AND (expiresat IS NULL OR expiresat > CURRENT_TIMESTAMP)
    ORDER BY role ASC
    LIMIT 1;

    -- 2. If target is a Team, check inheritance and direct team policies in auth.accesspolicies
    IF v_role IS NULL AND p_target_type = 2 THEN
        -- Resolve parent club to check for inherited club-level permissions
        SELECT clubid INTO v_club_id FROM public.teams WHERE id = p_target_id;

        SELECT role INTO v_role
        FROM (
            -- a) Inherited from parent Club policy (targettype = 1)
            SELECT role FROM auth.accesspolicies 
            WHERE userid = p_user_id AND targettype = 1 AND targetid = v_club_id
              AND (expiresat IS NULL OR expiresat > CURRENT_TIMESTAMP)
            
            UNION ALL

            -- b) Direct Team Policy (targettype = 2) 
            -- This is the record managed strictly by the TerminateMemberHandler
            SELECT role FROM auth.accesspolicies 
            WHERE userid = p_user_id AND targettype = 2 AND targetid = p_target_id
              AND (expiresat IS NULL OR expiresat > CURRENT_TIMESTAMP)
        ) AS combined_roles
        ORDER BY role ASC LIMIT 1;
    END IF;

    RETURN v_role;
END;$$ LANGUAGE plpgsql;

/**********************************************************************
 * Universal upsert for access policies. 
 * To revoke access, we call this with p_expiresat = CURRENT_TIMESTAMP.
 **********************************************************************/
CREATE OR REPLACE FUNCTION auth.upsert_access_policy(
    p_id UUID,
    p_userid VARCHAR(64),
    p_targettype INT,
    p_targetid UUID,
    p_role INT,
    p_createdat TIMESTAMPTZ,
    p_expiresat TIMESTAMPTZ DEFAULT NULL
)
RETURNS SETOF auth.accesspolicies AS $$
BEGIN
    RETURN QUERY
    INSERT INTO auth.accesspolicies (id, userid, targettype, targetid, role, createdat, expiresat)
    VALUES (p_id, p_userid, p_targettype, p_targetid, p_role, p_createdat, p_expiresat)
    ON CONFLICT (id) DO UPDATE SET
        role = EXCLUDED.role,
        expiresat = EXCLUDED.expiresat
    RETURNING *;
END;$$ LANGUAGE plpgsql;

/*******************************************************************************
 * Retrieves an active access policy for a specific user within a specific team.
 * An active policy is one where expiresat is either NULL or in the future.
 *******************************************************************************/
CREATE OR REPLACE FUNCTION auth.get_active_team_policy(
    p_user_id VARCHAR(64),
    p_team_id UUID
)
RETURNS SETOF auth.accesspolicies AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM auth.accesspolicies
    WHERE userid = p_user_id
      AND targettype = 2 -- Team scope
      AND targetid = p_team_id
      AND (expiresat IS NULL OR expiresat > CURRENT_TIMESTAMP);
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Removes an access policy record from the auth.accesspolicies table by identifier.
 * Returns TRUE if a record was actually deleted, FALSE otherwise.
 * Used for compensating transactions and entity cleanups.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION auth.delete_access_policy(
    p_id UUID
)
RETURNS BOOLEAN AS $$
BEGIN
    DELETE FROM auth.accesspolicies
    WHERE id = p_id;

    RETURN FOUND;
END;$$ LANGUAGE plpgsql;

-- ==========================================
-- GEOGRAPHY & USERS
-- ==========================================
/*******************************
 * Retrieve a single user by ID
 *******************************/
CREATE OR REPLACE FUNCTION public.get_user_by_id(p_id TEXT)
RETURNS SETOF public.users AS $$BEGIN
    RETURN QUERY
    SELECT * FROM public.users 
    WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/********************************************
 * Retrieves all users with a specific email.
 ********************************************/
CREATE OR REPLACE FUNCTION public.get_users_by_email(p_email TEXT)
RETURNS SETOF public.users AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.users 
    WHERE email = p_email;
END;
$$ LANGUAGE plpgsql;

/********************************************************************************
 * Upserts a user record into the public.users table and returns insertion provenance.
 * Used for Just-In-Time (JIT) user registration upon authentication/quick actions.
 ********************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_user(
    p_id VARCHAR(64),
    p_email VARCHAR(255),
    p_displayname VARCHAR(50),
    p_createdat TIMESTAMPTZ
)
RETURNS TABLE (
    out_id VARCHAR(64),
    out_email VARCHAR(255),
    out_displayname VARCHAR(50),
    out_createdat TIMESTAMPTZ,
    is_inserted BOOLEAN
) AS $$
DECLARE
    v_inserted BOOLEAN := FALSE;
    v_rows INT := 0;
BEGIN
    -- 1. Try to insert the new record. If a conflict on id occurs, do nothing.
    INSERT INTO public.users (id, email, displayname, createdat)
    VALUES (p_id, p_email, p_displayname, p_createdat)
    ON CONFLICT (id) DO NOTHING;

    GET DIAGNOSTICS v_rows = ROW_COUNT;

    -- If 1 row was inserted, set v_inserted to true
    IF v_rows > 0 THEN
        v_inserted := TRUE;
    ELSE
        -- If the record already existed, explicitly update its fields
        UPDATE public.users
        SET email = p_email,
            displayname = p_displayname
        WHERE public.users.id = p_id;
        
        v_inserted := FALSE;
    END IF;

    -- 2. Return the user record mapped to explicit out_ parameters to avoid ambiguity
    RETURN QUERY
    SELECT 
        us.id, 
        us.email, 
        us.displayname, 
        us.createdat, 
        v_inserted AS is_inserted
    FROM public.users AS us
    WHERE us.id = p_id;
END;$$ LANGUAGE plpgsql;

/********************************************************************************
 * Removes a user record from the public.users table by identifier.
 * Returns TRUE if a record was actually deleted, FALSE otherwise.
 * Used for compensating transactions and entity cleanups.
 ********************************************************************************/
CREATE OR REPLACE FUNCTION public.delete_user(
    p_id VARCHAR(64)
)
RETURNS BOOLEAN AS $$
BEGIN
    DELETE FROM public.users
    WHERE id = p_id;

    RETURN FOUND;
END;$$ LANGUAGE plpgsql;

-- =============================================================
-- SPORT & SPORT CONFIGURATION STORED FUNCTIONS
-- =============================================================
/*********************************
 * Retrieve a single sport by ID
 *********************************/
CREATE OR REPLACE FUNCTION public.get_sport_by_id(p_id UUID)
RETURNS SETOF public.sports AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.sports WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/************************************************
 * Retrieve a single sport configuration by ID
 ************************************************/
CREATE OR REPLACE FUNCTION public.get_sport_configuration_by_id(p_id UUID)
RETURNS SETOF public.sportconfigurations AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.sportconfigurations WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/*************************************************
 * Retrieves all available sports from the system.
 *************************************************/
CREATE OR REPLACE FUNCTION public.get_all_sports()
RETURNS SETOF public.sports AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.sports
    ORDER BY name ASC;
END;$$ LANGUAGE plpgsql;

/******************************************************************
 * Retrieves all configurations associated with a specific sport.
 ******************************************************************/
CREATE OR REPLACE FUNCTION public.get_sport_configurations_by_sport_id(
    p_sport_id UUID
)
RETURNS SETOF public.sportconfigurations AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.sportconfigurations
    WHERE sportid = p_sport_id;
END;$$ LANGUAGE plpgsql;

-- ====================================================
-- ORGANIZATIONS (CLUBS) STORED FUNCTIONS & PROCEDURES
-- ====================================================
/******************************************************************************
 * Atomic function to ensure user existence and create a club with ownership.
 * Maintains strict 'one club per owner' rule via unique constraint validation.
 ******************************************************************************/
CREATE OR REPLACE FUNCTION auth.create_club_with_ownership(
    p_id UUID,
    p_cityid UUID,
    p_name TEXT,
    p_ownerid TEXT,
    p_owner_email TEXT,    -- Added for JIT registration
    p_owner_name TEXT,     -- Added for JIT registration
    p_createdat TIMESTAMPTZ
) RETURNS UUID AS $$
DECLARE
    v_constraint_name TEXT;
BEGIN
    -- 1. Just-in-Time User Registration
    INSERT INTO public.users (id, email, displayname, createdat)
    VALUES (p_ownerid, p_owner_email, p_owner_name, p_createdat)
    ON CONFLICT (id) DO NOTHING;

    -- 2. Insert the club record
    INSERT INTO public.clubs (id, cityid, name, createdat)
    VALUES (p_id, p_cityid, p_name, p_createdat);

    -- 3. Insert the ownership policy
    -- targettype 1: Club, role 0: FullControl
    INSERT INTO auth.accesspolicies (userid, targettype, targetid, role, createdat)
    VALUES (p_ownerid, 1, p_id, 0, p_createdat);

    RETURN p_id;

EXCEPTION 
    WHEN unique_violation THEN
        GET STACKED DIAGNOSTICS v_constraint_name = CONSTRAINT_NAME;
        IF v_constraint_name = 'uix_accesspolicies_club_owner' THEN
            RAISE EXCEPTION 'User already owns a club.' USING ERRCODE = '23505';
        ELSE
            RAISE;
        END IF;
END;
$$ LANGUAGE plpgsql;

/******************************************************************************
 * Checks if a user already owns any club to enforce "one club per user" rule.
 ******************************************************************************/
CREATE OR REPLACE FUNCTION auth.check_user_owns_any_club(
    p_user_id TEXT
)
RETURNS BOOLEAN AS $$BEGIN
    RETURN EXISTS (
        SELECT 1 
        FROM auth.accesspolicies 
        WHERE userid = p_user_id 
          AND targettype = 1 -- 1: Club
          AND role = 0       -- 0: FullControl
          AND expiresat IS NULL
    );
END;$$ LANGUAGE plpgsql;

/******************************************************************************
 * Retrieves all clubs ordered by name.
 ******************************************************************************/
CREATE OR REPLACE FUNCTION public.get_clubs()
RETURNS SETOF public.clubs AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.clubs
    ORDER BY name ASC;
END;
$$ LANGUAGE plpgsql;

/******************************************************************************
 * Retrieves a single club by its unique identifier.
 ******************************************************************************/
CREATE OR REPLACE FUNCTION public.get_club_by_id(p_id UUID)
RETURNS SETOF public.clubs AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.clubs WHERE id = p_id;
END;
$$ LANGUAGE plpgsql;

-- ====================================================
-- TEAM MANAGEMENT STORED FUNCTIONS & PROCEDURES
-- ====================================================
/********************************************************
 * Upserts a team record and returns the updated entity.
 ********************************************************/
CREATE OR REPLACE FUNCTION public.upsert_team(
    p_id UUID,
    p_clubid UUID,
    p_sportid UUID,
    p_name VARCHAR(100),
    p_minbirthyear INT,
    p_gender INT, -- 0 for Male, 1 for Female
    p_createdat TIMESTAMPTZ
)
RETURNS SETOF public.teams AS $$
BEGIN
    -- 1. Validate gender input
    IF p_gender NOT IN (0, 1) THEN
        RAISE EXCEPTION 'Invalid gender value: %. Expected 0 (Male) or 1 (Female).', p_gender 
        USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    INSERT INTO public.teams (id, clubid, sportid, name, minbirthyear, gender, createdat)
    VALUES (p_id, p_clubid, p_sportid, p_name, p_minbirthyear, p_gender, p_createdat)
    ON CONFLICT (id) DO UPDATE SET
        clubid = EXCLUDED.clubid,
        sportid = EXCLUDED.sportid,
        name = EXCLUDED.name,
        minbirthyear = EXCLUDED.minbirthyear,
        gender = EXCLUDED.gender
    RETURNING *;
END;
$$ LANGUAGE plpgsql;

/*******************************************************
 * Retrieves all teams associated with a specific club.
 *******************************************************/
CREATE OR REPLACE FUNCTION public.get_teams_by_club(p_club_id UUID)
RETURNS SETOF public.teams AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.teams 
    WHERE clubid = p_club_id
    ORDER BY name ASC;
END;
$$ LANGUAGE plpgsql;

/*****************************************************************************
 * Retrieves all teams ordered by name, optionally filtered by sport.
 * A NULL p_sport_id returns the teams of every sport.
 *****************************************************************************/
CREATE OR REPLACE FUNCTION public.get_teams(p_sport_id UUID DEFAULT NULL)
RETURNS SETOF public.teams AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.teams
    WHERE (p_sport_id IS NULL OR sportid = p_sport_id)
    ORDER BY name ASC;
END;
$$ LANGUAGE plpgsql;

/*****************************************************************************
 * Retrieves the distinct teams registered in the player rosters of a tournament,
 * ordered by name.
 *****************************************************************************/
CREATE OR REPLACE FUNCTION public.get_tournament_teams(p_tournament_id UUID)
RETURNS SETOF public.teams AS $$
BEGIN
    RETURN QUERY
    SELECT t.* FROM public.teams t
    WHERE EXISTS (
        SELECT 1 FROM public.playerrosters pr
        WHERE pr.tournamentid = p_tournament_id AND pr.teamid = t.id
    )
    ORDER BY t.name ASC;
END;
$$ LANGUAGE plpgsql;

/*******************************
 * Retrieve a single team by ID
 *******************************/
CREATE OR REPLACE FUNCTION public.get_team_by_id(p_id UUID)
RETURNS SETOF public.teams AS $$BEGIN
    RETURN QUERY
    SELECT * FROM public.teams WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

-- ===============================================================================
-- TEAM MEMBERSHIP STORED FUNCTIONS
-- ===============================================================================
/*********************************************************************************
 * Enforce Business Rule 1 at the DB level to prevent concurrent-insert races.
 * This ensures only one active role of a specific type exists per user in a team.
 *********************************************************************************/
CREATE UNIQUE INDEX IF NOT EXISTS uix_teammemberships_active_role_per_team 
ON public.teammemberships (teamid, userid, roleinteam) 
WHERE (leftat IS NULL);

/**********************************************************************************************
 * Upsert function for team memberships with integrated access policy management.
 * Enforces strict integrity rules to maintain consistent team roles and permissions.
 * This is the single source of truth for all membership changes, including terminations.
 * Business Rules Enforced:
 * a. Prevents duplicate active roles for the same user in a team.
 * b. Ensures only one membership is marked as 'isprimary' for the user across all teams.
 * c. Uses p_approle to maintain a matching record in auth.accesspolicies for standard lookups.
 **********************************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_team_membership_with_policy(
    p_id UUID,
    p_teamid UUID,
    p_userid VARCHAR(64),
    p_roleinteam INT,
    p_isprimary BOOLEAN,
    p_joinedat TIMESTAMPTZ,
    p_approle INT -- Now used to synchronize the security policy
)
RETURNS SETOF public.teammemberships AS $$
BEGIN
    -- Business Rule 1: Prevent duplicate active roles in the same team
    IF EXISTS (
        SELECT 1 FROM public.teammemberships 
        WHERE teamid = p_teamid 
          AND userid = p_userid 
          AND roleinteam = p_roleinteam 
          AND leftat IS NULL
          AND id <> p_id 
    ) THEN
        RAISE EXCEPTION 'User already has an active membership with role % in this team.', p_roleinteam
        USING ERRCODE = '23505';
    END IF;

    -- Business Rule 2: Reset other primary flags for active memberships
    IF p_isprimary THEN
        UPDATE public.teammemberships
        SET isprimary = FALSE
        WHERE userid = p_userid 
            AND isprimary = TRUE 
            AND leftat IS NULL
            AND id <> p_id;
    END IF;

    -- 1. Insert or Update the membership record
    INSERT INTO public.teammemberships (id, teamid, userid, roleinteam, isprimary, joinedat)
    VALUES (p_id, p_teamid, p_userid, p_roleinteam, p_isprimary, p_joinedat)
    ON CONFLICT (id) DO UPDATE 
    SET 
        teamid = EXCLUDED.teamid,
        userid = EXCLUDED.userid,
        roleinteam = EXCLUDED.roleinteam,
        isprimary = EXCLUDED.isprimary,
        joinedat = EXCLUDED.joinedat;

    -- 2. Synchronize the security policy in the auth schema
    -- This ensures p_approle is used (Rabbit's fix) and permissions are explicitly stored.
    INSERT INTO auth.accesspolicies (id, userid, role, targettype, targetid, createdat)
    VALUES (gen_random_uuid(), p_userid, p_approle, 2, p_teamid, NOW())
    ON CONFLICT (userid, targettype, targetid) DO UPDATE 
    SET role = EXCLUDED.role;

    RETURN QUERY SELECT * FROM public.teammemberships WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/*****************************************************************
 * Retrieves all active members of a specific team in json-format.
 *****************************************************************/
CREATE OR REPLACE FUNCTION public.get_team_members_json(p_team_id UUID)
RETURNS TEXT AS $$
BEGIN
    RETURN (
        SELECT COALESCE(json_agg(t), '[]'::json)::TEXT
        FROM (
            SELECT 
                m.id AS "MembershipId",
                u.id AS "UserId",
                u.displayname AS "DisplayName",
                u.email AS "Email",
                m.roleinteam AS "RoleInTeam",
                m.joinedat AS "JoinedAt",
                m.isprimary AS "IsPrimary"
            FROM public.teammemberships m
            JOIN public.users u ON m.userid = u.id
            WHERE m.teamid = p_team_id AND m.leftat IS NULL
            ORDER BY m.joinedat DESC
        ) t
    );
END;
$$ LANGUAGE plpgsql;

/***************************************************************
 * Returns all active memberships for a user in a specific team.
 * A user can have multiple roles (e.g., Player and Captain).
 ***************************************************************/
CREATE OR REPLACE FUNCTION public.get_active_memberships_by_email(
    p_team_id UUID,
    p_email VARCHAR(255)
)
RETURNS SETOF public.teammemberships AS $$
BEGIN
    RETURN QUERY
    SELECT m.* FROM public.teammemberships m
    JOIN public.users u ON m.userid = u.id
    WHERE m.teamid = p_team_id 
      AND u.email = p_email 
      AND m.leftat IS NULL;
END;$$ LANGUAGE plpgsql;

/**************************************************************************
 * Returns a specific active membership for a user in a team by their role.
 **************************************************************************/
CREATE OR REPLACE FUNCTION public.get_active_membership_by_email_and_role(
    p_team_id UUID,
    p_email VARCHAR(255),
    p_role INT
)
RETURNS SETOF public.teammemberships AS $$
BEGIN
    RETURN QUERY
    SELECT m.* FROM public.teammemberships m
    JOIN public.users u ON m.userid = u.id
    WHERE m.teamid = p_team_id 
      AND u.email = p_email 
      AND m.roleinteam = p_role
      AND m.leftat IS NULL;
END;$$ LANGUAGE plpgsql;

/********************************************************************************************
 * Universal upsert for memberships (handles creation, updating and termination via p_leftat)
 ********************************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_team_membership(
    p_id UUID,
    p_userid VARCHAR(64),
    p_teamid UUID,
    p_roleinteam INT,
    p_joinedat TIMESTAMPTZ,
    p_isprimary BOOLEAN,
    p_leftat TIMESTAMPTZ DEFAULT NULL
)
RETURNS SETOF public.teammemberships AS $$
BEGIN
    RETURN QUERY
    INSERT INTO public.teammemberships (id, userid, teamid, roleinteam, joinedat, isprimary, leftat)
    VALUES (p_id, p_userid, p_teamid, p_roleinteam, p_joinedat, p_isprimary, p_leftat)
    ON CONFLICT (id) DO UPDATE SET
        roleinteam = EXCLUDED.roleinteam,
        isprimary = EXCLUDED.isprimary,
        leftat = EXCLUDED.leftat
    RETURNING *;
END;$$ LANGUAGE plpgsql;

-- ====================================================
-- PLAYERS STORED FUNCTIONS & PROCEDURES
-- ====================================================
/*********************************
 * Retrieve a single player by ID
 *********************************/
CREATE OR REPLACE FUNCTION public.get_player_by_id(p_id UUID)
RETURNS SETOF public.players AS $$BEGIN
    RETURN QUERY
    SELECT * FROM public.players WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/*******************************************************************************************
 * Upsert function for players: inserts a new player or updates existing one based on ID.
 *******************************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_player(
    p_id UUID,
    p_homeclubid UUID,
    p_firstname VARCHAR(100),
    p_lastname VARCHAR(100),
    p_birthdate DATE,
    p_gender INT,
    p_createdat TIMESTAMPTZ
)
RETURNS SETOF public.players AS $$
BEGIN
    -- Validate gender input
    IF p_gender NOT IN (0, 1) THEN
        RAISE EXCEPTION 'Invalid gender value: %. Expected 0 (Male) or 1 (Female).', p_gender 
        USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat)
    VALUES (p_id, p_homeclubid, p_firstname, p_lastname, p_birthdate, p_gender, p_createdat)
    ON CONFLICT (id) DO UPDATE SET
        homeclubid = EXCLUDED.homeclubid,
        firstname = EXCLUDED.firstname,
        lastname = EXCLUDED.lastname,
        birthdate = EXCLUDED.birthdate,
        gender = EXCLUDED.gender
    RETURNING *;
END;$$ LANGUAGE plpgsql;

/*********************************************************
 * Retrieves all players associated with a specific club.
 *********************************************************/

CREATE OR REPLACE FUNCTION public.get_players_by_club(p_club_id UUID)
RETURNS SETOF public.players AS $$BEGIN
    RETURN QUERY
    SELECT * FROM public.players 
    WHERE homeclubid = p_club_id;
END;$$ LANGUAGE plpgsql;

-- =============================================================
-- TOURNAMENT MANAGEMENT FUNCTIONS
-- =============================================================
/*************************************************************************
 * Inserts a new tournament or updates an existing one based on its ID.
 * Validates that the start date precedes the end date.
 * Check existence of related entities (Foreign Keys).
 * Authorization: Owner check for updates
 *************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_tournament(
    p_id UUID,
    p_sportid UUID,
    p_configurationid UUID,
    p_cityid UUID,
    p_ownerid VARCHAR(64),
    p_name VARCHAR(100),
    p_startdate TIMESTAMPTZ,
    p_enddate TIMESTAMPTZ,
    p_createdat TIMESTAMPTZ
)
RETURNS SETOF public.tournaments AS $$
BEGIN
    -- 1. Validation: Check existence of related entities (Foreign Keys)
    -- Explicitly raising 23503 allows the C# handler to catch it as a NotFoundException
    IF NOT EXISTS (SELECT 1 FROM public.cities WHERE id = p_cityid) THEN
        RAISE EXCEPTION 'City with id % not found', p_cityid USING ERRCODE = '23503';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM public.sports WHERE id = p_sportid) THEN
        RAISE EXCEPTION 'Sport with id % not found', p_sportid USING ERRCODE = '23503';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM public.sportconfigurations WHERE id = p_configurationid) THEN
        RAISE EXCEPTION 'Sport configuration with id % not found', p_configurationid USING ERRCODE = '23503';
    END IF;

    -- 2. Validation: Date logic
    IF p_enddate IS NOT NULL AND p_startdate >= p_enddate THEN
        RAISE EXCEPTION 'Invalid tournament dates: StartDate (%) must be earlier than EndDate (%).', 
            p_startdate, p_enddate 
        USING ERRCODE = '22023'; -- Invalid Parameter Value
    END IF;

    -- 3. Authorization: Owner check for updates
    IF EXISTS (SELECT 1 FROM public.tournaments WHERE id = p_id) THEN
        IF NOT EXISTS (SELECT 1 FROM public.tournaments WHERE id = p_id AND ownerid = p_ownerid) THEN
            RAISE EXCEPTION 'Access denied: You are not the owner of this tournament.'
            USING ERRCODE = 'P0001';
        END IF;
    END IF;

    -- 4. Execution: Upsert operation
    RETURN QUERY
    INSERT INTO public.tournaments (
        id, 
        sportid, 
        configurationid, 
        cityid, 
        ownerid, 
        name, 
        startdate, 
        enddate, 
        createdat
    )
    VALUES (
        p_id, 
        p_sportid, 
        p_configurationid, 
        p_cityid, 
        p_ownerid, 
        p_name, 
        p_startdate, 
        p_enddate, 
        p_createdat
    )
    ON CONFLICT (id) DO UPDATE SET
        sportid = EXCLUDED.sportid,
        configurationid = EXCLUDED.configurationid,
        cityid = EXCLUDED.cityid,
        name = EXCLUDED.name,
        startdate = EXCLUDED.startdate,
        enddate = EXCLUDED.enddate
        -- ownerid and createdat are preserved (not updated)
    RETURNING *;
END;
$$ LANGUAGE plpgsql;

/**********************************************************
 * Retrieves a single tournament by its unique identifier.
 **********************************************************/
CREATE OR REPLACE FUNCTION public.get_tournament_by_id(p_id UUID)
RETURNS SETOF public.tournaments AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.tournaments WHERE id = p_id;
END;
$$ LANGUAGE plpgsql;

/*****************************************************************************
 * Retrieves tournaments ordered by start date (newest first) and then by name.
 * A NULL p_sport_id returns the tournaments of every sport.
 * JIT Quick Match sandboxes are excluded unless p_include_jit is TRUE.
 *****************************************************************************/
CREATE OR REPLACE FUNCTION public.get_tournaments(
    p_sport_id UUID DEFAULT NULL,
    p_include_jit BOOLEAN DEFAULT FALSE
)
RETURNS SETOF public.tournaments AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.tournaments
    WHERE (p_sport_id IS NULL OR sportid = p_sport_id)
      AND (p_include_jit OR isjit = FALSE)
    ORDER BY startdate DESC, name ASC;
END;
$$ LANGUAGE plpgsql;

-- =============================================================
-- ROSTER MANAGEMENT FUNCTIONS
-- =============================================================
/*******************************************************************************************
 * Adds or updates a player's assignment in a specific tournament roster.
 * Includes a safety check to prevent cross-team player movement within the same tournament.
 *******************************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_player_to_roster(
    p_id UUID,
    p_tournament_id UUID,
    p_team_id UUID,
    p_player_id UUID,
    p_position_id UUID,
    p_number INT,
    p_created_at TIMESTAMPTZ
)
RETURNS SETOF public.playerrosters AS $$
BEGIN
    -- Validation: Check if the player is already registered for a DIFFERENT team in this tournament.
    -- This prevents silent reassignment and allows the C# Handler to catch SQLSTATE P0001.
    IF EXISTS (
        SELECT 1 FROM public.playerrosters 
        WHERE tournamentid = p_tournament_id 
          AND playerid = p_player_id
          AND teamid != p_team_id
    ) THEN
        RAISE EXCEPTION 'Player is already registered for another team in this tournament.' 
        USING ERRCODE = 'P0001';
    END IF;

    RETURN QUERY
    INSERT INTO public.playerrosters (
        id, tournamentid, teamid, playerid, positionid, number, createdat
    )
    VALUES (
        p_id, p_tournament_id, p_team_id, p_player_id, p_position_id, p_number, p_created_at
    )
    -- Handle existing registration for the SAME team (tournamentid, playerid conflict).
    ON CONFLICT (tournamentid, playerid) 
    DO UPDATE SET 
        positionid = EXCLUDED.positionid,
        number = EXCLUDED.number,
        createdat = EXCLUDED.createdat
        -- teamid is not updated as the IF EXISTS check above ensures it remains the same.
    RETURNING *;
END;
$$ LANGUAGE plpgsql;

/******************************************************************
 * Retrieves the full roster for a specific team in a tournament.
 * Joins with players and position definitions for a complete view.
 ******************************************************************/
CREATE OR REPLACE FUNCTION public.get_tournament_team_roster(
    p_tournament_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    id UUID,
    tournamentid UUID,
    teamid UUID,
    playerid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    positionid UUID,
    positionname VARCHAR,
    number INT,
    createdat TIMESTAMPTZ
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        r.id,
        r.tournamentid,
        r.teamid,
        r.playerid,
        p.firstname,
        p.lastname,
        r.positionid,
        pos.name as positionname,
        r.number,
        r.createdat
    FROM public.playerrosters r
    INNER JOIN public.players p ON r.playerid = p.id
    INNER JOIN public.playerpositiondefinitions pos ON r.positionid = pos.id
    WHERE r.tournamentid = p_tournament_id 
      AND r.teamid = p_team_id
    ORDER BY r.number ASC;
END;
$$ LANGUAGE plpgsql;

/********************************************
 * Removes a player from a tournament roster.
 ********************************************/
CREATE OR REPLACE FUNCTION public.remove_player_from_roster(
    p_tournament_id UUID,
    p_team_id UUID,
    p_player_id UUID
)
RETURNS VOID AS $$
BEGIN
    DELETE FROM public.playerrosters 
    WHERE 
        tournamentid = p_tournament_id 
        AND teamid = p_team_id
        AND playerid = p_player_id;
END;
$$ LANGUAGE plpgsql;

-- =============================================================
-- MATCH MANAGEMENT FUNCTIONS
-- =============================================================
/***************************************************************************************************
 * Upserts a match record with referential integrity checks.
 * Validates tournament existence and ensures both teams are registered in the tournament's rosters.
 * The signature gained p_review_video_url, so the previous overload is dropped first.
 ***************************************************************************************************/
DROP FUNCTION IF EXISTS public.upsert_match(UUID, UUID, UUID, UUID, TIMESTAMPTZ, VARCHAR, VARCHAR, FLOAT, INT, INT, TIMESTAMPTZ);
CREATE OR REPLACE FUNCTION public.upsert_match(
    p_id UUID,
    p_tournament_id UUID,
    p_home_team_id UUID,
    p_guest_team_id UUID,
    p_scheduled_at TIMESTAMPTZ,
    p_match_number VARCHAR,
    p_venue VARCHAR,
    p_temperature FLOAT,
    p_home_score INT,
    p_guest_score INT,
    p_created_at TIMESTAMPTZ,
    p_review_video_url TEXT DEFAULT NULL
)
RETURNS SETOF public.matches AS $$
BEGIN
    -- 1. Validate Tournament existence
    IF NOT EXISTS (SELECT 1 FROM public.tournaments WHERE id = p_tournament_id) THEN
        RAISE EXCEPTION 'Tournament with ID % not found.', p_tournament_id USING ERRCODE = 'P0002';
    END IF;

    -- 2. Validate that both teams are participants of the tournament (check playerrosters)
    IF NOT EXISTS (SELECT 1 FROM public.playerrosters WHERE tournamentid = p_tournament_id AND teamid = p_home_team_id) THEN
        RAISE EXCEPTION 'Home team % is not registered for this tournament.', p_home_team_id USING ERRCODE = 'P0001';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM public.playerrosters WHERE tournamentid = p_tournament_id AND teamid = p_guest_team_id) THEN
        RAISE EXCEPTION 'Guest team % is not registered for this tournament.', p_guest_team_id USING ERRCODE = 'P0001';
    END IF;

    RETURN QUERY
    INSERT INTO public.matches (
        id, tournamentid, hometeamid, guestteamid, scheduledat, 
        matchnumber, venue, temperature, homescore, guestscore, createdat, reviewvideourl
    )
    VALUES (
        p_id, p_tournament_id, p_home_team_id, p_guest_team_id, p_scheduled_at, 
        p_match_number, p_venue, p_temperature, p_home_score, p_guest_score, p_created_at, p_review_video_url
    )
    ON CONFLICT (id) DO UPDATE SET
        tournamentid = EXCLUDED.tournamentid,
        hometeamid = EXCLUDED.hometeamid,
        guestteamid = EXCLUDED.guestteamid,
        scheduledat = EXCLUDED.scheduledat,
        matchnumber = EXCLUDED.matchnumber,
        venue = EXCLUDED.venue,
        temperature = EXCLUDED.temperature,
        homescore = EXCLUDED.homescore,
        guestscore = EXCLUDED.guestscore,
        reviewvideourl = EXCLUDED.reviewvideourl
        -- createdbyuserid is intentionally never updated: the Quick Match creator is immutable
    RETURNING *;
END;
$$ LANGUAGE plpgsql;

/********************************************************************************************
 * Retrieves all matches for a tournament with joined metadata (tournament name, team names).
 ********************************************************************************************/
DROP FUNCTION IF EXISTS public.get_tournament_matches(UUID);
CREATE OR REPLACE FUNCTION public.get_tournament_matches(p_tournament_id UUID)
RETURNS TABLE (
    id UUID,
    tournamentid UUID,
    tournamentname VARCHAR,
    hometeamid UUID,
    hometeamname VARCHAR,
    guestteamid UUID,
    guestteamname VARCHAR,
    scheduledat TIMESTAMPTZ,
    matchnumber VARCHAR,
    venue VARCHAR,
    temperature DOUBLE PRECISION,
    homescore INT,
    guestscore INT,
    createdat TIMESTAMPTZ,
    reviewvideourl TEXT
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        m.id, m.tournamentid, t.name as tournamentname,
        m.hometeamid, ht.name as hometeamname,
        m.guestteamid, gt.name as guestteamname,
        m.scheduledat, m.matchnumber, m.venue, m.temperature, m.homescore, m.guestscore, m.createdat,
        m.reviewvideourl
    FROM public.matches m
    INNER JOIN public.tournaments t ON m.tournamentid = t.id
    INNER JOIN public.teams ht ON m.hometeamid = ht.id
    INNER JOIN public.teams gt ON m.guestteamid = gt.id
    WHERE m.tournamentid = p_tournament_id
    ORDER BY m.scheduledat ASC;
END;
$$ LANGUAGE plpgsql;

/************************************************************************************************
 * Retrieves a single match by its unique identifier.
 * Returns only columns defined in the public.matches table to match the Match entity structure.
 ************************************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_by_id(p_id UUID)
RETURNS SETOF public.matches AS $$
BEGIN
    RETURN QUERY
    SELECT m.*
    FROM public.matches m
    WHERE m.id = p_id;
END;
$$ LANGUAGE plpgsql;

/************************************************************************************************
 * Retrieves a single match by its unique identifier with joined metadata (Team and Tournament names).
 ************************************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_with_details_by_id(UUID);
CREATE OR REPLACE FUNCTION public.get_match_with_details_by_id(p_id UUID)
RETURNS TABLE (
    id UUID,
    tournamentid UUID,
    tournamentname VARCHAR,
    hometeamid UUID,
    hometeamname VARCHAR,
    guestteamid UUID,
    guestteamname VARCHAR,
    scheduledat TIMESTAMPTZ,
    matchnumber VARCHAR,
    venue VARCHAR,
    temperature DOUBLE PRECISION,
    homescore INT,
    guestscore INT,
    createdat TIMESTAMPTZ,
    reviewvideourl TEXT
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        m.id, m.tournamentid, t.name as tournamentname,
        m.hometeamid, ht.name as hometeamname,
        m.guestteamid, gt.name as guestteamname,
        m.scheduledat, m.matchnumber, m.venue, m.temperature, m.homescore, m.guestscore, m.createdat,
        m.reviewvideourl
    FROM public.matches m
    INNER JOIN public.tournaments t ON m.tournamentid = t.id
    INNER JOIN public.teams ht ON m.hometeamid = ht.id
    INNER JOIN public.teams gt ON m.guestteamid = gt.id
    WHERE m.id = p_id;
END;
$$ LANGUAGE plpgsql;

/***************************************************************************************************
 * Function: public.create_quick_match
 * Description: Sport-agnostic Quick Match creation. Does NOT provision any teams, tournaments,
 *              positions or rosters. It relies on the seeded Quick Match sandbox
 *              (see section 6 of 03-Infrastructure-and-Seed.sql) for (p_sport_id, p_configuration_id):
 *                - a JIT tournament (isjit = TRUE) bound to the sport configuration,
 *                - the 'Home Squad' and 'Opponent Squad' teams, each with a non-empty roster in that tournament.
 *              Steps: validates input parameters, executes JIT garbage collection for previous empty
 *              orphan matches owned by p_user_id, verifies the configuration belongs to the sport,
 *              resolves the seeded sandbox, inserts the match using the client-generated p_match_id
 *              and tracks it for the user (Home or Guest team based on p_is_guest_team).
 *              Raises:
 *                - 22004: match, user or configuration identifier is missing.
 *                - P0005: configuration was not found or does not belong to the sport.
 *                - P0006: the Quick Match sandbox is not provisioned for the sport and configuration.
 *              Returns full match entity record matching public.matches structure.
 ***************************************************************************************************/
CREATE OR REPLACE FUNCTION public.create_quick_match(
    p_match_id UUID,
    p_sport_id UUID,
    p_user_id VARCHAR(64),
    p_configuration_id UUID,
    p_is_guest_team BOOLEAN
)
RETURNS SETOF public.matches
LANGUAGE plpgsql
AS $$
#variable_conflict use_column
DECLARE
    v_home_team_id UUID;
    v_guest_team_id UUID;
    v_tournament_id UUID;
    v_match_id UUID := p_match_id;
    v_now TIMESTAMP WITH TIME ZONE := CURRENT_TIMESTAMP;
BEGIN
    -- Validation: Ensure match ID, user ID, and configuration ID are provided
    IF p_match_id IS NULL OR p_match_id = '00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION 'Match ID is required for quick match creation.'
            USING ERRCODE = '22004'; -- Null Value Not Allowed
    END IF;

    IF p_user_id IS NULL OR trim(p_user_id) = '' THEN
        RAISE EXCEPTION 'User ID is required for quick match tournament creation.'
            USING ERRCODE = '22004'; -- Null Value Not Allowed
    END IF;

    IF p_configuration_id IS NULL OR p_configuration_id = '00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION 'Configuration ID is required for quick match creation.'
            USING ERRCODE = '22004'; -- Null Value Not Allowed
    END IF;

    -- JIT Garbage Collection: Cleanup orphan empty quick matches for the user (scoped strictly to JIT tournaments via isjit marker)
    DELETE FROM public.matches m
    WHERE m.id IN (
        SELECT utm.matchid
        FROM public.usertrackedmatches utm
        WHERE utm.userid = p_user_id
    )
    AND EXISTS (
        SELECT 1 FROM public.tournaments t
        WHERE t.id = m.tournamentid AND t.isjit = TRUE
    )
    AND NOT EXISTS (
        SELECT 1 FROM public.gameevents ge
        JOIN public.matchlineups ml ON ge.matchlineupid = ml.id
        WHERE ml.matchid = m.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM public.timeanchors ta
        WHERE ta.matchid = m.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM public.usertrackedmatches other_utm
        WHERE other_utm.matchid = m.id
          AND other_utm.userid <> p_user_id
    );

    -- Validate that configuration exists AND belongs to the specified sport
    IF NOT EXISTS (
        SELECT 1 FROM public.sportconfigurations sc
        WHERE sc.id = p_configuration_id AND sc.sportid = p_sport_id
    ) THEN
        RAISE EXCEPTION 'Configuration % was not found or does not belong to sport %.', p_configuration_id, p_sport_id
            USING ERRCODE = 'P0005';
    END IF;

    -- Resolve the seeded JIT sandbox tournament for the sport configuration
    SELECT t.id INTO v_tournament_id
    FROM public.tournaments t
    WHERE t.sportid = p_sport_id AND t.configurationid = p_configuration_id AND t.isjit = TRUE
    ORDER BY t.createdat ASC, t.id ASC
    LIMIT 1;

    -- Resolve the seeded Home Squad among teams that have a roster in the sandbox tournament
    SELECT tm.id INTO v_home_team_id
    FROM public.teams tm
    WHERE tm.sportid = p_sport_id
      AND tm.name = 'Home Squad'
      AND EXISTS (
          SELECT 1 FROM public.playerrosters pr
          WHERE pr.tournamentid = v_tournament_id AND pr.teamid = tm.id
      )
    ORDER BY tm.createdat ASC, tm.id ASC
    LIMIT 1;

    -- Resolve the seeded Opponent Squad among teams that have a roster in the sandbox tournament
    SELECT tm.id INTO v_guest_team_id
    FROM public.teams tm
    WHERE tm.sportid = p_sport_id
      AND tm.name = 'Opponent Squad'
      AND EXISTS (
          SELECT 1 FROM public.playerrosters pr
          WHERE pr.tournamentid = v_tournament_id AND pr.teamid = tm.id
      )
    ORDER BY tm.createdat ASC, tm.id ASC
    LIMIT 1;

    IF v_tournament_id IS NULL OR v_home_team_id IS NULL OR v_guest_team_id IS NULL THEN
        RAISE EXCEPTION 'Quick match sandbox is not provisioned for sport % and configuration %.', p_sport_id, p_configuration_id
            USING ERRCODE = 'P0006';
    END IF;

    -- Insert Match entity directly using supplied match ID; the requesting user becomes its creator,
    -- which is the only non-admin identity allowed to modify this Quick Match
    INSERT INTO public.matches (
        id,
        tournamentid,
        hometeamid,
        guestteamid,
        scheduledat,
        createdat,
        createdbyuserid
    )
    VALUES (
        v_match_id,
        v_tournament_id,
        v_home_team_id,
        v_guest_team_id,
        v_now,
        v_now,
        p_user_id
    );

    -- Automatically track match for the user based on p_is_guest_team
    INSERT INTO public.usertrackedmatches (userid, matchid, teamid)
    VALUES (
        p_user_id,
        v_match_id,
        CASE WHEN p_is_guest_team THEN v_guest_team_id ELSE v_home_team_id END
    )
    ON CONFLICT (userid, matchid, teamid) DO NOTHING;

    -- Return full created match entity matching public.matches
    RETURN QUERY
    SELECT m.*
    FROM public.matches m
    WHERE m.id = v_match_id;
END;
$$;

/**********************************************************************************
 * Removes a match record from the database by its unique identifier.
 * Returns TRUE if the record was successfully deleted, FALSE otherwise.
 * Dynamic CASCADE constraints will clean up related lineups/events automatically.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.delete_match(
    p_id UUID
)
RETURNS BOOLEAN AS $$
BEGIN
    DELETE FROM public.matches
    WHERE id = p_id;

    RETURN FOUND;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Atomically ingests and upserts batch arrays of game events, time anchors, 
 * and player presences within a single transaction scope.
 * Normalized time of an already stored event:
 *   - a locked payload replaces the stored value and locks it;
 *   - an unlocked payload with a normalized time replaces the stored value and unlocks it;
 *   - an unlocked payload without a normalized time keeps both the stored value and its lock,
 *     so a client that does not know about protocol locks can never release them.
 * A stored event, anchor or presence can only be updated within its own match and team: reusing its ID
 * for another match or for the other team of the match is rejected with ERRCODE P0001.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.sync_match_batch(
    p_match_id UUID,
    p_events JSONB DEFAULT '[]'::jsonb,
    p_anchors JSONB DEFAULT '[]'::jsonb,
    p_presences JSONB DEFAULT '[]'::jsonb
)
RETURNS TABLE (
    synced_event_ids UUID[],
    synced_anchor_ids UUID[],
    synced_presence_ids UUID[]
) AS $$
DECLARE
    v_event_ids UUID[] := ARRAY[]::UUID[];
    v_anchor_ids UUID[] := ARRAY[]::UUID[];
    v_presence_ids UUID[] := ARRAY[]::UUID[];
    v_events_count INT := 0;
    v_anchors_count INT := 0;
    v_presences_count INT := 0;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.matches WHERE id = p_match_id) THEN
        RAISE EXCEPTION 'Match with ID % not found.', p_match_id USING ERRCODE = 'P0002';
    END IF;

    v_events_count := COALESCE(jsonb_array_length(p_events), 0);
    v_anchors_count := COALESCE(jsonb_array_length(p_anchors), 0);
    v_presences_count := COALESCE(jsonb_array_length(p_presences), 0);

    IF v_events_count > 0 THEN
        IF EXISTS (
            SELECT 1 FROM jsonb_to_recordset(p_events) AS x(id UUID)
            GROUP BY x.id HAVING count(*) > 1
        ) THEN
            RAISE EXCEPTION 'Batch events payload contains duplicate identifiers.' USING ERRCODE = 'P0001';
        END IF;
    END IF;

    IF v_anchors_count > 0 THEN
        IF EXISTS (
            SELECT 1 FROM jsonb_to_recordset(p_anchors) AS x(id UUID)
            GROUP BY x.id HAVING count(*) > 1
        ) THEN
            RAISE EXCEPTION 'Batch anchors payload contains duplicate identifiers.' USING ERRCODE = 'P0001';
        END IF;
    END IF;

    IF v_presences_count > 0 THEN
        IF EXISTS (
            SELECT 1 FROM jsonb_to_recordset(p_presences) AS x(id UUID)
            GROUP BY x.id HAVING count(*) > 1
        ) THEN
            RAISE EXCEPTION 'Batch presences payload contains duplicate identifiers.' USING ERRCODE = 'P0001';
        END IF;
    END IF;

    IF (v_events_count > 0 OR v_presences_count > 0) THEN
        IF EXISTS (
            SELECT 1 FROM (
                SELECT x.matchlineupid FROM jsonb_to_recordset(COALESCE(p_events, '[]'::jsonb)) AS x(matchlineupid UUID)
                UNION ALL
                SELECT x.matchlineupid FROM jsonb_to_recordset(COALESCE(p_presences, '[]'::jsonb)) AS x(matchlineupid UUID)
            ) r
            LEFT JOIN public.matchlineups ml ON ml.id = r.matchlineupid AND ml.matchid = p_match_id
            WHERE ml.id IS NULL
        ) THEN
            RAISE EXCEPTION 'Batch references lineups outside match %.', p_match_id USING ERRCODE = 'P0001';
        END IF;
    END IF;

    IF v_anchors_count > 0 THEN
        IF EXISTS (
            SELECT 1 FROM jsonb_to_recordset(p_anchors) AS x(matchid UUID)
            WHERE x.matchid IS DISTINCT FROM p_match_id
        ) THEN
            RAISE EXCEPTION 'Batch anchors reference match outside %.', p_match_id USING ERRCODE = 'P0001';
        END IF;

        -- Every anchor must be scoped to a team participating in the match (home or guest)
        IF EXISTS (
            SELECT 1
            FROM jsonb_to_recordset(p_anchors) AS x(teamid UUID)
            CROSS JOIN public.matches m
            WHERE m.id = p_match_id
              AND (x.teamid IS NULL OR x.teamid NOT IN (m.hometeamid, m.guestteamid))
        ) THEN
            RAISE EXCEPTION 'Batch anchors reference a team that does not participate in match %.', p_match_id USING ERRCODE = 'P0001';
        END IF;
    END IF;

    -- Upsert Game Events (using LEFT JOIN to trigger FK 23503 exception for invalid eventdefinitionid)
    IF v_events_count > 0 THEN
        WITH upserted_events AS (
            INSERT INTO public.gameevents (
                id, 
                matchlineupid, 
                eventdefinitionid, 
                periodnumber, 
                eventtimestamp, 
                normalizedmatchtime, 
                isleadtogoal, 
                locationx,
                locationy,
                shotlocationx,
                shotlocationy,
                createdat,
                isnormalizedtimelocked,
                videotimesec
            )
            SELECT 
                x.id, 
                x.matchlineupid, 
                x.eventdefinitionid, 
                x.periodnumber, 
                x.eventtimestamp, 
                x.normalizedmatchtime, 
                x.isleadtogoal, 
                x.locationx,
                x.locationy,
                CASE WHEN ed.isshot THEN x.shotlocationx ELSE NULL END,
                CASE WHEN ed.isshot THEN x.shotlocationy ELSE NULL END,
                COALESCE(x.createdat, CURRENT_TIMESTAMP),
                COALESCE(x.isnormalizedtimelocked, FALSE),
                x.videotimesec
            FROM jsonb_to_recordset(p_events) AS x(
                id UUID,
                matchlineupid UUID,
                eventdefinitionid UUID,
                periodnumber INT,
                eventtimestamp TIMESTAMPTZ,
                normalizedmatchtime INTERVAL,
                isleadtogoal BOOLEAN,
                locationx NUMERIC(5,2),
                locationy NUMERIC(5,2),
                shotlocationx NUMERIC(5,2),
                shotlocationy NUMERIC(5,2),
                createdat TIMESTAMPTZ,
                isnormalizedtimelocked BOOLEAN,
                videotimesec DOUBLE PRECISION
            )
            LEFT JOIN public.eventdefinitions ed ON x.eventdefinitionid = ed.id
            ON CONFLICT (id) DO UPDATE SET
                matchlineupid = EXCLUDED.matchlineupid,
                eventdefinitionid = EXCLUDED.eventdefinitionid,
                periodnumber = EXCLUDED.periodnumber,
                eventtimestamp = EXCLUDED.eventtimestamp,
                -- A locked payload always carries a normalized time (chk_gameevents_locked_requires_normalized_time)
                normalizedmatchtime = COALESCE(EXCLUDED.normalizedmatchtime, public.gameevents.normalizedmatchtime),
                isnormalizedtimelocked = CASE
                    WHEN EXCLUDED.normalizedmatchtime IS NULL THEN public.gameevents.isnormalizedtimelocked
                    ELSE EXCLUDED.isnormalizedtimelocked
                END,
                isleadtogoal = EXCLUDED.isleadtogoal,
                locationx = EXCLUDED.locationx,
                locationy = EXCLUDED.locationy,
                shotlocationx = EXCLUDED.shotlocationx,
                shotlocationy = EXCLUDED.shotlocationy,
                videotimesec = EXCLUDED.videotimesec
            -- Forbid reassigning an existing event to another match or team; another lineup entry of the same team is allowed
            WHERE EXISTS (
                SELECT 1
                FROM public.matchlineups existing_ml
                INNER JOIN public.playerrosters existing_pr ON existing_pr.id = existing_ml.playerrosterid
                INNER JOIN public.matchlineups excluded_ml ON excluded_ml.id = EXCLUDED.matchlineupid
                INNER JOIN public.playerrosters excluded_pr ON excluded_pr.id = excluded_ml.playerrosterid
                WHERE existing_ml.id = public.gameevents.matchlineupid
                  AND existing_ml.matchid = p_match_id
                  AND existing_pr.teamid = excluded_pr.teamid
            )
            RETURNING id
        )
        SELECT COALESCE(array_agg(id), ARRAY[]::UUID[]) INTO v_event_ids FROM upserted_events;

        IF CARDINALITY(v_event_ids) <> v_events_count THEN
            RAISE EXCEPTION 'Batch event upsert count mismatch for match %.', p_match_id USING ERRCODE = 'P0001';
        END IF;
    END IF;

    -- Upsert Time Anchors
    IF v_anchors_count > 0 THEN
        WITH upserted_anchors AS (
            INSERT INTO public.timeanchors (
                id,
                matchid,
                teamid,
                periodnumber,
                type,
                timestamp,
                videotimesec
            )
            SELECT 
                x.id, 
                x.matchid, 
                x.teamid, 
                x.periodnumber, 
                x.type, 
                x.timestamp,
                x.videotimesec
            FROM jsonb_to_recordset(p_anchors) AS x(
                id UUID,
                matchid UUID,
                teamid UUID,
                periodnumber INT,
                type INT,
                timestamp TIMESTAMPTZ,
                videotimesec DOUBLE PRECISION
            )
            ON CONFLICT (id) DO UPDATE SET
                periodnumber = EXCLUDED.periodnumber,
                type = EXCLUDED.type,
                timestamp = EXCLUDED.timestamp,
                videotimesec = EXCLUDED.videotimesec
            -- Forbid reassigning an existing anchor to another match or team perspective
            WHERE public.timeanchors.matchid = p_match_id
              AND public.timeanchors.teamid = EXCLUDED.teamid
            RETURNING id
        )
        SELECT COALESCE(array_agg(id), ARRAY[]::UUID[]) INTO v_anchor_ids FROM upserted_anchors;

        IF CARDINALITY(v_anchor_ids) <> v_anchors_count THEN
            RAISE EXCEPTION 'Batch anchor upsert count mismatch for match %.', p_match_id USING ERRCODE = 'P0001';
        END IF;
    END IF;

    -- Upsert Player Presences
    IF v_presences_count > 0 THEN
        WITH upserted_presences AS (
            INSERT INTO public.playerpresences (
                id,
                matchlineupid,
                periodnumber,
                timein,
                timeout,
                timeinvideosec,
                timeoutvideosec
            )
            SELECT 
                x.id, 
                x.matchlineupid, 
                x.periodnumber, 
                x.timein, 
                x.timeout,
                x.timeinvideosec,
                x.timeoutvideosec
            FROM jsonb_to_recordset(p_presences) AS x(
                id UUID,
                matchlineupid UUID,
                periodnumber INT,
                timein TIMESTAMPTZ,
                timeout TIMESTAMPTZ,
                timeinvideosec DOUBLE PRECISION,
                timeoutvideosec DOUBLE PRECISION
            )
            ON CONFLICT (id) DO UPDATE SET
                matchlineupid = EXCLUDED.matchlineupid,
                periodnumber = EXCLUDED.periodnumber,
                timein = EXCLUDED.timein,
                timeout = EXCLUDED.timeout,
                timeinvideosec = EXCLUDED.timeinvideosec,
                timeoutvideosec = EXCLUDED.timeoutvideosec
            -- Forbid reassigning an existing presence to another match or team; another lineup entry of the same team is allowed
            WHERE EXISTS (
                SELECT 1
                FROM public.matchlineups existing_ml
                INNER JOIN public.playerrosters existing_pr ON existing_pr.id = existing_ml.playerrosterid
                INNER JOIN public.matchlineups excluded_ml ON excluded_ml.id = EXCLUDED.matchlineupid
                INNER JOIN public.playerrosters excluded_pr ON excluded_pr.id = excluded_ml.playerrosterid
                WHERE existing_ml.id = public.playerpresences.matchlineupid
                  AND existing_ml.matchid = p_match_id
                  AND existing_pr.teamid = excluded_pr.teamid
            )
            RETURNING id
        )
        SELECT COALESCE(array_agg(id), ARRAY[]::UUID[]) INTO v_presence_ids FROM upserted_presences;

        IF CARDINALITY(v_presence_ids) <> v_presences_count THEN
            RAISE EXCEPTION 'Batch presence upsert count mismatch for match %.', p_match_id USING ERRCODE = 'P0001';
        END IF;
    END IF;

    RETURN QUERY
    SELECT 
        v_event_ids AS synced_event_ids,
        v_anchor_ids AS synced_anchor_ids,
        v_presence_ids AS synced_presence_ids;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Atomically publishes the Match Studio timeline of one or both teams of a match.
 * The stored events, anchors and presences of the published teams (p_team_ids) are replaced
 * by the payload, so publishing the same payload again is idempotent. The data of a team that
 * is not published is never read, changed or deleted.
 *
 * Scores (always supplied as a pair), temperature and review video URL keep their stored values
 * when the corresponding parameter is NULL. Unless p_normalize_time is FALSE, the clean time of
 * every published team is recalculated by public.normalize_match_events_time.
 *
 * The match row is locked first, so concurrent publishes of one match are serialized.
 * Any error rolls back the whole publish, including the deletion of the previous data.
 *
 * Raises P0002 when the match does not exist and P0001 when:
 *   - p_team_ids is empty, contains NULL or duplicates, or lists a team that does not play the match;
 *   - only one score is supplied, or a score is negative;
 *   - an event, presence or anchor is outside the match or outside the published teams;
 *   - a payload identifier already belongs to another match or to the team that is not published;
 *   - public.sync_match_batch or public.normalize_match_events_time rejects the data.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.publish_match_studio_data(
    p_match_id UUID,
    p_team_ids UUID[],
    p_events JSONB DEFAULT '[]'::jsonb,
    p_anchors JSONB DEFAULT '[]'::jsonb,
    p_presences JSONB DEFAULT '[]'::jsonb,
    p_home_score INT DEFAULT NULL,
    p_guest_score INT DEFAULT NULL,
    p_temperature DOUBLE PRECISION DEFAULT NULL,
    p_review_video_url TEXT DEFAULT NULL,
    p_normalize_time BOOLEAN DEFAULT TRUE
)
RETURNS TABLE (
    synced_event_ids UUID[],
    synced_anchor_ids UUID[],
    synced_presence_ids UUID[],
    normalized_team_ids UUID[],
    home_score INT,
    guest_score INT,
    review_video_url TEXT
) AS $$
DECLARE
    v_home_team_id UUID;
    v_guest_team_id UUID;
    v_team_id UUID;
    v_event_ids UUID[];
    v_anchor_ids UUID[];
    v_presence_ids UUID[];
    v_normalized_team_ids UUID[] := ARRAY[]::UUID[];
    v_home_score INT;
    v_guest_score INT;
    v_review_video_url TEXT;
BEGIN
    -- 1. Lock the match so that concurrent publishes of the same match are serialized
    SELECT m.hometeamid, m.guestteamid
    INTO v_home_team_id, v_guest_team_id
    FROM public.matches m
    WHERE m.id = p_match_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Match with ID % not found.', p_match_id USING ERRCODE = 'P0002';
    END IF;

    -- 2. Validate the published teams
    IF p_team_ids IS NULL OR CARDINALITY(p_team_ids) = 0 THEN
        RAISE EXCEPTION 'At least one team must be published for match %.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    IF EXISTS (SELECT 1 FROM unnest(p_team_ids) AS t(team_id) WHERE t.team_id IS NULL) THEN
        RAISE EXCEPTION 'Published teams of match % contain an empty identifier.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    IF EXISTS (SELECT 1 FROM unnest(p_team_ids) AS t(team_id) GROUP BY t.team_id HAVING COUNT(*) > 1) THEN
        RAISE EXCEPTION 'Published teams of match % contain duplicate identifiers.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    IF EXISTS (
        SELECT 1 FROM unnest(p_team_ids) AS t(team_id)
        WHERE t.team_id NOT IN (v_home_team_id, v_guest_team_id)
    ) THEN
        RAISE EXCEPTION 'Published teams include a team that does not participate in match %.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    -- 3. Validate the score pair
    IF (p_home_score IS NULL) <> (p_guest_score IS NULL) THEN
        RAISE EXCEPTION 'Home and guest scores of match % must be provided together.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    IF p_home_score < 0 OR p_guest_score < 0 THEN
        RAISE EXCEPTION 'Scores of match % cannot be negative.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    -- 4. Validate that the whole payload belongs to the published teams of this match
    IF EXISTS (
        SELECT 1
        FROM (
            SELECT x.matchlineupid FROM jsonb_to_recordset(p_events) AS x(matchlineupid UUID)
            UNION ALL
            SELECT x.matchlineupid FROM jsonb_to_recordset(p_presences) AS x(matchlineupid UUID)
        ) r
        WHERE NOT EXISTS (
            SELECT 1
            FROM public.matchlineups ml
            INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
            WHERE ml.id = r.matchlineupid
              AND ml.matchid = p_match_id
              AND pr.teamid = ANY(p_team_ids)
        )
    ) THEN
        RAISE EXCEPTION 'Events or presences reference lineups outside the published teams of match %.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(p_anchors) AS x(matchid UUID, teamid UUID)
        WHERE x.matchid IS DISTINCT FROM p_match_id
           OR x.teamid IS NULL
           OR x.teamid <> ALL(p_team_ids)
    ) THEN
        RAISE EXCEPTION 'Anchors reference another match or a team outside the published teams of match %.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    -- 5. Delete the previous data of the published teams only
    DELETE FROM public.gameevents ge
    USING public.matchlineups ml, public.playerrosters pr
    WHERE ge.matchlineupid = ml.id
      AND ml.playerrosterid = pr.id
      AND ml.matchid = p_match_id
      AND pr.teamid = ANY(p_team_ids);

    DELETE FROM public.playerpresences pp
    USING public.matchlineups ml, public.playerrosters pr
    WHERE pp.matchlineupid = ml.id
      AND ml.playerrosterid = pr.id
      AND ml.matchid = p_match_id
      AND pr.teamid = ANY(p_team_ids);

    DELETE FROM public.timeanchors ta
    WHERE ta.matchid = p_match_id
      AND ta.teamid = ANY(p_team_ids);

    -- 6. A payload identifier that still exists belongs to another match or to the unpublished team.
    --    Rejecting it here gives an explicit error; rows committed concurrently after this check are rejected
    --    by the ownership guards of public.sync_match_batch at write time.
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_events) AS x(id UUID)
        INNER JOIN public.gameevents ge ON ge.id = x.id
    ) OR EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_anchors) AS x(id UUID)
        INNER JOIN public.timeanchors ta ON ta.id = x.id
    ) OR EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_presences) AS x(id UUID)
        INNER JOIN public.playerpresences pp ON pp.id = x.id
    ) THEN
        RAISE EXCEPTION 'Payload of match % reuses identifiers of another match or of a team that is not published.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    -- 7. Insert the new data through the shared batch routine
    SELECT s.synced_event_ids, s.synced_anchor_ids, s.synced_presence_ids
    INTO v_event_ids, v_anchor_ids, v_presence_ids
    FROM public.sync_match_batch(p_match_id, p_events, p_anchors, p_presences) s;

    -- 8. Update the match metadata, keeping the stored value of every omitted parameter
    UPDATE public.matches m
    SET homescore = COALESCE(p_home_score, m.homescore),
        guestscore = COALESCE(p_guest_score, m.guestscore),
        temperature = COALESCE(p_temperature, m.temperature),
        reviewvideourl = COALESCE(p_review_video_url, m.reviewvideourl)
    WHERE m.id = p_match_id
    RETURNING m.homescore, m.guestscore, m.reviewvideourl
    INTO v_home_score, v_guest_score, v_review_video_url;

    -- 9. Recalculate the clean time of every published team
    IF COALESCE(p_normalize_time, TRUE) THEN
        FOREACH v_team_id IN ARRAY p_team_ids LOOP
            PERFORM public.normalize_match_events_time(p_match_id, v_team_id);
        END LOOP;

        v_normalized_team_ids := p_team_ids;
    END IF;

    -- 10. Return the publish summary
    RETURN QUERY
    SELECT
        v_event_ids,
        v_anchor_ids,
        v_presence_ids,
        v_normalized_team_ids,
        v_home_score,
        v_guest_score,
        v_review_video_url;
END;
$$ LANGUAGE plpgsql;

-- =============================================================
-- MATCHLINEUP MANAGEMENT FUNCTIONS
-- =============================================================
/**********************************************************************************
 * Upserts a player into the match lineup with full business rule validation.
 * * Validations:
 * 1. SQLSTATE 'P0001': Ensures player belongs to one of the teams in the match.
 * 2. SQLSTATE 'P0003': Validates team lineup limit for the match configuration.
 * 3. SQLSTATE '23505': Managed by database unique constraint on (matchid, playerrosterid).
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_match_lineup(
    p_id UUID,
    p_matchid UUID,
    p_playerrosterid UUID,
    p_number INT,
    p_positionid UUID
)
RETURNS SETOF public.matchlineups AS $$
DECLARE
    v_sport_id UUID;
    v_lineup_limit INT;
    v_current_count INT;
    v_team_id UUID;
    v_tournament_id UUID;
    v_roster_tournament_id UUID;
    v_final_id UUID := COALESCE(p_id, gen_random_uuid());
BEGIN
    -- 1. Resolve IDs and Tournament context
    SELECT teamid, tournamentid INTO v_team_id, v_roster_tournament_id 
    FROM public.playerrosters WHERE id = p_playerrosterid;
    
    SELECT tournamentid INTO v_tournament_id FROM public.matches WHERE id = p_matchid;

    -- 2. Validation: Tournament integrity
    IF v_tournament_id <> v_roster_tournament_id THEN
        RAISE EXCEPTION 'Player roster entry belongs to a different tournament.' USING ERRCODE = 'P0001';
    END IF;

    -- 3. Validation: Match participation
    IF NOT EXISTS (
        SELECT 1 FROM public.matches 
        WHERE id = p_matchid AND (hometeamid = v_team_id OR guestteamid = v_team_id)
    ) THEN
        RAISE EXCEPTION 'Player does not belong to any team participating in this match.' USING ERRCODE = 'P0001';
    END IF;

    -- 4. Concurrency Protection & Lineup Limit Check
    -- Lock is scoped to the specific Match + Team combination to prevent race conditions
    PERFORM pg_advisory_xact_lock(hashtext(p_matchid::text), hashtext(v_team_id::text));

    IF NOT EXISTS (SELECT 1 FROM public.matchlineups WHERE id = v_final_id) THEN
        SELECT sc.lineuplimit INTO v_lineup_limit
        FROM public.matches m
        JOIN public.tournaments t ON m.tournamentid = t.id
        JOIN public.sportconfigurations sc ON t.configurationid = sc.id
        WHERE m.id = p_matchid;

        SELECT COUNT(*) INTO v_current_count 
        FROM public.matchlineups ml
        JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
        WHERE ml.matchid = p_matchid AND pr.teamid = v_team_id;

        IF v_current_count >= v_lineup_limit THEN
            RAISE EXCEPTION 'Team lineup limit exceeded for Match %.', p_matchid USING ERRCODE = 'P0003';
        END IF;
    END IF;

    -- 5. Atomic Upsert
    RETURN QUERY
    INSERT INTO public.matchlineups (
        id, matchid, playerrosterid, number, positionid
    )
    VALUES (
        v_final_id, p_matchid, p_playerrosterid, p_number, p_positionid
    )
    ON CONFLICT (id) DO UPDATE SET
        number = EXCLUDED.number,
        positionid = EXCLUDED.positionid
    RETURNING *;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves the full match lineup protocol for all teams in a match with player details.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_lineups(
    p_match_id UUID
)
RETURNS TABLE (
    id UUID,
    matchid UUID,
    teamid UUID,
    playerrosterid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    number INT,
    positionid UUID,
    positionname VARCHAR
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ml.id, ml.matchid, pr.teamid, ml.playerrosterid,
        p.firstname, p.lastname, ml.number,
        ml.positionid, ppd.name
    FROM public.matchlineups ml
    JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    JOIN public.players p ON pr.playerid = p.id
    JOIN public.playerpositiondefinitions ppd ON ml.positionid = ppd.id
    WHERE ml.matchid = p_match_id
    ORDER BY ml.number;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves the match lineup for a specific team with player and position details.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_team_match_lineup(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    id UUID,
    matchid UUID,
    teamid UUID,
    playerrosterid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    number INT,
    positionid UUID,
    positionname VARCHAR
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ml.id, ml.matchid, pr.teamid, ml.playerrosterid,
        p.firstname, p.lastname, ml.number,
        ml.positionid, ppd.name
    FROM public.matchlineups ml
    JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    JOIN public.players p ON pr.playerid = p.id
    JOIN public.playerpositiondefinitions ppd ON ml.positionid = ppd.id
    WHERE ml.matchid = p_match_id AND pr.teamid = p_team_id
    ORDER BY ml.number;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Match analysis snapshot (1/3): match context.
 * Returns the match, its participating teams, the sport and the ACTUAL sport
 * configuration resolved through tournaments.configurationid (not the sport default).
 * Returns zero rows when the match does not exist OR the tracked team (p_team_id)
 * is neither the home nor the guest team of the match.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_analysis_context(UUID, UUID);
CREATE OR REPLACE FUNCTION public.get_match_analysis_context(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    matchid UUID,
    tournamentid UUID,
    tournamentname VARCHAR,
    scheduledat TIMESTAMPTZ,
    matchnumber VARCHAR,
    venue VARCHAR,
    temperature DOUBLE PRECISION,
    homescore INT,
    guestscore INT,
    hometeamid UUID,
    hometeamname VARCHAR,
    guestteamid UUID,
    guestteamname VARCHAR,
    sportid UUID,
    sportname VARCHAR,
    sportshortname VARCHAR,
    configurationid UUID,
    usescleantime BOOLEAN,
    periodscount INT,
    perioddurationminutes INT,
    fieldsize VARCHAR,
    rosterlimit INT,
    lineuplimit INT,
    activeplayerslimit INT,
    playground TEXT,
    shotmap TEXT,
    fieldlength NUMERIC,
    fieldwidth NUMERIC,
    maxpersonalfouls INT,
    reviewvideourl TEXT
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        m.id, m.tournamentid, t.name,
        m.scheduledat, m.matchnumber, m.venue, m.temperature, m.homescore, m.guestscore,
        m.hometeamid, ht.name, m.guestteamid, gt.name,
        s.id, s.name, s.shortname,
        sc.id, sc.usescleantime, sc.periodscount, sc.perioddurationminutes, sc.fieldsize,
        sc.rosterlimit, sc.lineuplimit, sc.activeplayerslimit,
        sc.playground, sc.shotmap, sc.fieldlength, sc.fieldwidth, sc.maxpersonalfouls,
        m.reviewvideourl
    FROM public.matches m
    INNER JOIN public.tournaments t ON m.tournamentid = t.id
    INNER JOIN public.teams ht ON m.hometeamid = ht.id
    INNER JOIN public.teams gt ON m.guestteamid = gt.id
    INNER JOIN public.sports s ON t.sportid = s.id
    INNER JOIN public.sportconfigurations sc ON t.configurationid = sc.id AND t.sportid = sc.sportid
    WHERE m.id = p_match_id
      AND (m.hometeamid = p_team_id OR m.guestteamid = p_team_id);
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Match analysis snapshot (2/3): tracked team lineup.
 * Returns the match lineup of a single team including position id, name, short name and
 * whether the position is the goalkeeper position of the sport.
 * Returns zero rows (not an error) when the team has no lineup entries.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_analysis_lineup(UUID, UUID);
CREATE OR REPLACE FUNCTION public.get_match_analysis_lineup(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    id UUID,
    playerrosterid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    number INT,
    positionid UUID,
    positionname VARCHAR,
    positionshortname VARCHAR,
    isgoalkeeper BOOLEAN
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        ml.id, ml.playerrosterid, p.firstname, p.lastname, ml.number,
        ml.positionid, ppd.name, ppd.shortname, ppd.isgoalkeeper
    FROM public.matchlineups ml
    INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    INNER JOIN public.players p ON pr.playerid = p.id
    INNER JOIN public.playerpositiondefinitions ppd ON ml.positionid = ppd.id
    WHERE ml.matchid = p_match_id AND pr.teamid = p_team_id
    ORDER BY ml.number;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Match analysis snapshot (3/3): system event definitions.
 * Returns ONLY active system-level event definitions (ownerid IS NULL, not soft-deleted)
 * for the given sport. Custom user-defined definitions are never returned.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_system_event_definitions_by_sport(UUID);
CREATE OR REPLACE FUNCTION public.get_system_event_definitions_by_sport(
    p_sport_id UUID
)
RETURNS TABLE (
    id UUID,
    name VARCHAR,
    shortname VARCHAR,
    ispositive BOOLEAN,
    isshot BOOLEAN,
    score INT,
    foulimpact INT,
    penaltydurationseconds INT,
    isteamevent BOOLEAN,
    possessionchange INT,
    isowngoal BOOLEAN
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        ed.id, ed.name, ed.shortname, ed.ispositive, ed.isshot,
        ed.score, ed.foulimpact, ed.penaltydurationseconds, ed.isteamevent,
        ed.possessionchange, ed.isowngoal
    FROM public.eventdefinitions ed
    WHERE ed.sportid = p_sport_id
      AND ed.ownerid IS NULL
      AND ed.issoftdeleted = FALSE
    ORDER BY ed.ispositive DESC, ed.defaultposition ASC NULLS LAST, ed.name ASC;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Match analysis and Match Studio snapshots: event definition pairs.
 * Returns the allowed pairs of active system-level event definitions of the given sport
 * together with their coordinate sharing rules. A pair is left out as soon as one of its
 * definitions is user-owned or soft-deleted, so every returned identifier is also returned
 * by public.get_system_event_definitions_by_sport.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_event_definition_pairs_by_sport(
    p_sport_id UUID
)
RETURNS TABLE (
    firsteventdefinitionid UUID,
    secondeventdefinitionid UUID,
    syncfieldmirrored BOOLEAN,
    syncshotlocation BOOLEAN,
    inferbyproximity BOOLEAN
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        edp.firsteventdefinitionid, edp.secondeventdefinitionid,
        edp.syncfieldmirrored, edp.syncshotlocation, edp.inferbyproximity
    FROM public.eventdefinitionpairs edp
    INNER JOIN public.eventdefinitions first_ed ON edp.firsteventdefinitionid = first_ed.id
    INNER JOIN public.eventdefinitions second_ed ON edp.secondeventdefinitionid = second_ed.id
    WHERE edp.sportid = p_sport_id
      AND first_ed.ownerid IS NULL
      AND first_ed.issoftdeleted = FALSE
      AND second_ed.ownerid IS NULL
      AND second_ed.issoftdeleted = FALSE
    ORDER BY edp.firsteventdefinitionid, edp.secondeventdefinitionid;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Match Studio snapshot: match context.
 * Returns the same columns as public.get_match_analysis_context, but without a tracked team:
 * the match is resolved by its identifier only. The lineups of both teams, the event
 * definitions and their pairs are read by public.get_match_analysis_lineup,
 * public.get_system_event_definitions_by_sport and
 * public.get_event_definition_pairs_by_sport.
 * Returns zero rows when the match does not exist.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_studio_context(
    p_match_id UUID
)
RETURNS TABLE (
    matchid UUID,
    tournamentid UUID,
    tournamentname VARCHAR,
    scheduledat TIMESTAMPTZ,
    matchnumber VARCHAR,
    venue VARCHAR,
    temperature DOUBLE PRECISION,
    homescore INT,
    guestscore INT,
    hometeamid UUID,
    hometeamname VARCHAR,
    guestteamid UUID,
    guestteamname VARCHAR,
    sportid UUID,
    sportname VARCHAR,
    sportshortname VARCHAR,
    configurationid UUID,
    usescleantime BOOLEAN,
    periodscount INT,
    perioddurationminutes INT,
    fieldsize VARCHAR,
    rosterlimit INT,
    lineuplimit INT,
    activeplayerslimit INT,
    playground TEXT,
    shotmap TEXT,
    fieldlength NUMERIC,
    fieldwidth NUMERIC,
    maxpersonalfouls INT,
    reviewvideourl TEXT
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        m.id, m.tournamentid, t.name,
        m.scheduledat, m.matchnumber, m.venue, m.temperature, m.homescore, m.guestscore,
        m.hometeamid, ht.name, m.guestteamid, gt.name,
        s.id, s.name, s.shortname,
        sc.id, sc.usescleantime, sc.periodscount, sc.perioddurationminutes, sc.fieldsize,
        sc.rosterlimit, sc.lineuplimit, sc.activeplayerslimit,
        sc.playground, sc.shotmap, sc.fieldlength, sc.fieldwidth, sc.maxpersonalfouls,
        m.reviewvideourl
    FROM public.matches m
    INNER JOIN public.tournaments t ON m.tournamentid = t.id
    INNER JOIN public.teams ht ON m.hometeamid = ht.id
    INNER JOIN public.teams gt ON m.guestteamid = gt.id
    INNER JOIN public.sports s ON t.sportid = s.id
    INNER JOIN public.sportconfigurations sc ON t.configurationid = sc.id AND t.sportid = sc.sportid
    WHERE m.id = p_match_id;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Removes a player from the match lineup.
 * Returns the number of rows affected (1 if deleted, 0 if not found).
 * Due to ON DELETE CASCADE settings, related records in playerpresences 
 * are removed automatically.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.delete_match_lineup_item(p_id UUID)
RETURNS INT AS $$
DECLARE
    v_affected_count INT;
BEGIN
    DELETE FROM public.matchlineups
    WHERE id = p_id;
    
    GET DIAGNOSTICS v_affected_count = ROW_COUNT;
    RETURN v_affected_count;
END;$$ LANGUAGE plpgsql;

/***************************************************************************************
 * Copies a specific selection of players from the tournament roster to the match.
 * Initialized with roster defaults: jersey number and position definition.
 * Uses ON CONFLICT to skip players already present in the match lineup.
 * p_player_roster_ids: Array of UUIDs from the playerrosters table.
 ***************************************************************************************/
CREATE OR REPLACE FUNCTION public.copy_team_roster_to_match_lineup(
    p_matchid UUID,
    p_teamid UUID,
    p_player_roster_ids UUID[]
)
RETURNS INT AS $$
DECLARE
    v_inserted_count INT;
    v_tournamentid UUID;
    v_lineup_limit INT;
    v_current_count INT;
    v_requested_count INT;
BEGIN
    -- 1. Resolve tournament ID and verify team participation
    SELECT tournamentid INTO v_tournamentid 
    FROM public.matches 
    WHERE id = p_matchid AND (hometeamid = p_teamid OR guestteamid = p_teamid);

    IF v_tournamentid IS NULL THEN
        RAISE EXCEPTION 'Team % does not belong to match % or match not found.', p_teamid, p_matchid 
        USING ERRCODE = 'P0001';
    END IF;

    -- 2. Concurrency Protection
    PERFORM pg_advisory_xact_lock(hashtext(p_matchid::text), hashtext(p_teamid::text));

    -- 3. Get lineup limit
    SELECT sc.lineuplimit INTO v_lineup_limit
    FROM public.matches m
    JOIN public.tournaments t ON m.tournamentid = t.id
    JOIN public.sportconfigurations sc ON t.configurationid = sc.id
    WHERE m.id = p_matchid;

    -- 4. Calculate total count after potential insertion
    v_requested_count := cardinality(p_player_roster_ids);
    
    SELECT COUNT(*) INTO v_current_count
    FROM public.matchlineups ml
    JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    WHERE ml.matchid = p_matchid 
      AND pr.teamid = p_teamid
      -- Do not count players that are already in lineup AND in the new selection
      AND ml.playerrosterid != ALL(p_player_roster_ids);

    IF (v_current_count + v_requested_count) > v_lineup_limit THEN
        RAISE EXCEPTION 'Total players (%) would exceed the lineup limit (%) for this team.', 
            (v_current_count + v_requested_count), v_lineup_limit
        USING ERRCODE = 'P0003';
    END IF;

    -- 5. Bulk insert from the provided array
    INSERT INTO public.matchlineups (
        id, matchid, playerrosterid, number, positionid
    )
    SELECT 
        gen_random_uuid(), 
        p_matchid, 
        pr.id, 
        pr.number, 
        pr.positionid 
    FROM public.playerrosters pr
    WHERE pr.id = ANY(p_player_roster_ids)
      AND pr.teamid = p_teamid 
      AND pr.tournamentid = v_tournamentid
    -- Matches unique constraint uix_matchlineups_match_player (matchid, playerrosterid)
    ON CONFLICT (matchid, playerrosterid) DO NOTHING;

    GET DIAGNOSTICS v_inserted_count = ROW_COUNT;
    RETURN v_inserted_count;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves a single match lineup record by its unique identifier.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_lineup_by_id(p_id UUID)
RETURNS SETOF public.matchlineups AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.matchlineups WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves a single match lineup record with joined player and position details.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_lineup_details_by_id(p_id UUID)
RETURNS TABLE (
    id UUID,
    matchid UUID,
    teamid UUID,
    playerrosterid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    number INT,
    positionid UUID,
    positionname VARCHAR
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ml.id, ml.matchid, pr.teamid, ml.playerrosterid,
        p.firstname, p.lastname, ml.number,
        ml.positionid, ppd.name
    FROM public.matchlineups ml
    JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    JOIN public.players p ON pr.playerid = p.id
    JOIN public.playerpositiondefinitions ppd ON ml.positionid = ppd.id
    WHERE ml.id = p_id;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Checks if a specific match lineup entry has any associated game events.
 * This is a safety check used to prevent data inconsistency before deletion.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.check_match_lineup_has_events(p_id UUID)
RETURNS BOOLEAN AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1 
        FROM public.gameevents 
        WHERE matchlineupid = p_id
    );
END;$$ LANGUAGE plpgsql;

-- =============================================================
-- EVENT DEFINITION & USER PRESETS STORED FUNCTIONS
-- =============================================================
/**********************************************************************************
 * Upserts a custom user event definition.
 * Includes optional p_is_shot parameter to set shot-related event definitions.
 * Includes optional p_foulimpact (0..3) and p_penaltydurationseconds (NULL or > 0)
 * disciplinary attributes:
 *   - foulimpact = 2 (DisqualificationWithSub): > 0 means a substitute may enter
 *     after the timed team penalty expires (e.g., 18s or 240s in water polo);
 *     NULL means immediate substitution is allowed with no timed shorthanded penalty.
 *   - foulimpact = 3 (DisqualificationNoSub): NULL means the team plays shorthanded
 *     until the end of the match (e.g., football red card); > 0 applies a timed
 *     shorthanded duration without player replacement.
 * Includes optional p_is_team_event: TRUE marks a team-level event (e.g., a timeout) that
 * stays on the match timeline but is excluded from individual player reports.
 * Includes optional p_possession_change (0..2): which team has the ball after the event,
 * from the view of the team of the event (0 = None, 1 = Gained, 2 = Lost).
 * Includes optional p_is_own_goal: TRUE credits the score to the opponent, so it requires
 * a negative event with a score greater than zero.
 * Validates ownership and prohibits modifying system default definitions.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.upsert_custom_event_definition(UUID, UUID, VARCHAR, VARCHAR, VARCHAR, BOOLEAN, BOOLEAN);
DROP FUNCTION IF EXISTS public.upsert_custom_event_definition(UUID, UUID, VARCHAR, VARCHAR, VARCHAR, BOOLEAN, BOOLEAN, INT);
DROP FUNCTION IF EXISTS public.upsert_custom_event_definition(UUID, UUID, VARCHAR, VARCHAR, VARCHAR, BOOLEAN, BOOLEAN, INT, INT, INT);
DROP FUNCTION IF EXISTS public.upsert_custom_event_definition(UUID, UUID, VARCHAR, VARCHAR, VARCHAR, BOOLEAN, BOOLEAN, INT, INT, INT, BOOLEAN);
CREATE OR REPLACE FUNCTION public.upsert_custom_event_definition(
    p_id UUID,
    p_sport_id UUID,
    p_owner_id VARCHAR(64),
    p_name VARCHAR(50),
    p_short_name VARCHAR(10),
    p_is_positive BOOLEAN,
    p_is_shot BOOLEAN DEFAULT FALSE,
    p_score INT DEFAULT 0,
    p_foulimpact INT DEFAULT 0,
    p_penaltydurationseconds INT DEFAULT NULL,
    p_is_team_event BOOLEAN DEFAULT FALSE,
    p_possession_change INT DEFAULT 0,
    p_is_own_goal BOOLEAN DEFAULT FALSE
)
RETURNS SETOF public.eventdefinitions AS $$
DECLARE
    v_now TIMESTAMPTZ := NOW();
    v_rows INT := 0;
BEGIN
    -- Validation: Owner ID must be provided for custom definitions
    IF p_owner_id IS NULL OR TRIM(p_owner_id) = '' THEN
        RAISE EXCEPTION 'Owner ID is required for custom event definitions.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Score must be non-negative
    IF COALESCE(p_score, 0) < 0 THEN
        RAISE EXCEPTION 'Score must be non-negative.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Foul impact must be a defined FoulImpact value (0..3)
    IF COALESCE(p_foulimpact, 0) NOT BETWEEN 0 AND 3 THEN
        RAISE EXCEPTION 'Foul impact must be between 0 and 3.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Penalty duration must be positive when provided.
    -- NULL is valid for:
    --   - foulimpact = 2 (DisqualificationWithSub): immediate substitution allowed (no timed team penalty)
    --   - foulimpact = 3 (DisqualificationNoSub): team remains shorthanded until match end
    IF p_penaltydurationseconds IS NOT NULL AND p_penaltydurationseconds <= 0 THEN
        RAISE EXCEPTION 'Penalty duration must be greater than zero.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Possession change must be a defined PossessionChange value (0..2)
    IF COALESCE(p_possession_change, 0) NOT BETWEEN 0 AND 2 THEN
        RAISE EXCEPTION 'Possession change must be between 0 and 2.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: An own goal credits its score to the opponent, so it must be negative and scored
    IF COALESCE(p_is_own_goal, FALSE) AND (p_is_positive OR COALESCE(p_score, 0) = 0) THEN
        RAISE EXCEPTION 'An own goal must be a negative event with a score greater than zero.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Acquire transaction-scoped advisory lock for target definition ID
    PERFORM pg_advisory_xact_lock(hashtext(p_id::text));
    PERFORM pg_advisory_xact_lock(hashtext(p_owner_id), hashtext(p_sport_id::text));

    -- Validation: Cannot update existing system default definition
    IF EXISTS (SELECT 1 FROM public.eventdefinitions WHERE id = p_id AND ownerid IS NULL) THEN
        RAISE EXCEPTION 'System default event definitions cannot be modified as custom definitions.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Cannot update or reuse a soft-deleted event definition
    IF EXISTS (SELECT 1 FROM public.eventdefinitions WHERE id = p_id AND issoftdeleted = TRUE) THEN
        RAISE EXCEPTION 'Cannot update or reuse a soft-deleted event definition.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Ownership check
    IF EXISTS (SELECT 1 FROM public.eventdefinitions WHERE id = p_id AND ownerid <> p_owner_id) THEN
        RAISE EXCEPTION 'Access denied: You are not the owner of this event definition.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Existing definition cannot change immutable semantic attributes (including isshot, score, isteamevent, possessionchange, and isowngoal)
    IF EXISTS (
        SELECT 1 FROM public.eventdefinitions
        WHERE id = p_id
          AND (sportid <> p_sport_id OR name <> p_name OR shortname <> p_short_name OR ispositive <> p_is_positive OR isshot <> COALESCE(p_is_shot, FALSE) OR score <> COALESCE(p_score, 0) OR foulimpact <> COALESCE(p_foulimpact, 0) OR penaltydurationseconds IS DISTINCT FROM p_penaltydurationseconds OR isteamevent <> COALESCE(p_is_team_event, FALSE) OR possessionchange <> COALESCE(p_possession_change, 0) OR isowngoal <> COALESCE(p_is_own_goal, FALSE))
    ) THEN
        RAISE EXCEPTION 'Modifying existing custom event definition attributes is prohibited. Create a new event definition instead.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Validation: Unique active name + positivity per owner and sport
    IF EXISTS (
        SELECT 1 FROM public.eventdefinitions
        WHERE sportid = p_sport_id
          AND ownerid = p_owner_id
          AND name = p_name
          AND ispositive = p_is_positive
          AND issoftdeleted = FALSE
          AND id <> p_id
    ) THEN
        RAISE EXCEPTION 'An active custom event definition with this name and positivity already exists for the sport.'
            USING ERRCODE = 'P0001';
    END IF;

    -- Upsert operation with isshot, score, isteamevent, possessionchange, and isowngoal persistence
    INSERT INTO public.eventdefinitions (
        id, sportid, ownerid, name, shortname, ispositive, isshot, score, foulimpact, penaltydurationseconds, isteamevent, possessionchange, isowngoal, issoftdeleted, createdat
    )
    VALUES (
        p_id, p_sport_id, p_owner_id, p_name, p_short_name, p_is_positive, COALESCE(p_is_shot, FALSE), COALESCE(p_score, 0), COALESCE(p_foulimpact, 0), p_penaltydurationseconds, COALESCE(p_is_team_event, FALSE), COALESCE(p_possession_change, 0), COALESCE(p_is_own_goal, FALSE), FALSE, v_now
    )
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        shortname = EXCLUDED.shortname,
        ispositive = EXCLUDED.ispositive,
        isshot = EXCLUDED.isshot,
        score = EXCLUDED.score,
        foulimpact = EXCLUDED.foulimpact,
        penaltydurationseconds = EXCLUDED.penaltydurationseconds,
        isteamevent = EXCLUDED.isteamevent,
        possessionchange = EXCLUDED.possessionchange,
        isowngoal = EXCLUDED.isowngoal
    WHERE eventdefinitions.issoftdeleted = FALSE AND eventdefinitions.ownerid = p_owner_id;

    GET DIAGNOSTICS v_rows = ROW_COUNT;

    IF v_rows = 0 THEN
        RAISE EXCEPTION 'Cannot update or reuse a soft-deleted event definition.'
            USING ERRCODE = 'P0001';
    END IF;

    RETURN QUERY
    SELECT * FROM public.eventdefinitions WHERE id = p_id;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Soft-deletes a user-owned custom event definition by setting issoftdeleted = TRUE.
 * Automatically purges the definition from active user presets across all users while
 * preserving historical game events references for analytical consistency.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.soft_delete_event_definition(
    p_id UUID,
    p_user_id VARCHAR(64)
)
RETURNS BOOLEAN AS $$
DECLARE
    v_deleted BOOLEAN := FALSE;
    v_sport_id UUID;
BEGIN
    -- Resolve sport ID and validate ownership
    SELECT sportid INTO v_sport_id
    FROM public.eventdefinitions 
    WHERE id = p_id AND ownerid = p_user_id AND issoftdeleted = FALSE;

    IF v_sport_id IS NULL THEN
        RETURN FALSE;
    END IF;

    -- Acquire transaction-scoped advisory lock for user and sport context
    PERFORM pg_advisory_xact_lock(hashtext(p_user_id), hashtext(v_sport_id::text));

    -- Set soft delete flag to preserve historical gameevents references
    UPDATE public.eventdefinitions
    SET issoftdeleted = TRUE
    WHERE id = p_id AND ownerid = p_user_id AND issoftdeleted = FALSE;

    v_deleted := FOUND;

    -- Purge soft-deleted event definition from all user presets
    IF v_deleted THEN
        DELETE FROM public.usereventpresets
        WHERE eventdefinitionid = p_id;
    END IF;

    RETURN v_deleted;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Atomically clears existing user presets for a specific sport and persists a new 
 * collection of active event definitions with matching array index layout order (sortorder).
 * Validates all supplied eventdefinition IDs against duplicate entries, sport scope,
 * active state, and ownership authorization before modifying the database state.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.save_user_event_preset(
    p_user_id VARCHAR(64),
    p_sport_id UUID,
    p_event_definition_ids UUID[]
)
RETURNS VOID AS $$
DECLARE
    v_invalid_count INT := 0;
BEGIN
    -- 0. Acquire transaction-scoped advisory lock for user and sport context
    PERFORM pg_advisory_xact_lock(hashtext(p_user_id), hashtext(p_sport_id::text));

    -- Validate provided event definition IDs if input array is non-empty
    IF p_event_definition_ids IS NOT NULL AND CARDINALITY(p_event_definition_ids) > 0 THEN
        -- Check for duplicate IDs in the input array
        IF CARDINALITY(p_event_definition_ids) <> (
            SELECT COUNT(DISTINCT id)
            FROM unnest(p_event_definition_ids) AS id
        ) THEN
            RAISE EXCEPTION 'Event definition IDs must be unique.'
                USING ERRCODE = 'P0001';
        END IF;

        SELECT COUNT(*) INTO v_invalid_count
        FROM (
            SELECT DISTINCT id FROM unnest(p_event_definition_ids) AS id
        ) inputs
        LEFT JOIN public.eventdefinitions ed 
            ON inputs.id = ed.id 
           AND ed.sportid = p_sport_id 
           AND ed.issoftdeleted = FALSE 
           AND (ed.ownerid IS NULL OR ed.ownerid = p_user_id)
        WHERE ed.id IS NULL;

        IF v_invalid_count > 0 THEN
            RAISE EXCEPTION 'One or more event definition IDs are invalid, belong to a different sport, soft-deleted, or unauthorized.'
                USING ERRCODE = 'P0001';
        END IF;
    END IF;

    -- 1. Clear previous active presets for the specified user and sport
    DELETE FROM public.usereventpresets uep
    USING public.eventdefinitions ed
    WHERE uep.eventdefinitionid = ed.id 
      AND uep.userid = p_user_id 
      AND ed.sportid = p_sport_id;

    -- 2. Bulk insert new preset selection with matching array index as sortorder
    IF p_event_definition_ids IS NOT NULL AND CARDINALITY(p_event_definition_ids) > 0 THEN
        INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat)
        SELECT 
            p_user_id,
            item.def_id,
            (item.ord - 1)::INT AS sortorder,
            NOW()
        FROM unnest(p_event_definition_ids) WITH ORDINALITY AS item(def_id, ord)
        ON CONFLICT (userid, eventdefinitionid) DO UPDATE
        SET sortorder = EXCLUDED.sortorder;
    END IF;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves all available event definitions for a user and sport context.
 * Includes isshot, score, isteamevent, possessionchange, and isowngoal columns in projection output.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_user_available_event_definitions(VARCHAR, UUID);
CREATE OR REPLACE FUNCTION public.get_user_available_event_definitions(
    p_user_id VARCHAR(64),
    p_sport_id UUID
)
RETURNS TABLE (
    id UUID,
    sportid UUID,
    name VARCHAR,
    shortname VARCHAR,
    ispositive BOOLEAN,
    isshot BOOLEAN,
    score INT,
    foulimpact INT,
    penaltydurationseconds INT,
    isteamevent BOOLEAN,
    possessionchange INT,
    isowngoal BOOLEAN,
    iscustom BOOLEAN,
    isenabled BOOLEAN,
    sortorder INT
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ed.id,
        ed.sportid,
        ed.name,
        ed.shortname,
        ed.ispositive,
        ed.isshot,
        ed.score,
        ed.foulimpact,
        ed.penaltydurationseconds,
        ed.isteamevent,
        ed.possessionchange,
        ed.isowngoal,
        (ed.ownerid IS NOT NULL) AS iscustom,
        (uep.eventdefinitionid IS NOT NULL) AS isenabled,
        COALESCE(uep.sortorder, ed.defaultposition, 0) AS sortorder
    FROM public.eventdefinitions ed
    LEFT JOIN public.usereventpresets uep 
        ON ed.id = uep.eventdefinitionid AND uep.userid = p_user_id
    WHERE ed.sportid = p_sport_id
      AND ed.issoftdeleted = FALSE
      AND (ed.ownerid IS NULL OR ed.ownerid = p_user_id)
    ORDER BY 
        (uep.eventdefinitionid IS NOT NULL) DESC,
        uep.sortorder ASC NULLS LAST,
        ed.ispositive DESC,
        ed.defaultposition ASC NULLS LAST,
        ed.name ASC;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves active event definitions required for match hydration.
 * Includes isshot, score, isteamevent, possessionchange, and isowngoal columns in output projection.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_event_definitions(UUID, VARCHAR);
CREATE OR REPLACE FUNCTION public.get_match_event_definitions(
    p_match_id UUID,
    p_user_id VARCHAR(64) DEFAULT NULL
)
RETURNS TABLE (
    id UUID,
    sportid UUID,
    name VARCHAR,
    shortname VARCHAR,
    ispositive BOOLEAN,
    isshot BOOLEAN,
    score INT,
    foulimpact INT,
    penaltydurationseconds INT,
    isteamevent BOOLEAN,
    possessionchange INT,
    isowngoal BOOLEAN,
    iscustom BOOLEAN,
    isenabled BOOLEAN,
    sortorder INT
) AS $$
DECLARE
    v_sport_id UUID;
    v_has_preset BOOLEAN := FALSE;
BEGIN
    SELECT t.sportid INTO v_sport_id
    FROM public.matches m
    INNER JOIN public.tournaments t ON m.tournamentid = t.id
    WHERE m.id = p_match_id;

    IF v_sport_id IS NULL THEN
        RAISE EXCEPTION 'Match with ID % not found.', p_match_id USING ERRCODE = 'P0002';
    END IF;

    IF p_user_id IS NOT NULL AND TRIM(p_user_id) <> '' THEN
        SELECT EXISTS (
            SELECT 1 
            FROM public.usereventpresets uep
            INNER JOIN public.eventdefinitions ed ON uep.eventdefinitionid = ed.id
            WHERE uep.userid = p_user_id 
              AND ed.sportid = v_sport_id
              AND ed.issoftdeleted = FALSE
              AND (ed.ownerid IS NULL OR ed.ownerid = p_user_id)
        ) INTO v_has_preset;
    END IF;

    IF v_has_preset THEN
        RETURN QUERY
        SELECT 
            ed.id,
            ed.sportid,
            ed.name,
            ed.shortname,
            ed.ispositive,
            ed.isshot,
            ed.score,
            ed.foulimpact,
            ed.penaltydurationseconds,
            ed.isteamevent,
            ed.possessionchange,
            ed.isowngoal,
            (ed.ownerid IS NOT NULL) AS iscustom,
            TRUE AS isenabled,
            uep.sortorder
        FROM public.usereventpresets uep
        INNER JOIN public.eventdefinitions ed ON uep.eventdefinitionid = ed.id
        WHERE uep.userid = p_user_id 
          AND ed.sportid = v_sport_id
          AND ed.issoftdeleted = FALSE
          AND (ed.ownerid IS NULL OR ed.ownerid = p_user_id)
        ORDER BY uep.sortorder ASC, ed.name ASC;
    ELSE
        RETURN QUERY
        SELECT 
            ed.id,
            ed.sportid,
            ed.name,
            ed.shortname,
            ed.ispositive,
            ed.isshot,
            ed.score,
            ed.foulimpact,
            ed.penaltydurationseconds,
            ed.isteamevent,
            ed.possessionchange,
            ed.isowngoal,
            FALSE AS iscustom,
            TRUE AS isenabled,
            COALESCE(ed.defaultposition, 0) AS sortorder
        FROM public.eventdefinitions ed
        WHERE ed.sportid = v_sport_id
          AND ed.ownerid IS NULL
          AND ed.issoftdeleted = FALSE
        ORDER BY 
            ed.ispositive DESC, 
            ed.defaultposition ASC NULLS LAST, 
            ed.name ASC;
    END IF;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves the sort order for a specific user event preset.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_user_event_preset_sort_order(
    p_user_id VARCHAR(64),
    p_event_definition_id UUID
)
RETURNS INT AS $$
DECLARE
    v_sort_order INT;
BEGIN
    SELECT sortorder INTO v_sort_order
    FROM public.usereventpresets
    WHERE userid = p_user_id AND eventdefinitionid = p_event_definition_id;

    RETURN COALESCE(v_sort_order, 0);
END;
$$ LANGUAGE plpgsql;

-- =============================================================
-- GAME EVENTS STORED FUNCTIONS
-- =============================================================
/**********************************************************************************
 * Ingests a JSONB array of game events of a single match and performs set-based upsert operations.
 * Maps shotlocationx and shotlocationy properties alongside field coordinates.
 * Persists the normalized time lock (isnormalizedtimelocked, FALSE when omitted) and the review video
 * offset (videotimesec) exactly as provided, both on insert and on update.
 * Every event must reference a lineup of p_match_id, and an existing event can only be
 * updated while its current lineup belongs to p_match_id (no cross-match ID hijacking).
 * When p_team_id is provided (team-scoped routes), both the incoming lineups and the current
 * lineup of an existing event must additionally belong to that team (no cross-team ID hijacking).
 * A lineup's team is resolved through its roster entry (matchlineups.playerrosterid -> playerrosters.teamid).
 * Any rejected row aborts the whole statement with ERRCODE P0001.
 * The signature gained p_match_id and p_team_id, so the previous overloads are dropped first.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.upsert_game_event(JSONB);
DROP FUNCTION IF EXISTS public.upsert_game_event(UUID, JSONB);
CREATE OR REPLACE FUNCTION public.upsert_game_event(
    p_match_id UUID,
    p_events JSONB,
    p_team_id UUID DEFAULT NULL
)
RETURNS SETOF public.gameevents AS $$
DECLARE
    v_events_count INT := COALESCE(jsonb_array_length(p_events), 0);
    v_affected_count INT := 0;
BEGIN
    -- 0. Nothing to persist for an empty payload
    IF v_events_count = 0 THEN
        RETURN;
    END IF;

    -- 1. Validate that the payload does not contain duplicate game event IDs
    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(p_events) AS x(id UUID)
        GROUP BY x.id
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Batch payload contains duplicate game event identifiers.' USING ERRCODE = 'P0001';
    END IF;

    -- 2. Validate that every event references a lineup entry of the target match (and of the target team, if scoped)
    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(p_events) AS x(matchlineupid UUID)
        LEFT JOIN (public.matchlineups ml
                   JOIN public.playerrosters pr ON pr.id = ml.playerrosterid)
               ON ml.id = x.matchlineupid
              AND ml.matchid = p_match_id
              AND (p_team_id IS NULL OR pr.teamid = p_team_id)
        WHERE ml.id IS NULL
    ) THEN
        RAISE EXCEPTION 'Game events reference lineups outside match % (team scope %).', p_match_id, p_team_id USING ERRCODE = 'P0001';
    END IF;

    -- 3. Execute set-based upsert operation (existing events must already belong to the target match and team scope)
    RETURN QUERY
    INSERT INTO public.gameevents (
        id, 
        matchlineupid, 
        eventdefinitionid, 
        periodnumber, 
        eventtimestamp, 
        normalizedmatchtime, 
        isleadtogoal, 
        locationx,
        locationy,
        shotlocationx,
        shotlocationy,
        createdat,
        isnormalizedtimelocked,
        videotimesec
    )
    SELECT 
        x.id, 
        x.matchlineupid, 
        x.eventdefinitionid, 
        x.periodnumber, 
        x.eventtimestamp, 
        x.normalizedmatchtime, 
        x.isleadtogoal, 
        x.locationx,
        x.locationy,
        CASE WHEN ed.isshot THEN x.shotlocationx ELSE NULL END,
        CASE WHEN ed.isshot THEN x.shotlocationy ELSE NULL END,
        COALESCE(x.createdat, CURRENT_TIMESTAMP),
        COALESCE(x.isnormalizedtimelocked, FALSE),
        x.videotimesec
    FROM jsonb_to_recordset(p_events) AS x(
        id UUID,
        matchlineupid UUID,
        eventdefinitionid UUID,
        periodnumber INT,
        eventtimestamp TIMESTAMPTZ,
        normalizedmatchtime INTERVAL,
        isleadtogoal BOOLEAN,
        locationx NUMERIC(5,2),
        locationy NUMERIC(5,2),
        shotlocationx NUMERIC(5,2),
        shotlocationy NUMERIC(5,2),
        createdat TIMESTAMPTZ,
        isnormalizedtimelocked BOOLEAN,
        videotimesec DOUBLE PRECISION
    )
    LEFT JOIN public.eventdefinitions ed ON x.eventdefinitionid = ed.id
    ON CONFLICT (id) DO UPDATE SET
        matchlineupid = EXCLUDED.matchlineupid,
        eventdefinitionid = EXCLUDED.eventdefinitionid,
        periodnumber = EXCLUDED.periodnumber,
        eventtimestamp = EXCLUDED.eventtimestamp,
        normalizedmatchtime = EXCLUDED.normalizedmatchtime,
        isleadtogoal = EXCLUDED.isleadtogoal,
        locationx = EXCLUDED.locationx,
        locationy = EXCLUDED.locationy,
        shotlocationx = EXCLUDED.shotlocationx,
        shotlocationy = EXCLUDED.shotlocationy,
        isnormalizedtimelocked = EXCLUDED.isnormalizedtimelocked,
        videotimesec = EXCLUDED.videotimesec
    WHERE EXISTS (
        SELECT 1
        FROM public.matchlineups ml
        JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
        WHERE ml.id = public.gameevents.matchlineupid
          AND ml.matchid = p_match_id
          AND (p_team_id IS NULL OR pr.teamid = p_team_id)
    )
    RETURNING *;

    -- 4. Reject cross-match / cross-team ID hijacking (skipped conflict rows) atomically
    GET DIAGNOSTICS v_affected_count = ROW_COUNT;
    IF v_affected_count <> v_events_count THEN
        RAISE EXCEPTION 'Game event upsert count mismatch for match %: expected %, affected %.', p_match_id, v_events_count, v_affected_count
            USING ERRCODE = 'P0001';
    END IF;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves a single game event record by its primary key.
 * Strictly returns columns defined in the public.gameevents table including coordinates.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_game_event_by_id(UUID);
CREATE OR REPLACE FUNCTION public.get_game_event_by_id(p_id UUID)
RETURNS TABLE (
    id UUID,
    matchlineupid UUID,
    eventdefinitionid UUID,
    periodnumber INT,
    eventtimestamp TIMESTAMPTZ,
    normalizedmatchtime INTERVAL,
    isleadtogoal BOOLEAN,
    locationx NUMERIC(5,2),
    locationy NUMERIC(5,2),
    shotlocationx NUMERIC(5,2),
    shotlocationy NUMERIC(5,2),
    createdat TIMESTAMPTZ,
    isnormalizedtimelocked BOOLEAN,
    videotimesec DOUBLE PRECISION
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ge.id, 
        ge.matchlineupid, 
        ge.eventdefinitionid, 
        ge.periodnumber, 
        ge.eventtimestamp, 
        ge.normalizedmatchtime, 
        ge.isleadtogoal, 
        ge.locationx,
        ge.locationy,
        ge.shotlocationx,
        ge.shotlocationy,
        ge.createdat,
        ge.isnormalizedtimelocked,
        ge.videotimesec
    FROM public.gameevents ge
    WHERE ge.id = p_id;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves a single game event enriched with metadata and spatial coordinates.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_game_event_by_id_with_details(UUID);
CREATE OR REPLACE FUNCTION public.get_game_event_by_id_with_details(p_id UUID)
RETURNS TABLE (
    id UUID,
    matchlineupid UUID,
    eventdefinitionid UUID,
    eventname VARCHAR,
    ispositive BOOLEAN,
    score INT,
    foulimpact INT,
    penaltydurationseconds INT,
    periodnumber INT,
    eventtimestamp TIMESTAMPTZ,
    normalizedmatchtime INTERVAL,
    isleadtogoal BOOLEAN,
    locationx NUMERIC(5,2),
    locationy NUMERIC(5,2),
    shotlocationx NUMERIC(5,2),
    shotlocationy NUMERIC(5,2),
    playername TEXT,
    playernumber INT,
    teamid UUID,
    teamname VARCHAR,
    isnormalizedtimelocked BOOLEAN,
    videotimesec DOUBLE PRECISION
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ge.id, ge.matchlineupid, ge.eventdefinitionid, ed.name AS eventname, ed.ispositive, ed.score,
        ed.foulimpact, ed.penaltydurationseconds,
        ge.periodnumber, ge.eventtimestamp, ge.normalizedmatchtime, ge.isleadtogoal,
        ge.locationx, ge.locationy, ge.shotlocationx, ge.shotlocationy,
        (p.firstname || ' ' || p.lastname) AS playername, ml.number AS playernumber,
        pr.teamid, t.name AS teamname,
        ge.isnormalizedtimelocked, ge.videotimesec
    FROM public.gameevents ge
    JOIN public.eventdefinitions ed ON ge.eventdefinitionid = ed.id
    LEFT JOIN public.matchlineups ml ON ge.matchlineupid = ml.id
    LEFT JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    LEFT JOIN public.players p ON pr.playerid = p.id
    LEFT JOIN public.teams t ON pr.teamid = t.id
    WHERE ge.id = p_id;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves all events for a specific match including spatial coordinates.
 * Mapped to TTA.BusinessLogic.Features.GameEvents.DTOs.GameEventResponse.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_events(UUID);
CREATE OR REPLACE FUNCTION public.get_match_events(
    p_match_id UUID
)
RETURNS TABLE (
    id UUID,
    matchlineupid UUID,
    eventdefinitionid UUID,
    eventname VARCHAR,
    ispositive BOOLEAN,
    score INT,
    foulimpact INT,
    penaltydurationseconds INT,
    periodnumber INT,
    eventtimestamp TIMESTAMPTZ,
    normalizedmatchtime INTERVAL,
    isleadtogoal BOOLEAN,
    locationx NUMERIC(5,2),
    locationy NUMERIC(5,2),
    shotlocationx NUMERIC(5,2),
    shotlocationy NUMERIC(5,2),
    playername TEXT,
    playernumber INT,
    teamid UUID,
    teamname VARCHAR,
    isnormalizedtimelocked BOOLEAN,
    videotimesec DOUBLE PRECISION
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ge.id, 
        ge.matchlineupid, 
        ge.eventdefinitionid, 
        ed.name AS eventname, 
        ed.ispositive,
        ed.score,
        ed.foulimpact,
        ed.penaltydurationseconds,
        ge.periodnumber, 
        ge.eventtimestamp, 
        ge.normalizedmatchtime,
        ge.isleadtogoal,
        ge.locationx,
        ge.locationy,
        ge.shotlocationx,
        ge.shotlocationy,
        (p.firstname || ' ' || p.lastname)::TEXT AS playername,
        ml.number AS playernumber,
        pr.teamid,
        t.name AS teamname,
        ge.isnormalizedtimelocked,
        ge.videotimesec
    FROM public.gameevents ge
    INNER JOIN public.eventdefinitions ed ON ge.eventdefinitionid = ed.id
    INNER JOIN public.matchlineups ml ON ge.matchlineupid = ml.id
    LEFT JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    LEFT JOIN public.players p ON pr.playerid = p.id
    LEFT JOIN public.teams t ON pr.teamid = t.id
    WHERE ml.matchid = p_match_id
    ORDER BY ge.periodnumber ASC, ge.eventtimestamp ASC;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Removes a game event from the database.
 * Returns TRUE if the record was successfully deleted, FALSE otherwise.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.delete_game_event(
    p_id UUID
)
RETURNS BOOLEAN AS $$
BEGIN
    DELETE FROM public.gameevents
    WHERE id = p_id;

    -- Returns TRUE if a row was actually deleted, otherwise FALSE
    RETURN FOUND;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Returns the active (match clock running) segments of every period recorded from
 * the perspective of a single team (p_match_id, p_team_id).
 * A segment is a chronologically adjacent anchor pair (a_i, a_i+1) of the same period where:
 *   - a_i.type   IN (0 = PeriodStart, 3 = StoppageEnd),
 *   - a_i+1.type IN (1 = PeriodEnd, 2 = StoppageStart),
 *   - a_i+1.timestamp > a_i.timestamp.
 * Stoppage intervals (StoppageStart..StoppageEnd) and malformed or unpaired anchors
 * never form a segment. Anchors sharing a timestamp are ordered closing types first
 * (PeriodEnd / StoppageStart before PeriodStart / StoppageEnd) so that the result is
 * deterministic. This contract mirrors TimeNormalizationService (TTA.BusinessLogic).
 * Declared as a STABLE SQL function so the planner can inline it into callers.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_team_period_active_segments(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    periodnumber INT,
    segmentstart TIMESTAMPTZ,
    segmentend TIMESTAMPTZ
) AS $$
    SELECT
        ordered.periodnumber,
        ordered.anchortimestamp,
        ordered.nexttimestamp
    FROM (
        SELECT
            ta.periodnumber,
            ta.type AS anchortype,
            ta.timestamp AS anchortimestamp,
            LEAD(ta.type) OVER anchor_window AS nexttype,
            LEAD(ta.timestamp) OVER anchor_window AS nexttimestamp
        FROM public.timeanchors ta
        WHERE ta.matchid = p_match_id
          AND ta.teamid = p_team_id
        WINDOW anchor_window AS (
            PARTITION BY ta.periodnumber
            ORDER BY ta.timestamp ASC, CASE WHEN ta.type IN (1, 2) THEN 0 ELSE 1 END ASC
        )
    ) ordered
    WHERE ordered.anchortype IN (0, 3)
      AND ordered.nexttype IN (1, 2)
      AND ordered.nexttimestamp > ordered.anchortimestamp;
$$ LANGUAGE sql STABLE;

/**********************************************************************************
 * Recomputes the normalized (clean, period-scoped) time of the target team's unlocked game
 * events by monotonic piecewise-linear interpolation between the period boundaries and the
 * protocol-locked events of the same team (isnormalizedtimelocked = TRUE).
 *
 * For a period with A > 0 active seconds (public.get_team_period_active_segments) and a
 * nominal duration of N seconds, every event is placed at a in [0, A], the active seconds
 * elapsed before it. The clean time is interpolated between adjacent knots (a, c):
 *   - (0, 0) and (A, N) are the period boundaries;
 *   - every locked event with 0 < a < A adds a knot whose clean time is clamped to [0, N];
 *   - locked events sharing the same a (e.g., recorded during one stoppage) are averaged into
 *     one knot, so an interval never has zero length;
 *   - a running maximum over the knots keeps them non-decreasing, so a typo in the protocol
 *     can never move the clean time backwards.
 * A period without locked events therefore keeps the plain linear scale a * N / A.
 *
 * Locked events are never updated. A period that contains only locked events does not need
 * anchors, and a team without unlocked events is a no-op. Raises P0001 when a period containing
 * unlocked target team events has no target team anchors or no valid active segment. Other
 * teams' events, anchors and locks are never read. The segments are materialized once into the
 * transaction-scoped temp table temp_normalization_segments (ON COMMIT DROP) so that
 * the validation and the update use the same snapshot.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.normalize_match_events_time(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS VOID AS $$
DECLARE
    v_nominal_minutes INT;
    v_nominal_seconds DOUBLE PRECISION;
    v_missing_period INT;
    v_inactive_period INT;
BEGIN
    -- 1. Retrieve the nominal period duration from sport configuration
    SELECT sc.perioddurationminutes INTO v_nominal_minutes
    FROM public.matches m
    JOIN public.tournaments t ON m.tournamentid = t.id
    JOIN public.sportconfigurations sc ON t.configurationid = sc.id
    WHERE m.id = p_match_id;

    IF v_nominal_minutes IS NULL OR v_nominal_minutes <= 0 THEN
        RAISE EXCEPTION 'Invalid sport configuration or nominal period duration for match %', p_match_id;
    END IF;

    v_nominal_seconds := v_nominal_minutes * 60.0;

    -- 2. Check that every period containing unlocked target team events has anchors for the target team
    SELECT ge.periodnumber INTO v_missing_period
    FROM public.gameevents ge
    INNER JOIN public.matchlineups ml ON ge.matchlineupid = ml.id
    INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    WHERE ml.matchid = p_match_id
      AND pr.teamid = p_team_id
      AND ge.isnormalizedtimelocked = FALSE
      AND NOT EXISTS (
          SELECT 1
          FROM public.timeanchors ta
          WHERE ta.matchid = p_match_id
            AND ta.teamid = p_team_id
            AND ta.periodnumber = ge.periodnumber
      )
    ORDER BY ge.periodnumber ASC
    LIMIT 1;

    IF v_missing_period IS NOT NULL THEN
        RAISE EXCEPTION 'No time anchors found for match %, team %, period %, but target team events exist',
            p_match_id, p_team_id, v_missing_period
            USING ERRCODE = 'P0001';
    END IF;

    -- 3. Materialize the target team's active segments once so that validation and update
    --    read the same snapshot (a concurrent anchor change cannot slip in between them).
    --    DROP keeps the function safe when it is invoked twice within the same transaction.
    DROP TABLE IF EXISTS temp_normalization_segments;
    CREATE TEMP TABLE temp_normalization_segments ON COMMIT DROP AS
    SELECT * FROM public.get_team_period_active_segments(p_match_id, p_team_id);

    -- 4. Ensure every period containing unlocked target team events has at least one valid active segment
    SELECT ge.periodnumber INTO v_inactive_period
    FROM public.gameevents ge
    INNER JOIN public.matchlineups ml ON ge.matchlineupid = ml.id
    INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    WHERE ml.matchid = p_match_id
      AND pr.teamid = p_team_id
      AND ge.isnormalizedtimelocked = FALSE
      AND NOT EXISTS (
          SELECT 1
          FROM temp_normalization_segments seg
          WHERE seg.periodnumber = ge.periodnumber
      )
    ORDER BY ge.periodnumber ASC
    LIMIT 1;

    IF v_inactive_period IS NOT NULL THEN
        RAISE EXCEPTION 'Cannot normalize match %, period % without active play time while target team events exist',
            p_match_id, v_inactive_period
            USING ERRCODE = 'P0001';
    END IF;

    -- 5. Set-based update: interpolate the clean time of every unlocked event between the surrounding knots.
    --    Active seconds are summed as NUMERIC and only then cast, so events of one stoppage share the exact same value.
    WITH period_totals AS (
        SELECT
            seg.periodnumber AS period_number,
            SUM(EXTRACT(EPOCH FROM (seg.segmentend - seg.segmentstart)))::DOUBLE PRECISION AS total_active_seconds
        FROM temp_normalization_segments seg
        GROUP BY seg.periodnumber
    ),
    team_events AS (
        SELECT
            ge.id AS event_id,
            ge.periodnumber AS period_number,
            ge.isnormalizedtimelocked AS is_locked,
            EXTRACT(EPOCH FROM ge.normalizedmatchtime)::DOUBLE PRECISION AS stored_clean_seconds,
            SUM(
                GREATEST(0, EXTRACT(EPOCH FROM (LEAST(ge.eventtimestamp, seg.segmentend) - seg.segmentstart)))
            )::DOUBLE PRECISION AS active_seconds
        FROM public.gameevents ge
        INNER JOIN public.matchlineups ml ON ge.matchlineupid = ml.id
        INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
        INNER JOIN temp_normalization_segments seg ON seg.periodnumber = ge.periodnumber
        WHERE ml.matchid = p_match_id
          AND pr.teamid = p_team_id
        GROUP BY ge.id
    ),
    locked_knots AS (
        SELECT
            te.period_number,
            te.active_seconds,
            AVG(LEAST(GREATEST(te.stored_clean_seconds, 0), v_nominal_seconds)) AS clean_seconds
        FROM team_events te
        INNER JOIN period_totals pt ON pt.period_number = te.period_number
        WHERE te.is_locked
          AND te.active_seconds > 0
          AND te.active_seconds < pt.total_active_seconds
        GROUP BY te.period_number, te.active_seconds
    ),
    knots AS (
        SELECT pt.period_number, 0::DOUBLE PRECISION AS active_seconds, 0::DOUBLE PRECISION AS clean_seconds
        FROM period_totals pt
        UNION ALL
        SELECT
            lk.period_number,
            lk.active_seconds,
            MAX(lk.clean_seconds) OVER (PARTITION BY lk.period_number ORDER BY lk.active_seconds ASC)
        FROM locked_knots lk
        UNION ALL
        SELECT pt.period_number, pt.total_active_seconds, v_nominal_seconds
        FROM period_totals pt
    ),
    intervals AS (
        SELECT
            k.period_number,
            k.active_seconds AS active_start,
            k.clean_seconds AS clean_start,
            LEAD(k.active_seconds) OVER knot_window AS active_end,
            LEAD(k.clean_seconds) OVER knot_window AS clean_end,
            LEAD(k.active_seconds, 2) OVER knot_window IS NULL AS is_last_interval
        FROM knots k
        WINDOW knot_window AS (PARTITION BY k.period_number ORDER BY k.active_seconds ASC)
    ),
    interpolated_events AS (
        SELECT
            te.event_id,
            -- Multiplying before dividing keeps a period without locked events equal to a * N / A
            iv.clean_start
                + (te.active_seconds - iv.active_start) * (iv.clean_end - iv.clean_start)
                / (iv.active_end - iv.active_start) AS clean_seconds
        FROM team_events te
        INNER JOIN intervals iv
                ON iv.period_number = te.period_number
               AND te.active_seconds >= iv.active_start
               AND (te.active_seconds < iv.active_end
                    OR (iv.is_last_interval AND te.active_seconds = iv.active_end))
        WHERE NOT te.is_locked
    )
    UPDATE public.gameevents target
    SET normalizedmatchtime = ie.clean_seconds * INTERVAL '1 second'
    FROM interpolated_events ie
    WHERE target.id = ie.event_id
      AND target.isnormalizedtimelocked = FALSE;
END;$$ LANGUAGE plpgsql;

-- =============================================================
-- TIME ANCHORS STORED FUNCTIONS
-- =============================================================
/**********************************************************************************
 * Ingests a JSONB array of time anchors and performs set-based upsert operations.
 * Maps JSON properties directly to public.timeanchors table columns.
 * Every anchor must reference an existing match and a team participating in it
 * (home or guest). Existing anchors cannot be reassigned to another match or team;
 * any rejected row aborts the whole statement with ERRCODE P0001.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.upsert_time_anchor(
    p_anchors JSONB
)
RETURNS SETOF public.timeanchors AS $$
DECLARE
    v_anchors_count INT := COALESCE(jsonb_array_length(p_anchors), 0);
    v_affected_count INT := 0;
BEGIN
    -- 0. Nothing to persist for an empty payload
    IF v_anchors_count = 0 THEN
        RETURN;
    END IF;

    -- 1. Validate that input JSONB array does not contain duplicate time anchor IDs
    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(p_anchors) AS x(id UUID)
        GROUP BY x.id
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Batch payload contains duplicate time anchor identifiers.' USING ERRCODE = 'P0001';
    END IF;

    -- 2. Validate that every anchor references a match and a team participating in that match
    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(p_anchors) AS x(matchid UUID, teamid UUID)
        LEFT JOIN public.matches m
               ON m.id = x.matchid
              AND (m.hometeamid = x.teamid OR m.guestteamid = x.teamid)
        WHERE x.matchid IS NULL
           OR x.teamid IS NULL
           OR m.id IS NULL
    ) THEN
        RAISE EXCEPTION 'Batch anchors must reference an existing match and a team participating in that match.' USING ERRCODE = 'P0001';
    END IF;

    -- 3. Execute set-based upsert operation (existing anchors keep their match and team scope)
    RETURN QUERY
    INSERT INTO public.timeanchors (
        id,
        matchid,
        teamid,
        periodnumber,
        type,
        timestamp,
        videotimesec
    )
    SELECT 
        x.id, 
        x.matchid, 
        x.teamid, 
        x.periodnumber, 
        x.type, 
        x.timestamp,
        x.videotimesec
    FROM jsonb_to_recordset(p_anchors) AS x(
        id UUID,
        matchid UUID,
        teamid UUID,
        periodnumber INT,
        type INT,
        timestamp TIMESTAMPTZ,
        videotimesec DOUBLE PRECISION
    )
    ON CONFLICT (id) DO UPDATE SET
        periodnumber = EXCLUDED.periodnumber,
        type = EXCLUDED.type,
        timestamp = EXCLUDED.timestamp,
        videotimesec = EXCLUDED.videotimesec
    WHERE public.timeanchors.matchid = EXCLUDED.matchid
      AND public.timeanchors.teamid = EXCLUDED.teamid
    RETURNING *;

    -- 4. Reject cross-match or cross-team ID hijacking (skipped conflict rows) atomically
    GET DIAGNOSTICS v_affected_count = ROW_COUNT;
    IF v_affected_count <> v_anchors_count THEN
        RAISE EXCEPTION 'Time anchor upsert count mismatch: expected %, affected %.', v_anchors_count, v_affected_count
            USING ERRCODE = 'P0001';
    END IF;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves a single time anchor record by its unique identifier.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_time_anchor_by_id(
    p_id UUID
)
RETURNS SETOF public.timeanchors AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.timeanchors
    WHERE id = p_id;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves time anchors associated with a specific match, optionally scoped to a
 * single team perspective (p_team_id). When p_team_id is NULL, anchors of both
 * teams are returned. Results are ordered chronologically by period and timestamp.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_anchors(UUID);
CREATE OR REPLACE FUNCTION public.get_match_anchors(
    p_match_id UUID,
    p_team_id UUID DEFAULT NULL
)
RETURNS SETOF public.timeanchors AS $$
BEGIN
    RETURN QUERY
    SELECT * FROM public.timeanchors
    WHERE matchid = p_match_id
      AND (p_team_id IS NULL OR teamid = p_team_id)
    ORDER BY periodnumber ASC, timestamp ASC;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Removes a specific time anchor record from the database.
 * Returns TRUE if the record was successfully deleted, FALSE otherwise.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.delete_time_anchor(
    p_id UUID
)
RETURNS BOOLEAN AS $$
BEGIN
    DELETE FROM public.timeanchors
    WHERE id = p_id;
    
    RETURN FOUND;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves the nominal period duration in minutes from the sport configuration
 * associated with a specific match identifier.
 * Traverses matches, tournaments, and sportconfigurations tables.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_period_duration_minutes(
    p_match_id UUID
)
RETURNS INT AS $$
DECLARE
    v_period_duration INT;
BEGIN
    SELECT sc.perioddurationminutes INTO v_period_duration
    FROM public.matches m
    JOIN public.tournaments t ON m.tournamentid = t.id
    JOIN public.sportconfigurations sc ON t.configurationid = sc.id
    WHERE m.id = p_match_id;

    RETURN COALESCE(v_period_duration, 0);
END;$$ LANGUAGE plpgsql;

-- =============================================================
-- PLAYER PRESENCE STORED FUNCTIONS & PROCEDURES
-- =============================================================
/**********************************************************************************
 * Inserts a new player presence record or updates an existing one (e.g., setting timeout).
 * An existing presence can only be updated through its own lineup entry: reusing a presence ID
 * of another lineup (and therefore of another match) is rejected with ERRCODE P0001.
 * The signature gained the review video offsets, so the previous overload is dropped first.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.record_player_presence(UUID, UUID, INT, TIMESTAMPTZ, TIMESTAMPTZ);
CREATE OR REPLACE FUNCTION public.record_player_presence(
    p_id UUID,
    p_match_lineup_id UUID,
    p_period_number INT,
    p_time_in TIMESTAMPTZ,
    p_time_out TIMESTAMPTZ DEFAULT NULL,
    p_time_in_video_sec DOUBLE PRECISION DEFAULT NULL,
    p_time_out_video_sec DOUBLE PRECISION DEFAULT NULL
)
RETURNS SETOF public.playerpresences AS $$
DECLARE
    v_affected_count INT := 0;
BEGIN
    RETURN QUERY
    INSERT INTO public.playerpresences (
        id, matchlineupid, periodnumber, timein, timeout, timeinvideosec, timeoutvideosec
    )
    VALUES (
        p_id, p_match_lineup_id, p_period_number, p_time_in, p_time_out, p_time_in_video_sec, p_time_out_video_sec
    )
    ON CONFLICT (id) DO UPDATE
    SET timeout = EXCLUDED.timeout,
        timeoutvideosec = EXCLUDED.timeoutvideosec
    WHERE public.playerpresences.matchlineupid = EXCLUDED.matchlineupid
    RETURNING *;

    -- Reject cross-lineup / cross-match presence ID hijacking (skipped conflict row)
    GET DIAGNOSTICS v_affected_count = ROW_COUNT;
    IF v_affected_count <> 1 THEN
        RAISE EXCEPTION 'Player presence % belongs to another lineup entry.', p_id USING ERRCODE = 'P0001';
    END IF;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves all player presence records for a specific match.
 * Joins with matchlineups to filter by matchid. Ordered chronologically.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.get_match_presence(
    p_match_id UUID
)
RETURNS SETOF public.playerpresences AS $$
BEGIN
    RETURN QUERY
    SELECT pp.* FROM public.playerpresences pp
    JOIN public.matchlineups ml ON pp.matchlineupid = ml.id
    WHERE ml.matchid = p_match_id
    ORDER BY pp.periodnumber ASC, pp.timein ASC;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Bulk inserts presence records with client-generated IDs, TimeIn timestamp and the optional
 * TimeIn offset on the review video (shared by all inserted presences).
 * Deduplicates the input array by lineup ID to prevent duplicate active records.
 * Handles idempotency via ON CONFLICT (id) DO NOTHING.
 * Every lineup ID must belong to p_match_id; otherwise ERRCODE P0001 is raised and nothing is inserted.
 * The signature gained p_match_id and then p_time_in_video_sec, so the previous overloads are dropped first.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.init_period_presence(INT, TIMESTAMPTZ, UUID[], UUID[]);
DROP FUNCTION IF EXISTS public.init_period_presence(UUID, INT, TIMESTAMPTZ, UUID[], UUID[]);
CREATE OR REPLACE FUNCTION public.init_period_presence(
    p_match_id UUID,
    p_period_number INT,
    p_time_in TIMESTAMPTZ,
    p_ids UUID[],
    p_lineup_ids UUID[],
    p_time_in_video_sec DOUBLE PRECISION DEFAULT NULL
)
RETURNS VOID AS $$
BEGIN
    -- 1. Validate that every lineup entry belongs to the target match (no cross-match lineup injection)
    IF EXISTS (
        SELECT 1
        FROM unnest(p_lineup_ids) AS t(lineup_id)
        LEFT JOIN public.matchlineups ml
               ON ml.id = t.lineup_id
              AND ml.matchid = p_match_id
        WHERE ml.id IS NULL
    ) THEN
        RAISE EXCEPTION 'Presence initialization references lineups outside match %.', p_match_id USING ERRCODE = 'P0001';
    END IF;

    -- 2. Bulk insert the starting presences
    INSERT INTO public.playerpresences (id, matchlineupid, periodnumber, timein, timeinvideosec)
    SELECT item.id, item.lineup_id, p_period_number, p_time_in, p_time_in_video_sec
    FROM (
        SELECT DISTINCT ON (lineup_id) id, lineup_id
        FROM unnest(p_ids, p_lineup_ids) AS t(id, lineup_id)
    ) AS item
    ON CONFLICT (id) DO NOTHING;
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Automatically updates the timeout for all currently active players in a match period
 * when that specific period ends.
 * Validates that p_time_out is not earlier than timein, and that p_time_out_video_sec is not earlier
 * than timeinvideosec (when both are known), for any selected active presence (ERRCODE P0001).
 * The signature gained p_time_out_video_sec, so the previous overload is dropped first.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.close_active_presences(UUID, INT, TIMESTAMPTZ, UUID[]);
CREATE OR REPLACE FUNCTION public.close_active_presences(
    p_match_id UUID,
    p_period_number INT,
    p_time_out TIMESTAMPTZ,
    p_lineup_ids UUID[] DEFAULT NULL,
    p_time_out_video_sec DOUBLE PRECISION DEFAULT NULL
)
RETURNS VOID AS $$
BEGIN
    -- 1. Validation: Ensure p_time_out is not earlier than timein for active presences in scope
    IF EXISTS (
        SELECT 1 
        FROM public.playerpresences pp
        JOIN public.matchlineups ml ON pp.matchlineupid = ml.id
        WHERE ml.matchid = p_match_id
          AND pp.periodnumber = p_period_number
          AND pp.timeout IS NULL
          AND (p_lineup_ids IS NULL OR CARDINALITY(p_lineup_ids) = 0 OR pp.matchlineupid = ANY(p_lineup_ids))
          AND pp.timein > p_time_out
    ) THEN
        RAISE EXCEPTION 'TimeOut (%) cannot be earlier than TimeIn for active player presences in period %.', 
            p_time_out, p_period_number 
        USING ERRCODE = 'P0001';
    END IF;

    -- 2. Validation: Ensure p_time_out_video_sec is not earlier than timeinvideosec (a NULL on either side never matches)
    IF EXISTS (
        SELECT 1
        FROM public.playerpresences pp
        JOIN public.matchlineups ml ON pp.matchlineupid = ml.id
        WHERE ml.matchid = p_match_id
          AND pp.periodnumber = p_period_number
          AND pp.timeout IS NULL
          AND (p_lineup_ids IS NULL OR CARDINALITY(p_lineup_ids) = 0 OR pp.matchlineupid = ANY(p_lineup_ids))
          AND pp.timeinvideosec > p_time_out_video_sec
    ) THEN
        RAISE EXCEPTION 'TimeOut video offset (% s) cannot be earlier than TimeIn video offset for active player presences in period %.',
            p_time_out_video_sec, p_period_number
        USING ERRCODE = 'P0001';
    END IF;

    -- 3. Execution: Bulk update active presences
    UPDATE public.playerpresences pp
    SET timeout = p_time_out,
        timeoutvideosec = p_time_out_video_sec
    FROM public.matchlineups ml
    WHERE pp.matchlineupid = ml.id
      AND ml.matchid = p_match_id
      AND pp.periodnumber = p_period_number
      AND pp.timeout IS NULL
      AND (p_lineup_ids IS NULL OR CARDINALITY(p_lineup_ids) = 0 OR pp.matchlineupid = ANY(p_lineup_ids));
END;$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Calculates the real ("dirty") active seconds spent on the field by each player
 * of a specific team in a selected match, grouped by period.
 * - Periods with active segments (public.get_team_period_active_segments): the sum of
 *   overlaps between [timein, effective timeout] and the period's active segments, so
 *   StoppageStart..StoppageEnd intervals are excluded.
 * - Periods without any active segment yet (open / unanchored): falls back to the raw
 *   elapsed time (effective timeout - timein).
 * The effective timeout of an open presence (timeout IS NULL) is the period's
 * PeriodEnd anchor of the target team when it exists, otherwise CURRENT_TIMESTAMP.
 * Returns the exact seconds as DOUBLE PRECISION for clean .NET TimeSpan mapping.
 * Declared STABLE (read-only) so that, when called from another query, it reads the
 * same MVCC snapshot as the calling query.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.calculate_players_dirty_time_by_period(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    matchlineupid UUID,
    periodnumber INT,
    dirtyseconds DOUBLE PRECISION
) AS $$
BEGIN
    RETURN QUERY
    WITH team_presences AS (
        SELECT
            ml.id AS lineup_id,
            pp.periodnumber AS period_number,
            pp.timein,
            COALESCE(pp.timeout, period_end.end_timestamp, CURRENT_TIMESTAMP) AS effective_timeout
        FROM public.playerpresences pp
        INNER JOIN public.matchlineups ml ON pp.matchlineupid = ml.id
        INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
        LEFT JOIN LATERAL (
            SELECT MAX(ta.timestamp) AS end_timestamp
            FROM public.timeanchors ta
            WHERE ta.matchid = p_match_id
              AND ta.teamid = p_team_id
              AND ta.periodnumber = pp.periodnumber
              AND ta.type = 1 -- PeriodEnd
        ) period_end ON TRUE
        WHERE ml.matchid = p_match_id
          AND pr.teamid = p_team_id
    )
    SELECT
        tp.lineup_id AS matchlineupid,
        tp.period_number AS periodnumber,
        COALESCE(SUM(
            CASE
                -- Fallback for periods without active segments: raw elapsed time
                WHEN seg.periodnumber IS NULL THEN
                    GREATEST(0, EXTRACT(EPOCH FROM (tp.effective_timeout - tp.timein)))
                -- Overlap between the presence interval and the active segment
                ELSE
                    GREATEST(0, EXTRACT(EPOCH FROM (
                        LEAST(tp.effective_timeout, seg.segmentend) - GREATEST(tp.timein, seg.segmentstart)
                    )))
            END
        ), 0)::DOUBLE PRECISION AS dirtyseconds
    FROM team_presences tp
    LEFT JOIN public.get_team_period_active_segments(p_match_id, p_team_id) seg
           ON seg.periodnumber = tp.period_number
    GROUP BY tp.lineup_id, tp.period_number;
END;
$$ LANGUAGE plpgsql STABLE;

-- =============================================================
-- TTA MATCH & PLAYER REPORTS STORED FUNCTIONS
-- =============================================================
/**********************************************************************************
 * Function: public.get_match_team_summary_report
 * Description: Generates a generalized summary report for all players of a specific
 *              team in a match (Type 1 report) with calculated play percentage.
 *              playpercentage is computed on the normalized clean-time basis of the
 *              target team's played periods (periods with active segments):
 *                clean_p   = active_seconds_p * (nominal_seconds / period_active_seconds_p)
 *                playpct   = SUM(clean_p) / (played_periods * nominal_seconds) * 100
 *              where active_seconds_p comes from public.calculate_players_dirty_time_by_period
 *              (stoppages excluded, open presences capped at PeriodEnd) and nominal_seconds
 *              from public.get_match_period_duration_minutes. Returns 0 when the
 *              denominator is not positive (no played period or no configuration).
 *              Team events (eventdefinitions.isteamevent = TRUE, e.g., timeouts) of any sport
 *              are excluded from scores and all action counters; every roster player row
 *              and its playpercentage are preserved.
 *              Declared STABLE (read-only) so that period_active and the nested
 *              calculate_players_dirty_time_by_period call read one MVCC snapshot.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_team_summary_report(UUID, UUID);
CREATE OR REPLACE FUNCTION public.get_match_team_summary_report(
    p_match_id UUID,
    p_team_id UUID
)
RETURNS TABLE (
    matchlineupid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    number INT,
    scores BIGINT,
    positivegoalleadingactions INT,
    negativegoalleadingactions INT,
    totalpositiveactions INT,
    totalnegativeactions INT,
    playpercentage DOUBLE PRECISION
) AS $$
DECLARE
    v_nominal_period_seconds DOUBLE PRECISION;
BEGIN
    -- 1. Resolve the nominal period duration (0 when the sport configuration is unavailable)
    v_nominal_period_seconds := public.get_match_period_duration_minutes(p_match_id) * 60.0;

    -- 2. Return aggregated query results
    RETURN QUERY
    WITH period_active AS (
        -- Total active (stoppage-excluded) real seconds of each played period of the target team
        SELECT
            seg.periodnumber AS period_number,
            SUM(EXTRACT(EPOCH FROM (seg.segmentend - seg.segmentstart)))::DOUBLE PRECISION AS active_seconds
        FROM public.get_team_period_active_segments(p_match_id, p_team_id) seg
        GROUP BY seg.periodnumber
    ),
    nominal_total AS (
        -- Nominal duration of all played periods (denominator of the play percentage)
        SELECT COUNT(*) * v_nominal_period_seconds AS total_seconds
        FROM period_active
    ),
    player_clean AS (
        -- Normalized clean seconds of each player across the played periods
        SELECT
            dt.matchlineupid AS lineup_id,
            SUM(dt.dirtyseconds * v_nominal_period_seconds / pa.active_seconds) AS clean_seconds
        FROM public.calculate_players_dirty_time_by_period(p_match_id, p_team_id) dt
        INNER JOIN period_active pa ON pa.period_number = dt.periodnumber
        GROUP BY dt.matchlineupid
    )
    SELECT
        ml.id AS matchlineupid,
        p.firstname,
        p.lastname,
        ml.number,
        -- Total score accumulated from positive events (ed.ispositive = TRUE)
        COALESCE(SUM(CASE WHEN ed.ispositive = TRUE THEN ed.score ELSE 0 END), 0)::BIGINT AS scores,
        -- Positive goal-leading actions
        COALESCE(SUM(CASE WHEN ge.isleadtogoal = TRUE AND ed.ispositive = TRUE THEN 1 ELSE 0 END), 0)::INT AS positivegoalleadingactions,
        -- Negative goal-leading actions
        COALESCE(SUM(CASE WHEN ge.isleadtogoal = TRUE AND ed.ispositive = FALSE THEN 1 ELSE 0 END), 0)::INT AS negativegoalleadingactions,
        -- Total positive actions
        COALESCE(SUM(CASE WHEN ed.ispositive = TRUE THEN 1 ELSE 0 END), 0)::INT AS totalpositiveactions,
        -- Total negative actions
        COALESCE(SUM(CASE WHEN ed.ispositive = FALSE THEN 1 ELSE 0 END), 0)::INT AS totalnegativeactions,
        -- Play percentage on the normalized clean-time basis: 0 when the nominal denominator is not positive
        CASE
            WHEN nt.total_seconds > 0 THEN
                ROUND(
                    ((COALESCE(pc.clean_seconds, 0) / nt.total_seconds) * 100.0)::NUMERIC,
                    2
                )::DOUBLE PRECISION
            ELSE 0
        END AS playpercentage
    FROM public.matchlineups ml
    INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    INNER JOIN public.players p ON pr.playerid = p.id
    CROSS JOIN nominal_total nt
    -- Team events never match the inner join, so the player row is kept with NULL event columns
    LEFT JOIN (
        public.gameevents ge
        INNER JOIN public.eventdefinitions ed ON ge.eventdefinitionid = ed.id AND ed.isteamevent = FALSE
    ) ON ml.id = ge.matchlineupid
    LEFT JOIN player_clean pc ON ml.id = pc.lineup_id
    WHERE ml.matchid = p_match_id AND pr.teamid = p_team_id
    GROUP BY ml.id, p.firstname, p.lastname, ml.number, pc.clean_seconds, nt.total_seconds
    ORDER BY ml.number ASC;
END;
$$ LANGUAGE plpgsql STABLE;

/**********************************************************************************
 * Function: public.get_match_player_detailed_report
 * Description: Retrieves detailed event chronologies for a specific player lineup 
 *              entry across match periods with spatial event coordinates.
 *              Team events (eventdefinitions.isteamevent = TRUE, e.g., timeouts) of any sport
 *              are excluded from the personal action card. A player without personal events
 *              (including one with team events only) still yields one row with eventid = NULL
 *              (isnormalizedtimelocked and videotimesec are NULL in that row as well).
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_match_player_detailed_report(UUID, UUID);
CREATE OR REPLACE FUNCTION public.get_match_player_detailed_report(
    p_match_id UUID,
    p_match_lineup_id UUID
)
RETURNS TABLE (
    matchlineupid UUID,
    firstname VARCHAR,
    lastname VARCHAR,
    number INT,
    eventid UUID,
    eventname VARCHAR,
    ispositive BOOLEAN,
    periodnumber INT,
    eventtimestamp TIMESTAMPTZ,
    normalizedmatchtime INTERVAL,
    isleadtogoal BOOLEAN,
    locationx NUMERIC(5,2),
    locationy NUMERIC(5,2),
    shotlocationx NUMERIC(5,2),
    shotlocationy NUMERIC(5,2),
    isnormalizedtimelocked BOOLEAN,
    videotimesec DOUBLE PRECISION
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        ml.id AS matchlineupid,
        p.firstname,
        p.lastname,
        ml.number,
        ge.id AS eventid,
        ed.name AS eventname,
        ed.ispositive,
        ge.periodnumber,
        ge.eventtimestamp,
        ge.normalizedmatchtime,
        ge.isleadtogoal,
        ge.locationx,
        ge.locationy,
        ge.shotlocationx,
        ge.shotlocationy,
        ge.isnormalizedtimelocked,
        ge.videotimesec
    FROM public.matchlineups ml
    INNER JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
    INNER JOIN public.players p ON pr.playerid = p.id
    -- Team events never match the inner join, so the player row is kept with NULL event columns
    LEFT JOIN (
        public.gameevents ge
        INNER JOIN public.eventdefinitions ed ON ge.eventdefinitionid = ed.id AND ed.isteamevent = FALSE
    ) ON ml.id = ge.matchlineupid
    WHERE ml.id = p_match_lineup_id AND ml.matchid = p_match_id
    ORDER BY ge.eventtimestamp ASC;
END;
$$ LANGUAGE plpgsql;

-- =============================================================
-- USER TRACKED MATCHES STORED FUNCTIONS
-- =============================================================

/**********************************************************************************
 * Links a user to a specific match and team context for tracking.
 * Validates that the specified team actually participates in the match.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.catch_user_match(
    p_user_id VARCHAR(64),
    p_match_id UUID,
    p_team_id UUID
)
RETURNS BOOLEAN AS $$
DECLARE
    v_affected_rows INT;
BEGIN
    -- Validate team participation in the match
    IF NOT EXISTS (
        SELECT 1 FROM public.matches 
        WHERE id = p_match_id AND (hometeamid = p_team_id OR guestteamid = p_team_id)
    ) THEN
        RAISE EXCEPTION 'Team % does not participate in match %.', p_team_id, p_match_id 
        USING ERRCODE = 'P0001';
    END IF;

    INSERT INTO public.usertrackedmatches (userid, matchid, teamid)
    VALUES (p_user_id, p_match_id, p_team_id)
    ON CONFLICT (userid, matchid, teamid) DO NOTHING;

    GET DIAGNOSTICS v_affected_rows = ROW_COUNT;
    RETURN v_affected_rows > 0;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Removes tracking link between a user and a specific match/team context.
 * Automatically deletes the match entity if no tracking references remain AND 
 * the match is a JIT Quick Match (identified by isjit = TRUE flag).
 * Returns TRUE if a tracking record was deleted, FALSE otherwise.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.uncatch_user_match(
    p_user_id VARCHAR(64),
    p_match_id UUID,
    p_team_id UUID
)
RETURNS BOOLEAN AS $$
DECLARE
    v_deleted BOOLEAN := FALSE;
BEGIN
    -- 1. Remove the tracking record for the specified user and match/team context
    DELETE FROM public.usertrackedmatches
    WHERE userid = p_user_id AND matchid = p_match_id AND teamid = p_team_id;

    v_deleted := FOUND;

    -- 2. If the tracking record existed and was deleted,
    -- check if any other user is still tracking this match
    IF v_deleted THEN
        IF NOT EXISTS (
            SELECT 1 FROM public.usertrackedmatches
            WHERE matchid = p_match_id
        ) THEN
            -- 3. Delete the match entity ONLY if it is a JIT Quick Match (isjit = TRUE)
            DELETE FROM public.matches m
            WHERE m.id = p_match_id
              AND EXISTS (
                  SELECT 1 FROM public.tournaments t
                  WHERE t.id = m.tournamentid AND t.isjit = TRUE
              );
        END IF;
    END IF;

    RETURN v_deleted;
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Checks whether a user tracks a specific match and team context.
 **********************************************************************************/
CREATE OR REPLACE FUNCTION public.is_match_catched_by_user(
    p_user_id VARCHAR(64),
    p_match_id UUID,
    p_team_id UUID
)
RETURNS BOOLEAN AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1 FROM public.usertrackedmatches
        WHERE userid = p_user_id AND matchid = p_match_id AND teamid = p_team_id
    );
END;
$$ LANGUAGE plpgsql;

/**********************************************************************************
 * Retrieves all matches tracked by a specific user with detailed metadata.
 **********************************************************************************/
DROP FUNCTION IF EXISTS public.get_user_catched_matches(VARCHAR);
CREATE OR REPLACE FUNCTION public.get_user_catched_matches(
    p_user_id VARCHAR(64)
)
RETURNS TABLE (
    id UUID,
    tournamentid UUID,
    tournamentname VARCHAR,
    hometeamid UUID,
    hometeamname VARCHAR,
    guestteamid UUID,
    guestteamname VARCHAR,
    scheduledat TIMESTAMPTZ,
    matchnumber VARCHAR,
    venue VARCHAR,
    temperature DOUBLE PRECISION,
    homescore INT,
    guestscore INT,
    createdat TIMESTAMPTZ,
    reviewvideourl TEXT,
    trackedteamid UUID
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        m.id, m.tournamentid, t.name as tournamentname,
        m.hometeamid, ht.name as hometeamname,
        m.guestteamid, gt.name as guestteamname,
        m.scheduledat, m.matchnumber, m.venue, m.temperature, m.homescore, m.guestscore, m.createdat,
        m.reviewvideourl, utm.teamid as trackedteamid
    FROM public.usertrackedmatches utm
    INNER JOIN public.matches m ON utm.matchid = m.id
    INNER JOIN public.tournaments t ON m.tournamentid = t.id
    INNER JOIN public.teams ht ON m.hometeamid = ht.id
    INNER JOIN public.teams gt ON m.guestteamid = gt.id
    WHERE utm.userid = p_user_id
    ORDER BY m.scheduledat DESC;
END;
$$ LANGUAGE plpgsql;