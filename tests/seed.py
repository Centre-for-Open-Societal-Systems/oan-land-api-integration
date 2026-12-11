"""(Re)create the fake registry DB used by the land-api-service tests."""
import psycopg2

from common import PG_HOST, PG_PORT

ADMIN = dict(host=PG_HOST, port=PG_PORT, user="postgres",
             password="postgres", dbname="postgres")


def recreate_databases():
    conn = psycopg2.connect(**ADMIN)
    conn.autocommit = True
    with conn.cursor() as cur:
        for name in ("odoo_test", "land_api_service_db"):
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                (name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{name}"')
        cur.execute('CREATE DATABASE "odoo_test"')  # control DB is auto-created by the service
    conn.close()


def seed_registry():
    conn = psycopg2.connect(**{**ADMIN, "dbname": "odoo_test"})
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("""
        CREATE TABLE g2p_zone (id serial PRIMARY KEY, code varchar, name varchar);
        CREATE TABLE g2p_woreda (id serial PRIMARY KEY, zone integer, code varchar, name varchar);
        CREATE TABLE g2p_kebele (id serial PRIMARY KEY, woreda integer, code varchar, name varchar);
        INSERT INTO g2p_woreda (id, code, name) VALUES (1,'ET040505','Cheliya'), (2,'ET040506','Dendi');
        INSERT INTO g2p_kebele (id, woreda, code, name) VALUES (1,1,'K-1','Bilof'), (2,2,'K-2','Ginchi');
        CREATE TABLE res_partner (
            id serial PRIMARY KEY, name varchar, farmer_id varchar, woreda integer,
            partner_latitude double precision, partner_longitude double precision,
            is_orphan varchar);
        CREATE TABLE g2p_land_information (
            id serial PRIMARY KEY, land_id varchar, partner_id integer REFERENCES res_partner(id),
            total_land_area numeric, polygon_data text, current_land_use text,
            land_kebele integer, integration_status varchar, write_date timestamp);
        INSERT INTO res_partner (id, name, farmer_id, woreda) VALUES
            (1,'p1','FR-0001',1),(2,'p2','FR-0002',1),(3,'p3','FR-0003',1),
            (4,'p4','FR-0004',2),(5,'p5',NULL,2);
        SELECT setval('res_partner_id_seq', 5);
        INSERT INTO g2p_land_information (land_id, partner_id, total_land_area, integration_status) VALUES
            ('U-DIRECT',   1, 0, NULL),        -- 1 matched by upid
            ('A-FALLBACK', 2, 0, 'invalid'),   -- 2 matched by adjudication-id (retry)
            ('A-FALLBACK', 3, 0, NULL),        -- 3 same land_id -> one lookup
            ('A-MISSING',  4, 0, NULL),        -- 4 404 on both -> invalid
            ('A-AMBIG',    5, 0, NULL),        -- 5 400 multi-match -> invalid
            ('A-BOOM',     5, 0, NULL),        -- 6 500 -> retried, left pending
            ('U-NOGEOM',   5, 7, NULL),        -- 7 valid but no geometry
            ('U-BADGEOM',  4, 0, NULL),        -- 8 valid but unparseable geometry
            ('  U-DIRECT  ',1, 0, NULL),       -- 9 whitespace variant of #1
            ('',           1, 0, NULL),        -- 10 blank -> never queued
            ('U-DIRECT',   1, 0, 'valid'),     -- 11 already valid -> untouched
            ('A-INVALID-ONLY', 4, 0, 'invalid');  -- 12 only record is invalid -> priority 1

        -- what the service reads: the Gen2 registry's land view, over the tables above
        CREATE VIEW oan_land_enrichment_candidates AS
        SELECT l.id::text AS land_internal_record_id, l.partner_id::text AS farmer_internal_record_id,
               btrim(l.land_id) AS land_id, p.farmer_id, l.integration_status AS nrlais_status,
               jsonb_build_object('hierarchy', jsonb_build_array(jsonb_build_object(
                   'level_mnemonic', 'WOREDA', 'level_value_id', w.code,
                   'level_value_mnemonic', w.name))) AS farmer_geo_code_hierarchy_json
        FROM g2p_land_information l
        JOIN res_partner p ON p.id = l.partner_id JOIN g2p_woreda w ON w.id = p.woreda;
        """)
    conn.close()


if __name__ == "__main__":
    recreate_databases()
    seed_registry()
    print("seeded odoo_test")
