# Canopy polygon preprocessing

Click Run on `src/canopy_pipeline.py` in PyCharm to use the YAML file beside it.
You can also run from the CityModeller root with the existing environment (Shapely >=2.1,
GEOS >=3.10, pyproj). No point clouds, rasters, EnergyPlus objects, or MUBES
installation are needed. Scripts are independent of the existing workflows.

```bash
venv/bin/python src/canopy_pipeline.py
```

The YAML file sets the canopy input, building input, and output folder. Relative
paths are resolved from the CityModeller project folder. Command-line
`--canopies`, `--buildings`, and `--output` options can override those paths.
Add `--building-uuid UUID` to select one building; repeat it for more buildings.
Omit it to search all buildings.
Use a fresh output directory for each run: existing unrelated/stale files are not
removed. `report.json` is the authoritative manifest of the current run.
All `Config` fields can be set in the commented YAML configuration. JSON remains
supported for compatibility. For another dataset,
set the actual attribute mappings and source CRS rather than copying this example.
The current reader accepts polygonal GeoJSON, including MultiPolygons. It is not
a 3D building-shell reader: provide building footprints, not wall/roof faces.

## Outputs and statistics

- `01_nearby.geojson`: repaired input parts within the search distance.
- `02_filtered.geojson`: individual polygon parts meeting the area threshold.
- `03_merged.geojson`: overlapping, height-compatible groups.
- `04_simplified.geojson`: adaptive topology-preserving simplification.
- `05_building_clearance.geojson`: canopy polygons clipped outside building footprints plus the configured clearance.
- `06_convex.geojson`: convex partition of each clipped polygon.
- `07_elevated.geojson`: horizontal XYZ preview surfaces.
- `by_building/<UUID>.geojson`: final surfaces with scalar `building_uuid` and
  `50A_UUID` (or the configured building ID field), when `generate_by_building` is true.
- `report.json`: union coverage, polygon and vertex counts, area changes versus
  previous stage and nearby baseline, processing/validation/export timings,
  invalid/repaired/rejected records, configuration, paths and building manifest.

The outputs use **legacy projected GeoJSON with an explicit CRS member** for QGIS
and metric geometry consumers; they are not RFC 7946 longitude/latitude GeoJSON.
Vertices exclude repeated ring closure but include hole vertices. Coverage is
always the XY union, including for overlapping surfaces at different heights.
Step 1 repairs invalid inputs before indexing; rejected and repaired inputs are
reported there. Step 2 counts rejected polygon parts. Step 6 rejects parts with
unknown ground rather than silently placing them at zero. Those remain visible
in the previous five exports. Missing canopy height uses a flagged 10 m fallback;
missing ground can use an explicitly configured `fallback_ground_m`.
Original properties, including all elevation fields, are retained in
`source_attributes`; `source_canopy_ids` retains the original IDs. Features
without IDs receive a stable input-index ID. Flattened scalar fields support
QGIS inspection; provenance lists are JSON arrays.

## Algorithms and limitations

A single canopy STRtree is reused across buildings, and each selected canopy part
is processed once. The default distance is to the building **boundary** as
requested; `search_from: footprint` also includes canopies deep inside large
footprints. No buffer polygons are needed. UUID associations refer to original
nearby canopies; merged/decomposed parts inherit the union of these associations,
so some resulting parts can be farther than the search radius. Per-building
files are references/copies of the same processed surfaces, not independent
preprocessing runs. Empty files are omitted unless `export_empty_buildings` is true.
Indexes, resolved elevations and associations are cached in memory for the run;
there is no persistent cross-run cache with potentially stale source data.

Merge edges require positive area overlap, not mere touching. Both the full
height-above-ground range and full absolute-top range of a group must fit the
height threshold; this prevents transitive height chains and merges across
strong terrain changes. Missing either value prevents merging. An exact planar
overlay supplies disjoint area cells; each cell contributes its area times the
mean of its covering source heights. This avoids counting overlapping ground
coverage multiple times in the representative height. Groups at different
heights intentionally retain their overlapping XY coverage.

Simplification bounds both net area difference and symmetric-difference area
against the original polygon. Tolerance is reduced until accepted; exhausting
attempts retains the original. This is a shape/area approximation, not a solar
shading simulation or a guarantee on irradiance error. Neighbouring polygons
are simplified independently. Convex partition nonoverlap and coverage checks
apply **within each simplified canopy**, not across distinct canopy layers.

Convex inputs are unchanged. Concave inputs use constrained Delaunay triangles
that respect boundaries and holes, then greedily merge adjacent pieces along
long shared edges whenever their union is convex. Collinear vertices are removed
on merged pieces. This avoids exporting a triangle-only mesh but does not promise
a globally minimum convex partition. Each partition is checked for convexity,
validity, coverage preservation and absence of positive-area overlaps.
Large, densely overlapping groups can make the exact height overlay expensive;
large concave crowns can make convex merging expensive. Coverage statistics also
require unions, whose timing is separated from the core stage timing.

Shapely references: [STRtree](https://shapely.readthedocs.io/en/stable/strtree.html)
and [constrained triangulation](https://shapely.readthedocs.io/en/stable/reference/shapely.constrained_delaunay_triangles.html).

## Inspected inputs and elevation references

The current example configuration reads Boverket's Stockholm tree-cover and
tree-height rasters and selects the UUIDs listed in its YAML file.
Its output Z is height above local ground because Boverket supplies no ground
elevation; it is not an absolute building-aligned elevation. The older
`outputs/trees_34_buildings_20m.geojson` has 60
**unverified candidate crowns** with legacy `tree_id`, `tree_height_m` and
`ground_elevation_m`; its XY coordinates are longitude/latitude. The existing
producer `Geometry/code/identify_trees.py` confirms height is above ground and
exports WGS84. This pipeline only consumes those existing polygons.
The source was already selected within 20 m of 34 buildings: a new 50 m query
cannot recover crowns absent from that source. Supply a spatially complete
canopy dataset for a complete 50 m neighbourhood.

The City Planner footprint file has 84,256 features, longitude/latitude XY,
`50A_UUID`, and no Z coordinates. The example reprojects both inputs to EPSG:3006.
The local `tradtackning_tatorter_och_deso.gpkg` contains settlement/DeSO tree-cover
summary layers and no per-canopy height/ground fields; it was not substituted
for individual crowns.

See [ELEVATION_AUDIT.md](ELEVATION_AUDIT.md) for the inspected CMP/MUBES code paths.
Preprocessing stores `Z = ground_elevation_m + tree_height_m` in the **source's
unverified elevation reference**, without a vertical datum correction or a local
model offset. `height_mode: absolute_top` supports datasets whose height field
already represents absolute top elevation. Original attributes are preserved.
`canopy_coordinates.py` supplies a separate, opt-in conversion function:

```python
from src.canopy_coordinates import CoordinateTransform, to_model_coordinates
# Only after establishing source/target datums and the actual MUBES model origin:
settings = CoordinateTransform(
    source_vertical_reference='confirmed source datum',
    target_vertical_reference='confirmed building datum',
    datum_offset_m=0, model_origin_z_m=25,
    model_origin_x_m=670000, model_origin_y_m=6580000,
    alignment_verified=True,
)
local_polygon = to_model_coordinates(preview_polygon, settings)
```

Offsets above are illustrative, not site values. Conversion never runs implicitly.
It applies Z_source + datum_offset - model_origin_z and subtracts XY model origin.
A constant datum offset is not a substitute for a spatially varying geodetic
transformation. The preprocessing exports always remain flagged unverified.

Run validation with `venv/bin/python -m unittest discover -s tests -v`.
