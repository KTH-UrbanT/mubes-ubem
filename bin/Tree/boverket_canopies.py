"""Create canopy polygons directly from Boverket coverage and height rasters."""
from pathlib import Path
import uuid

import numpy as np
import rasterio
from pyproj import CRS
from rasterio.features import geometry_mask, shapes
from rasterio.windows import Window, from_bounds, transform as window_transform
from shapely.geometry import shape
from shapely.ops import unary_union


def read_boverket_canopies(coverage_path, height_path, footprints, search_distance_m):
    """Return projected canopy records with height above ground; no terrain input."""
    records = []
    with rasterio.open(coverage_path) as cover, rasterio.open(height_path) as heights:
        if cover.crs != heights.crs or cover.transform != heights.transform or cover.shape != heights.shape:
            raise ValueError('Boverket coverage and height rasters must have the same grid and CRS')
        if not CRS(cover.crs).is_projected or abs(cover.res[0] - 1) > 1e-9:
            raise ValueError('Expected projected Boverket canopy raster with 1 m pixels')
        # Read only the region around selected buildings, once per raster.
        region = unary_union(list(footprints.values())).buffer(search_distance_m)
        left, bottom, right, top = region.bounds
        window = from_bounds(left, bottom, right, top, cover.transform).round_offsets().round_lengths()
        pixels = cover.read(1, window=window, boundless=True, fill_value=0)
        height_dm = heights.read(1, window=window, boundless=True, fill_value=65535)
        grid = window_transform(window, cover.transform)
        inside = geometry_mask([region.__geo_interface__], out_shape=pixels.shape, transform=grid, invert=True)
        valid = (pixels == 1) & inside
        for geometry, value in shapes(valid.astype('uint8'), mask=valid, transform=grid):
            if value != 1:
                continue
            polygon = shape(geometry)
            xmin, ymin, xmax, ymax = polygon.bounds
            local_window = from_bounds(xmin, ymin, xmax, ymax, grid).round_offsets().round_lengths()
            row = max(0, int(local_window.row_off))
            col = max(0, int(local_window.col_off))
            row_end = min(pixels.shape[0], row + max(1, int(local_window.height)))
            col_end = min(pixels.shape[1], col + max(1, int(local_window.width)))
            local = geometry_mask([geometry], out_shape=(row_end - row, col_end - col),
                                  transform=window_transform(Window(col, row, col_end - col, row_end - row), grid),
                                  invert=True)
            samples = height_dm[row:row_end, col:col_end][local & valid[row:row_end, col:col_end]]
            samples = samples[(samples >= 5) & (samples <= 450) & (samples != 65535)]
            canopy_height = float(np.median(samples) / 10) if len(samples) else None
            records.append((len(records), {
                'canopy_id': f'canopy_{uuid.uuid4()}',
                'tree_height_m': canopy_height,
                'ground_elevation_m': None,
                'source': 'Boverket tree coverage and continuous tree height rasters',
                'height_reference': 'above_local_ground',
            }, [polygon]))
    return records
