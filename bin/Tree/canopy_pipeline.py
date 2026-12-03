"""Canopy-only preprocessing. All geometry calculations use a metric projected CRS."""
from __future__ import annotations

import argparse
import heapq
import json
import math
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import perf_counter

import yaml
from pyproj import CRS, Transformer
from shapely import STRtree, constrained_delaunay_triangles, force_2d, make_valid, transform
from shapely.geometry import Polygon, mapping, shape
from shapely.errors import GEOSException
from shapely.ops import polygonize, unary_union


@dataclass(frozen=True)
class Config:
    canopies: str | None = None
    boverket_coverage: str | None = None
    boverket_height: str | None = None
    building_uuids: list[str] | None = None
    buildings_footprint: str | None = None
    output_dir: str | None = None
    metric_crs: str = 'EPSG:3006'
    canopy_crs: str | None = None
    building_crs: str | None = None
    canopy_id_field: str = 'canopy_id'
    building_id_field: str = '50A_UUID'
    height_field: str = 'tree_height_m'
    ground_field: str = 'ground_elevation_m'
    height_mode: str = 'above_ground'  # or absolute_top
    search_distance_m: float = 50.0
    building_clearance_m: float = 1.0
    search_from: str = 'boundary'  # footprint includes canopies entirely inside buildings
    minimum_area_m2: float = 5.0
    height_difference_m: float = 2.0
    simplify_tolerance_m: float = 1.0
    max_area_change_fraction: float = 0.10
    tolerance_reduction: float = 0.5
    simplify_attempts: int = 12
    fallback_height_m: float = 10.0
    fallback_ground_m: float | None = None
    area_epsilon_m2: float = 1e-7
    canopy_vertical_reference: str = 'unknown'
    building_vertical_reference: str = 'unknown'
    generate_by_building: bool = True
    export_empty_buildings: bool = False
    elevation_alignment: str = 'unverified'

    def __post_init__(self):
        crs = CRS(self.metric_crs)
        if not crs.is_projected or any(abs(a.unit_conversion_factor - 1) > 1e-12 for a in crs.axis_info[:2]):
            raise ValueError('metric_crs must be projected with metre units')
        for name in ('search_distance_m', 'building_clearance_m', 'minimum_area_m2', 'height_difference_m',
                     'simplify_tolerance_m', 'fallback_height_m', 'area_epsilon_m2'):
            if not math.isfinite(getattr(self, name)) or getattr(self, name) < 0:
                raise ValueError(f'{name} must be finite and nonnegative')
        if not 0 <= self.max_area_change_fraction < 1 or not 0 < self.tolerance_reduction < 1:
            raise ValueError('Invalid simplification fractions')
        if self.simplify_attempts < 1 or self.search_from not in ('boundary', 'footprint'):
            raise ValueError('Invalid attempts or search_from')
        if self.height_mode not in ('above_ground', 'absolute_top'):
            raise ValueError('height_mode must be above_ground or absolute_top')
        if self.fallback_ground_m is not None and not math.isfinite(self.fallback_ground_m):
            raise ValueError('fallback_ground_m must be finite')
        # Preprocessing never asserts a datum transformation has been verified.
        if self.elevation_alignment != 'unverified':
            raise ValueError('Alignment must remain unverified in preprocessing')


@dataclass
class Canopy:
    geometry: Polygon
    source_ids: tuple[str, ...]
    sources: tuple[dict, ...]
    building_uuids: tuple[str, ...] = ()
    height_m: float | None = None
    top_m: float | None = None
    flags: tuple[str, ...] = ()
    details: dict = field(default_factory=dict)
    canopy_id: str | None = None


def load_config(path):
    """Load pipeline settings from a YAML or JSON mapping."""
    config_path = Path(path)
    if config_path.suffix.lower() in ('.yml', '.yaml'):
        values = yaml.safe_load(config_path.read_text(encoding='utf-8'))
    elif config_path.suffix.lower() == '.json':
        values = json.loads(config_path.read_text(encoding='utf-8'))
    else:
        raise ValueError('Configuration file must use .yml, .yaml, or .json')
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValueError('Configuration file must contain a key-value mapping')
    return Config(**values)


def polygon_parts(g):
    if g.geom_type == 'Polygon':
        if not g.is_empty:
            yield g
    elif hasattr(g, 'geoms'):
        for child in g.geoms:
            yield from polygon_parts(child)


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def read_geojson(path, explicit_crs, target_crs):
    data = json.loads(Path(path).read_text())
    declared = data.get('crs', {}).get('properties', {}).get('name')
    if explicit_crs and declared and CRS(explicit_crs) != CRS(declared):
        raise ValueError(f'Configured CRS disagrees with {path}')
    # RFC 7946 has WGS84 XY when no legacy CRS member is present.
    source = CRS(explicit_crs or declared or 'EPSG:4326')
    projector = Transformer.from_crs(source, target_crs, always_xy=True).transform
    records, issues = [], []
    for i, f in enumerate(data['features']):
        try:
            g = force_2d(shape(f['geometry'])) if f.get('geometry') else Polygon()
            if source.is_geographic and not g.is_empty:
                a, b, c, d = g.bounds
                if a < -180 or c > 180 or b < -90 or d > 90:
                    raise ValueError('Coordinates outside geographic bounds; specify source CRS')
            g = transform(g, projector, interleaved=False)
            if not g.is_empty and not all(math.isfinite(v) for v in g.bounds):
                raise ValueError('Nonfinite projected coordinates')
            invalid = not g.is_valid
            if invalid:
                g = make_valid(g)
            parts = list(polygon_parts(g))
            if not parts:
                issues.append({'feature_index': i, 'reason': 'empty or nonpolygonal', 'rejected': True})
                continue
            if invalid:
                issues.append({'feature_index': i, 'reason': 'invalid geometry repaired', 'rejected': False})
            records.append((i, f.get('properties') or {}, parts))
        except (TypeError, KeyError, GEOSException) as exc:
            issues.append({'feature_index': i, 'reason': str(exc), 'rejected': True})
    return records, issues, source.to_string()


def resolve_height(props, cfg):
    value, ground = number(props.get(cfg.height_field)), number(props.get(cfg.ground_field))
    flags = []
    if cfg.height_mode == 'absolute_top' and value is not None:
        return value - ground if ground is not None else None, value, flags
    if value is None or (cfg.height_mode == 'above_ground' and value < 0):
        value = cfg.fallback_height_m
        flags.append('fallback_height')
    if ground is None:
        ground = cfg.fallback_ground_m
        flags.append('missing_ground' if ground is None else 'fallback_ground')
    return value, None if ground is None else ground + value, flags


def load_canopies(records, cfg):
    result = []
    seen = set()
    for i, props, parts in records:
        identifier = props.get(cfg.canopy_id_field)
        if identifier is None and 'tree_id' in props:
            identifier = f'legacy_tree_id:{props["tree_id"]}'
        elif identifier is None:
            identifier = f'feature:{i}'
        identifier = str(identifier)
        if identifier in seen:
            raise ValueError(f'Duplicate source canopy identifier: {identifier}')
        seen.add(identifier)
        current_id = f'canopy_{uuid.uuid4()}'
        if identifier.startswith('canopy_'):
            try:
                parsed = uuid.UUID(identifier[7:])
                if parsed.version == 4 and str(parsed) == identifier[7:]:
                    current_id = identifier
            except ValueError:
                pass
        height, top, flags = resolve_height(props, cfg)
        for part in parts:
            result.append(Canopy(part, (identifier,), ({'feature_index': i, 'properties': props},),
                                 height_m=height, top_m=top, flags=tuple(flags), canopy_id=current_id))
    return result


def find_nearby(canopies, buildings, cfg):
    """One index, one search per UUID; retain each canopy part only once."""
    index = STRtree([c.geometry for c in canopies])
    links = {}
    for uuid, footprint in buildings.items():
        query = footprint.boundary if cfg.search_from == 'boundary' else footprint
        for i in index.query(query, predicate='dwithin', distance=cfg.search_distance_m):
            links.setdefault(int(i), set()).add(uuid)
    return [replace(canopies[i], building_uuids=tuple(sorted(ids))) for i, ids in sorted(links.items())]


def remove_small(canopies, cfg):
    return [c for c in canopies if c.geometry.area >= cfg.minimum_area_m2]


def weighted_values(group):
    """Integrate local mean attributes over disjoint overlay cells (overlap counted once)."""
    if len(group) == 1:
        return group[0].height_m, group[0].top_m
    geoms = [c.geometry for c in group]
    index = STRtree(geoms)
    totals = [0., 0.]
    weights = [0., 0.]
    for cell in polygonize(unary_union([g.boundary for g in geoms])):
        hits = index.query(cell.representative_point(), predicate='within')
        if not len(hits):
            continue
        for k, attr in enumerate(('height_m', 'top_m')):
            vals = [getattr(group[int(i)], attr) for i in hits]
            if all(v is not None for v in vals):
                totals[k] += cell.area * sum(vals) / len(vals)
                weights[k] += cell.area
    return tuple(t / w if w else None for t, w in zip(totals, weights))


def merge_overlaps(canopies, cfg):
    n = len(canopies)
    parent = list(range(n))
    members = {i: [i] for i in range(n)}
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    index = STRtree([c.geometry for c in canopies])
    for i, canopy in enumerate(canopies):
        for j in sorted(map(int, index.query(canopy.geometry, predicate='intersects'))):
            if j <= i:
                continue
            a, b = root(i), root(j)
            if a == b:
                continue
            joined = members[a] + members[b]
            # Complete range check prevents a 10->12->14 m transitive merge.
            if any(any(getattr(canopies[k], attr) is None for k in joined) or
                   max(getattr(canopies[k], attr) for k in joined) -
                   min(getattr(canopies[k], attr) for k in joined) > cfg.height_difference_m
                   for attr in ('height_m', 'top_m')):
                continue
            if canopy.geometry.intersection(canopies[j].geometry).area <= cfg.area_epsilon_m2:
                continue
            parent[b] = a
            members[a] = joined
            del members[b]
    result = []
    for indices in members.values():
        group = [canopies[i] for i in indices]
        h, z = weighted_values(group)
        sources = {s['feature_index']: s for c in group for s in c.sources}
        merged = unary_union([c.geometry for c in group])
        merged_id = group[0].canopy_id if len(group) == 1 else f'canopy_{uuid.uuid4()}'
        for part in polygon_parts(merged):
            result.append(Canopy(part, tuple(sorted({v for c in group for v in c.source_ids})),
                tuple(sources.values()), tuple(sorted({v for c in group for v in c.building_uuids})),
                h, z, tuple(sorted({v for c in group for v in c.flags})),
                {'merged_parts': len(group), 'height_weighting': 'disjoint coverage cells; local mean'}, merged_id))
    return result


def simplify_canopies(canopies, cfg):
    result = []
    for c in canopies:
        original = c.geometry
        tolerance = cfg.simplify_tolerance_m
        chosen = original
        for _ in range(cfg.simplify_attempts):
            candidate = original.simplify(tolerance, preserve_topology=True)
            # Symmetric difference also constrains relocation that net area hides.
            if (candidate.is_valid and not candidate.is_empty and
                abs(candidate.area - original.area) / original.area <= cfg.max_area_change_fraction and
                candidate.symmetric_difference(original).area / original.area <= cfg.max_area_change_fraction):
                chosen = candidate
                break
            tolerance *= cfg.tolerance_reduction
        else:
            tolerance = 0.
        result.append(replace(c, geometry=chosen, details={**c.details,
            'simplification_tolerance_m': tolerance, 'area_before_simplification_m2': original.area,
            'area_change_fraction': (chosen.area - original.area) / original.area}))
    return result


def clear_building_footprints(canopies, buildings, cfg):
    """Cut the selected building footprints plus clearance from each canopy."""
    if not canopies or not buildings:
        return canopies
    exclusion = unary_union(list(buildings.values())).buffer(cfg.building_clearance_m)
    index = STRtree([exclusion])
    result = []
    for canopy in canopies:
        cut = (canopy.geometry.difference(exclusion)
               if len(index.query(canopy.geometry, predicate='intersects')) else canopy.geometry)
        parts = [part for part in polygon_parts(cut) if part.area >= cfg.minimum_area_m2]
        for j, part in enumerate(parts):
            changed = not part.equals(canopy.geometry)
            result.append(replace(canopy, geometry=part,
                canopy_id=canopy.canopy_id if not changed and len(parts) == 1 else f'canopy_{uuid.uuid4()}',
                details={**canopy.details, 'clearance_parent_canopy_id': canopy.canopy_id,
                         'clearance_part': j} if changed else canopy.details))
    return result


def is_convex(p):
    return p.geom_type == 'Polygon' and not p.interiors and p.equals(p.convex_hull)


def convex_decompose(p, cfg):
    """Constrained triangles, greedily merged along longest shared edges.

    Already convex polygons bypass triangulation. This is a practical reduction,
    not a guarantee of a globally minimum convex partition.
    """
    if is_convex(p):
        return [p]
    pieces = {i: g for i, g in enumerate(constrained_delaunay_triangles(p).geoms)}
    index = STRtree(list(pieces.values()))
    adjacent = {i: set() for i in pieces}
    queue = []
    def offer(a, b):
        if a > b:
            a, b = b, a
        length = pieces[a].boundary.intersection(pieces[b].boundary).length
        if length > 0:
            adjacent[a].add(b)
            adjacent[b].add(a)
            heapq.heappush(queue, (-length, a, b))
    for i, g in pieces.items():
        for j in index.query(g, predicate='intersects'):
            if int(j) > i:
                offer(i, int(j))
    next_id = len(pieces)
    while queue:
        _, a, b = heapq.heappop(queue)
        if a not in pieces or b not in pieces:
            continue
        merged = pieces[a].union(pieces[b]).simplify(0, preserve_topology=True)
        if not is_convex(merged):
            continue
        neighbors = (adjacent.pop(a) | adjacent.pop(b)) - {a, b}
        del pieces[a], pieces[b]
        k = next_id
        next_id += 1
        pieces[k], adjacent[k] = merged, set()
        for j in sorted(neighbors):
            adjacent[j].difference_update({a, b})
            offer(k, j)
    result = list(pieces.values())
    union = unary_union(result)
    if (union.symmetric_difference(p).area > cfg.area_epsilon_m2 or
        abs(sum(g.area for g in result) - union.area) > cfg.area_epsilon_m2 or
        not all(is_convex(g) and g.is_valid for g in result)):
        raise ValueError('Convex partition failed coverage/nonoverlap validation')
    return result


def decompose_canopies(canopies, cfg):
    result = []
    for i, c in enumerate(canopies):
        parts = convex_decompose(c.geometry, cfg)
        for j, p in enumerate(parts):
            result.append(replace(c, geometry=p,
                canopy_id=c.canopy_id if len(parts) == 1 else f'canopy_{uuid.uuid4()}',
                details={**c.details, 'parent_canopy': i, 'parent_canopy_id': c.canopy_id,
                         'convex_part': j}))
    return result


def assign_elevation(canopies):
    result, rejected = [], []
    for c in canopies:
        if c.top_m is None:
            rejected.append({'source_ids': c.source_ids, 'reason': 'ground elevation unavailable', 'rejected': True})
            continue
        p = Polygon([(x, y, c.top_m) for x, y in c.geometry.exterior.coords])
        result.append(replace(c, geometry=p, flags=tuple(sorted(set(c.flags) | {'elevation_alignment_unverified'}))))
    return result, rejected


def vertices(g):
    return sum(len(p.exterior.coords) - 1 + sum(len(r.coords) - 1 for r in p.interiors)
               for p in polygon_parts(g))


def write_geojson(path, canopies, cfg, building_uuid=None):
    features = []
    for i, c in enumerate(canopies):
        props = {'surface_id': i, 'canopy_id': c.canopy_id, 'source_canopy_ids': c.source_ids,
                 'nearby_building_uuids': c.building_uuids, 'height_above_ground_m': c.height_m,
                 'canopy_top_elevation_m': c.top_m, 'elevation_alignment': cfg.elevation_alignment,
                 'canopy_vertical_reference': cfg.canopy_vertical_reference,
                 'building_vertical_reference': cfg.building_vertical_reference,
                 'flags': c.flags, 'source_attributes': c.sources, **c.details}
        if building_uuid is not None:
            props['building_uuid'] = building_uuid
            props[cfg.building_id_field] = building_uuid
        features.append({'type': 'Feature', 'geometry': mapping(c.geometry), 'properties': props})
    # Legacy projected GeoJSON intentionally used for QGIS and metric MUBES input.
    Path(path).write_text(json.dumps({'type': 'FeatureCollection',
        'crs': {'type': 'name', 'properties': {'name': cfg.metric_crs}},
        'features': features}, indent=2, ensure_ascii=False, allow_nan=False) + '\n')


def run(canopy_path, building_path, output, cfg=Config(), building_uuids=None):
    started = perf_counter()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    br, building_issues, building_crs = read_geojson(building_path, cfg.building_crs, cfg.metric_crs)
    selected = set(building_uuids or cfg.building_uuids or [])
    if cfg.boverket_coverage and not selected:
        raise ValueError('Select building_uuids in the YAML to limit Boverket raster processing')
    grouped = {}
    for _, props, parts in br:
        if cfg.building_id_field not in props:
            raise ValueError(f'Missing building identifier field {cfg.building_id_field}')
        uuid = str(props[cfg.building_id_field])
        if not selected or uuid in selected:
            grouped.setdefault(uuid, []).extend(parts)
    if selected - grouped.keys():
        raise ValueError(f'Building UUIDs not found: {sorted(selected - grouped.keys())}')
    buildings = {k: unary_union(v) for k, v in grouped.items()}
    if cfg.boverket_coverage:
        if not cfg.boverket_height:
            raise ValueError('boverket_height is required with boverket_coverage')
        from boverket_canopies import read_boverket_canopies
        cr = read_boverket_canopies(cfg.boverket_coverage, cfg.boverket_height,
                                    buildings, cfg.search_distance_m)
        canopy_issues, canopy_crs = [], cfg.metric_crs
    else:
        cr, canopy_issues, canopy_crs = read_geojson(canopy_path, cfg.canopy_crs, cfg.metric_crs)
    canopies = load_canopies(cr, cfg)
    report = {'warnings': [
                  'Elevation alignment is unverified; no vertical transformation applied.',
                  'Boverket-only output Z is relative height above local ground when fallback_ground_m is 0.' if cfg.boverket_coverage else 'Search completeness is limited by the spatial coverage of the input canopy file.',
                  'Building links are inherited from original canopies, not re-queried after merging.'
              ], 'config': asdict(cfg), 'canopy_path': str(canopy_path), 'building_path': str(building_path),
              'source_crs': {'canopies': canopy_crs, 'buildings': building_crs},
              'building_count': len(buildings), 'input_canopy_parts': len(canopies),
              'canopy_input_issues': canopy_issues, 'building_input_issues': building_issues,
              'load_seconds': perf_counter() - started, 'steps': []}
    previous = None
    baseline = None
    def record(name, rows, elapsed, rejected=0, invalid=0):
        nonlocal previous, baseline
        t = perf_counter()
        coverage = unary_union([force_2d(c.geometry) for c in rows]).area
        if baseline is None:
            baseline = coverage
        report['steps'].append({'step': name, 'polygons': len(rows),
            'vertices': sum(vertices(c.geometry) for c in rows), 'coverage_area_m2': coverage,
            'area_change_percent': 0 if not previous else 100 * (coverage - previous) / previous,
            'area_change_from_nearby_percent': 0 if not baseline else 100 * (coverage - baseline) / baseline,
            'processing_seconds': elapsed, 'invalid_geometries': invalid,
            'rejected_geometries': rejected,
            'output_invalid_geometries': sum(not c.geometry.is_valid for c in rows)})
        previous = coverage
        write_geojson(output / f'{name}.geojson', rows, cfg)
        report['steps'][-1]['validation_export_seconds'] = perf_counter() - t
    for name, operation in [('01_nearby', lambda x: find_nearby(x, buildings, cfg)),
                            ('02_filtered', lambda x: remove_small(x, cfg)),
                            ('03_merged', lambda x: merge_overlaps(x, cfg)),
                            ('04_simplified', lambda x: simplify_canopies(x, cfg)),
                            ('05_building_clearance', lambda x: clear_building_footprints(x, buildings, cfg)),
                            ('06_convex', lambda x: decompose_canopies(x, cfg))]:
        t, before = perf_counter(), len(canopies)
        canopies = operation(canopies)
        record(name, canopies, perf_counter() - t,
               max(0, before - len(canopies)) if name in ('02_filtered', '05_building_clearance') else
               sum(v['rejected'] for v in canopy_issues) if name == '01_nearby' else 0,
               sum(not v['rejected'] for v in canopy_issues) if name == '01_nearby' else 0)
    t = perf_counter()
    canopies, rejects = assign_elevation(canopies)
    record('07_elevated', canopies, perf_counter() - t, len(rejects))
    report['elevation_rejections'] = rejects
    manifest = {}
    if cfg.generate_by_building:
        # Reuse links from step 1; no repeated canopy processing or spatial searches.
        per_building = {uuid: [] for uuid in buildings}
        for c in canopies:
            for uuid in c.building_uuids:
                per_building[uuid].append(c)
        folder = output / 'by_building'
        folder.mkdir(exist_ok=True)
        from urllib.parse import quote
        for uuid, rows in per_building.items():
            if not rows and not cfg.export_empty_buildings:
                manifest[uuid] = {'path': None, 'polygons': 0}
                continue
            filename = quote(uuid, safe='') + '.geojson'
            write_geojson(folder / filename, rows, cfg, uuid)
            manifest[uuid] = {'path': f'by_building/{filename}', 'polygons': len(rows)}
    report['by_building'] = manifest
    report['total_seconds'] = perf_counter() - started
    (output / 'report.json').write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--canopies', help='Override the canopy path in the config')
    parser.add_argument('--buildings', help='Override the building path in the config')
    parser.add_argument('--output', help='Override the output path in the config')
    parser.add_argument('--config', help='YAML or JSON file; defaults to canopy_config.example.yml beside this script')
    parser.add_argument('--building-uuid', action='append', help='Repeat to select buildings; default all')
    args = parser.parse_args()
    project_root = Path(__file__).resolve().parent.parent
    config_path = Path(args.config) if args.config else Path(__file__).with_name('canopy_config.example.yml')
    cfg = load_config(config_path)
    def project_path(value):
        if value is None:
            return None
        path = Path(value).expanduser()
        return path if path.is_absolute() else project_root / path
    canopies = project_path(args.canopies or cfg.canopies)
    if cfg.boverket_coverage:
        cfg = replace(cfg, boverket_coverage=str(project_path(cfg.boverket_coverage)),
                      boverket_height=str(project_path(cfg.boverket_height)) if cfg.boverket_height else None)
    buildings = project_path(args.buildings or cfg.buildings_footprint)
    output = project_path(args.output or cfg.output_dir)
    if not all((buildings, output)) or (canopies is None and not cfg.boverket_coverage):
        parser.error('Set buildings, output, and either canopies or Boverket raster paths in the YAML')
    report = run(canopies, buildings, output, cfg, args.building_uuid)
    for step in report['steps']:
        print(f"{step['step']}: {step['polygons']} polygons, {step['vertices']} vertices, "
              f"{step['coverage_area_m2']:.3f} m², {step['area_change_percent']:+.3f}%, "
              f"{step['processing_seconds']:.3f} s; rejected={step['rejected_geometries']}")
    print(f"Elevation alignment: UNVERIFIED. Report: {Path(output) / 'report.json'}")


if __name__ == '__main__':
    main()
