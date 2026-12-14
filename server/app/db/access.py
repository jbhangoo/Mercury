"""
Database access routines for API operations and for the data loaders.

Positions are plain latitude/longitude numbers on a sphere the size of Mercury, so
distances are great-circle distances and no PostGIS functions are involved.

Searching around a point
------------------------
Each observation is described by its boresight point (where the instrument was
pointing) and footprint_radius_km, the distance from that point to the nearest
perimeter vertex of its footprint. A circle of interest (lon, lat, radius) overlaps
an observation when

    distance(boresight point, circle center) <= footprint_radius_km + circle radius

and the observation's contribution to a result is weighted by a Gaussian of the
distance between its boresight point and the circle center,

    weight = exp(-distance**2 / (2 * sigma**2)),  sigma = WEIGHT_SIGMA_FRACTION * footprint_radius_km

so the weight is 1.0 at the boresight point and exp(-2) = 0.135 at the edge of the
certain-coverage circle. sigma is a modelling choice, not something in the data.
With a circle radius above zero the weight is that of the circle's center.

Optionally the search can be restricted to observations flagged as taken during a solar flare
(flare_only=True), which is the data the spectra are normally integrated from.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, bindparam, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Engine, RowMapping

from .schema import DETAIL_COLUMNS, SPECTRUM_SEARCH_COLUMNS, xrs

_MAX_XRS_SEARCH_RADIUS_KM = 2500.0

# Same value as database/messenger/pds2db/pds_consts.py (the server image does not contain that package;
# tests/server/test_db_access.py checks the two stay equal).
MERCURY_RADIUS_KM = 2439.4

# Gaussian width as a fraction of the observation's footprint radius.
WEIGHT_SIGMA_FRACTION = 0.5

# An observation is "valid" for a spatial search when it has a boresight point and a
# footprint radius, and bit 0 of data_quality (packet length mismatch) is clear.
VALID_FOR_SEARCH = and_(
    xrs.c.boresight_lat.is_not(None),
    xrs.c.footprint_radius_km.is_not(None),
    xrs.c.data_quality.op("&")(1) == 0,
)

# Columns the exposure-normalized spectrum integration needs for each overlapping observation: the
# spectra, the integration interval (observed_start .. observed_end) and the solar monitor rate.
SPECTRUM_RATE_SEARCH_COLUMNS = (
    *SPECTRUM_SEARCH_COLUMNS,
    xrs.c.observed_end,
    xrs.c.solar_monitor_rate,
)

# Footprint labels give whole-second start times, while CDR times have milliseconds. Only rows this
# close in time are considered; a MET match disambiguates multiple rows in the window.
FOOTPRINT_TIME_TOLERANCE = timedelta(seconds=2)

XRS_INSERT_SQL = text("""
INSERT INTO xrs (
    source_file, source_id, met, orbit_number, observed_start, observed_end,
    fov_status, intersection, data_quality, boresight_lat, boresight_lon,
    spacecraft_altitude_km, solar_flare_detected, solar_monitor_rate, solar_monitor_spect_shift,
    gpc1_mg_spectrum, gpc2_al_spectrum, gpc3_un_spectrum, solar_mon_spectrum,
    housekeeping, processing_version
) VALUES (
    :source_file, :source_id, :met, :orbit_number, :observed_start, :observed_end,
    :fov_status, :intersection, :data_quality, :boresight_lat, :boresight_lon,
    :scalt, :solar_flare_detected, :solar_monitor_rate, :solar_monitor_spect_shift,
    CAST(:gpc1_mg_spectrum AS integer[]), CAST(:gpc2_al_spectrum AS integer[]),
    CAST(:gpc3_un_spectrum AS integer[]), CAST(:solar_mon_spectrum AS integer[]),
    :housekeeping, :processing_version
)
ON CONFLICT (source_file, source_id) DO UPDATE SET
    met = EXCLUDED.met, orbit_number = EXCLUDED.orbit_number,
    observed_start = EXCLUDED.observed_start, observed_end = EXCLUDED.observed_end,
    fov_status = EXCLUDED.fov_status, intersection = EXCLUDED.intersection,
    data_quality = EXCLUDED.data_quality,
    boresight_lat = EXCLUDED.boresight_lat, boresight_lon = EXCLUDED.boresight_lon,
    footprint_radius_km = CASE
        WHEN xrs.boresight_lat IS NOT DISTINCT FROM EXCLUDED.boresight_lat
         AND xrs.boresight_lon IS NOT DISTINCT FROM EXCLUDED.boresight_lon
        THEN xrs.footprint_radius_km END,
    spacecraft_altitude_km = EXCLUDED.spacecraft_altitude_km,
    solar_flare_detected = EXCLUDED.solar_flare_detected,
    solar_monitor_rate = EXCLUDED.solar_monitor_rate,
    solar_monitor_spect_shift = EXCLUDED.solar_monitor_spect_shift,
    gpc1_mg_spectrum = EXCLUDED.gpc1_mg_spectrum, gpc2_al_spectrum = EXCLUDED.gpc2_al_spectrum,
    gpc3_un_spectrum = EXCLUDED.gpc3_un_spectrum, solar_mon_spectrum = EXCLUDED.solar_mon_spectrum,
    housekeeping = EXCLUDED.housekeeping, processing_version = EXCLUDED.processing_version
""").bindparams(bindparam("housekeeping", type_=JSONB))
# A reload keeps footprint_radius_km, sclk_partition and the external solar_intensity columns,
# unless the boresight point changed: the radius was measured from it, so it is cleared.

XRS_FOOTPRINT_BY_TIME_SQL = text("""
SELECT id, met, observed_start, boresight_lat, boresight_lon, footprint_radius_km, sclk_partition
FROM xrs
WHERE observed_start BETWEEN :window_start AND :window_end
ORDER BY abs(extract(epoch FROM observed_start - :start_time)), id
""")

# The SIS produces a footprint for every CDR observation whose FOV_STATUS is 1 (on the planet, lit) or
# 3 (partly on the planet, lit); the other statuses have none.
XRS_ROWS_EXPECTING_FOOTPRINTS_SQL = text("""
SELECT id, met, observed_start
FROM xrs
WHERE observed_start >= :day_start AND observed_start < :day_end AND fov_status IN (1, 3)
ORDER BY observed_start, id
""")

# When a footprint finds no CDR row, the nearest rows by time say why (wrong MET? day not loaded?).
NEAREST_TIME_WINDOW = timedelta(days=1)

XRS_NEAREST_BY_TIME_SQL = text("""
SELECT met, observed_start
FROM xrs
WHERE observed_start BETWEEN :window_start AND :window_end
ORDER BY abs(extract(epoch FROM observed_start - :when)), id
LIMIT :count
""")

XRS_FOOTPRINT_UPDATE_SQL = text("""
UPDATE xrs SET sclk_partition = :partition, footprint_radius_km = :radius_km WHERE id = :id
""")


def get_max_xrs_search_radius_km() -> float:
    """Return the largest supported radius for an XRS spatial search."""
    return _MAX_XRS_SEARCH_RADIUS_KM


def db_xrs_insert(engine: Engine, records: Sequence[Mapping[str, object]]) -> None:
    """Insert or update XRS records atomically."""
    with engine.begin() as connection:
        connection.execute(XRS_INSERT_SQL, records)


def db_xrs_find_for_footprint_by_time(
    connection: Connection, start_time: datetime, tolerance: timedelta = FOOTPRINT_TIME_TOLERANCE
) -> list[RowMapping]:
    """All CDR rows that start within `tolerance` of a footprint's start time, nearest first."""
    return list(connection.execute(XRS_FOOTPRINT_BY_TIME_SQL, {
        "start_time": start_time,
        "window_start": start_time - tolerance,
        "window_end": start_time + tolerance,
    }).mappings())


def db_xrs_rows_expecting_footprints(connection: Connection, day_start: datetime, day_end: datetime) -> list[RowMapping]:
    """CDR rows starting in [day_start, day_end) whose FOV status means a footprint file should exist."""
    return list(connection.execute(XRS_ROWS_EXPECTING_FOOTPRINTS_SQL,
                                   {"day_start": day_start, "day_end": day_end}).mappings())


def db_xrs_nearest_by_time(connection: Connection, when: datetime, count: int = 3) -> list[RowMapping]:
    """The `count` CDR rows (met, observed_start) closest in time to `when`, within a day of it.
    Empty if the table has nothing within a day: usually the day's CDR file is not loaded."""
    return list(connection.execute(XRS_NEAREST_BY_TIME_SQL, {
        "when": when,
        "window_start": when - NEAREST_TIME_WINDOW,
        "window_end": when + NEAREST_TIME_WINDOW,
        "count": count,
    }).mappings())


def db_xrs_set_footprint(connection: Connection, row_id: int, partition: int, radius_km: float) -> None:
    """Record a footprint's radius and clock partition on its CDR row."""
    connection.execute(XRS_FOOTPRINT_UPDATE_SQL, {"id": row_id, "partition": partition, "radius_km": radius_km})


def great_circle_distance_km(lat_column, lon_column, lat, lon):
    """SQL expression: distance in km on Mercury from (lat_column, lon_column) to (lat, lon)."""
    lat_a, lat_b = func.radians(lat_column), func.radians(lat)
    cosine = (func.sin(lat_a) * func.sin(lat_b)
              + func.cos(lat_a) * func.cos(lat_b) * func.cos(func.radians(lon_column - lon)))
    return MERCURY_RADIUS_KM * func.acos(func.least(1.0, func.greatest(-1.0, cosine)))


def near_observations_statement(columns=DETAIL_COLUMNS, limit: int | None = None, flare_only: bool = False):
    """Valid observations overlapping a circle of interest, strongest weight first.

    `columns` are the xrs columns to return (distance_km and weight are always added).
    With `flare_only`, only observations with solar_flare_detected set are considered.
    Bind parameters: lon, lat (center, degrees), roi_radius_km (>= 0), and optionally limit."""
    distance = great_circle_distance_km(
        xrs.c.boresight_lat, xrs.c.boresight_lon, bindparam("lat"), bindparam("lon")
    ).label("distance_km")
    valid = and_(VALID_FOR_SEARCH, xrs.c.solar_flare_detected.is_(True)) if flare_only else VALID_FOR_SEARCH
    candidates = select(*columns, distance).where(valid).subquery("candidates")
    sigma = WEIGHT_SIGMA_FRACTION * candidates.c.footprint_radius_km
    weight = func.exp(-(candidates.c.distance_km * candidates.c.distance_km) / (2.0 * sigma * sigma)).label("weight")
    statement = (
        select(candidates, weight)
        .where(candidates.c.distance_km <= candidates.c.footprint_radius_km + bindparam("roi_radius_km"))
        .order_by(weight.desc(), candidates.c.observed_start.desc(), candidates.c.id.desc())
    )
    return statement.limit(bindparam("limit")) if limit is not None else statement


def find_xrs_observations_near(
    engine: Engine,
    lon: float,
    lat: float,
    radius_km: float,
    limit: int | None = None,
    columns=DETAIL_COLUMNS,
    flare_only: bool = False,
) -> list[RowMapping]:
    """Valid XRS observations overlapping the circle of interest (lon, lat, radius_km).

    Each row has the observation's columns plus distance_km (from its boresight point to the
    center of the circle) and weight (see the module docstring). Rows come back in descending
    weight. If supplied, `limit` keeps only the observations that matter most. With `flare_only`,
    observations not flagged as taken during a solar flare are left out."""
    with engine.connect() as connection:
        parameters: dict[str, float | int] = {"lon": lon, "lat": lat, "roi_radius_km": radius_km}
        if limit is not None:
            parameters["limit"] = limit
        result = connection.execute(
            near_observations_statement(columns, limit, flare_only),
            parameters,
        ).mappings()
        return result.all()