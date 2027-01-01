import geopandas as gpd
import pandas as pd
import json
import os
import warnings
from collections import Counter
from typing import Optional, Union
from .utils import (
    make_request,
    has_filegdb_write_support,
    drop_empty_geometries,
    unique_geometry_types,
    write_ndjson,
    set_rate_limit,
    geojson_to_esri_geometry,
    decode_dataframe,
    build_codebook,
)
import requests
from tqdm import tqdm
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

# Cap per-request feature batches. Servers often advertise a high
# maxRecordCount they cannot actually serialize with full geometry.
DEFAULT_MAX_BATCH_SIZE = 1000


class EsriLayerError(Exception):
    """Raised when an Esri layer metadata or query response contains an error."""

    def __init__(self, message: str, code=None, details=None):
        self.code = code
        self.details = details
        super().__init__(message)


def _raise_for_esri_error(payload: dict, context: str):
    """Raise EsriLayerError when a response body includes Esri's error object."""
    if not isinstance(payload, dict) or 'error' not in payload:
        return
    err = payload['error'] or {}
    if isinstance(err, dict):
        code = err.get('code')
        message = err.get('message') or err.get('description') or str(err)
        details = err.get('details')
    else:
        code = None
        message = str(err)
        details = None
    raise EsriLayerError(
        f"{context}: code={code} message={message}",
        code=code,
        details=details,
    )


def get_metadata(url: str) -> dict:
    """Fetches layer metadata from an Esri REST API endpoint.

    Args:
        url: The URL of the feature layer.

    Returns:
        A dictionary containing the layer's metadata.
    """
    params = {'f': 'json'}
    try:
        response = make_request(url, params=params)
        return response.json()
    except requests.exceptions.RequestException as e:
        print(f"An error occurred: {e}")
        return {}

def summarize_metadata(metadata: dict) -> str:
    """
    Creates a human-readable summary from a metadata dictionary.

    Args:
        metadata: The metadata dictionary from the Esri JSON response.

    Returns:
        A formatted string containing the summarized metadata.
    """
    summary = []
    
    # Basic info
    summary.append(f"Layer Name: {metadata.get('name', 'N/A')}")
    summary.append(f"Description: {metadata.get('description', 'N/A')}")
    summary.append(f"Geometry Type: {metadata.get('geometryType', 'N/A')}")
    summary.append(f"Record Count: {metadata.get('maxRecordCount', 'N/A')}")
    
    # Spatial reference
    sr = metadata.get('spatialReference', {})
    if sr:
        summary.append(f"Spatial Reference (WKID): {sr.get('wkid', 'N/A')}")

    # Extent
    extent = metadata.get('extent')
    if extent:
        summary.append("Extent:")
        summary.append(f"  XMin: {extent.get('xmin')}, YMin: {extent.get('ymin')}")
        summary.append(f"  XMax: {extent.get('xmax')}, YMax: {extent.get('ymax')}")

    # Fields
    fields = metadata.get('fields')
    if fields:
        summary.append("\nFields:")
        for field in fields:
            summary.append(f"  - {field.get('name', 'N/A')} (Type: {field.get('type', 'N/A')}, Alias: {field.get('alias', 'N/A')})")
            
    return "\n".join(summary)

def get_codebook(url: str) -> dict:
    """
    Builds a codebook of every coded-value domain and date field on a layer.

    Write this alongside an export so the original codes stay recoverable.

    Args:
        url: The URL of the feature layer or table.

    Returns:
        A JSON-serializable codebook, or an empty dict if metadata is unavailable.
    """
    metadata = get_metadata(url)
    if not metadata:
        return {}
    return build_codebook(metadata)


def _build_spatial_filter(
    bbox: tuple = None,
    geometry=None,
    spatial_rel: str = 'esriSpatialRelIntersects',
) -> dict:
    """
    Builds the Esri query parameters for a spatial filter.

    Args:
        bbox: A bounding box (xmin, ymin, xmax, ymax) in WGS84.
        geometry: A GeoJSON geometry, Feature, FeatureCollection or JSON string.
        spatial_rel: The spatial relationship to apply.

    Returns:
        A dict of query parameters, empty when no spatial filter is requested.
    """
    if bbox is not None:
        return {
            'geometry': f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}",
            'geometryType': 'esriGeometryEnvelope',
            'inSR': '4326',  # bbox input is documented as WGS84
            'spatialRel': spatial_rel,
        }

    if geometry:
        esri_geometry, geometry_type = geojson_to_esri_geometry(geometry)
        return {
            'geometry': esri_geometry,
            'geometryType': geometry_type,
            'inSR': '4326',
            'spatialRel': spatial_rel,
        }

    return {}


def get_count(
    url: str,
    where: str = '1=1',
    bbox: tuple = None,
    geometry=None,
    spatial_rel: str = 'esriSpatialRelIntersects',
) -> Optional[int]:
    """
    Asks the server how many features match a query, without downloading them.

    Args:
        url: The URL of the feature layer or table.
        where: An optional SQL-like where clause to filter features.
        bbox: An optional bounding box (xmin, ymin, xmax, ymax) in WGS84.
        geometry: An optional GeoJSON geometry to filter by.
        spatial_rel: The spatial relationship to use for filtering.

    Returns:
        The feature count, or None if the server does not report one.
    """
    params = {
        'f': 'json',
        'where': where or '1=1',
        'returnCountOnly': 'true',
    }
    params.update(_build_spatial_filter(bbox, geometry, spatial_rel))

    try:
        r = make_request(f"{url}/query", params=params)
        data = r.json()
    except requests.exceptions.RequestException as e:
        print(f"Could not get a feature count from {url}. Error: {e}")
        return None

    if 'error' in data:
        print(f"Could not get a feature count for {url}. Server response: {data['error']}")
        return None

    count = data.get('count')
    return int(count) if count is not None else None


def _fetch_all_object_ids(url: str, query_params: dict, oid_field: str = 'OBJECTID') -> list:
    """Fetch all matching object IDs, paging past ArcGIS transfer limits.

    Hosted Feature Services often cap a single ``returnIdsOnly`` response at
    1,000,000 IDs and set ``exceededTransferLimit``. Subsequent pages use
    ``resultOffset`` with a stable ``orderByFields`` so IDs are not skipped or
    duplicated.
    """
    all_ids = []
    offset = 0

    while True:
        params = dict(query_params)
        params.update({
            'f': 'json',
            'returnIdsOnly': 'true',
            'orderByFields': f'{oid_field} ASC',
        })
        if offset:
            params['resultOffset'] = offset

        try:
            r = make_request(f"{url}/query", params=params)
            data = r.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            raise EsriLayerError(f"Failed to get object IDs from {url}: {e}") from e

        if 'error' in data:
            # Some older services reject orderByFields / resultOffset on
            # returnIdsOnly. Retry once without them when still on page one.
            if offset == 0 and all_ids == []:
                try:
                    r = make_request(f"{url}/query", params=query_params)
                    data = r.json()
                except (requests.exceptions.RequestException, ValueError) as e:
                    raise EsriLayerError(f"Failed to get object IDs from {url}: {e}") from e
                if 'error' in data:
                    _raise_for_esri_error(data, f"Could not get Object IDs for {url}")
                ids = data.get('objectIds') or []
                if data.get('exceededTransferLimit'):
                    print(
                        f"Warning: Object ID query for {url} hit the server transfer "
                        f"limit ({len(ids)} IDs). This service does not support paging "
                        "ID queries, so some features may be missing."
                    )
                return ids

            _raise_for_esri_error(data, f"Could not get Object IDs for {url}")

        ids = data.get('objectIds') or []
        if not ids:
            break

        all_ids.extend(ids)

        if not data.get('exceededTransferLimit'):
            break

        offset += len(ids)
        print(f"Object ID transfer limit reached; fetching next page at offset {offset}...")

    return all_ids


def _object_id_field(metadata: dict) -> str:
    """Returns the layer's object ID field. Older MapServers only mark it by type."""
    if metadata.get('objectIdField'):
        return metadata['objectIdField']
    for field in metadata.get('fields') or []:
        if field.get('type') == 'esriFieldTypeOID' and field.get('name'):
            return field['name']
    return 'OBJECTID'


def _missing_object_ids(batch: list, features: list, oid_field: str) -> Optional[list]:
    """Returns the requested IDs absent from features, or None if features carry no IDs."""
    returned = set()
    for feature in features:
        values = feature.get('properties') or feature.get('attributes') or {}
        oid = values.get(oid_field, feature.get('id'))
        if oid is None:
            return None
        returned.add(str(oid))
    return [oid for oid in batch if str(oid) not in returned]


def _query_features_batch(
    url: str,
    object_ids: list,
    where: str,
    has_geometry: bool,
    query_format: str,
    out_sr: int = 4326,
    oid_field: str = 'OBJECTID',
) -> list:
    """Fetch one batch of features by object ID. Raises EsriLayerError on failure.

    A response can hold fewer features than requested, either because the server
    truncated it or because rows were deleted since the IDs were listed. Missing
    IDs are requested again until the server returns nothing more for them.
    """
    features = _post_features_query(
        url, object_ids, where, has_geometry, query_format, out_sr
    )
    if len(features) >= len(object_ids):
        return features

    missing = _missing_object_ids(object_ids, features, oid_field)
    if missing is None:
        # No way to tell which rows are absent, so let the caller shrink the batch
        raise EsriLayerError(
            f"Server returned {len(features)} of {len(object_ids)} requested features"
        )

    while missing:
        more = _post_features_query(
            url, missing, where, has_geometry, query_format, out_sr
        )
        still_missing = _missing_object_ids(missing, more, oid_field)
        if still_missing is None or len(still_missing) >= len(missing):
            break
        features = features + more
        missing = still_missing

    if missing:
        warnings.warn(
            f"{len(missing)} of {len(object_ids)} requested features were not returned "
            f"by {url}. They may have been deleted during the download. "
            f"First missing ID: {missing[0]}",
            stacklevel=2,
        )
    return features


def _post_features_query(
    url: str,
    object_ids: list,
    where: str,
    has_geometry: bool,
    query_format: str,
    out_sr: int,
) -> list:
    """Send one feature query by object ID and return whatever features come back."""
    params = {
        'f': query_format,
        'where': where,
        'objectIds': ','.join(map(str, object_ids)),
        'outFields': '*',
    }
    if has_geometry:
        params['returnGeometry'] = 'true'
        params['outSR'] = str(out_sr)

    try:
        r = make_request(f"{url}/query", method='post', data=params)
        features_json = r.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        raise EsriLayerError(f"Failed to fetch a batch from {url}: {e}") from e

    _raise_for_esri_error(features_json, f"Error fetching batch from {url}")
    return features_json.get('features') or []


def _fetch_features_adaptive(
    url: str,
    object_ids: list,
    where: str,
    has_geometry: bool,
    query_format: str,
    batch_size: int,
    out_sr: int = 4326,
    oid_field: str = 'OBJECTID',
) -> list:
    """Download features in batches, halving batch size when a request fails."""
    all_features = []
    batch_size = max(1, batch_size)
    i = 0

    with tqdm(total=len(object_ids), desc="Downloading features") as pbar:
        while i < len(object_ids):
            size = min(batch_size, len(object_ids) - i)
            batch = object_ids[i:i + size]
            try:
                features = _query_features_batch(
                    url, batch, where, has_geometry, query_format,
                    out_sr=out_sr, oid_field=oid_field,
                )
            except EsriLayerError as e:
                if size <= 1:
                    raise EsriLayerError(
                        f"Failed to fetch features from {url} even with batch size 1: {e}"
                    ) from e
                new_size = max(1, size // 2)
                print(
                    f"Batch of {size} failed ({e}); "
                    f"retrying with batch size {new_size}..."
                )
                batch_size = new_size
                continue

            all_features.extend(features)
            i += size
            pbar.update(size)

    return all_features


def extract_layer(
    url: str,
    where: str = '1=1',
    bbox: tuple = None,
    geometry=None,
    spatial_rel: str = 'esriSpatialRelIntersects',
    out_sr: int = 4326,
    decode_domains: bool = True,
    parse_dates: bool = True,
    batch_size: Optional[int] = None,
) -> Union[gpd.GeoDataFrame, pd.DataFrame]:
    """
    Extracts a feature layer or table into a GeoDataFrame or DataFrame.

    If the layer has geometry, it returns a GeoDataFrame.
    If the layer is a table (no geometry), it returns a pandas DataFrame.

    Args:
        url: The URL of the feature layer or table.
        where: An optional SQL-like where clause to filter features.
        bbox: An optional tuple defining a bounding box (xmin, ymin, xmax, ymax) to filter by.
        geometry: An optional GeoJSON geometry, Feature, FeatureCollection or JSON
            string to filter by.
        spatial_rel: The spatial relationship to use for filtering. Defaults to 'esriSpatialRelIntersects'.
        out_sr: The WKID of the output spatial reference. Defaults to 4326 (WGS84).
        decode_domains: Replace Esri coded values with their labels. Defaults to True.
        parse_dates: Convert Esri date fields to timestamps. Defaults to True.
        batch_size: Optional per-request feature count. Defaults to the lesser of the
            layer's maxRecordCount and 1000, and never exceeds maxRecordCount. On
            failure the batch is halved and retried.

    Returns:
        A GeoDataFrame or DataFrame containing the features from the layer.

    Raises:
        EsriLayerError: If the layer metadata or a feature query returns an Esri error,
            or if feature batches keep failing after shrinking to size 1.
    """
    # A None where clause would be dropped by requests, sending a query with no
    # filter at all, which some servers reject.
    where = where or '1=1'

    metadata = get_metadata(url)
    if not metadata:
        return gpd.GeoDataFrame()

    _raise_for_esri_error(metadata, f"Esri layer metadata request failed for {url}")

    has_geometry = metadata.get('geometryType') is not None
    max_record_count = batch_size if batch_size is not None else DEFAULT_MAX_BATCH_SIZE
    if metadata.get('maxRecordCount'):
        # Servers truncate anything larger than this
        max_record_count = min(max_record_count, int(metadata['maxRecordCount']))
    max_record_count = max(1, max_record_count)
    oid_field = _object_id_field(metadata)

    empty = gpd.GeoDataFrame() if has_geometry else pd.DataFrame()

    try:
        spatial_filter = _build_spatial_filter(
            bbox if has_geometry else None,
            geometry if has_geometry else None,
            spatial_rel,
        )
    except ValueError as e:
        raise EsriLayerError(f"Invalid geometry filter for {url}: {e}") from e

    # 1. Get Object IDs (paged when the server hits its transfer limit)
    params = {
        'f': 'json',
        'where': where,
        'returnIdsOnly': 'true'
    }
    params.update(spatial_filter)

    object_ids = _fetch_all_object_ids(url, params, oid_field=oid_field)

    if not object_ids:
        return empty

    # 2. Fetch features in adaptive batches
    query_format = 'geojson' if has_geometry else 'json'
    all_features = _fetch_features_adaptive(
        url,
        object_ids,
        where=where,
        has_geometry=has_geometry,
        query_format=query_format,
        batch_size=max_record_count,
        out_sr=out_sr,
        oid_field=oid_field,
    )

    # 3. Create DataFrame or GeoDataFrame
    if not all_features:
        return empty

    if has_geometry:
        df = gpd.GeoDataFrame.from_features(all_features, crs=f"EPSG:{out_sr}")
    else:
        rows = [f['attributes'] for f in all_features]
        df = pd.DataFrame(rows)

    # 4. Replace coded values with labels and turn epoch dates into timestamps
    if decode_domains or parse_dates:
        df, report = decode_dataframe(
            df, metadata, decode_domains=decode_domains, parse_dates=parse_dates
        )
        if report['decoded_fields']:
            print(f"Decoded coded values in: {', '.join(report['decoded_fields'])}")
        if report['date_fields']:
            print(f"Parsed dates in: {', '.join(report['date_fields'])}")
        for field, codes in report['unmapped_codes'].items():
            preview = ', '.join(str(c) for c in codes[:5])
            suffix = f" (and {len(codes) - 5} more)" if len(codes) > 5 else ""
            print(
                f"Note: {field} had codes with no matching label, left as-is: {preview}{suffix}"
            )

    return df

SPATIAL_ONLY_FORMATS = ('geojson', 'shapefile', 'gdb', 'gpkg', 'geoparquet')


def _unique_layer_names(layers: list) -> dict:
    """
    Maps each layer ID to an output name that no other layer shares.

    Names that are already unique are unchanged. Repeated names all get their layer
    ID appended. Comparison ignores case because many filesystems do.
    """
    names = {
        layer['id']: (layer.get('name') or f"layer_{layer['id']}")
        .replace(" ", "_").replace("/", "-")
        for layer in layers
    }
    counts = Counter(name.lower() for name in names.values())
    used = {name for name, count in counts.items() if count == 1}

    for layer_id, name in names.items():
        if counts[name.lower()] == 1:
            continue
        candidate = f"{name}_{layer_id}"
        while candidate.lower() in used:
            candidate = f"{candidate}_{layer_id}"
        used.add(candidate.lower())
        names[layer_id] = candidate

    return names


def bulk_export(
    service_url: str,
    output_dir: str,
    output_format: str = 'geojson',
    workers: int = 1,
    rate: float = 0.0,
    where: str = '1=1',
    bbox: tuple = None,
    geometry=None,
    spatial_rel: str = 'esriSpatialRelIntersects',
    out_sr: int = 4326,
    decode_domains: bool = True,
    parse_dates: bool = True,
    write_codebook: bool = False,
    batch_size: Optional[int] = None,
):
    """
    Discovers and exports all layers and tables from a MapServer or FeatureServer.

    Tables have no geometry, so they are only exported to 'csv', 'parquet' and
    'ndjson'. Layers that share a name get their layer ID appended to the output name.

    Args:
        service_url: The base URL of the Esri service.
        output_dir: The directory to save the output files to.
        output_format: The format to save the files in ('geojson', 'shapefile', 'csv', 'gdb', 'gpkg', 'geoparquet', 'parquet', 'ndjson').
        workers: Number of parallel workers to use.
        rate: Global max requests per second across all workers (0 to disable).
        where: An optional SQL-like where clause applied to every layer.
        bbox: An optional bounding box (xmin, ymin, xmax, ymax) in WGS84.
        geometry: An optional GeoJSON geometry to filter by.
        spatial_rel: The spatial relationship to use for filtering.
        out_sr: The WKID of the output spatial reference.
        decode_domains: Replace Esri coded values with their labels. Defaults to True.
        parse_dates: Convert Esri date fields to timestamps. Defaults to True.
        write_codebook: Write a <layer>.codebook.json next to each layer's output.
        batch_size: Optional per-request feature count, passed to each layer's extract.
    """
    if rate and rate > 0:
        set_rate_limit(rate)

    print(f"Fetching service metadata from: {service_url}")
    service_metadata = get_metadata(service_url)
    if not service_metadata or 'layers' not in service_metadata:
        print("Could not fetch service metadata or no layers found.")
        return

    os.makedirs(output_dir, exist_ok=True)
    
    gdb_path = None
    gpkg_path = None
    if output_format == 'gdb':
        supported, msg = has_filegdb_write_support()
        if not supported:
            print(msg)
            print(f"Tip: Try: ezesri bulk-fetch {service_url} {output_dir} --format gpkg")
            return
        # Sanitize service name for the GDB filename
        service_name = os.path.basename(service_url.rstrip('/'))
        sanitized_name = "".join(c for c in service_name if c.isalnum() or c in (' ', '_')).rstrip()
        gdb_path = os.path.join(output_dir, f"{sanitized_name}.gdb")
        print(f"Output will be saved to File Geodatabase: {gdb_path}")
    elif output_format == 'gpkg':
        service_name = os.path.basename(service_url.rstrip('/'))
        sanitized_name = "".join(c for c in service_name if c.isalnum() or c in (' ', '_')).rstrip()
        gpkg_path = os.path.join(output_dir, f"{sanitized_name}.gpkg")
        print(f"Output will be saved to GeoPackage: {gpkg_path}")

    # Locks for container formats to prevent concurrent writes to the same file
    container_write_lock = threading.Lock()

    def process_layer(layer):
        if layer.get('type') == 'Group Layer':
            print(f"--- Skipping Group Layer: {layer.get('name', 'Unnamed')} (ID: {layer['id']}) ---")
            return False

        layer_id = layer['id']
        layer_name = layer_names[layer_id]
        layer_url = f"{service_url}/{layer_id}"

        print(f"--- Processing layer: {layer_name} (ID: {layer_id}) ---")
        try:
            df = extract_layer(
                layer_url,
                where=where,
                bbox=bbox,
                geometry=geometry,
                spatial_rel=spatial_rel,
                out_sr=out_sr,
                decode_domains=decode_domains,
                parse_dates=parse_dates,
                batch_size=batch_size,
            )
            if df.empty:
                print(f"Layer is empty or could not be extracted. Skipping.")
                return False

            if write_codebook:
                codebook = get_codebook(layer_url)
                if codebook:
                    codebook_path = os.path.join(output_dir, f"{layer_name}.codebook.json")
                    with open(codebook_path, 'w', encoding='utf-8') as f:
                        json.dump(codebook, f, indent=2, default=str)

            is_spatial = isinstance(df, gpd.GeoDataFrame)

            if not is_spatial and output_format in SPATIAL_ONLY_FORMATS:
                print(f"Cannot save non-spatial layer {layer_name} as {output_format}. Skipping.")
                return False

            if output_format == 'gdb':
                print(f"Saving to {gdb_path}...")
                df_clean, dropped = drop_empty_geometries(df)
                if dropped:
                    print(f"Warning: Dropped {dropped} features with null/empty geometry for layer {layer_name}.")
                geom_types = unique_geometry_types(df_clean)
                if len(geom_types) > 1:
                    print(
                        f"Skipping layer {layer_name}: mixed geometry types detected {geom_types}. "
                        "GDB writes generally require a single geometry type per layer."
                    )
                    return False
                with container_write_lock:
                    df_clean.to_file(gdb_path, driver='FileGDB', layer=layer_name)
            elif output_format == 'gpkg':
                print(f"Saving to {gpkg_path}...")
                df_clean, dropped = drop_empty_geometries(df)
                if dropped:
                    print(f"Warning: Dropped {dropped} features with null/empty geometry for layer {layer_name}.")
                with container_write_lock:
                    df_clean.to_file(gpkg_path, driver='GPKG', layer=layer_name)
            elif output_format in ['geoparquet', 'parquet', 'ndjson']:
                ext = '.parquet' if output_format in ['geoparquet', 'parquet'] else '.ndjson'
                output_path = os.path.join(output_dir, f"{layer_name}{ext}")
                print(f"Saving to {output_path}...")
                if output_format == 'parquet':
                    df_to_save = df.drop(columns='geometry', errors='ignore')
                    df_to_save.to_parquet(output_path)
                elif output_format == 'geoparquet':
                    df_clean, dropped = drop_empty_geometries(df)
                    if dropped:
                        print(f"Warning: Dropped {dropped} features with null/empty geometry for layer {layer_name}.")
                    df_clean.to_parquet(output_path)
                else:  # ndjson
                    df_clean, dropped = (drop_empty_geometries(df) if is_spatial else (df, 0))
                    if dropped:
                        print(f"Warning: Dropped {dropped} features with null/empty geometry for layer {layer_name}.")
                    write_ndjson(df_clean, output_path)
            else:
                file_extension = {
                    'geojson': '.geojson', 'shapefile': '.shp', 'csv': '.csv'
                }[output_format]
                output_path = os.path.join(output_dir, f"{layer_name}{file_extension}")
                print(f"Saving to {output_path}...")
                if output_format == 'csv':
                    df.drop(columns='geometry', errors='ignore').to_csv(output_path, index=False)
                else:
                    df.to_file(output_path, driver='GeoJSON' if output_format == 'geojson' else None)

            print(f"Successfully saved {layer_name}.")
            return True
        except Exception as e:
            print(f"Failed to process layer {layer_name} (ID: {layer_id}). Error: {e}")
            return False

    layers = list(service_metadata['layers'] or [])
    tables = service_metadata.get('tables') or []
    if tables and output_format in SPATIAL_ONLY_FORMATS:
        names = ', '.join(str(t.get('name') or t['id']) for t in tables)
        print(
            f"Skipping {len(tables)} non-spatial table(s) that cannot be saved as "
            f"{output_format}: {names}. Use csv, parquet or ndjson to export them."
        )
    else:
        layers += tables

    layer_names = _unique_layer_names(
        [layer for layer in layers if layer.get('type') != 'Group Layer']
    )

    if workers <= 1:
        for layer in layers:
            process_layer(layer)
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(process_layer, layer) for layer in layers]
            for _ in as_completed(futures):
                pass