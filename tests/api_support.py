"""Helpers for the API and engine tests: a synthetic forecast store and an OpenAPI contract checker.

The forecast values are synthetic (smooth daily curves); they only need to vary by hour.
"""

import json
import math
from pathlib import Path

import pandas as pd
import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from gotime_data.schema import SITE_COLUMNS, Batch, normalise
from gotime_data.store import write_batch

SPEC_FILE = Path(__file__).resolve().parent.parent / "docs" / "openapi.yaml"
CELLS = {"amsterdam": (52.4, 4.9), "chennai": (13.1, 80.2)}
AIR = {"amsterdam": "cams_eu", "chennai": "cams_global"}


def write_forecast(issue: str, hours: int = 97, locations=("amsterdam", "chennai")) -> None:
    """One complete synthetic cycle per location: ECMWF t2m_c, CAMS pm25_ugm3 (+ birch pollen, Amsterdam)."""
    issue_t = pd.Timestamp(issue, tz="UTC")
    t = pd.date_range(issue_t, periods=hours, freq="h")
    for loc in locations:
        series = {
            ("ecmwf_ifs", "t2m_c"): [10 + 5 * math.sin(2 * math.pi * (x.hour - 9) / 24) for x in t],
            (AIR[loc], "pm25_ugm3"): [12 + 6 * math.cos(2 * math.pi * x.hour / 24) for x in t],
        }
        if loc == "amsterdam":
            series[("cams_eu", "pollen_birch_gm3")] = [float(x.hour % 6) for x in t]
        rows, cycles = [], []
        for (source, var), values in series.items():
            rows.append(
                pd.DataFrame(
                    {
                        "location_id": loc,
                        "valid_time_utc": t,
                        "variable": var,
                        "value": values,
                        "source": source,
                        "kind": "forecast",
                        "issue_time_utc": issue_t,
                        "lead_h": range(hours),
                        "status": "ok",
                        "site_id": f"grid:{source}:{loc}",
                    }
                )
            )
            cycles.append(
                {
                    "source": source,
                    "location_id": loc,
                    "variable": var,
                    "issue_time_utc": issue_t,
                    "publish_time_utc": issue_t + pd.Timedelta(hours=9),
                    "fetched_time_utc": issue_t + pd.Timedelta(hours=10),
                    "n_expected": hours,
                    "n_missing": 0,
                    "complete": True,
                }
            )
        lat, lon = CELLS[loc]
        sites = pd.DataFrame(
            [[f"grid:ecmwf_ifs:{loc}", "nearest land cell", lat, lon, "grid", "ecmwf_ifs"]],
            columns=SITE_COLUMNS,
        )
        batch = Batch(normalise(pd.concat(rows, ignore_index=True)), sites=sites, cycles=pd.DataFrame(cycles))
        write_batch(batch, f"{issue_t:%Y%m%d%H}_{loc}")


class Contract:
    """Validates responses against docs/openapi.yaml (status listed, content type, body schema, headers)."""

    def __init__(self):
        self.spec = yaml.safe_load(SPEC_FILE.read_text())
        self.registry = Registry().with_resource("urn:spec", Resource(self.spec, specification=DRAFT202012))
        self.checked = 0

    def _validator(self, pointer: str) -> Draft202012Validator:
        return Draft202012Validator(
            {"$ref": f"urn:spec#{pointer}"}, registry=self.registry, format_checker=FormatChecker()
        )

    def _deref(self, obj: dict) -> tuple[dict, str | None]:
        ref = obj.get("$ref")
        if not ref:
            return obj, None
        node = self.spec
        for part in ref.removeprefix("#/").split("/"):
            node = node[part]
        return node, ref.removeprefix("#")

    def check(self, method: str, path: str, response) -> None:
        status = response.status_code
        assert response.headers.get("x-request-id"), "every response carries X-Request-ID"
        op = self.spec["paths"].get(path.removeprefix("/v1"), {}).get(method.lower())
        if op is None:  # unknown path or method: still a problem+json
            assert response.headers["content-type"].startswith("application/problem+json")
            self._validator("/components/schemas/Problem").validate(response.json())
            self.checked += 1
            return
        assert str(status) in op["responses"], f"{method} {path}: status {status} not in the spec"
        if status == 304:
            assert not response.content
            self.checked += 1
            return
        resp, ref = self._deref(op["responses"][str(status)])
        base = (
            ref or f"/paths/{path.removeprefix('/v1').replace('/', '~1')}/{method.lower()}/responses/{status}"
        )
        ctype = response.headers["content-type"].split(";")[0]
        assert ctype in resp["content"], f"{method} {path} {status}: content type {ctype} not in the spec"
        self._validator(f"{base}/content/{ctype.replace('/', '~1')}/schema").validate(response.json())
        for name in resp.get("headers", {}):
            if name == "Retry-After":
                assert response.headers.get("retry-after"), f"{status} needs Retry-After"
        self.checked += 1


class ContractClient(TestClient):
    """A TestClient that checks every response against the OpenAPI contract."""

    def __init__(self, app, contract: Contract, **kw):
        super().__init__(app, **kw)
        self.contract = contract

    def request(self, method, url, *args, **kwargs):
        response = super().request(method, url, *args, **kwargs)
        self.contract.check(method, str(url).split("?")[0], response)
        return response


# ---- synthetic prepared stores for /v1/conditions (Argentina) ----
# SYNTHETIC values in the layout of the real stores (gotime-data prepare smn_wrf | cams_global). Used by
# tests/test_conditions.py and written into tests/fixtures/e2e/ for the Newman run (make_snapshot.py).


def _showcase_points() -> dict[str, tuple[float, float]]:
    from gotime_data import showcase

    return {cid: (c["lat"], c["lon"]) for cid, c in showcase.cities().items()}


CITIES_AR = _showcase_points()  # the 11 showcase cities (config/showcase_cities.yaml)
CAMS_LATS = [round(-22.0 - 0.4 * i, 1) for i in range(84)]  # -22.0 .. -55.2, descending as from the ADS
CAMS_LONS = [round(-73.6 + 0.4 * i, 1) for i in range(51)]  # -73.6 .. -53.6
CAMS_SEA_CELL = (-34.8, -58.4)  # made "sea" (lsm 0.3), so Buenos Aires gets the land cell -34.4, -58.4


def synthetic_quality(hours: int) -> dict:
    """The quality record of a synthetic run: passed for every showcase city (the stores are built so)."""
    return {"status": "passed", "hours": hours, "cities": list(CITIES_AR), "synthetic": True}


def synthetic_smn_store(run: pd.Timestamp, centres=None, empty=None) -> None:
    """An SMN WRF store: one 10 x 10 patch of 0.04 deg points around each centre (default: every showcase
    city), stacked along y.

    empty: (city id, variable, leads) -> that variable has no value (NaN) at the city's nearest point in
    those leads, in an otherwise full store (quality gate tests).

    T2 = 20 + (lead % 10) C, HR2 60 %, wind 4 m/s, PP 0.2 mm/h, ACSWDNB growing by 100 W/m2 an hour.
    """
    import h5py
    import numpy as np

    from gotime_data.sources import smn_wrf

    centres = centres or tuple(CITIES_AR.values())
    patches = [
        (
            round(lat, 1) - 0.2 + 0.04 * np.arange(10)[:, None] + 0 * np.arange(10)[None, :],
            round(lon, 1) - 0.2 + 0 * np.arange(10)[:, None] + 0.04 * np.arange(10)[None, :],
        )
        for lat, lon in centres
    ]
    lat = np.vstack([p[0] for p in patches]).astype("float32")
    lon = np.vstack([p[1] for p in patches]).astype("float32")
    leads = np.arange(smn_wrf.MAX_LEAD + 1)
    ones = np.ones((len(leads), *lat.shape), dtype="float32")
    path = smn_wrf.store_path(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    gz = {"compression": "gzip", "compression_opts": 4}
    with h5py.File(path, "w") as f:
        f.attrs.update(
            {
                "missing_leads": np.asarray([], dtype="int32"),
                "run": run.isoformat(),
                "synthetic": 1,
                "quality": json.dumps(synthetic_quality(len(leads))),
            }
        )
        f["lead"] = leads.astype("int32")
        f.create_dataset("lat", data=lat, **gz)
        f.create_dataset("lon", data=lon, **gz)
        fields = {
            "T2": ones * (20 + leads[:, None, None] % 10),
            "HR2": ones * 60,
            "magViento10": ones * 4,
            "PP": ones * 0.2,
            "ACSWDNB": ones * 3600 * 100 * leads[:, None, None],
            "dirViento10": ones * 90,  # wind from the east
            "PSFC": ones * 1005,
        }
        if empty:
            from gotime_data import showcase

            city, var, gap = empty
            i, j, _ = smn_wrf.nearest_point(lat, lon, *showcase.point(city))
            fields[var][list(gap), i, j] = np.nan
        for name, data in fields.items():
            f.create_dataset(name, data=data, **gz)


def cams_forecast(variables: dict[str, float], run: pd.Timestamp, level: bool, lats, lons):
    """A dataset shaped like an ADS CAMS global NetCDF (level-137 longitudes 0..360, as from the ADS)."""
    import numpy as np
    import xarray as xr

    steps = pd.to_timedelta(range(121), unit="h")
    dims = (
        "forecast_period",
        "forecast_reference_time",
        *(("model_level",) if level else ()),
        "latitude",
        "longitude",
    )
    shape = (len(steps), 1, *((1,) if level else ()), len(lats), len(lons))
    coords = {
        "forecast_period": steps,
        "forecast_reference_time": [run.tz_localize(None)],
        "latitude": list(lats),
        "longitude": [lon + 360 for lon in lons] if level else list(lons),
        "valid_time": (("forecast_reference_time", "forecast_period"), [run.tz_localize(None) + steps]),
    }
    if level:
        coords["model_level"] = [137.0]
    return xr.Dataset({k: (dims, np.full(shape, v, dtype="float32")) for k, v in variables.items()}, coords)


def synthetic_cams_store(run: pd.Timestamp) -> None:
    """A CAMS global store for the whole Argentina box plus the CAMS land-sea mask (constant values, zlib)."""
    import numpy as np
    import xarray as xr

    from gotime_data import prepared
    from gotime_data.sources import cams_global

    folder = prepared.store_dir("cams_global") / f"{run:%Y%m%d%H}"
    folder.mkdir(parents=True, exist_ok=True)
    zlib = lambda ds: {v: {"zlib": True, "complevel": 4} for v in ds.data_vars}  # noqa: E731
    sfc = cams_forecast(
        {"pm2p5": 1.2e-8, "pm10": 2e-8, "sp": 101325.0, "t2m": 298.15}, run, False, CAMS_LATS, CAMS_LONS
    )
    lev = cams_forecast({"no2": 2e-8, "go3": 5e-8}, run, True, CAMS_LATS, CAMS_LONS)
    sfc.to_netcdf(folder / "surface.nc", encoding=zlib(sfc))
    lev.to_netcdf(folder / "level137.nc", encoding=zlib(lev))
    (folder / "quality.json").write_text(json.dumps(synthetic_quality(121)))
    lsm = np.ones((len(CAMS_LATS), len(CAMS_LONS)), dtype="float32")
    lsm[CAMS_LATS.index(CAMS_SEA_CELL[0]), CAMS_LONS.index(CAMS_SEA_CELL[1])] = 0.3
    mask = xr.Dataset(
        {"lsm": (("latitude", "longitude"), lsm)}, {"latitude": CAMS_LATS, "longitude": CAMS_LONS}
    )
    target = cams_global.static_lsm_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    mask.to_netcdf(target, encoding=zlib(mask))


def synthetic_climate_cache(points=None) -> None:
    """Climate cache entries (SYNTHETIC percentiles) for the ERA5 cells of the points (default: CITIES_AR)."""
    import json

    from gotime_data import climate

    cache = climate.cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    for lat, lon in points or CITIES_AR.values():
        clat, clon = climate.cell_of(round(lat, 2), round(lon, 2))
        entry = {
            "variable": "daily mean t2m_c, warm season",
            "season": "Nov-Mar",
            "p75_c": 24.9,
            "p90_c": 26.5,
            "p99_c": 29.3,
            "n_days": 3024,
            "first_year": 2006,
            "last_year": 2025,
            "era5_cell_lat": clat,
            "era5_cell_lon": clon,
            "source": "era5",
            "tz": "America/Argentina/Buenos_Aires",
            "synthetic": True,
        }
        climate.cache_file(cache, clat, clon).write_text(json.dumps(entry, indent=1))


def age_prepared_runs(source: str, hours: float = 12) -> None:
    """Move the publish time (mtime) of every prepared run back, as if the runs were published hours ago
    (retention keeps a replaced run for prepared.RETENTION_GRACE_S after its successor was published)."""
    import os
    import time

    from gotime_data import prepared

    t = time.time() - hours * 3600
    for path in prepared.runs(source):
        os.utime(path, (t, t))
