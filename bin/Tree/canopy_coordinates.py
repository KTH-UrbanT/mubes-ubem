"""Optional downstream coordinate conversion; never called by preprocessing.

A constant datum offset is appropriate only when independently established.
Use a surveyed/geodetic transformation externally for spatially varying offsets.
"""
from dataclasses import dataclass
import math
from shapely import get_coordinates, transform


@dataclass(frozen=True)
class CoordinateTransform:
    source_vertical_reference: str
    target_vertical_reference: str
    datum_offset_m: float
    model_origin_z_m: float
    model_origin_x_m: float = 0.0
    model_origin_y_m: float = 0.0
    alignment_verified: bool = False


def to_model_coordinates(polygon, config):
    """Z_model = Z_source + datum_offset - model_origin; XY subtract origin."""
    if not config.alignment_verified or any(v.lower() == 'unknown' or not v for v in
            (config.source_vertical_reference, config.target_vertical_reference)):
        raise ValueError('Confirm both vertical references and alignment before conversion')
    if not all(math.isfinite(v) for v in (config.datum_offset_m, config.model_origin_z_m,
                                         config.model_origin_x_m, config.model_origin_y_m)):
        raise ValueError('Offsets must be finite')
    if not polygon.has_z or not all(math.isfinite(z) for z in get_coordinates(polygon, include_z=True)[:, 2]):
        raise ValueError('Expected finite 3D coordinates')
    return transform(polygon, lambda x, y, z: (x - config.model_origin_x_m,
                                      y - config.model_origin_y_m,
                                      z + config.datum_offset_m - config.model_origin_z_m), include_z=True, interleaved=False)
