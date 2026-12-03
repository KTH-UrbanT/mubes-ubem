# Local elevation audit — 2026-11-26

**Alignment remains unverified.** EPSG:3006 declares horizontal SWEREF 99 TM,
not a vertical datum. No inspected source establishes RH 2000 for both inputs.
There are multiple local MUBES checkouts; their differing behaviours mean the
actual simulation checkout, configuration and data path must be identified
before a canopy-to-model elevation conversion is applied.

| Inspected path | Finding |
|---|---|
| `Features/Scripts/Generate_CityModeller.py`, `coordination`, lines 168–185 | City Planner footprint XY is projected from 4326 to 3006. Floor Z is explicitly 0; roof Z is `Height`. These are relative building elevations. |
| `Geometry/code/generate_baseline.py`, `heights`, lines 256–262 | Ground comes from median terrain values; roof comes from original surface elevations. No vertical datum conversion is shown. |
| `Geometry/code/model_common.py`, `extrude` and `model_features`, lines 155–206 | Shell floor uses stored ground; top uses ground + building height. This retains terrain-referenced elevations rather than resetting to zero. Named vertical datum is not established by this code. |
| `Geometry/WORKFLOW_MAPPING.md`, Groundheight and 3DForcer/Extruder entries | Documents the corresponding CMP/FME ground sampling and ground + height extrusion. |
| `Geometry/code/identify_trees.py` | Existing canopy producer derives tree height as surface Z minus sampled terrain, and saves ground and height separately. Their aggregation means ground median + height percentile is a representative top, not necessarily the percentile of absolute surface Z. No datum declaration is exported. No point-cloud code was run for this task. |
| `/Users/alizad/PycharmProjects/NewWorking-MUBES-clean-retrofitting/bin/building_geometry/BuildingObject.py`, `getfootprint`, around 435–475 | Reads paired floor/roof Z values into `BlocAlt`/`BlocMaxAlt`. |
| Same file, around 278–290 | Local XY coordinates subtract `RefCoord`. This is separate from vertical normalization. |
| Same file, around 1144 | GeoJSON shading path sets block altitudes to zero when `BuildingElevation` is false. Thus this branch may erase source ground elevations before IDF generation. |
| `/Users/alizad/PycharmProjects/NewWorking-MUBES-clean-retrofitting/bin/eplus/GeomScripts.py`, lines 54–59 | With `BuildingElevation` true, passes block altitude unchanged; otherwise simulation altitude is `BlocAlt[bloc] - min(BlocAlt)`. Plot behaviour differs. |
| Same file, shading functions around 120–145 | Existing wall-shading heights subtract minimum block altitude. These are wall-extrusion paths, not a ready-made canopy conversion. |
| `/Users/alizad/PycharmProjects/NewWorking-MUBES-clean-retrofitting/default/config/DefaultConfig.yml`, line 242 | Default `BuildingElevation: False`; this does not prove the effective setting in any particular run. |
| `/Users/alizad/PycharmProjects/MUBES_4_Dev/bin/eplus/GeomScripts.py`, lines 54–59 | Same conditional altitude behaviour. |
| `/Users/alizad/PycharmProjects/mubes-ubem/bin/eplus/GeomScripts.py`, line 53 | Simulation path subtracts minimum block altitude without that conditional. |
| `/Users/alizad/PycharmProjects/mubes-ubem/bin/building_geometry/BuildingObject.py`, around 847 | GeoJSON shading branch resets block altitudes to zero. |

Therefore an offset **can** be applied during IDF generation, but it is not a
universal fixed offset. For an absolute-elevation building normalized by its
minimum altitude, canopy Z would need the same model origin after datum alignment.
For the Features workflow whose ground is already zero, the original ground
reference must be supplied independently; subtracting its zero `BlocAlt` from an
absolute canopy top would be wrong.

No IDF objects or MUBES source files were changed. The separate optional
`canopy_coordinates.py` function is deliberately not invoked by preprocessing.
