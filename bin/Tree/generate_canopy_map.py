"""Write a self-contained interactive HTML map for a projected canopy GeoJSON."""
import argparse
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import yaml
from pyproj import Transformer
from shapely.geometry import mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import transform


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def project_path(value):
    """Resolve relative paths from CityModeller, independent of the Run directory."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def make_map(canopy_geojson, street_xml, output_html, report_path=None):
    canopy_geojson = project_path(canopy_geojson)
    street_xml = project_path(street_xml)
    output_html = project_path(output_html)
    data = json.loads(canopy_geojson.read_text())
    source_crs = data.get('crs', {}).get('properties', {}).get('name', 'EPSG:4326')
    project = Transformer.from_crs(source_crs, 'EPSG:4326', always_xy=True).transform
    canopies = []
    for feature in data['features']:
        geom = transform(project, shape(feature['geometry']))
        props = feature['properties']
        canopies.append({'type': 'Feature', 'geometry': mapping(geom), 'properties': {
            'canopy_id': props.get('canopy_id'),
            'height_m': props.get('height_above_ground_m'),
            'building_uuids': props.get('nearby_building_uuids', []),
        }})
    roads = []
    if street_xml.exists():
        root = ET.parse(street_xml).getroot()
        nodes = {node.attrib['id']: [float(node.attrib['lon']), float(node.attrib['lat'])]
                 for node in root.findall('node')}
        for way in root.findall('way'):
            tags = {tag.attrib['k']: tag.attrib['v'] for tag in way.findall('tag')}
            coordinates = [nodes[node.attrib['ref']] for node in way.findall('nd')
                           if node.attrib['ref'] in nodes]
            if len(coordinates) < 2:
                continue
            if 'highway' in tags:
                roads.append({'type': 'Feature', 'geometry': {
                    'type': 'LineString', 'coordinates': coordinates},
                    'properties': {'name': tags.get('name', '')}})
    report_path = project_path(report_path) if report_path else canopy_geojson.with_name('report.json')
    report = json.loads(report_path.read_text())
    config = report['config']
    selected_ids = set(config.get('building_uuids') or [])
    if not selected_ids:
        raise ValueError('Map requires the building UUIDs used by the pipeline in report.json')
    building_data = json.loads(project_path(report['building_path']).read_text())
    buildings = []
    for feature in building_data['features']:
        identifier = feature['properties'].get(config['building_id_field'])
        if identifier not in selected_ids:
            continue
        geom = shape(feature['geometry'])
        buildings.append({'type': 'Feature', 'geometry': mapping(orient(geom, sign=-1)),
                          'properties': {'building_uuid': identifier}})
    payload = json.dumps({'canopies': canopies, 'roads': roads, 'buildings': buildings},
                         ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    html = TEMPLATE.replace('MAP_DATA_PLACEHOLDER', payload)
    if not roads:
        html = html.replace('Streets: © OpenStreetMap contributors.', 'Street layer unavailable.')
    output_html = Path(output_html)
    output_html.parent.mkdir(parents=True, exist_ok=True)
    output_html.write_text(html, encoding='utf-8')
    return output_html


TEMPLATE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Boverket canopy surfaces</title>
<style>
body{font:16px system-ui,sans-serif;margin:0;background:#f7f8f5;color:#17251e}
header{padding:14px 20px;background:#fff;border-bottom:1px solid #ccd4cc}
h1{font-size:20px;margin:0 0 5px}p{margin:0;color:#47564b}
.controls{display:flex;gap:20px;flex-wrap:wrap;padding:10px 20px;background:#fff}
label{display:flex;align-items:center;gap:5px}input{accent-color:#d77024}
#map{display:block;width:100%;height:76vh;min-height:420px;background:#eaf0e8;touch-action:none}
#detail{padding:10px 20px;background:#fff;min-height:24px}
.road{fill:none;stroke:#9aa9a3;stroke-width:1.6;vector-effect:non-scaling-stroke}
.building{fill:#c3cec7;stroke:#879a8e;stroke-width:.6;vector-effect:non-scaling-stroke}
.canopy{fill:#e88a36;fill-opacity:.55;stroke:#a94d14;stroke-width:.75;vector-effect:non-scaling-stroke;cursor:pointer}
.canopy:hover{fill-opacity:.85;stroke-width:1.5}
</style></head><body>
<header><h1>Boverket canopy surfaces</h1><p>Final convex GeoJSON after 1 m building clearance. Z is height above local ground; building elevation alignment is unverified.</p></header>
<div class="controls"><label><input id="show-canopies" type="checkbox" checked>Canopy surfaces</label><label><input id="show-buildings" type="checkbox" checked>Building footprints</label><label><input id="show-roads" type="checkbox" checked>Streets</label><span id="count"></span></div>
<svg id="map" role="img" aria-label="Interactive street map showing Boverket canopy surfaces and buildings"></svg>
<div id="detail" aria-live="polite">Click a canopy surface to see its ID and height. Drag to pan; scroll to zoom. Building footprints: City Planner (the exact clipping source). Streets: © OpenStreetMap contributors.</div>
<script src="https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js"></script>
<script type="application/json" id="map-data">MAP_DATA_PLACEHOLDER</script>
<script>
const data=JSON.parse(document.getElementById('map-data').textContent),svg=d3.select('#map');
document.getElementById('count').textContent=`${data.canopies.length} surfaces`;
const bounds={type:'FeatureCollection',features:data.canopies};
function draw(){
 const w=svg.node().clientWidth,h=svg.node().clientHeight;
 svg.attr('viewBox',`0 0 ${w} ${h}`).selectAll('*').remove();
 const projection=d3.geoMercator().fitExtent([[35,25],[w-35,h-25]],bounds),path=d3.geoPath(projection),scene=svg.append('g');
 const roads=scene.append('g'),buildings=scene.append('g'),canopies=scene.append('g');
 roads.selectAll('path').data(data.roads).join('path').attr('class','road').attr('d',path);
 buildings.selectAll('path').data(data.buildings).join('path').attr('class','building').attr('d',path);
 canopies.selectAll('path').data(data.canopies).join('path').attr('class','canopy').attr('d',path)
  .on('click',(event,d)=>{document.getElementById('detail').textContent=`${d.properties.canopy_id} · ${d.properties.height_m?.toFixed(1)??'unknown'} m above local ground · linked buildings: ${d.properties.building_uuids.length}`});
 for(const [id,layer] of [['show-canopies',canopies],['show-buildings',buildings],['show-roads',roads]]){
  const input=document.getElementById(id);layer.style('display',input.checked?null:'none');input.onchange=()=>layer.style('display',input.checked?null:'none');
 }
 svg.call(d3.zoom().scaleExtent([1,20]).on('zoom',event=>scene.attr('transform',event.transform)));
}
new ResizeObserver(draw).observe(svg.node());
</script></body></html>'''


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--canopies', help='Final canopy GeoJSON; defaults to the YAML output_dir/07_elevated.geojson')
    parser.add_argument('--streets', default='outputs/canopy_map/osm_context.xml')
    parser.add_argument('--output', help='HTML path; defaults to the YAML output_dir/canopy_map.html')
    parser.add_argument('--report', help='Pipeline report.json; defaults to the canopy GeoJSON folder')
    args = parser.parse_args()
    settings = yaml.safe_load((PROJECT_ROOT / 'Tree/canopy_config.example.yml').read_text())
    result_dir = project_path(settings['output_dir'])
    canopies = args.canopies or result_dir / '07_elevated.geojson'
    output = args.output or result_dir / 'canopy_map.html'
    print(make_map(canopies, args.streets, output, args.report))
