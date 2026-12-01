"""
Build a Euclidean distance heatmap from walked coordinates.

Loads all 5-decimal lat/long parquet files, builds a grid, and computes
the Euclidean distance from each grid cell to the nearest walked location.
Renders as a heatmap and saves as PNG.
"""

import argparse
import json
import urllib.request
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap, BoundaryNorm
from scipy import ndimage
from shapely.geometry import shape, LineString, MultiLineString
from shapely import contains_xy
import glob
from pathlib import Path
from matplotlib.collections import LineCollection
from matplotlib.patches import Circle, Ellipse, Patch
import squadrats
import ct_outline
import coverage_bands
import grid_extent

# Configuration
LAT_STEP = 0.0012  # Latitude grid spacing (3:4 lat:lon ratio, ~438 ft cells)
LON_STEP = 0.0016  # Longitude grid spacing (3:4 lat:lon ratio, ~439 ft cells)
MILES_PER_DEGREE_LAT = 69.17  # Constant everywhere
MILES_PER_DEGREE_LON = 52.0   # At CT's latitude (~41-42°N)
CT_BBOX = {
    'lat_min': 41.00,
    'lat_max': 42.05,
    'lon_min': -73.73,
    'lon_max': -71.79,
}

BOUNDARY_URL = (
    "https://raw.githubusercontent.com/PublicaMundi/"
    "MappingAPI/master/data/geojson/us-states.json"
)
BOUNDARY_CACHE = "ct_boundary.json"

TOWNS_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/"
    "10m_cultural/ne_10m_admin_2_counties_lakes.zip"
)
TOWNS_CACHE = "ct_towns.json"
TOWN_BOUNDARIES_CSV = "town_boundaries.csv"

# Output
OUTPUT_PNG = "heatmap.png"


def get_ct_boundary(source="shoreline"):
    """The Connecticut outline used to clip the grid and the squadrat tiles.

    Defaults to the shoreline-clipped town outlines. The old 16-vertex state
    polygon straight-lines the entire coast; against the real outlines it
    wrongly claimed 31 tiles sitting in no Connecticut town and hid 127 that
    do. See ct_outline for the other choices.
    """
    geom = ct_outline.ct_outline(source)
    print(f"Boundary: {source} outline, {geom.geom_type}, area {geom.area:.4f} deg^2")
    return geom


def download_state_boundary():
    """Refresh ct_boundary.json from the PublicaMundi us-states file."""
    print("Downloading US states GeoJSON...")
    with urllib.request.urlopen(BOUNDARY_URL) as resp:
        data = json.loads(resp.read().decode())

    for feature in data['features']:
        if feature['properties']['name'] == 'Connecticut':
            geom = feature['geometry']
            with open(BOUNDARY_CACHE, 'w') as f:
                json.dump(geom, f)
            print(f"Cached CT boundary to {BOUNDARY_CACHE}")
            return shape(geom)

    raise ValueError("Connecticut not found in GeoJSON")


def get_town_boundaries():
    """
    Load town boundaries and classify as walked/unwalked.

    Returns:
        walked_lines: list of (coords) for walked boundaries
        unwalked_lines: list of (coords) for unwalked boundaries
    """
    if not Path(TOWN_BOUNDARIES_CSV).exists():
        print(f"Warning: {TOWN_BOUNDARIES_CSV} not found. Skipping town boundaries.")
        return [], []

    if not Path("ct_towns.geojson").exists():
        print("Note: ct_towns.geojson not found. To add town boundaries:")
        print("  1. Download Connecticut town boundaries as GeoJSON")
        print("  2. Save as ct_towns.geojson in src/plotmap/")
        print("  3. Re-run this script")
        return [], []

    # Load town boundaries from GeoJSON
    print("Loading town boundaries from ct_towns.geojson...")
    with open("ct_towns.geojson", 'r') as f:
        towns_geojson = json.load(f)

    # Parse town geometries
    towns = {}
    for feature in towns_geojson.get('features', []):
        name = feature['properties'].get('name', '').strip()
        geom = shape(feature['geometry'])
        if name:
            towns[name] = geom

    print(f"Loaded {len(towns)} towns")

    # Load town boundary pairs and their crossed status
    bounds_df = pd.read_csv(TOWN_BOUNDARIES_CSV)
    walked_lines = []
    unwalked_lines = []

    for _, row in bounds_df.iterrows():
        town1 = row['Town1'].strip()
        town2 = row['Town2'].strip()
        crossed = row['crossed']

        if town1 not in towns or town2 not in towns:
            continue

        # Get intersection boundary
        geom1 = towns[town1]
        geom2 = towns[town2]

        try:
            # Get the boundary line(s) between the two towns
            boundary = geom1.boundary.intersection(geom2.boundary)

            if boundary.is_empty:
                continue

            # Extract coordinates from boundary
            if hasattr(boundary, 'geoms'):  # MultiLineString
                for line in boundary.geoms:
                    coords = list(line.coords)
                    if crossed:
                        walked_lines.append(coords)
                    else:
                        unwalked_lines.append(coords)
            else:  # LineString
                coords = list(boundary.coords)
                if coords:
                    if crossed:
                        walked_lines.append(coords)
                    else:
                        unwalked_lines.append(coords)
        except Exception as e:
            pass  # Skip problematic boundaries

    print(f"Found {len(walked_lines)} walked town boundaries")
    print(f"Found {len(unwalked_lines)} unwalked town boundaries")

    return walked_lines, unwalked_lines


def snap_coordinates(walked):
    """Round a walked frame to the 0.0001-degree lattice and de-duplicate."""
    out = pd.DataFrame({'lat': np.round(walked['lat'], 4),
                        'lon': np.round(walked['lon'], 4)})
    return out.drop_duplicates(subset=['lat', 'lon']).reset_index(drop=True)


def load_walked_coordinates(snap=True):
    """Every walked coordinate from the monthly parquet files, de-duplicated.

    snap=True rounds to the nearest 0.0001 degree first, which collapses 6.9M
    distinct points to 1.8M. That is what the distance grid wants: its cells
    are 0.0012 x 0.0016 degrees, so the rounding cannot move a point out of its
    own cell, and the 4x smaller frame is 4x less to walk in build_distance_grid.

    snap=False keeps the coordinates as recorded. Squadrat callers need this.
    A z14 tile boundary can fall anywhere, so rounding CAN carry a point across
    one: a single GPS fix 2.4 m inside the north-east corner of tile 4915/6118
    in Ledyard rounded diagonally into its neighbour, and the map then showed
    ground that had been walked as an unwalked square.
    """
    parquet_files = sorted(glob.glob("../../data/lat_long.5.*.parquet"))

    print(f"Loading {len(parquet_files)} parquet files...")
    dfs = []
    for pf in parquet_files:
        df = pd.read_parquet(pf)
        dfs.append(df)

    combined = pd.concat(dfs, ignore_index=True)

    if snap:
        # Vectorised; the old per-value .apply() cost a minute on 7M rows.
        combined['lat'] = np.round(combined['lat'], 4)
        combined['lon'] = np.round(combined['lon'], 4)

    combined = combined.drop_duplicates(subset=['lat', 'lon']).reset_index(drop=True)

    print(f"Total unique walked coordinates: {len(combined)}")
    return combined


def build_distance_grid(walked_coords, ct_boundary, metric=False):
    """
    Build a grid where each cell contains Euclidean distance to nearest walk.
    Uses 3:4 latitude:longitude ratio for square-ish cells.

    Returns:
        distance_grid: 2D array of distances in miles (np.nan outside CT)
        extent: [west, east, south, north] cell EDGES, for imshow
    """
    lat_min, lat_max = CT_BBOX['lat_min'], CT_BBOX['lat_max']
    lon_min, lon_max = CT_BBOX['lon_min'], CT_BBOX['lon_max']

    # Grid dimensions using 3:4 latitude:longitude ratio
    rows = int(round((lat_max - lat_min) / LAT_STEP)) + 1
    cols = int(round((lon_max - lon_min) / LON_STEP)) + 1

    print(f"Grid dimensions: {rows} rows × {cols} cols (using 3:4 lat:lon ratio)")

    # Create walked mask: True where we walked, False elsewhere
    walked_mask = np.zeros((rows, cols), dtype=bool)

    for _, row in walked_coords.iterrows():
        lat, lon = row['lat'], row['lon']
        r = int(round((lat - lat_min) / LAT_STEP))
        c = int(round((lon - lon_min) / LON_STEP))
        if 0 <= r < rows and 0 <= c < cols:
            walked_mask[r, c] = True

    print(f"Walked cells marked: {walked_mask.sum()}")

    # Compute Euclidean distance from each unwalked cell to nearest walked cell
    # distance_transform_edt expects 1=background, 0=feature
    # So we invert: True (walked) -> 0 (feature), False (unwalked) -> 1 (background)
    # Use sampling to account for different lat/lon grid steps and mile conversions
    sampling = [LAT_STEP * MILES_PER_DEGREE_LAT, LON_STEP * MILES_PER_DEGREE_LON]
    distance_grid = ndimage.distance_transform_edt(~walked_mask, sampling=sampling).astype(float)

    if metric:
        print(f"Distance range: {distance_grid.min() * coverage_bands.METERS_PER_MILE:.0f} "
              f"to {distance_grid.max() * coverage_bands.METERS_PER_MILE:.0f} m")
    else:
        print(f"Distance range: {distance_grid.min():.2f} to {distance_grid.max():.2f} miles")

    # Mask to CT boundary
    # Create lat/lon coordinate arrays for each grid cell using appropriate steps
    lats = np.arange(rows) * LAT_STEP + lat_min
    lons = np.arange(cols) * LON_STEP + lon_min

    lon_grid, lat_grid = np.meshgrid(lons, lats)

    # Point-in-polygon check for all grid cells
    inside_ct = contains_xy(ct_boundary, lon_grid.ravel(), lat_grid.ravel())
    inside_ct = inside_ct.reshape(distance_grid.shape)

    # Set cells outside CT to NaN
    distance_grid[~inside_ct] = np.nan

    # Cell edges, not the bbox this grid was cut from: rows/cols come from a
    # rounded division, so the last cell center is not lon_max/lat_max.
    extent = grid_extent.cell_extent(lon_min, lat_min, cols, rows,
                                     LON_STEP, LAT_STEP)
    return distance_grid, extent


def grid_cells_to_miles(distance_miles):
    """Pass-through function for distance values already in miles.

    The distance_transform_edt now uses sampling parameter with the 3:4 lat:lon ratio,
    so distances are already computed in miles. This function is kept for compatibility.
    """
    return distance_miles


def find_towns_with_largest_holes(distance_grid, ct_bbox=CT_BBOX, min_hole_miles=1.0, metric=False):
    """Find towns with largest maximum distances (biggest unwalked holes)."""
    if not Path("ct_towns.geojson").exists():
        print("Note: ct_towns.geojson not found. Skipping town analysis.")
        return

    print("Analyzing towns for largest unwalked holes...")
    with open("ct_towns.geojson", 'r') as f:
        towns_geojson = json.load(f)

    # Build lat/lon grids for distance lookups using 3:4 ratio
    lat_min, lat_max = ct_bbox['lat_min'], ct_bbox['lat_max']
    lon_min, lon_max = ct_bbox['lon_min'], ct_bbox['lon_max']
    rows = int(round((lat_max - lat_min) / LAT_STEP)) + 1
    cols = int(round((lon_max - lon_min) / LON_STEP)) + 1

    lats = np.arange(rows) * LAT_STEP + lat_min
    lons = np.arange(cols) * LON_STEP + lon_min
    lon_grid, lat_grid = np.meshgrid(lons, lats)

    # Extract towns and compute max distance in each
    town_holes = []
    for feature in towns_geojson.get('features', []):
        name = feature['properties'].get('name', '').strip()
        if not name or 'not defined' in name.lower():
            continue

        geom = shape(feature['geometry'])

        # Find all grid cells within this town
        inside_town = contains_xy(geom, lon_grid.ravel(), lat_grid.ravel())
        inside_town = inside_town.reshape(distance_grid.shape)

        # Get distances within town (excluding NaN)
        town_distances = distance_grid[inside_town & ~np.isnan(distance_grid)]

        if len(town_distances) > 0:
            max_dist = np.nanmax(town_distances)
            # Find the grid cell with the max distance
            max_idx = np.nanargmax(distance_grid[inside_town])
            max_row, max_col = np.where(inside_town)
            max_row = max_row[max_idx]
            max_col = max_col[max_idx]
            hole_lat = lats[max_row]
            hole_lon = lons[max_col]
            town_holes.append((name, max_dist, hole_lat, hole_lon))

    # Sort by max distance descending
    town_holes.sort(key=lambda x: x[1], reverse=True)

    # Print top 125
    print("\n" + "="*70)
    print("Top 125 Towns with Largest Unwalked Holes")
    print("="*70)
    print(f"{'Town':30} | {'Max Distance (m)' if metric else 'Max Distance (miles)':>20}")
    print("-"*70)

    top_125_towns = []
    hole_centers = []
    for i, (town, max_dist_cells, hole_lat, hole_lon) in enumerate(town_holes[:125], 1):
        max_dist_miles = grid_cells_to_miles(max_dist_cells)
        if metric:
            print(f"{town:30} | {max_dist_miles * coverage_bands.METERS_PER_MILE:>20.0f}")
        else:
            print(f"{town:30} | {max_dist_miles:>20.2f}")
        if max_dist_miles > min_hole_miles:
            top_125_towns.append(town)
            hole_centers.append((hole_lat, hole_lon, max_dist_cells))

    print("="*70 + "\n")

    return top_125_towns, hole_centers


def find_largest_unwalked_areas(distance_grid, ct_bbox=CT_BBOX, metric=False):
    """Find the 10 largest contiguous unwalked areas.

    Uses orthogonal connectivity (4-neighbor: north, south, east, west).
    Returns top_10 areas and labeled_grid for visualization.
    """
    # Create mask for unwalked areas (distance > 0, i.e., not walked)
    unwalked_mask = (distance_grid > 0) & ~np.isnan(distance_grid)

    # Define orthogonal connectivity (4-neighbor only: north, south, east, west)
    orthogonal_structure = ndimage.generate_binary_structure(2, 1)

    # Label connected components with orthogonal connectivity
    labeled_grid, num_features = ndimage.label(unwalked_mask, structure=orthogonal_structure)

    if num_features == 0:
        print("No unwalked areas found (all areas have been walked)")
        return [], labeled_grid

    # Compute area of each component
    lat_step_miles = LAT_STEP * MILES_PER_DEGREE_LAT
    lon_step_miles = LON_STEP * MILES_PER_DEGREE_LON
    sq_miles_per_cell = lat_step_miles * lon_step_miles

    areas = []
    for label_id in range(1, num_features + 1):
        cell_mask = labeled_grid == label_id
        cell_count = np.sum(cell_mask)
        area_sq_miles = cell_count * sq_miles_per_cell

        # Find centroid (center) of area
        rows, cols = np.where(cell_mask)
        center_row = int(np.mean(rows))
        center_col = int(np.mean(cols))

        # Convert to lat/lon
        lat_min = ct_bbox['lat_min']
        lon_min = ct_bbox['lon_min']
        center_lat = lat_min + center_row * LAT_STEP
        center_lon = lon_min + center_col * LON_STEP

        areas.append({
            'label_id': label_id,
            'cell_count': cell_count,
            'area_sq_miles': area_sq_miles,
            'center_lat': center_lat,
            'center_lon': center_lon
        })

    # Sort by area descending
    areas.sort(key=lambda x: x['area_sq_miles'], reverse=True)
    top_10 = areas[:10]

    # Palette of 4 primary-ish colors, cycled across the top 10 areas
    primary_palette = [
        (0.85, 0.0, 0.0),     # red
        (0.0, 0.0, 0.85),     # blue
        (0.0, 0.65, 0.0),     # green
        (0.6, 0.0, 0.7),      # purple
    ]

    for i, area in enumerate(top_10):
        area['color'] = primary_palette[i % len(primary_palette)]

    print("\n" + "="*100)
    print(f"Top 10 Largest Contiguous Unwalked Areas (distance > {'0 m' if metric else '0.0 mi'})")
    print("="*100)
    print(f"{'Rank':>5} | {'Cell Count':>12} | {'Area (sq km)' if metric else 'Area (sq mi)':>15} | {'Center Lat':>12} | {'Center Lon':>12}")
    print("-"*100)

    # 1 sq mi is METERS_PER_MILE^2 square metres; divide by 1e6 for sq km
    sq_km_per_sq_mile = coverage_bands.METERS_PER_MILE ** 2 / 1e6
    for rank, area in enumerate(top_10, 1):
        shown = area['area_sq_miles'] * sq_km_per_sq_mile if metric else area['area_sq_miles']
        print(f"{rank:>5} | {area['cell_count']:>12} | {shown:>15.2f} | "
              f"{area['center_lat']:>12.4f} | {area['center_lon']:>12.4f}")

    print("="*100)
    print(f"Total contiguous unwalked areas found: {num_features}\n")

    return top_10, labeled_grid


def print_distance_summary(distance_grid, metric=False):
    """Print summary of number of grid cells at each Euclidean distance (in miles, or metres)."""
    # Flatten and remove NaN values
    distances = distance_grid[~np.isnan(distance_grid)].flatten()

    if len(distances) == 0:
        print("No distance data to summarize")
        return

    # Round to 0.01 mile (or 10 m) precision for summary
    if metric:
        distances_rounded = np.round(distances * coverage_bands.METERS_PER_MILE, -1)
    else:
        distances_rounded = np.round(distances, 2)
    unique_distances, counts = np.unique(distances_rounded, return_counts=True)

    print("\n" + "="*65)
    print(f"Euclidean Distance Summary (in {'metres' if metric else 'miles'})")
    print("="*65)
    print(f"{'Distance (m)' if metric else 'Distance (mi)':>15} | {'Cell Count':>15} | {'Cumulative %':>12}")
    print("-"*65)

    total = len(distances)
    cumulative = 0

    for dist, count in zip(unique_distances, counts):
        cumulative += count
        pct = (cumulative / total) * 100
        print(f"{dist:>15.0f} | {count:>15} | {pct:>11.1f}%" if metric
              else f"{dist:>15.2f} | {count:>15} | {pct:>11.1f}%")

    print("-"*65)
    print(f"{'TOTAL':>15} | {total:>15}")
    print("="*65 + "\n")


def add_town_labels(ax, highlight_towns=None):
    """Add town name labels to the heatmap."""
    if not Path("ct_towns.geojson").exists():
        return

    with open("ct_towns.geojson", 'r') as f:
        towns_geojson = json.load(f)

    for feature in towns_geojson.get('features', []):
        name = feature['properties'].get('name', '').strip()
        if not name or 'not defined' in name.lower():
            continue

        geom = shape(feature['geometry'])
        centroid = geom.centroid

        # Determine label color and size
        if highlight_towns and name in highlight_towns:
            color = 'red'
            fontsize = 8
            weight = 'bold'
        else:
            color = 'black'
            fontsize = 6
            weight = 'normal'

        ax.text(centroid.x, centroid.y, name, fontsize=fontsize,
                color=color, weight=weight, ha='center', va='center',
                alpha=0.7)


def get_town_boundary_lines(town_names):
    """Extract boundary lines for specified towns from GeoJSON."""
    if not Path("ct_towns.geojson").exists():
        return []

    with open("ct_towns.geojson", 'r') as f:
        towns_geojson = json.load(f)

    boundary_lines = []
    for feature in towns_geojson.get('features', []):
        name = feature['properties'].get('name', '').strip()
        if name and 'not defined' not in name.lower() and name in town_names:
            geom = shape(feature['geometry'])
            boundary = geom.boundary

            # Extract coordinates from boundary
            if hasattr(boundary, 'geoms'):  # MultiLineString
                for line in boundary.geoms:
                    coords = list(line.coords)
                    if coords:
                        boundary_lines.append(coords)
            else:  # LineString
                coords = list(boundary.coords)
                if coords:
                    boundary_lines.append(coords)

    return boundary_lines


def render_heatmap(distance_grid, extent, walked_lines=None, unwalked_lines=None, highlight_towns=None, hole_centers=None, top_10_areas=None, labeled_grid=None, squadrat_tiles=None, metric=False):
    """Render distance grid as heatmap with optional town boundaries and hole centers.

    metric=True draws the 500 m bands, labels holes in metres and writes
    heatmap_metric.png instead of heatmap.png.
    """
    fig, ax = plt.subplots(figsize=(15, 12))

    # Flip vertically so north is up (matches find_largest_unwalked.py pattern)
    distance_grid_flipped = distance_grid[::-1]

    # Quarter-mile (or 500 m) bands, from coverage_bands so this and the
    # per-town maps and the interactive overlay cannot drift apart.
    bands = coverage_bands.METRIC_BANDS if metric else coverage_bands.BANDS
    rgb_grid = coverage_bands.rgb_grid(distance_grid, bands=bands)

    # Paint the top unwalked areas over the bands, at the bottom of the draw
    # order, so the circles and labels added later still show on top.
    if top_10_areas and labeled_grid is not None:
        for area in top_10_areas:
            colour = area.get('color', (0.0, 0.0, 1.0))
            rgb_grid[labeled_grid == area['label_id']] = np.array(colour)

    # Flip for display (north up)
    rgb_grid = rgb_grid[::-1]

    im = ax.imshow(
        rgb_grid,
        extent=extent,
        aspect=1.4,
        interpolation='nearest'
    )

    # Draw town boundaries if provided
    if walked_lines:
        for coords in walked_lines:
            lons = [c[0] for c in coords]
            lats = [c[1] for c in coords]
            ax.plot(lons, lats, color='gray', linewidth=0.5, alpha=0.7)

    if unwalked_lines:
        for coords in unwalked_lines:
            lons = [c[0] for c in coords]
            lats = [c[1] for c in coords]
            ax.plot(lons, lats, color='darkgray', linewidth=0.5, alpha=0.7)

    # Highlight towns with largest holes
    if highlight_towns:
        highlight_lines = get_town_boundary_lines(highlight_towns)
        for coords in highlight_lines:
            lons = [c[0] for c in coords]
            lats = [c[1] for c in coords]
            ax.plot(lons, lats, color='red', linewidth=0.5, alpha=0.9, label='Top holes' if coords == highlight_lines[0] else '')

    # Mark centers of largest holes with black dots and circles (only for holes
    # > 1.0 miles, or > 1500 m on the metric map)
    min_hole_miles = 1500 / coverage_bands.METERS_PER_MILE if metric else 1.0
    if hole_centers:
        for hole_lat, hole_lon, max_dist_miles in hole_centers:
            if max_dist_miles <= min_hole_miles:
                continue
            # Convert distance in miles to degrees for each direction separately
            # Account for different mile-per-degree conversions
            radius_lat = max_dist_miles / MILES_PER_DEGREE_LAT
            radius_lon = max_dist_miles / MILES_PER_DEGREE_LON
            # Draw ellipse that appears as a circle on the map (accounting for 3:4 ratio)
            ellipse = Ellipse((hole_lon, hole_lat), width=2*radius_lon, height=2*radius_lat,
                            fill=False, edgecolor='black', linewidth=1.0, zorder=10)
            ax.add_patch(ellipse)
            # Draw small dot at center
            ax.plot(hole_lon, hole_lat, 'ko', markersize=1, markerfacecolor='black', markeredgecolor='black', zorder=11)
            # Add distance text inside the circle with transparent background
            label = (f'{max_dist_miles * coverage_bands.METERS_PER_MILE:.0f}' if metric
                     else f'{max_dist_miles:.2f}')
            ax.text(hole_lon, hole_lat, label, fontsize=6,
                    color='black', weight='bold', ha='center', va='center',
                    bbox=dict(boxstyle='round,pad=0.3', facecolor='white', alpha=0.0, edgecolor='none'),
                    zorder=12)

    # Add numeric labels (1-10) to top 10 unwalked areas at their centroids
    if top_10_areas and labeled_grid is not None:
        lat_min = CT_BBOX['lat_min']
        lon_min = CT_BBOX['lon_min']
        for rank, area in enumerate(top_10_areas, 1):
            center_lat = area['center_lat']
            center_lon = area['center_lon']
            ax.text(center_lon, center_lat, str(rank), fontsize=10, color='white',
                    weight='bold', ha='center', va='center',
                    bbox=dict(boxstyle='circle,pad=0.3', facecolor='black', alpha=0.7, edgecolor='white', linewidth=1),
                    zorder=15)

    # Fill contiguous regions of 2+ unwalked squadrats and label the tile count,
    # then draw every tile outline on top (heatmap shows through both)
    if squadrat_tiles:
        regions = squadrats.cluster_tiles(squadrat_tiles, min_size=2)
        filled = squadrats.draw_squadrat_clusters(ax, regions, bbox=extent)
        print(f"Filled {filled} contiguous unwalked squadrat regions of 2+ tiles "
              f"(largest: {len(regions[0]) if regions else 0} tiles)")
        # Tiles with no walkable road in their CT part get a darker, heavier
        # outline - they are unwalked for a different reason than the rest.
        roadless = squadrats.load_roadless() & set(squadrat_tiles)
        drawn = squadrats.draw_squadrat_tiles(
            ax, set(squadrat_tiles) - roadless, bbox=extent)
        print(f"Drew {drawn} unwalked squadrat (z{squadrats.Z}) tile outlines")
        if roadless:
            marked = squadrats.draw_squadrat_tiles(
                ax, roadless, bbox=extent,
                edgecolor=squadrats.ROADLESS_COLOR,
                linewidth=squadrats.ROADLESS_LINEWIDTH, alpha=1.0, zorder=21)
            print(f"Marked {marked} tile(s) with no road in the CT part")

    # Add town name labels
    add_town_labels(ax, highlight_towns)

    # Create custom legend for distance bands
    if metric:
        legend_elements = coverage_bands.legend_patches(
            bands=coverage_bands.METRIC_BANDS, walked=coverage_bands.METRIC_WALKED)
    else:
        legend_elements = coverage_bands.legend_patches()
    if squadrat_tiles:
        legend_elements.append(squadrats.legend_patch())
        legend_elements.append(squadrats.cluster_legend_patch())
        if squadrats.load_roadless() & set(squadrat_tiles):
            legend_elements.append(squadrats.roadless_legend_patch())
    ax.legend(handles=legend_elements, loc='upper left', fontsize=9, framealpha=0.95)

    ax.set_xlabel('Longitude')
    ax.set_ylabel('Latitude')
    ax.set_title('Andy Walks Connecticut - Coverage Heatmap' + (' (metres)' if metric else ''))

    output_png = "heatmap_metric.png" if metric else OUTPUT_PNG
    plt.tight_layout()
    plt.savefig(output_png, dpi=150, bbox_inches='tight')
    print(f"Saved {output_png}")


def main():
    parser = argparse.ArgumentParser(
        description="Build the statewide Connecticut coverage heatmap."
    )
    parser.add_argument(
        "--boundary",
        choices=["shoreline", "towns", "state"],
        default="shoreline",
        help="Outline to clip to: shoreline (default, land only), towns (adds "
             "each coastal town's water jurisdiction) or state (the old maps).",
    )
    parser.add_argument(
        "--no-squadrats",
        action="store_true",
        help="Do not overlay earned squadrats (z14) tile outlines.",
    )
    parser.add_argument(
        "--metric",
        action="store_true",
        help="Draw 500 m bands and write heatmap_metric.png instead of heatmap.png.",
    )
    args = parser.parse_args()

    print("Building Euclidean distance heatmap with 3:4 latitude:longitude ratio...")

    # Load data
    # Read once at full precision. The squadrats are decided on these
    # coordinates, the distance grid on the snapped copy below.
    walked_raw = load_walked_coordinates(snap=False)

    # Get CT boundary
    ct_boundary = get_ct_boundary(args.boundary)

    # Compute UNWALKED squadrats (z14): tiles overlapping CT with no walked point
    squadrat_tiles = None
    if not args.no_squadrats:
        squadrat_tiles = squadrats.unwalked_tiles(
            walked_raw['lat'].to_numpy(), walked_raw['lon'].to_numpy(),
            ct_boundary,
        )
        print(f"{len(squadrat_tiles)} unwalked squadrat (z{squadrats.Z}) tiles in CT")

    # Build grid with distances
    walked_coords = snap_coordinates(walked_raw)
    print(f"Snapped to {len(walked_coords)} grid coordinates")
    distance_grid, extent = build_distance_grid(walked_coords, ct_boundary, metric=args.metric)

    # Print distance summary
    print_distance_summary(distance_grid, metric=args.metric)

    # Find largest contiguous unwalked areas
    top_10_areas, labeled_grid = find_largest_unwalked_areas(distance_grid, metric=args.metric)

    # Find towns with largest holes
    top_towns, hole_centers = find_towns_with_largest_holes(
        distance_grid,
        min_hole_miles=1500 / coverage_bands.METERS_PER_MILE if args.metric else 1.0,
        metric=args.metric)

    # Load town boundaries (optional)
    walked_lines, unwalked_lines = get_town_boundaries()

    # Render with highlighted top towns, black dots at hole centers, and top 10 unwalked areas
    render_heatmap(distance_grid, extent, walked_lines, unwalked_lines, top_towns, hole_centers, top_10_areas, labeled_grid, squadrat_tiles, metric=args.metric)

    print("Done!")


if __name__ == "__main__":
    main()
