namespace TTA.DataAccess.Repository;

/// <summary>
/// Contains SQL command constants for invoking PostgreSQL storage functions.
/// </summary>
public static class SqlStatements
{
    /// <summary>
    /// SQL constants for User-related database operations.
    /// </summary>
    public static class ForUsers
    {
        /// <summary>
        /// SQL to retrieve a single user by ID.
        /// </summary>
        public const string GetUserById =
            "SELECT * FROM public.get_user_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve a User by email.
        /// </summary>
        public const string GetUsersByEmail =
            "SELECT * FROM public.get_users_by_email(@p_email)";

        /// <summary>
        /// SQL command to insert or update a user entity JIT via stored function.
        /// </summary>
        public const string UpsertUser =
            "SELECT * FROM public.upsert_user(@p_id, @p_email, @p_displayname, @p_createdat)";

        /// <summary>
        /// SQL statement to delete a user by primary key ID via stored function.
        /// </summary>
        public const string DeleteUser =
            "SELECT public.delete_user(@p_id)";
    }

    /// <summary>
    /// Commands related to user access, roles, and authorization policies.
    /// </summary>
    public static class ForAccessPolicies
    {
        /// <summary>
        /// Invokes the universal upsert function for access policies.
        /// Used for both granting new permissions and revoking existing ones (by setting ExpiresAt).
        /// </summary>
        public const string UpsertAccessPolicy =
            "SELECT * FROM auth.upsert_access_policy(@Id, @UserId, @TargetType, @TargetId, @Role, @CreatedAt, @ExpiresAt)";

        /// <summary>
        /// Calls the authorization engine to retrieve the effective user role for a specific context.
        /// </summary>
        public const string GetUserPermission =
            "SELECT auth.get_user_permission(@UserId, @TargetType, @TargetId)";

        /// <summary>
        /// SQL to retrieve an active access policy for a user within a specific team context.
        /// </summary>
        public const string GetActiveTeamPolicy =
            "SELECT * FROM auth.get_active_team_policy(@UserId, @TeamId)";

        /// <summary>
        /// SQL statement to delete an access policy by primary key ID via stored function.
        /// </summary>
        public const string DeleteAccessPolicy =
            "SELECT auth.delete_access_policy(@p_id)";
    }

    /// <summary>
    /// SQL constants for Sport-related database operations.
    /// </summary>
    public static class ForSports
    {
        /// <summary>
        /// SQL to retrieve a single sport by ID.
        /// </summary>
        public const string GetSportById =
            "SELECT * FROM public.get_sport_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve all available sports.
        /// </summary>
        public const string GetAllSports =
            "SELECT * FROM public.get_all_sports()";
    }

    /// <summary>
    /// SQL constants for SportConfiguration-related database operations.
    /// </summary>
    public static class ForSportConfigurations
    {
        /// <summary>
        /// SQL to retrieve a single sport configuration by ID.
        /// </summary>
        public const string GetSportConfigurationById =
            "SELECT * FROM public.get_sport_configuration_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve all configurations for a specific sport by sport ID.
        /// </summary>
        public const string GetSportConfigurationsBySportId =
            "SELECT * FROM public.get_sport_configurations_by_sport_id(@p_sport_id)";
    }

    /// <summary>
    /// SQL constants for Club-related database operations.
    /// </summary>
    public static class ForClubs
    {
        /// <summary>
        /// Name of the PostgreSQL function to create a club with ownership.
        /// </summary>
        public const string CreateClubWithOwnership =
           "SELECT auth.create_club_with_ownership(@Id, @CityId, @Name, @OwnerId, @OwnerEmail, @OwnerName, @CreatedAt)";

        /// <summary>
        /// Name of the PostgreSQL function to check if a specific user owns any club.
        /// </summary>
        public const string CheckUserOwnsAnyClub =
            "SELECT auth.check_user_owns_any_club(@UserId)";

        /// <summary>
        /// SQL to retrieve all clubs ordered by name using public.get_clubs.
        /// </summary>
        public const string GetClubs =
            "SELECT * FROM public.get_clubs()";

        /// <summary>
        /// SQL to retrieve a single club by its ID using public.get_club_by_id.
        /// </summary>
        public const string GetClubById =
            "SELECT * FROM public.get_club_by_id(@p_id)";
    }

    /// <summary>
    /// SQL constants for Team-related database operations.
    /// </summary>
    public static class ForTeams
    {
        /// <summary>
        /// SQL to call the upsert function and return the resulting team record.
        /// </summary>
        public const string UpsertTeam =
            "SELECT * FROM public.upsert_team(@Id, @ClubId, @SportId, @Name, @MinBirthYear, @Gender, @CreatedAt)";

        /// <summary>
        /// SQL to retrieve all teams for a specific club.
        /// </summary>
        public const string GetTeamsByClub =
            "SELECT * FROM public.get_teams_by_club(@p_club_id)";

        /// <summary>
        /// SQL to retrieve a single team by ID.
        /// </summary>
        public const string GetTeamById =
            "SELECT * FROM public.get_team_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve all teams ordered by name, optionally filtered by sport, using public.get_teams.
        /// </summary>
        public const string GetTeams =
            "SELECT * FROM public.get_teams(@p_sport_id)";

        /// <summary>
        /// SQL to retrieve the distinct teams registered in the rosters of a tournament using public.get_tournament_teams.
        /// </summary>
        public const string GetTournamentTeams =
            "SELECT * FROM public.get_tournament_teams(@p_tournament_id)";
    }

    /// <summary>
    /// Commands for managing team memberships and player/staff assignments.
    /// </summary>
    public static class ForTeamMemberships
    {
        /// <summary>
        /// SQL to call the upsert function for team membership.
        /// </summary>
        public const string UpsertMembershipWithPolicy =
            "SELECT * FROM public.upsert_team_membership_with_policy(@Id, @TeamId, @UserId, @RoleInTeam, @IsPrimary, @JoinedAt, @AppRole)";

        /// <summary>
        /// SQL to retrieve active team members with user details in JSON format.
        /// </summary>
        public const string GetMembersJson =
            "SELECT public.get_team_members_json(@p_team_id)";

        /// <summary>
        /// Invokes the universal upsert function for team memberships.
        /// Handles role updates, primary flag changes, and termination via the LeftAt parameter.
        /// </summary>
        public const string UpsertMembership =
            "SELECT * FROM public.upsert_team_membership(@Id, @UserId, @TeamId, @RoleInTeam, @JoinedAt, @IsPrimary, @LeftAt)";

        /// <summary>
        /// Calls a specialized function to retrieve all active memberships (where LeftAt is NULL) 
        /// for a user identified by email within a specific team.
        /// </summary>
        public const string GetActiveByEmail =
            "SELECT * FROM public.get_active_memberships_by_email(@TeamId, @UserEmail)";

        /// <summary>
        /// Calls a specialized function to retrieve an active membership (where LeftAt is NULL) 
        /// for a user identified by email and role within a specific team.
        /// </summary>
        public const string GetActiveByEmailAndRole =
            "SELECT * FROM public.get_active_membership_by_email_and_role(@TeamId, @UserEmail, @RoleInTeam)";
    }

    /// <summary>
    /// SQL constants for Player-related database operations.
    /// </summary>
    public static class ForPlayers
    {
        /// <summary>
        /// SQL to call the upsert function and return the resulting player record.
        /// </summary>
        public const string UpsertPlayer =
            "SELECT * FROM public.upsert_player(@Id, @HomeClubId, @FirstName, @LastName, @BirthDate, @Gender, @CreatedAt)";

        /// <summary>
        /// SQL to retrieve all players for a specific club.
        /// </summary>
        public const string GetPlayersByClub =
            "SELECT * FROM public.get_players_by_club(@p_club_id)";

        /// <summary>
        /// SQL to retrieve a single player by ID.
        /// </summary>
        public const string GetPlayerById =
            "SELECT * FROM public.get_player_by_id(@p_id)";

        /// <summary>
        /// SQL to delete a player.
        /// </summary>
        public const string DeletePlayer =
            "DELETE FROM public.players WHERE id = @p_id";
    }

    /// <summary>
    /// SQL constants for Tournament-related database operations.
    /// </summary>
    public static class ForTournaments
    {
        /// <summary>
        /// SQL to call the upsert function for tournaments and return the resulting record.
        /// Matches parameters of public.upsert_tournament.
        /// </summary>
        public const string UpsertTournament =
        "SELECT * FROM public.upsert_tournament(@Id, @SportId, @ConfigurationId, @CityId, @OwnerId, @Name, @StartDate, @EndDate, @CreatedAt)";

        /// <summary>
        /// SQL to retrieve a single tournament record by its ID using public.get_tournament_by_id.
        /// </summary>
        public const string GetTournamentById =
            "SELECT * FROM public.get_tournament_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve tournaments, optionally filtered by sport and including JIT Quick Match tournaments, using public.get_tournaments.
        /// </summary>
        public const string GetTournaments =
            "SELECT * FROM public.get_tournaments(@p_sport_id, @p_include_jit)";
    }

    /// <summary>
    /// Contains SQL command constants for invoking PostgreSQL storage functions related to Rosters.
    /// </summary>
    public static class ForRosters
    {
        /// <summary>
        /// SQL to call the upsert function for tournament rosters.
        /// Matches parameters of public.upsert_player_to_roster.
        /// </summary>
        public const string UpsertPlayerToRoster =
            "SELECT * FROM public.upsert_player_to_roster(@Id, @TournamentId, @TeamId, @PlayerId, @PositionId, @Number, @CreatedAt)";

        /// <summary>
        /// SQL to retrieve the team roster for a specific tournament.
        /// Calls public.get_tournament_team_roster.
        /// </summary>
        public const string GetTournamentTeamRoster =
            "SELECT * FROM public.get_tournament_team_roster(@TournamentId, @TeamId)";

        /// <summary>
        /// SQL to remove a player from a specific tournament roster by tournament and player IDs.
        /// </summary>
        public const string RemovePlayerFromRoster =
            "SELECT public.remove_player_from_roster(@TournamentId, @TeamId, @PlayerId)";
    }

    /// <summary>
    /// Contains SQL command constants for invoking PostgreSQL storage functions related to Matches.
    /// </summary>
    public static class ForMatches
    {
        /// <summary>
        /// SQL to call the upsert function for matches.
        /// </summary>
        public const string UpsertMatch = @"
            SELECT * FROM public.upsert_match(
                @Id, @TournamentId, @HomeTeamId, @GuestTeamId, @ScheduledAt, @MatchNumber, @Venue, @Temperature, @HomeScore, @GuestScore, @CreatedAt, @ReviewVideoUrl
            )";

        /// <summary>
        /// SQL to retrieve a match by its unique identifier.
        /// </summary>
        public const string GetMatchById =
            "SELECT * FROM public.get_match_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve all matches for a specific tournament.
        /// </summary>
        public const string GetTournamentMatches =
            "SELECT * FROM public.get_tournament_matches(@p_tournament_id)";

        /// <summary>
        /// SQL to call the storage function that returns match details by ID.
        /// </summary>
        public const string GetMatchWithDetailsById =
            "SELECT * FROM public.get_match_with_details_by_id(@p_id)";

        /// <summary>
        /// SQL to retrieve the match analysis context (match, teams, sport and actual sport configuration) for a tracked team.
        /// Returns no rows when the match does not exist or the team does not participate in it.
        /// </summary>
        public const string GetMatchAnalysisContext =
            "SELECT * FROM public.get_match_analysis_context(@p_match_id, @p_team_id)";

        /// <summary>
        /// SQL to retrieve the tracked team lineup (with position short names) for the match analysis snapshot.
        /// </summary>
        public const string GetMatchAnalysisLineup =
            "SELECT * FROM public.get_match_analysis_lineup(@p_match_id, @p_team_id)";

        /// <summary>
        /// SQL to retrieve the match studio context (match, teams, sport and actual sport configuration) without a tracked team.
        /// Returns no rows when the match does not exist.
        /// </summary>
        public const string GetMatchStudioContext =
            "SELECT * FROM public.get_match_studio_context(@p_match_id)";

        /// <summary>
        /// SQL to retrieve active system-level event definitions (excluding custom and soft-deleted ones) for a sport.
        /// </summary>
        public const string GetSystemEventDefinitionsBySport =
            "SELECT * FROM public.get_system_event_definitions_by_sport(@p_sport_id)";

        /// <summary>
        /// SQL to retrieve the allowed pairs of active system-level event definitions of a sport with their
        /// coordinate sharing rules.
        /// </summary>
        public const string GetEventDefinitionPairsBySport =
            "SELECT * FROM public.get_event_definition_pairs_by_sport(@p_sport_id)";

        /// <summary>
        /// Executes the sport-agnostic storage function that creates a quick match on top of the seeded
        /// quick match sandbox (teams, JIT tournament and rosters) and tracks it for the user.
        /// </summary>
        public const string CreateQuickMatch =
            "SELECT * FROM public.create_quick_match(@p_match_id, @p_sport_id, @p_user_id, @p_configuration_id, @p_is_guest_team)";

        /// <summary>
        /// Executes the storage function to delete a match by its unique identifier.
        /// </summary>
        public const string DeleteMatch =
            "SELECT public.delete_match(@p_id);";

        /// <summary>
        /// SQL to retrieve the team summary report for a match.
        /// </summary>
        public const string GetTeamSummaryReport =
            "SELECT * FROM public.get_match_team_summary_report(@p_match_id, @p_team_id);";

        /// <summary>
        /// SQL to retrieve the detailed player report for a match lineup.
        /// </summary>
        public const string GetPlayerDetailedReport =
            "SELECT * FROM public.get_match_player_detailed_report(@p_match_id, @p_match_lineup_id);";

        /// <summary>
        /// SQL to catch (track) a match for a user and team.
        /// </summary>
        public const string CatchUserMatch =
            "SELECT public.catch_user_match(@p_user_id, @p_match_id, @p_team_id);";

        /// <summary>
        /// SQL to uncatch (untrack) a match for a user and team.
        /// </summary>
        public const string UncatchUserMatch =
            "SELECT public.uncatch_user_match(@p_user_id, @p_match_id, @p_team_id);";

        /// <summary>
        /// SQL to check if a match and team combination is tracked by a specific user.
        /// </summary>
        public const string IsMatchCatchedByUser =
            "SELECT public.is_match_catched_by_user(@p_user_id, @p_match_id, @p_team_id);";

        /// <summary>
        /// SQL to retrieve all matches tracked by a specific user with detailed metadata.
        /// </summary>
        public const string GetUserCatchedMatches =
            "SELECT * FROM public.get_user_catched_matches(@p_user_id);";

        /// <summary>
        /// Executes the storage function to atomically persist batch arrays of game events, time anchors, and player presences.
        /// </summary>
        public const string SyncMatchBatch = @"
            SELECT 
                synced_event_ids AS SyncedEventIds,
                synced_anchor_ids AS SyncedAnchorIds,
                synced_presence_ids AS SyncedPresenceIds
            FROM public.sync_match_batch(
                @p_match_id, 
                @p_events::jsonb, 
                @p_anchors::jsonb, 
                @p_presences::jsonb
            );";

        /// <summary>
        /// Executes the storage function that atomically replaces the timeline of the published teams of a match,
        /// updates the match metadata and optionally recalculates the clean time of those teams.
        /// </summary>
        public const string PublishMatchStudioData = @"
            SELECT
                synced_event_ids AS SyncedEventIds,
                synced_anchor_ids AS SyncedAnchorIds,
                synced_presence_ids AS SyncedPresenceIds,
                normalized_team_ids AS NormalizedTeamIds,
                home_score AS HomeScore,
                guest_score AS GuestScore,
                review_video_url AS ReviewVideoUrl
            FROM public.publish_match_studio_data(
                @p_match_id,
                @p_team_ids,
                @p_events::jsonb,
                @p_anchors::jsonb,
                @p_presences::jsonb,
                @p_home_score,
                @p_guest_score,
                @p_temperature,
                @p_review_video_url,
                @p_normalize_time
            );";
    }

    /// <summary>
    /// Contains SQL command constants for Match Lineups operations.
    /// All commands execute stored procedures defined in the database schema.
    /// </summary>
    public static class ForMatchLineups
    {
        /// <summary>
        /// Executes upsert operation for a single match lineup entry.
        /// </summary>
        public const string UpsertLineupItem = @"
            SELECT * FROM public.upsert_match_lineup(
                @Id, @MatchId, @PlayerRosterId, @Number, @PositionId
            );";

        /// <summary>
        /// Retrieves the complete protocol (lineups for all teams) in a match.
        /// </summary>
        public const string GetMatchLineups =
            "SELECT * FROM public.get_match_lineups(@p_match_id);";

        /// <summary>
        /// Retrieves the protocol (lineup) for a specific team in a match.
        /// </summary>
        public const string GetTeamMatchLineup =
            "SELECT * FROM public.get_team_match_lineup(@p_match_id, @p_team_id);";

        /// <summary>
        /// Removes a specific player from the match protocol using a storage function.
        /// </summary>
        public const string DeleteLineupItem =
            "SELECT public.delete_match_lineup_item(@p_id);";

        /// <summary>
        /// Executes the bulk copy of specific players from the tournament roster to a match protocol.
        /// Expected parameters: @p_matchid (UUID), @p_teamid (UUID), @p_player_roster_ids (UUID[]).
        /// </summary>
        public const string CopyRosterToLineup = @"
            SELECT public.copy_team_roster_to_match_lineup(
                @p_matchid, @p_teamid, @p_player_roster_ids
            );";

        /// <summary>
        /// Executes the function to retrieve a raw match lineup record by its ID.
        /// </summary>
        public const string GetById =
            "SELECT * FROM public.get_match_lineup_by_id(@p_id);";

        /// <summary>
        /// Executes the function to retrieve a match lineup entry with enriched player and position data.
        /// </summary>
        public const string GetByIdWithDetails =
            "SELECT * FROM public.get_match_lineup_details_by_id(@p_id);";

        /// <summary>
        /// Executes the function to check if a lineup entry is linked to any game events.
        /// </summary>
        public const string CheckHasEvents =
            "SELECT public.check_match_lineup_has_events(@p_id);";
    }

    /// <summary>
    /// SQL constants for Event Definition related database operations.
    /// </summary>
    public static class ForEventDefinitions
    {
        /// <summary>
        /// SQL statement to upsert a custom user event definition.
        /// </summary>
        public const string UpsertCustomEventDefinition = @"
            SELECT * FROM public.upsert_custom_event_definition(
                @p_id, @p_sport_id, @p_owner_id, @p_name, @p_short_name, @p_is_positive, @p_is_shot, @p_score, @p_foulimpact, @p_penaltydurationseconds, @p_is_team_event, @p_possession_change, @p_is_own_goal
            );";

        /// <summary>
        /// SQL statement to soft delete a custom user event definition.
        /// </summary>
        public const string SoftDeleteEventDefinition = @"
            SELECT public.soft_delete_event_definition(
                @p_id, @p_user_id
            );";

        /// <summary>
        /// SQL statement to retrieve all available event definitions for a user and sport with preset state.
        /// </summary>
        public const string GetUserAvailableEventDefinitions = @"
            SELECT * FROM public.get_user_available_event_definitions(
                @p_user_id, @p_sport_id
            );";

        /// <summary>
        /// Invokes the storage function to retrieve all event definitions associated with the sport of a specific match.
        /// </summary>
        public const string GetMatchEventDefinitions = @"
            SELECT * FROM public.get_match_event_definitions(
                @p_match_id, @p_user_id
            );";
    }

    /// <summary>
    /// SQL constants for User Event Preset related database operations.
    /// </summary>
    public static class ForUserEventPresets
    {
        /// <summary>
        /// SQL statement to save user event definition presets and layout order.
        /// </summary>
        public const string SaveUserEventPreset = @"
        SELECT public.save_user_event_preset(
            @p_user_id, @p_sport_id, @p_event_definition_ids
        );";

        /// <summary>
        /// Invokes the storage function to retrieve the sort order of a user event preset.
        /// </summary>
        public const string GetUserEventPresetSortOrder = @"
        SELECT public.get_user_event_preset_sort_order(
            @p_user_id, @p_event_definition_id
        );";
    }

    /// <summary>
    /// SQL command constants for Game Events related operations.
    /// These constants invoke storage functions defined in the public schema.
    /// </summary>
    public static class ForGameEvents
    {
        /// <summary>
        /// Invokes the JSONB storage function to batch create or update game events of a single match,
        /// optionally scoped to one team (<c>@p_team_id</c> may be NULL).
        /// The function rejects lineups or existing events outside the match (or the team scope) with ERRCODE P0001.
        /// </summary>
        public const string UpsertEvent =
            "SELECT * FROM public.upsert_game_event(@p_match_id, @p_events::jsonb, @p_team_id);";

        /// <summary>
        /// Invokes the storage function to retrieve a raw game event record by its unique identifier.
        /// Returns columns matching the public.gameevents table.
        /// </summary>
        public const string GetById =
            "SELECT * FROM public.get_game_event_by_id(@p_id);";

        /// <summary>
        /// SQL statement to invoke the detailed game event retrieval function.
        /// </summary>
        public const string GetByIdWithDetails =
            "SELECT * FROM public.get_game_event_by_id_with_details(@p_id);";

        /// <summary>
        /// Invokes the storage function to retrieve the full chronological timeline of events for a specific match.
        /// Returns events enriched with player names, team names, and event type metadata.
        /// </summary>
        public const string GetMatchEvents =
            "SELECT * FROM public.get_match_events(@p_match_id);";

        /// <summary>
        /// Invokes the storage function to permanently remove a game event record.
        /// </summary>
        public const string DeleteEvent =
            "SELECT public.delete_game_event(@p_id);";

        /// <summary>
        /// Invokes the batch storage function to calculate and update normalized match time for a team's events.
        /// </summary>
        public const string NormalizeMatchEventsTime =
            "SELECT public.normalize_match_events_time(@p_match_id, @p_team_id);";
    }

    /// <summary>
    /// SQL constants for Time Anchor related database operations.
    /// </summary>
    public static class ForTimeAnchors
    {
        /// <summary>
        /// Invokes the JSONB storage function to batch insert or update time anchors.
        /// </summary>
        public const string UpsertTimeAnchor =
            "SELECT * FROM public.upsert_time_anchor(@p_anchors::jsonb);";

        /// <summary>
        /// Invokes the storage function to retrieve a specific time anchor by its unique identifier.
        /// </summary>
        public const string GetById =
            "SELECT * FROM public.get_time_anchor_by_id(@p_id);";

        /// <summary>
        /// Invokes the storage function to retrieve the time anchors of a specific match,
        /// optionally scoped to a single team perspective (a <c>NULL</c> <c>@p_team_id</c> returns both teams).
        /// </summary>
        public const string GetMatchAnchors =
            "SELECT * FROM public.get_match_anchors(@p_match_id, @p_team_id);";

        /// <summary>
        /// Invokes the storage function to permanently remove a time anchor record.
        /// </summary>
        public const string DeleteAnchor =
            "SELECT public.delete_time_anchor(@p_id);";

        /// <summary>
        /// Invokes the storage function to retrieve the nominal period duration in minutes for a specific match.
        /// </summary>
        public const string GetMatchPeriodDuration =
            "SELECT public.get_match_period_duration_minutes(@p_match_id);";
    }

    /// <summary>
    /// SQL constants for Player Presence related database operations.
    /// Used for tracking active playing time and substitutions.
    /// </summary>
    public static class ForPlayerPresence
    {
        /// <summary>
        /// Invokes the storage function to insert or update a player presence record.
        /// </summary>
        public const string RecordPresence =
            @"SELECT * FROM public.record_player_presence(
                @Id, 
                @MatchLineupId, 
                @PeriodNumber, 
                @TimeIn, 
                @TimeOut,
                @TimeInVideoSec,
                @TimeOutVideoSec
            );";

        /// <summary>
        /// Invokes the storage function to retrieve all presence records for a specific match.
        /// </summary>
        public const string GetMatchPresence =
            "SELECT * FROM public.get_match_presence(@p_match_id);";

        /// <summary>
        /// Invokes the storage function to bulk insert explicit client presence IDs and lineup IDs for period start.
        /// <c>@p_time_in_video_sec</c> is the optional review video offset shared by all inserted presences.
        /// The function rejects lineup IDs outside the match with ERRCODE P0001.
        /// </summary>
        public const string InitializePeriodPresence =
            "SELECT public.init_period_presence(@p_match_id, @p_period_number, @p_time_in, @p_ids, @p_lineup_ids, @p_time_in_video_sec);";

        /// <summary>
        /// Invokes the storage function to automatically set the timeout (and its optional review video offset) for active players when a period finishes.
        /// </summary>
        public const string CloseActivePresences =
            "SELECT public.close_active_presences(@p_match_id, @p_period_number, @p_time_out, @p_lineup_ids, @p_time_out_video_sec);";

        /// <summary>
        /// Invokes the storage function to calculate raw dirty play time by period for a specific team in a match.
        /// </summary>
        public const string CalculatePlayersDirtyTimeByPeriod =
            "SELECT * FROM public.calculate_players_dirty_time_by_period(@p_match_id, @p_team_id);";
    }
}
