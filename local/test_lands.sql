-- Test lands for the parcels in mock_nrlais.py, added to the local registry's demo farmers
-- (farmer 1 is the lowest farmer number). Local stack only; safe to run again.
--   docker exec -i farmer-upstream-postgres psql -U postgres -d farmer_registry_db < local/test_lands.sql
-- To remove them: DELETE FROM g2p_register_lands WHERE created_by = 'NRLAIS test data';
WITH farmer AS (
    SELECT internal_record_id, row_number() OVER (ORDER BY functional_record_id) AS n
    FROM g2p_register_farmers WHERE record_status = 'ACTIVE'
), land (n, land_id) AS (VALUES
    (1, 'TEST-UPID-01'),    -- found by UPID
    (1, 'TEST-ADJ-02'),     -- found by adjudication id; waits for farmer 1's first change request
    (2, 'TEST-MULTI-03'),   -- MULTIPOLYGON in UTM metres
    (2, 'TEST-NOGEOM-04'),  -- no shape, unknown land use: the rest is still written
    (3, 'TEST-SHARED-05'),  -- one land of two farmers: one lookup, two change requests
    (4, 'TEST-SHARED-05'),
    (3, 'TEST-AMBIG-06'),   -- several parcels match: invalid
    (4, 'TEST-MISSING-07'), -- NRLAIS does not know it: invalid
    (4, 'TEST-RETRY-08')    -- NRLAIS fails at first, then answers
)
INSERT INTO g2p_register_lands (internal_record_id, link_internal_record_id, land_id, land_size, unit,
    area_in_hectare, land_ownership_type, record_status, created_by, created_at, last_approved_by, last_approved_at)
SELECT md5('nrlais-test:' || land.n || land.land_id)::uuid::text, farmer.internal_record_id, land.land_id,
    1, 'HECTARE', 1, 'OWNER', 'ACTIVE', 'NRLAIS test data', now(), 'NRLAIS test data', now()
FROM land JOIN farmer USING (n)
ON CONFLICT (internal_record_id) DO NOTHING;
