-- ==========================================================================================
-- UKRAINIAN MEN'S WATER POLO CHAMPIONSHIP (SUPER LEAGUE), 2026/2027 SEASON, ROUND 2, GROUP B
-- ==========================================================================================
-- Real tournament seed: geography, clubs, teams, tournament, rosters, matches, match lineups
-- and tracked matches for the seed owner (hlib.bondarev@gmail.com).
--
-- The script is strictly idempotent:
--   * SERIAL identifiers (countries, regions) are never hardcoded; they are resolved after
--     an ON CONFLICT DO NOTHING insert, which keeps the sequences in sync.
--   * Every UUID row uses a deterministic fixed identifier with ON CONFLICT DO NOTHING.
--   * Cities are resolved by (regionid, name) after insert.
--   * No auth.accesspolicies rows are inserted: the owner already holds a Global FullControl
--     policy (see 03-Infrastructure-and-Seed.sql).
--
-- Deterministic UUID scheme (team ordinal T = 1..6, match ordinal M = 1..3, cap number C = 1..15):
--   cities          c0000000-0000-0000-0238-00000000000N
--   clubs           11111111-1111-1111-0238-00000000000T
--   teams           22222222-2222-2222-0238-00000000000T
--   tournament      33333333-3333-3333-0238-000000000001
--   players         44444444-4444-4444-0238-  LPAD(T * 100 + C)
--   playerrosters   55555555-5555-5555-0238-  LPAD(T * 100 + C)
--   matches         66666666-6666-6666-0238-00000000000M
--   matchlineups    77777777-7777-7777-0238-  LPAD(M * 1000 + T * 100 + C)

DO $$
DECLARE
    v_owner_email CONSTANT varchar := 'hlib.bondarev@gmail.com';
    v_owner_id varchar;

    -- Waterpolo identifiers from 03-Infrastructure-and-Seed.sql
    wp_sport_id CONSTANT uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f';
    wp_config_id CONSTANT uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70';
    wp_goalkeeper_id CONSTANT uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f61';
    wp_utility_id CONSTANT uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f66';

    -- Geography
    v_country_id int;
    v_donetsk_region_id int;
    v_lviv_region_id int;
    v_kharkiv_region_id int;
    v_dnipropetrovsk_region_id int;
    v_mariupol_city_id uuid;
    v_lviv_city_id uuid;
    v_kharkiv_city_id uuid;
    v_kamianske_city_id uuid;

    -- Tournament
    v_tournament_id CONSTANT uuid := '33333333-3333-3333-0238-000000000001';
BEGIN
    -- A. OWNER
    SELECT id INTO v_owner_id FROM public.users WHERE email = v_owner_email;

    IF v_owner_id IS NULL THEN
        RAISE EXCEPTION 'Super League seed requires the owner user % (seeded by 03-Infrastructure-and-Seed.sql).', v_owner_email;
    END IF;

    -- B. GEOGRAPHY (SERIAL ids resolved after insert)
    INSERT INTO public.countries (name, code)
    VALUES ('Ukraine', 'UA')
    ON CONFLICT DO NOTHING;

    SELECT id INTO v_country_id
    FROM public.countries
    WHERE code = 'UA' OR name = 'Ukraine'
    ORDER BY CASE WHEN code = 'UA' THEN 0 ELSE 1 END
    LIMIT 1;

    INSERT INTO public.regions (countryid, name) VALUES
    (v_country_id, 'Donetsk Oblast'),
    (v_country_id, 'Lviv Oblast'),
    (v_country_id, 'Kharkiv Oblast'),
    (v_country_id, 'Dnipropetrovsk Oblast')
    ON CONFLICT DO NOTHING;

    SELECT id INTO v_donetsk_region_id FROM public.regions WHERE countryid = v_country_id AND name = 'Donetsk Oblast';
    SELECT id INTO v_lviv_region_id FROM public.regions WHERE countryid = v_country_id AND name = 'Lviv Oblast';
    SELECT id INTO v_kharkiv_region_id FROM public.regions WHERE countryid = v_country_id AND name = 'Kharkiv Oblast';
    SELECT id INTO v_dnipropetrovsk_region_id FROM public.regions WHERE countryid = v_country_id AND name = 'Dnipropetrovsk Oblast';

    INSERT INTO public.cities (id, regionid, name) VALUES
    ('c0000000-0000-0000-0238-000000000001', v_donetsk_region_id, 'Mariupol'),
    ('c0000000-0000-0000-0238-000000000002', v_lviv_region_id, 'Lviv'),
    ('c0000000-0000-0000-0238-000000000003', v_kharkiv_region_id, 'Kharkiv'),
    ('c0000000-0000-0000-0238-000000000004', v_dnipropetrovsk_region_id, 'Kamianske')
    ON CONFLICT DO NOTHING;

    SELECT id INTO v_mariupol_city_id FROM public.cities WHERE regionid = v_donetsk_region_id AND name = 'Mariupol';
    SELECT id INTO v_lviv_city_id FROM public.cities WHERE regionid = v_lviv_region_id AND name = 'Lviv';
    SELECT id INTO v_kharkiv_city_id FROM public.cities WHERE regionid = v_kharkiv_region_id AND name = 'Kharkiv';
    SELECT id INTO v_kamianske_city_id FROM public.cities WHERE regionid = v_dnipropetrovsk_region_id AND name = 'Kamianske';

    -- C. CLUBS AND TEAMS (one male Waterpolo team per club, named after the club)
    INSERT INTO public.clubs (id, cityid, name, createdat) VALUES
    ('11111111-1111-1111-0238-000000000001', v_mariupol_city_id, 'SHVSM VC "Mariupol"', NOW()),
    ('11111111-1111-1111-0238-000000000002', v_lviv_city_id, 'VC "Dynamo" Lviv', NOW()),
    ('11111111-1111-1111-0238-000000000003', v_lviv_city_id, 'VC "Aquatico" Lviv', NOW()),
    ('11111111-1111-1111-0238-000000000004', v_lviv_city_id, '"KIVS-Levy" (Lviv)', NOW()),
    ('11111111-1111-1111-0238-000000000005', v_kharkiv_city_id, 'Kharkiv Oblast Team', NOW()),
    ('11111111-1111-1111-0238-000000000006', v_kharkiv_city_id, 'VC "Kharkiv" (NTU "KhPI" - SHVSM)', NOW())
    ON CONFLICT DO NOTHING;

    INSERT INTO public.teams (id, clubid, sportid, name, minbirthyear, gender, createdat)
    SELECT
        ('22222222-2222-2222-0238-' || LPAD(t.ordinal::text, 12, '0'))::uuid,
        c.id,
        wp_sport_id,
        c.name,
        NULL,
        0,
        NOW()
    FROM generate_series(1, 6) AS t(ordinal)
    JOIN public.clubs c ON c.id = ('11111111-1111-1111-0238-' || LPAD(t.ordinal::text, 12, '0'))::uuid
    ON CONFLICT DO NOTHING;

    -- D. TOURNAMENT
    INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, isjit, startdate, enddate, createdat)
    VALUES (
        v_tournament_id,
        wp_sport_id,
        wp_config_id,
        v_kamianske_city_id,
        v_owner_id,
        'Ukrainian Men''s Championship (Super League). 2026/2027 Season (Round 2, Group B)',
        FALSE,
        '2026-12-04 17:30:00+02:00'::timestamptz,
        '2026-12-06 13:00:00+02:00'::timestamptz,
        NOW()
    )
    ON CONFLICT DO NOTHING;

    -- E. PLAYERS (Group B teams: 1 = SHVSM VC "Mariupol", 5 = Kharkiv Oblast Team, 6 = VC "Kharkiv" (NTU "KhPI" - SHVSM))
    INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat)
    SELECT
        ('44444444-4444-4444-0238-' || LPAD((p.team_ordinal * 100 + p.cap)::text, 12, '0'))::uuid,
        ('11111111-1111-1111-0238-' || LPAD(p.team_ordinal::text, 12, '0'))::uuid,
        p.firstname,
        p.lastname,
        p.birthdate::date,
        0,
        NOW()
    FROM (VALUES
        -- SHVSM VC "Mariupol"
        (1, 1, 'Maksym', 'Yarina', '2010-01-11'),
        (1, 2, 'Dmytro', 'Soroka', '2006-12-21'),
        (1, 3, 'Myron', 'Suslov', '2011-05-03'),
        (1, 4, 'Mykyta', 'Anashenko', '2004-03-15'),
        (1, 5, 'Oleksandr', 'Vasylenko', '2010-07-05'),
        (1, 6, 'Artem', 'Barbul', '2010-04-17'),
        (1, 7, 'Denys', 'Kokhan', '2010-04-22'),
        (1, 8, 'Viacheslav', 'Baklin', '2008-01-02'),
        (1, 9, 'Herman', 'Orlov', '2005-12-23'),
        (1, 10, 'Andrii', 'Hyrych', '2005-05-25'),
        (1, 11, 'Bohdan', 'Vronskyi', '2010-06-11'),
        (1, 12, 'Serhii', 'Poberezhnichenko', '2011-10-20'),
        (1, 13, 'Andrii', 'Bukharin-Arkhanhelskyi', '2008-04-28'),
        (1, 14, 'Anton', 'Trostynskyi', '2010-05-27'),
        (1, 15, 'Tymur', 'Tsariuk', '2010-04-25'),
        -- Kharkiv Oblast Team
        (5, 1, 'Anton', 'Shushunov', '2010-01-01'),
        (5, 2, 'Heorhii', 'Akimov', '2009-01-01'),
        (5, 3, 'Andrii', 'Kotolup', '2007-03-20'),
        (5, 4, 'Oleksandr', 'Korabel', '2009-01-01'),
        (5, 5, 'Oleksandr', 'Vysokos', '2006-01-01'),
        (5, 6, 'Daniil', 'Chumak', '2010-01-01'),
        (5, 7, 'Artur', 'Odnoletkov', '1991-01-01'),
        (5, 8, 'Oleksandr', 'Ananiev', '2010-01-01'),
        (5, 9, 'Vladyslav', 'Kovalenko', '2010-01-01'),
        (5, 10, 'Daniil', 'Babak', '2008-08-30'),
        (5, 11, 'Mykhailo', 'Tsarov', '2007-01-01'),
        (5, 12, 'Mykyta', 'Trehubenko', '2010-01-01'),
        (5, 13, 'Artemii', 'Sydorenko', '2011-01-01'),
        (5, 14, 'Illia', 'Mitiurich', '2003-01-01'),
        (5, 15, 'Yaroslav', 'Kuzmenkov', '2011-01-01'),
        -- VC "Kharkiv" (NTU "KhPI" - SHVSM)
        (6, 1, 'Kostiantyn', 'Tsioma', '2001-12-26'),
        (6, 2, 'Artem', 'Salikhov', '1997-04-23'),
        (6, 3, 'Artem', 'Tsybulnyk', '1987-06-23'),
        (6, 4, 'Roman', 'Polupan', '1973-01-23'),
        (6, 5, 'Artem', 'Treitiak', '1995-05-20'),
        (6, 6, 'Mykhailo', 'Sych', '1977-01-12'),
        (6, 7, 'Mykyta', 'Apostol', '1997-06-07'),
        (6, 8, 'Kingsley', 'Avak', '1992-12-01'),
        (6, 9, 'Vadym', 'Yevstratov', '1994-12-27'),
        (6, 10, 'Oleksii', 'Samoilov', '1980-09-20'),
        (6, 11, 'Anton', 'Polunin', '2003-02-09'),
        (6, 12, 'Oleh', 'Kabanov', '1972-06-22'),
        (6, 13, 'Mykyta', 'Myzynenko', '2011-03-22'),
        (6, 14, 'Kostiantyn', 'Tsarov', '1971-04-16'),
        (6, 15, 'Serhii', 'Mykhailenko', '1992-08-31')
    ) AS p(team_ordinal, cap, firstname, lastname, birthdate)
    ON CONFLICT DO NOTHING;

    -- F. PLAYER ROSTERS (15 per Group B team): caps 1 and 13 are goalkeepers, all other caps are utility players
    INSERT INTO public.playerrosters (id, playerid, tournamentid, teamid, number, positionid, createdat)
    SELECT
        ('55555555-5555-5555-0238-' || LPAD((t.team_ordinal * 100 + cap)::text, 12, '0'))::uuid,
        ('44444444-4444-4444-0238-' || LPAD((t.team_ordinal * 100 + cap)::text, 12, '0'))::uuid,
        v_tournament_id,
        ('22222222-2222-2222-0238-' || LPAD(t.team_ordinal::text, 12, '0'))::uuid,
        cap,
        CASE WHEN cap IN (1, 13) THEN wp_goalkeeper_id ELSE wp_utility_id END,
        NOW()
    FROM (VALUES (1), (5), (6)) AS t(team_ordinal)
    CROSS JOIN generate_series(1, 15) AS cap
    ON CONFLICT DO NOTHING;

    -- G. MATCHES (Kamianske, MiKomp pool)
    INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, matchnumber, venue, temperature, homescore, guestscore, createdat)
    SELECT
        ('66666666-6666-6666-0238-' || LPAD(m.match_ordinal::text, 12, '0'))::uuid,
        v_tournament_id,
        ('22222222-2222-2222-0238-' || LPAD(m.home_ordinal::text, 12, '0'))::uuid,
        ('22222222-2222-2222-0238-' || LPAD(m.guest_ordinal::text, 12, '0'))::uuid,
        m.scheduledat::timestamptz,
        m.match_ordinal::text,
        'Kamianske, MiKomp pool',
        NULL,
        NULL,
        NULL,
        NOW()
    FROM (VALUES
        (1, 1, 5, '2026-12-04 19:30:00+02:00'),
        (2, 5, 6, '2026-12-05 19:30:00+02:00'),
        (3, 1, 6, '2026-12-06 09:30:00+02:00')
    ) AS m(match_ordinal, home_ordinal, guest_ordinal, scheduledat)
    ON CONFLICT DO NOTHING;

    -- H. MATCH LINEUPS (full 15-player roster of both teams in every match)
    INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid)
    SELECT
        ('77777777-7777-7777-0238-' || LPAD((m.match_ordinal * 1000 + m.team_ordinal * 100 + pr.number)::text, 12, '0'))::uuid,
        ('66666666-6666-6666-0238-' || LPAD(m.match_ordinal::text, 12, '0'))::uuid,
        pr.id,
        pr.number,
        pr.positionid
    FROM (VALUES (1, 1), (1, 5), (2, 5), (2, 6), (3, 1), (3, 6)) AS m(match_ordinal, team_ordinal)
    JOIN public.playerrosters pr
        ON pr.tournamentid = v_tournament_id
       AND pr.teamid = ('22222222-2222-2222-0238-' || LPAD(m.team_ordinal::text, 12, '0'))::uuid
    ON CONFLICT DO NOTHING;

    -- I. TRACKED MATCHES (home and guest perspective of every match for the owner)
    INSERT INTO public.usertrackedmatches (userid, matchid, teamid)
    SELECT v_owner_id, m.id, perspective.teamid
    FROM public.matches m
    CROSS JOIN LATERAL (VALUES (m.hometeamid), (m.guestteamid)) AS perspective(teamid)
    WHERE m.tournamentid = v_tournament_id
    ON CONFLICT (userid, matchid, teamid) DO NOTHING;

    RAISE NOTICE 'Super League 2026/2027 Round 2 Group B seeding completed successfully.';
END $$;
