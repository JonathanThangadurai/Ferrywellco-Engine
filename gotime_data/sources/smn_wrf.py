"""SMN WRF: the Argentine weather service's 4 km forecast over southern South America (no key).

Public bucket smn-ar-wrf (AWS us-west-2). Runs 00/06/12/18 UTC, one NetCDF (CF) file per forecast hour,
0-72 h, on a Lambert conformal grid of 1249 x 999 points with 2-D lat/lon arrays. The domain covers
Argentina, Chile, Uruguay, Paraguay and parts of Bolivia and Brazil. T2 and magViento10 are debiased by
SMN against surface stations (raw model values when that step fails). Licence: CC BY 2.5 Argentina.
Layout and variables: docs/data-sources.md section 11.

fetch(): for each location inside the domain, find the nearest grid point once (from the lat/lon arrays
of the step-0 file), then read only a 3 x 3 window around it from every hourly file, by HTTP range
requests through a small block cache (RangeFile). A whole field is never downloaded on purpose; the bytes
actually read per cycle are logged and kept in the manifest, because they depend on SMN's chunking.

to_points(): canonical rows at the centre point. T2, HR2 and magViento10 are instant values at the file
time. PP is the sum over the hour ending at the file time, and ACSWDNB is accumulated since the run
start; both are stored at the START of their hour, as for KNMI and ERA5.
"""

import io
import logging
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import xarray as xr

from .. import convert, grid
from ..config import locations
from ..schema import SITE_COLUMNS, Batch
from ._common import batch_dir, cycle_rows, now_utc, read_manifest, rows, utc, write_manifest
from .ecmwf import get_with_retry

log = logging.getLogger(__name__)

NAME = "smn_wrf"
BASE_URL = "https://smn-ar-wrf.s3.us-west-2.amazonaws.com"
MAX_LEAD = 72
VARIABLES = ["T2", "HR2", "magViento10", "PP", "ACSWDNB"]
# Grid spacing is about 4 km, so the nearest point of a location inside the domain is at most ~3 km away.
MAX_CELL_DISTANCE_KM = 5.0
WINDOW = 1  # points on each side of the centre point (3 x 3 window)
BLOCK_SIZE = 1 << 20  # 1 MiB per range request
ATTRIBUTION = "Servicio Meteorologico Nacional (SMN-Arg), WRF deterministic forecast, CC BY 2.5 AR"


class OutsideDomain(ValueError):
    """The location is not covered by the SMN WRF grid."""


def file_path(run: pd.Timestamp, lead: int) -> str:
    """Path of one hourly file below the bucket root."""
    return f"/DATA/WRF/DET/{run:%Y/%m/%d/%H}/WRFDETAR_01H_{run:%Y%m%d}_{run:%H}_{lead:03d}.nc"


class RangeFile(io.RawIOBase):
    """A read-only file over HTTP: reads are served from 1 MiB blocks fetched with Range requests.

    h5netcdf/h5py read a NetCDF4 file by seeking around in it, so only the header, the index and the
    chunks of our variables and window are fetched, not the whole file.
    """

    def __init__(self, http: httpx.Client, url: str):
        self.http, self.url = http, url
        head = http.head(url)
        head.raise_for_status()
        self.size = int(head.headers["content-length"])
        self.pos, self.blocks, self.bytes_read = 0, {}, 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.pos, io.SEEK_END: self.size}[whence]
        self.pos = max(0, base + offset)
        return self.pos

    def _block(self, n: int) -> bytes:
        if n not in self.blocks:
            start, end = n * BLOCK_SIZE, min(self.size, (n + 1) * BLOCK_SIZE) - 1
            data = get_with_retry(self.http, self.url, {"Range": f"bytes={start}-{end}"}).content
            self.blocks[n] = data
            self.bytes_read += len(data)
        return self.blocks[n]

    def readinto(self, buffer) -> int:
        n = min(len(buffer), self.size - self.pos)
        if n <= 0:
            return 0
        out, pos = bytearray(), self.pos
        while len(out) < n:
            block, offset = divmod(pos, BLOCK_SIZE)
            chunk = self._block(block)[offset : offset + n - len(out)]
            out += chunk
            pos += len(chunk)
        buffer[:n] = out
        self.pos += n
        return n


def latest_run(http: httpx.Client, now=None) -> pd.Timestamp:
    """Newest run whose last hourly file is in the bucket (runs every 6 h; look back 48 h)."""
    base = pd.Timestamp(now or now_utc()).floor("6h")
    for k in range(9):
        run = base - pd.Timedelta(hours=6 * k)
        if http.head(BASE_URL + file_path(run, MAX_LEAD)).status_code == 200:
            return run
    raise RuntimeError("no complete SMN WRF run found in the last 48 h")


def nearest_point(lat2d, lon2d, lat: float, lon: float) -> tuple[int, int, float]:
    """(y index, x index, distance in km) of the grid point nearest to lat/lon."""
    dist = grid.distance_km(lat, lon, np.asarray(lat2d), np.asarray(lon2d))
    i, j = np.unravel_index(int(np.nanargmin(dist)), dist.shape)
    return int(i), int(j), float(dist[i, j])


def window(ds: xr.Dataset, i: int, j: int) -> xr.Dataset:
    """Our variables in a (2 WINDOW + 1)^2 window around (i, j), clipped at the grid edge."""
    ys = slice(max(0, i - WINDOW), min(ds.sizes["y"], i + WINDOW + 1))
    xs = slice(max(0, j - WINDOW), min(ds.sizes["x"], j + WINDOW + 1))
    keep = [v for v in VARIABLES if v in ds] + ["lat", "lon"]
    part = ds[keep].isel(y=ys, x=xs).load()
    return part.squeeze("time", drop=True) if "time" in part.dims else part


def open_remote(http: httpx.Client, run: pd.Timestamp, lead: int) -> tuple[xr.Dataset, RangeFile]:
    f = RangeFile(http, BASE_URL + file_path(run, lead))
    return xr.open_dataset(f, engine="h5netcdf", decode_times=False), f


def fetch(now=None, max_lead: int = MAX_LEAD) -> Path:
    """Read the newest run at every location inside the domain. Returns the raw batch folder."""
    with httpx.Client(timeout=120, follow_redirects=True) as http:
        run = latest_run(http, now)
        out = batch_dir(NAME, f"{run:%Y%m%d%H}")
        ds0, f0 = open_remote(http, run, 0)
        with ds0:
            lat2d, lon2d = ds0["lat"].values, ds0["lon"].values
        points = {}
        for loc_id, loc in locations().items():
            i, j, dist = nearest_point(lat2d, lon2d, loc["lat"], loc["lon"])
            if dist > MAX_CELL_DISTANCE_KM:
                log.info("SMN WRF: %s is outside the domain (nearest point %.0f km)", loc_id, dist)
                continue
            points[loc_id] = (i, j, dist)
        if not points:
            raise OutsideDomain("no location is inside the SMN WRF domain")
        bytes_read, missing, parts = f0.bytes_read, [], {loc_id: [] for loc_id in points}
        for lead in range(max_lead + 1):
            try:
                ds, f = open_remote(http, run, lead)
            except (httpx.HTTPError, OSError) as exc:
                log.error("SMN WRF %s lead %d missing: %s", run, lead, exc)
                missing.append(lead)
                continue
            with ds:
                for loc_id, (i, j, _) in points.items():
                    parts[loc_id].append(window(ds, i, j).expand_dims(lead=[lead]))
            bytes_read += f.bytes_read
        for loc_id, (i, j, dist) in points.items():
            if parts[loc_id]:
                merged = xr.concat(parts[loc_id], dim="lead")
                merged.attrs |= {"centre_y": i, "centre_x": j, "distance_km": round(dist, 2)}
                merged.attrs |= {"window_y0": max(0, i - WINDOW), "window_x0": max(0, j - WINDOW)}
                merged.to_netcdf(out / f"{loc_id}.nc", engine="h5netcdf")
    log.info("SMN WRF %s: %.1f MB read for %d location(s)", run, bytes_read / 1e6, len(points))
    write_manifest(
        out,
        {
            "source": NAME,
            "issue_time_utc": run,
            "publish_time_utc": None,
            "fetched_time_utc": now_utc(),
            "leads": list(range(max_lead + 1)),
            "missing_steps": missing,
            "bytes_read": bytes_read,
            "locations": sorted(points),
        },
    )
    return out


def centre(ds: xr.Dataset) -> tuple[int, int]:
    """Position of the centre point inside the stored window."""
    return ds.attrs["centre_y"] - ds.attrs["window_y0"], ds.attrs["centre_x"] - ds.attrs["window_x0"]


def centre_series(ds: xr.Dataset, var: str, run: pd.Timestamp, leads) -> pd.Series:
    """Values at the centre point, indexed by the file's valid time (run + lead hours)."""
    cy, cx = centre(ds)
    values = ds[var].isel(y=cy, x=cx).reindex(lead=leads)
    index = pd.DatetimeIndex([run + pd.Timedelta(hours=int(h)) for h in leads])
    return pd.Series(np.asarray(values.values, dtype="float64"), index=index)


def to_points(raw: Path) -> Batch:
    """Canonical rows, the chosen point per location, and cycle records."""
    manifest = read_manifest(raw)
    run = utc(manifest["issue_time_utc"])
    leads = manifest.get("leads", list(range(MAX_LEAD + 1)))
    frames, sites = [], []
    for loc_id, loc in locations().items():
        path = raw / f"{loc_id}.nc"
        if not path.exists():
            continue
        with xr.open_dataset(path, engine="h5netcdf") as ds:
            site_id = f"grid:{NAME}:{loc_id}"
            cy, cx = centre(ds)
            plat, plon = float(ds["lat"][cy, cx]), float(ds["lon"][cy, cx])
            note = f"nearest grid point to {loc['lat']}, {loc['lon']} ({ds.attrs['distance_km']} km)"
            sites.append([site_id, note, plat, plon, "grid", NAME])
            instant = {"T2": "t2m_c", "HR2": "rh2m_pct", "magViento10": "wind10m_ms"}
            for var, name in instant.items():
                values = centre_series(ds, var, run, leads)
                frames.append(rows(loc_id, name, values, "ok", NAME, "forecast", run, site_id))
            hour = pd.Timedelta(hours=1)
            pp = centre_series(ds, "PP", run, leads).iloc[1:]  # lead 0 has no hour behind it
            pp.index = pp.index - hour
            frames.append(rows(loc_id, "precip_mm", pp, "ok", NAME, "forecast", run, site_id))
            sw = convert.deaccumulate(centre_series(ds, "ACSWDNB", run, leads)).iloc[1:]
            sw.index = sw.index - hour
            frames.append(
                rows(loc_id, "ssrd_wm2", sw, "ok", NAME, "forecast", run, site_id, "hourly mean of ACSWDNB")
            )
    hourly = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    return Batch(hourly, pd.DataFrame(sites, columns=SITE_COLUMNS), cycle_rows(hourly, manifest))
