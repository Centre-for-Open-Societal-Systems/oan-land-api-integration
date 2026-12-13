"""MOCK of the NRLAIS parcel API for the local stack. Every parcel here is invented.

Answers GET /pub-api/v1/parcel-data the way spec V1.2 does, for the land ids of the
local registry's demo farmers. The DEMO and HHD areas equal what the registry already
holds, so a run does not distort the demo data. TEST-* are the lands of test_lands.sql.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse


def square(x, y, dx, dy):
    ring = [(x, y), (x + dx, y), (x + dx, y + dy), (x, y + dy), (x, y)]
    return "POLYGON((%s))" % ", ".join(f"{a} {b}" for a, b in ring)


def parcel(upid, area, use, wkt):
    return {"upid": upid, "parcelArea": area, "landUse": use, "geometryWkt": wkt,
            "rights": [{"rightType": "Ownership", "party": {"name": "MOCK", "isorphan": "No"}}],
            "restrictions": []}


BY_UPID = {  # geometry in WGS84 degrees
    "DEMO-LAND-1": parcel("DEMO-LAND-1", 25000, "Annual Crop", square(37.75, 6.2, 0.00143, 0.00143)),
    # geometry in Adindan UTM 37N meters
    "HHD-LAND-1": parcel("HHD-LAND-1", 12500, "Grazing", square(361700, 685500, 111.8, 111.8)),
    "TEST-UPID-01": parcel("TEST-UPID-01", 18250.5, "Annual Crop", square(37.754, 6.21, 0.00122, 0.00122)),
    "TEST-MULTI-03": parcel("TEST-MULTI-03", 32000, "Forest", "MULTI" + square(362000, 686000, 120, 120).replace(
        "))", ")), " + square(362300, 686000, 120, 146)[len("POLYGON"):] + ")").replace("((", "(((", 1)),
    "TEST-NOGEOM-04": parcel("TEST-NOGEOM-04", 4100, "Wetland", None),
    "TEST-SHARED-05": parcel("TEST-SHARED-05", 9600, "Grazing", square(37.757, 6.212, 0.00088, 0.00088)),
    # lands on the demo forms that are not approved yet
    "PIPE-LAND-1": parcel("PIPE-LAND-1", 12500, "Annual Crop", square(37.77, 6.22, 0.00101, 0.00101)),
    "PIP2-LAND-1": parcel("PIP2-LAND-1", 12500, "Grazing", square(37.772, 6.22, 0.00101, 0.00101)),
    "LINK-LAND-1": parcel("LINK-LAND-1", 12500, "Forest", square(37.774, 6.22, 0.00101, 0.00101)),
    "DCI-LAND-1": parcel("DCI-LAND-1", 12500, "Annual Crop", square(37.776, 6.22, 0.00101, 0.00101)),
    "TEST-RETRY-08": parcel("TEST-RETRY-08", 5500, "Residential", square(37.76, 6.215, 0.00067, 0.00067)),
}
BY_ADJUDICATION = {  # 404 as a UPID, found on the second request
    "DEMO-LAND-2": parcel("MOCK-UPID-2", 7500, "Perennial Crop", square(37.752, 6.2, 0.00078, 0.00078)),
    "TEST-ADJ-02": parcel("MOCK-UPID-02", 6400, "Perennial Crop", square(37.755, 6.211, 0.00072, 0.00072)),
}
AMBIGUOUS = {"TEST-AMBIG-06"}  # 400 as an adjudication id
FAILURES = {"TEST-RETRY-08": 3}  # 503 this many times, then answers
IDENTIFIERS = {"upid": BY_UPID, "adjudication-id": BY_ADJUDICATION,
               "title-deed-no": {}, "national-id": {}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        query = dict(parse_qsl(url.query))
        used = [name for name in IDENTIFIERS if name in query]
        if url.path != "/pub-api/v1/parcel-data":
            return self.answer(404, {"error": "no such endpoint"})
        if self.headers.get("api-key") != os.environ["MOCK_API_KEY"]:
            return self.answer(401, {"error": "Unauthorized"})
        if len(used) != 1 or set(query) - {used[0], "data-depth"}:
            return self.answer(400, {"error": "exactly one identifier must be supplied"})
        land_id = query[used[0]]
        if FAILURES.get(land_id):
            FAILURES[land_id] -= 1
            return self.answer(503, {"error": "MOCK: unavailable"})
        if used[0] == "adjudication-id" and land_id in AMBIGUOUS:
            return self.answer(400, {"error": "Multiple parcels match adjudication id"})
        found = IDENTIFIERS[used[0]].get(land_id)
        if found is None:
            return self.answer(404, {"error": f"MOCK: no parcel for {used[0]}"})
        self.answer(200, {"parcel": found})

    def answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
