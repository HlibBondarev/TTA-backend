-- ==========================================
-- 1. GEOGRAPHY (Minimal Seed for Dummy Environment)
-- ==========================================

DO $$ 
DECLARE 
    v_country_id INT;
BEGIN
    INSERT INTO countries (name, code) 
    VALUES ('country', 'CTR')
    ON CONFLICT DO NOTHING;

    SELECT id INTO v_country_id FROM countries WHERE code = 'CTR';

    INSERT INTO regions (countryid, name) VALUES 
    (v_country_id, 'region')
    ON CONFLICT DO NOTHING;

    INSERT INTO cities (id, regionid, name) VALUES 
    ('c0000000-0000-0000-0000-000000000005', (SELECT id FROM regions WHERE name = 'region' AND countryid = v_country_id), 'city')
    ON CONFLICT DO NOTHING;

    RAISE NOTICE 'Minimal geography seeding completed successfully.';
END $$;

-- ==========================================
-- 2. SPORT DEFINITIONS & CONFIGURATIONS
-- ==========================================

DO $$ 
DECLARE 
    -- Waterpolo IDs
    wp_sport_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f';
    wp_config_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70';
    wp_config_alt_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f71';
    
    /*
    -- Football IDs
    fb_sport_id uuid := '7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a6b';
    fb_config_id uuid := '7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a70';

    -- Basketball IDs
    bb_sport_id uuid := '8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b7c';
    bb_config_id uuid := '8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b80';
    */

BEGIN
    -- A. WATERPOLO SEEDING
    INSERT INTO sports (id, name, shortname, defaultconfigid) 
    VALUES (wp_sport_id, 'Waterpolo', 'WP', wp_config_id)
    ON CONFLICT DO NOTHING;

    INSERT INTO playerpositiondefinitions (id, sportid, name, shortname, isgoalkeeper) VALUES
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f61', wp_sport_id, 'Goalkeeper', 'GK', true),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f62', wp_sport_id, 'Center Forward', 'CF', false),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f63', wp_sport_id, 'Center Back', 'CB', false),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f64', wp_sport_id, 'Driver', 'D', false),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f65', wp_sport_id, 'Wing', 'W', false),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f66', wp_sport_id, 'Utility', 'UTL', false)
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        shortname = EXCLUDED.shortname,
        isgoalkeeper = EXCLUDED.isgoalkeeper;

    -- Standard Waterpolo Configuration (25x20 m)
    INSERT INTO sportconfigurations (
        id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, shotmap, fieldlength, fieldwidth, maxpersonalfouls
    )
    VALUES (
        wp_config_id, 
        wp_sport_id, 
        true, 
        4, 
        8, 
        '25x20 sq.m.',
        15,
        15,
        7,
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 250"><defs><linearGradient id="poolWater" x1="0%" y1="0%" x2="0%" y2="100%"><stop offset="0%" stop-color="#38bdf8"/><stop offset="50%" stop-color="#0284c7"/><stop offset="100%" stop-color="#38bdf8"/></linearGradient></defs><rect x="0" y="0" width="200" height="250" fill="url(#poolWater)" rx="4"/><rect x="0" y="0" width="200" height="250" fill="none" stroke="#0369a1" stroke-width="3"/><g id="opponent-goal"><rect x="85" y="-8" width="30" height="8" fill="#e0f2fe" fill-opacity="0.3" stroke="#ffffff" stroke-width="1.5"/><line x1="85" y1="0" x2="115" y2="0" stroke="#ef4444" stroke-width="2.5" stroke-linecap="round"/></g><g id="home-goal"><rect x="85" y="250" width="30" height="8" fill="#e0f2fe" fill-opacity="0.3" stroke="#ffffff" stroke-width="1.5"/><line x1="85" y1="250" x2="115" y2="250" stroke="#3b82f6" stroke-width="2.5" stroke-linecap="round"/></g><line x1="0" y1="125" x2="200" y2="125" stroke="#ffffff" stroke-width="2" stroke-dasharray="4 2" opacity="0.9"/><circle cx="100" cy="125" r="3" fill="#ffffff"/><line x1="0" y1="20" x2="200" y2="20" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="65" y1="0" x2="65" y2="20" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="135" y1="0" x2="135" y2="20" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="50" x2="200" y2="50" stroke="#eab308" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="60" x2="200" y2="60" stroke="#22c55e" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="190" x2="200" y2="190" stroke="#22c55e" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="200" x2="200" y2="200" stroke="#eab308" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="230" x2="200" y2="230" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="65" y1="250" x2="65" y2="230" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="135" y1="250" x2="135" y2="230" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><g id="side-markers" opacity="0.9"><rect x="0" y="18" width="4" height="4" fill="#ef4444"/><rect x="196" y="18" width="4" height="4" fill="#ef4444"/><rect x="0" y="48" width="4" height="4" fill="#eab308"/><rect x="196" y="48" width="4" height="4" fill="#eab308"/><rect x="0" y="58" width="4" height="4" fill="#22c55e"/><rect x="196" y="58" width="4" height="4" fill="#22c55e"/><rect x="0" y="123" width="4" height="4" fill="#ffffff"/><rect x="196" y="123" width="4" height="4" fill="#ffffff"/><rect x="0" y="188" width="4" height="4" fill="#22c55e"/><rect x="196" y="188" width="4" height="4" fill="#22c55e"/><rect x="0" y="198" width="4" height="4" fill="#eab308"/><rect x="196" y="198" width="4" height="4" fill="#eab308"/><rect x="0" y="228" width="4" height="4" fill="#ef4444"/><rect x="196" y="228" width="4" height="4" fill="#ef4444"/></g></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 615 247.5"><rect x="0" y="0" width="615" height="247.5" fill="#0284c7" fill-opacity="0.15" stroke="#0284c7" stroke-width="2"/><rect x="157.5" y="157.5" width="300" height="90" fill="#ffffff" fill-opacity="0.25" stroke="#ffffff" stroke-width="2"/><line x1="157.5" y1="150" x2="457.5" y2="150" stroke="#ef4444" stroke-width="7.5" stroke-linecap="square"/><line x1="153.75" y1="150" x2="153.75" y2="247.5" stroke="#ef4444" stroke-width="7.5"/><line x1="461.25" y1="150" x2="461.25" y2="247.5" stroke="#ef4444" stroke-width="7.5"/></svg>',
        25.00,
        20.00,
        3
    )
    ON CONFLICT DO NOTHING;
    
    -- Alternative Waterpolo Configuration (25x15 m)
    INSERT INTO sportconfigurations (
        id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, shotmap, fieldlength, fieldwidth, maxpersonalfouls
    )
    VALUES (
        wp_config_alt_id, 
        wp_sport_id, 
        true, 
        4, 
        7, 
        '25x15 sq.m.',
        15,
        15,
        6,
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 150 250"><defs><linearGradient id="poolWaterAlt" x1="0%" y1="0%" x2="0%" y2="100%"><stop offset="0%" stop-color="#38bdf8"/><stop offset="50%" stop-color="#0284c7"/><stop offset="100%" stop-color="#38bdf8"/></linearGradient></defs><rect x="0" y="0" width="150" height="250" fill="url(#poolWaterAlt)" rx="4"/><rect x="0" y="0" width="150" height="250" fill="none" stroke="#0369a1" stroke-width="3"/><g id="opponent-goal"><rect x="60" y="-8" width="30" height="8" fill="#e0f2fe" fill-opacity="0.3" stroke="#ffffff" stroke-width="1.5"/><line x1="60" y1="0" x2="90" y2="0" stroke="#ef4444" stroke-width="2.5" stroke-linecap="round"/></g><g id="home-goal"><rect x="60" y="250" width="30" height="8" fill="#e0f2fe" fill-opacity="0.3" stroke="#ffffff" stroke-width="1.5"/><line x1="60" y1="250" x2="90" y2="250" stroke="#3b82f6" stroke-width="2.5" stroke-linecap="round"/></g><line x1="0" y1="125" x2="150" y2="125" stroke="#ffffff" stroke-width="2" stroke-dasharray="4 2" opacity="0.9"/><circle cx="75" cy="125" r="3" fill="#ffffff"/><line x1="0" y1="20" x2="150" y2="20" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="40" y1="0" x2="40" y2="20" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="110" y1="0" x2="110" y2="20" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="50" x2="150" y2="50" stroke="#eab308" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="60" x2="150" y2="60" stroke="#22c55e" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="190" x2="150" y2="190" stroke="#22c55e" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="200" x2="150" y2="200" stroke="#eab308" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="0" y1="230" x2="150" y2="230" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="40" y1="250" x2="40" y2="230" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><line x1="110" y1="250" x2="110" y2="230" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="3 2" opacity="0.8"/><g id="side-markers" opacity="0.9"><rect x="0" y="18" width="4" height="4" fill="#ef4444"/><rect x="146" y="18" width="4" height="4" fill="#ef4444"/><rect x="0" y="48" width="4" height="4" fill="#eab308"/><rect x="146" y="48" width="4" height="4" fill="#eab308"/><rect x="0" y="58" width="4" height="4" fill="#22c55e"/><rect x="146" y="58" width="4" height="4" fill="#22c55e"/><rect x="0" y="123" width="4" height="4" fill="#ffffff"/><rect x="146" y="123" width="4" height="4" fill="#ffffff"/><rect x="0" y="188" width="4" height="4" fill="#22c55e"/><rect x="146" y="188" width="4" height="4" fill="#22c55e"/><rect x="0" y="198" width="4" height="4" fill="#eab308"/><rect x="146" y="198" width="4" height="4" fill="#eab308"/><rect x="0" y="228" width="4" height="4" fill="#ef4444"/><rect x="146" y="228" width="4" height="4" fill="#ef4444"/></g></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 615 247.5"><rect x="0" y="0" width="615" height="247.5" fill="#0284c7" fill-opacity="0.15" stroke="#0284c7" stroke-width="2"/><rect x="157.5" y="157.5" width="300" height="90" fill="#ffffff" fill-opacity="0.25" stroke="#ffffff" stroke-width="2"/><line x1="157.5" y1="150" x2="457.5" y2="150" stroke="#ef4444" stroke-width="7.5" stroke-linecap="square"/><line x1="153.75" y1="150" x2="153.75" y2="247.5" stroke="#ef4444" stroke-width="7.5"/><line x1="461.25" y1="150" x2="461.25" y2="247.5" stroke="#ef4444" stroke-width="7.5"/></svg>',
        25.00,
        15.00,
        3
    )
    ON CONFLICT DO NOTHING;
    
    -- Retire the split Red Card definitions of upgraded databases (no-op on fresh ones);
    -- rows are only soft-deleted so that historical gameevents foreign keys remain intact
    UPDATE eventdefinitions
    SET issoftdeleted = TRUE
    WHERE sportid = wp_sport_id
      AND ownerid IS NULL
      AND id IN ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f83', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f84')
      AND issoftdeleted = FALSE;

    -- Waterpolo Event Definitions (11 Positive, 16 Negative)
    INSERT INTO eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isshot, score, defaultposition, foulimpact, penaltydurationseconds, isteamevent, possessionchange, isowngoal, issoftdeleted, createdat) VALUES
    -- Positive Actions (1..11)
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f57', wp_sport_id, NULL, 'Goal', 'G', true, true, 1, 1, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f54', wp_sport_id, NULL, 'Shot on Goal', 'SOG', true, true, 0, 2, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f51', wp_sport_id, NULL, 'Steal', 'ST', true, false, 0, 3, 0, NULL, false, 1, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f58', wp_sport_id, NULL, 'Assist', 'A', true, false, 0, 4, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f60', wp_sport_id, NULL, 'Exclusion Earned', 'EE', true, false, 0, 5, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f52', wp_sport_id, NULL, 'Key Pass', 'SP', true, false, 0, 6, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55', wp_sport_id, NULL, 'Save', 'ASV', true, true, 0, 7, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f56', wp_sport_id, NULL, 'Field Block', 'FB', true, false, 0, 8, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f62', wp_sport_id, NULL, 'Sprint Won', 'SW', true, false, 0, 9, 0, NULL, false, 1, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f63', wp_sport_id, NULL, 'Penalty Earned', 'PE', true, false, 0, 10, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f85', wp_sport_id, NULL, 'Timeout', 'TA', true, false, 0, 11, 0, NULL, true, 0, false, false, NOW()),
    -- Negative Actions (1..16)
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f72', wp_sport_id, NULL, 'Goal', 'GC', false, true, 1, 1, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70', wp_sport_id, NULL, 'Missed Shot', 'MS', false, true, 0, 2, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f64', wp_sport_id, NULL, 'Turnover', 'TO', false, false, 0, 3, 0, NULL, false, 2, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f73', wp_sport_id, NULL, 'Exclusion', 'E', false, false, 0, 4, 1, 18, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f65', wp_sport_id, NULL, 'Bad Pass', 'BP', false, false, 0, 5, 0, NULL, false, 2, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f68', wp_sport_id, NULL, 'Player Beaten', 'PB', false, false, 0, 6, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f69', wp_sport_id, NULL, 'Offensive Foul', 'OF', false, false, 0, 7, 0, NULL, false, 2, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f71', wp_sport_id, NULL, 'Shot Blocked', 'SB', false, false, 0, 8, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f81', wp_sport_id, NULL, 'Goalkeeper Error', 'GKE', false, false, 0, 9, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f77', wp_sport_id, NULL, 'Ball Under', 'BU', false, false, 0, 10, 0, NULL, false, 2, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f78', wp_sport_id, NULL, 'Sprint Lost', 'SL', false, false, 0, 11, 0, NULL, false, 2, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f79', wp_sport_id, NULL, 'Penalty Committed', 'PC', false, false, 0, 12, 1, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f80', wp_sport_id, NULL, 'Red Card', 'RC', false, false, 0, 13, 2, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f82', wp_sport_id, NULL, 'Own Goal', 'OG', false, true, 1, 14, 0, NULL, false, 0, true, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f86', wp_sport_id, NULL, 'Penalty Missed', 'PM', false, true, 0, 15, 0, NULL, false, 0, false, false, NOW()),
    ('6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f87', wp_sport_id, NULL, 'Weak Shot on Goal', 'WSG', false, true, 0, 16, 0, NULL, false, 0, false, false, NOW())
    ON CONFLICT (id) DO UPDATE SET
        name = EXCLUDED.name,
        shortname = EXCLUDED.shortname,
        ispositive = EXCLUDED.ispositive,
        isshot = EXCLUDED.isshot,
        score = EXCLUDED.score,
        defaultposition = EXCLUDED.defaultposition,
        foulimpact = EXCLUDED.foulimpact,
        penaltydurationseconds = EXCLUDED.penaltydurationseconds,
        isteamevent = EXCLUDED.isteamevent,
        possessionchange = EXCLUDED.possessionchange,
        isowngoal = EXCLUDED.isowngoal,
        issoftdeleted = FALSE
    WHERE eventdefinitions.ownerid IS NULL;

    -- Waterpolo Event Definition Pairs (9), each in canonical order (first id < second id)
    INSERT INTO eventdefinitionpairs (sportid, firsteventdefinitionid, secondeventdefinitionid, syncfieldmirrored, syncshotlocation, inferbyproximity) VALUES
    -- Goal <-> Goal Conceded
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f57', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f72', true, true, false),
    -- Shot on Goal <-> Save
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f54', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55', true, true, false),
    -- Save <-> Weak Shot on Goal
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f87', true, true, false),
    -- Save <-> Penalty Missed
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f86', true, true, false),
    -- Penalty Earned <-> Penalty Committed
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f63', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f79', true, false, false),
    -- Exclusion Earned <-> Exclusion
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f60', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f73', true, false, false),
    -- Sprint Won <-> Sprint Lost
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f62', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f78', true, false, false),
    -- Steal <-> Turnover: two separate reports of one moment, matched by proximity
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f51', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f64', true, false, true),
    -- Field Block <-> Shot Blocked: paired, but the blocker may be far from the shooter
    (wp_sport_id, '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f56', '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f71', false, false, false)
    ON CONFLICT (firsteventdefinitionid, secondeventdefinitionid) DO UPDATE SET
        sportid = EXCLUDED.sportid,
        syncfieldmirrored = EXCLUDED.syncfieldmirrored,
        syncshotlocation = EXCLUDED.syncshotlocation,
        inferbyproximity = EXCLUDED.inferbyproximity;

    /*
    -- B. FOOTBALL SEEDING
    INSERT INTO sports (id, name, shortname, defaultconfigid) 
    VALUES (fb_sport_id, 'Football', 'FB', fb_config_id)
    ON CONFLICT DO NOTHING;

    INSERT INTO playerpositiondefinitions (id, sportid, name, shortname) VALUES 
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a61', fb_sport_id, 'Goalkeeper', 'GK'),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a62', fb_sport_id, 'Defender', 'DEF'),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a63', fb_sport_id, 'Midfielder', 'MID'),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a64', fb_sport_id, 'Forward', 'FWD')
    ON CONFLICT DO NOTHING;

    INSERT INTO sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit)
    VALUES (fb_config_id, fb_sport_id, false, 2, 45, '105x68 sq.m.', 23, 18, 11)
    ON CONFLICT DO NOTHING;

    INSERT INTO eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, score, issoftdeleted, createdat) VALUES 
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a81', fb_sport_id, NULL, 'Goal', 'GOAL', true, 1, false, NOW()),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a82', fb_sport_id, NULL, 'Assist', 'ASST', true, 0, false, NOW()),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a83', fb_sport_id, NULL, 'Key Pass', 'KP', true, 0, false, NOW()),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a84', fb_sport_id, NULL, 'Yellow Card', 'YC', false, 0, false, NOW()),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a85', fb_sport_id, NULL, 'Red Card', 'RC', false, 0, false, NOW()),
    ('7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a86', fb_sport_id, NULL, 'Foul Committed', 'FOUL', false, 0, false, NOW())
    ON CONFLICT DO NOTHING;

    -- C. BASKETBALL SEEDING
    INSERT INTO sports (id, name, shortname, defaultconfigid) 
    VALUES (bb_sport_id, 'Basketball', 'BB', bb_config_id)
    ON CONFLICT DO NOTHING;

    INSERT INTO playerpositiondefinitions (id, sportid, name, shortname) VALUES 
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b61', bb_sport_id, 'Point Guard', 'PG'),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b62', bb_sport_id, 'Shooting Guard', 'SG'),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b63', bb_sport_id, 'Small Forward', 'SF'),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b64', bb_sport_id, 'Power Forward', 'PF'),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b65', bb_sport_id, 'Center', 'C')
    ON CONFLICT DO NOTHING;

    INSERT INTO sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit)
    VALUES (bb_config_id, bb_sport_id, true, 4, 10, '28x15 sq.m.', 12, 12, 5)
    ON CONFLICT DO NOTHING;

    INSERT INTO eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, score, issoftdeleted, createdat) VALUES 
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b81', bb_sport_id, NULL, 'Field Goal', 'FG', true, 2, false, NOW()),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b82', bb_sport_id, NULL, 'Three-Pointer', '3PT', true, 3, false, NOW()),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b83', bb_sport_id, NULL, 'Assist', 'AST', true, 0, false, NOW()),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b84', bb_sport_id, NULL, 'Rebound', 'REB', true, 0, false, NOW()),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b85', bb_sport_id, NULL, 'Turnover', 'TO', false, 0, false, NOW()),
    ('8b4c0e3c-9d5e-6f7a-0b1c-2d3e4f5a6b86', bb_sport_id, NULL, 'Personal Foul', 'PF', false, 0, false, NOW())
    ON CONFLICT DO NOTHING;
    */

END $$;

-- ==========================================
-- 3. BASE CLUB (TTA Training Club)
-- ==========================================

INSERT INTO clubs (id, cityid, name, createdat) VALUES 
('11111111-1111-1111-1111-000000000001', 
    (SELECT c.id FROM cities c JOIN regions r ON c.regionid = r.id JOIN countries co ON r.countryid = co.id 
     WHERE c.name = 'city' AND r.name = 'region' AND co.code = 'CTR' LIMIT 1), 'TTA Training Club', NOW())
ON CONFLICT DO NOTHING;

-- ==========================================
-- 4. USERS (Without pre-assigned clubs/teams)
-- ==========================================

DO $$ 
DECLARE 
    v_user_id VARCHAR := 'auth0|69cf7ec5eff8f1358a0b9ae0'; 
    v_user_id_2 VARCHAR := 'auth0|698b956080889e5401cef7c5'; 
    v_user_id_3 VARCHAR := 'auth0|698b9bd69f764e2999518960';
BEGIN
    INSERT INTO public.users (id, email, displayname, createdat)
    VALUES (v_user_id, 'hlib.bondarev@gmail.com', 'Hlib Bondarev', NOW())
    ON CONFLICT DO NOTHING;

    INSERT INTO public.users (id, email, displayname, createdat)
    VALUES (v_user_id_2, 'user1@example.com', 'Taras Shevchenko', NOW())
    ON CONFLICT DO NOTHING;

    INSERT INTO public.users (id, email, displayname, createdat)
    VALUES (v_user_id_3, 'user2@example.com', 'Ivan Franko', NOW())
    ON CONFLICT DO NOTHING;

    -- Assign Global FullControl (Admin) policy to v_user_id (Hlib Bondarev)
    INSERT INTO auth.accesspolicies (id, userid, role, targettype, targetid, createdat)
    SELECT '99999999-9999-9999-9999-999999999904', v_user_id, 0, 0, NULL, NOW()
    WHERE NOT EXISTS (
        SELECT 1 FROM auth.accesspolicies 
        WHERE userid = v_user_id AND targettype = 0
    );

END $$;

-- ======================================================
-- 5. PLAYERS (100 Home + 100 Guest Static Club Players)
-- ======================================================

DO $$ 
DECLARE 
    v_tta_club_id uuid := '11111111-1111-1111-1111-000000000001';
BEGIN
    -- 100 Home Players
    INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat)
    SELECT 
        ('44444444-4444-4444-1111-' || LPAD(i::text, 12, '0'))::UUID AS id,
        v_tta_club_id AS homeclubid,
        'Home Player' AS firstname,
        i::text AS lastname,
        '2011-01-01'::DATE AS birthdate,
        0 AS gender,
        NOW() AS createdat
    FROM generate_series(1, 100) AS i
    ON CONFLICT DO NOTHING;

    -- 100 Guest Players
    INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat)
    SELECT 
        ('44444444-4444-4444-2222-' || LPAD(i::text, 12, '0'))::UUID AS id,
        v_tta_club_id AS homeclubid,
        'Guest Player' AS firstname,
        i::text AS lastname,
        '2011-01-01'::DATE AS birthdate,
        0 AS gender,
        NOW() AS createdat
    FROM generate_series(1, 100) AS i
    ON CONFLICT DO NOTHING;

    RAISE NOTICE 'Seed for 100 Home and 100 Guest static players in TTA Training Club completed successfully.';
END $$;

-- ======================================================
-- 6. QUICK MATCH SANDBOXES (Per Sport)
-- ======================================================
-- Static sandbox consumed by public.create_quick_match: it only verifies and references these rows.
-- Per sport: two shared teams (Home Squad / Opponent Squad) and one JIT tournament per sport configuration,
-- with a full roster for each team built from the static club players of section 5.

DO $$
DECLARE
    v_club_id uuid := '11111111-1111-1111-1111-000000000001';
    v_city_id uuid := 'c0000000-0000-0000-0000-000000000005';
    v_owner_id varchar := 'auth0|69cf7ec5eff8f1358a0b9ae0';

    -- Waterpolo
    wp_sport_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f';
    wp_config_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70';
    wp_config_alt_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f71';
    wp_goalkeeper_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f61';
    wp_utility_id uuid := '6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f66';
    wp_home_team_id uuid := '22222222-2222-2222-1111-000000000001';
    wp_guest_team_id uuid := '22222222-2222-2222-2222-000000000001';
    wp_tournament_id uuid := '33333333-3333-3333-3333-000000000070';
    wp_tournament_alt_id uuid := '33333333-3333-3333-3333-000000000071';
BEGIN
    -- A. WATERPOLO TEAMS (shared by both configurations)
    INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES
    (wp_home_team_id, v_club_id, wp_sport_id, 'Home Squad', 0, NOW()),
    (wp_guest_team_id, v_club_id, wp_sport_id, 'Opponent Squad', 0, NOW())
    ON CONFLICT DO NOTHING;

    -- B. WATERPOLO JIT TOURNAMENTS (one per configuration)
    INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, isjit, startdate, createdat) VALUES
    (wp_tournament_id, wp_sport_id, wp_config_id, v_city_id, v_owner_id, 'Training & Friendly Matches', TRUE, NOW(), NOW()),
    (wp_tournament_alt_id, wp_sport_id, wp_config_alt_id, v_city_id, v_owner_id, 'Training & Friendly Matches', TRUE, NOW(), NOW())
    ON CONFLICT DO NOTHING;

    -- C. WATERPOLO ROSTERS (15 per team and configuration): caps 1 and 13 are goalkeepers, all other caps are utility players
    INSERT INTO public.playerrosters (id, playerid, tournamentid, teamid, number, positionid, createdat)
    SELECT
        ('55555555-5555-5555-' || r.id_prefix || '-' || LPAD(i::text, 12, '0'))::uuid,
        (r.player_prefix || LPAD(i::text, 12, '0'))::uuid,
        r.tournament_id,
        r.team_id,
        i,
        CASE WHEN i IN (1, 13) THEN wp_goalkeeper_id ELSE wp_utility_id END,
        NOW()
    FROM (VALUES
        ('7011', '44444444-4444-4444-1111-', wp_tournament_id, wp_home_team_id),
        ('7022', '44444444-4444-4444-2222-', wp_tournament_id, wp_guest_team_id),
        ('7111', '44444444-4444-4444-1111-', wp_tournament_alt_id, wp_home_team_id),
        ('7122', '44444444-4444-4444-2222-', wp_tournament_alt_id, wp_guest_team_id)
    ) AS r(id_prefix, player_prefix, tournament_id, team_id)
    CROSS JOIN generate_series(1, 15) AS i
    ON CONFLICT DO NOTHING;

    RAISE NOTICE 'Quick Match sandbox seeding for Waterpolo completed successfully.';
END $$;
