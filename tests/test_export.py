"""Tests that run extraction and export end to end against a fake Esri server."""
import json

import geopandas as gpd
import pandas as pd
import pytest
from click.testing import CliRunner

from ezesri import bulk_export, extract_layer
from ezesri.cli import cli
from ezesri.extract import _unique_layer_names

SERVICE = "http://example.test/FeatureServer"
LAYER = f"{SERVICE}/0"
DATE_FIELD = {"name": "FILED", "type": "esriFieldTypeDate"}


class FakeServer:
    """Answers metadata, ID and feature queries, truncating like a real server."""

    def __init__(self, ids, limit=1000, deleted=(), service=None, tables=(),
                 with_ids=True, advertise_limit=True):
        self.ids = list(ids)
        self.limit = limit
        self.deleted = set(deleted)
        self.service = service
        self.tables = set(tables)
        self.with_ids = with_ids
        self.advertise_limit = advertise_limit
        self.batches = []

    def __call__(self, url, method="get", params=None, data=None, **kwargs):
        self.payload = self._respond(url, method, data)
        response = type("Response", (), {})()
        response.json = lambda payload=self.payload: payload
        return response

    def _respond(self, url, method, data):
        if url.endswith("Server"):
            return self.service
        layer_id = int(url.replace("/query", "").rsplit("/", 1)[1])
        spatial = layer_id not in self.tables
        if method == "post":
            return self._features(data, layer_id, spatial)
        if url.endswith("/query"):
            return {"objectIds": self.ids}
        metadata = {
            "name": "Layer",
            "fields": [{"name": "FID", "type": "esriFieldTypeOID"}, DATE_FIELD],
        }
        if self.advertise_limit:
            metadata["maxRecordCount"] = self.limit
        if spatial:
            metadata["geometryType"] = "esriGeometryPoint"
        return metadata

    def _features(self, data, layer_id, spatial):
        requested = [int(i) for i in data["objectIds"].split(",")]
        self.batches.append(requested)
        features = []
        for oid in [i for i in requested if i not in self.deleted][:self.limit]:
            values = {"LAYER": layer_id, "FILED": 1735689600000}
            if self.with_ids:
                values["FID"] = oid
            if spatial:
                features.append({
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [oid, oid]},
                    "properties": values,
                })
            else:
                features.append({"attributes": values})
        return {"features": features}


@pytest.fixture
def serve(mocker):
    def install(*args, **kwargs):
        server = FakeServer(*args, **kwargs)
        mocker.patch("ezesri.extract.make_request", side_effect=server)
        return server
    return install


# --- Complete downloads ---------------------------------------------------


def test_batch_size_is_capped_at_max_record_count(serve):
    server = serve(range(1, 6), limit=2)
    assert list(extract_layer(LAYER, batch_size=5)["FID"]) == [1, 2, 3, 4, 5]
    assert [len(b) for b in server.batches] == [2, 2, 1]


@pytest.mark.parametrize("tables", [(), (0,)])
def test_unadvertised_truncation_is_refetched(serve, tables):
    serve(range(1, 6), limit=2, advertise_limit=False, tables=tables)
    assert sorted(extract_layer(LAYER)["FID"]) == [1, 2, 3, 4, 5]


def test_truncation_without_ids_shrinks_batches(serve):
    """With no IDs to compare, the batch shrinks until responses are complete."""
    serve(range(1, 6), limit=2, advertise_limit=False, with_ids=False)
    gdf = extract_layer(LAYER)
    assert sorted(gdf.geometry.x) == [1, 2, 3, 4, 5]


def test_deleted_rows_warn_and_keep_the_rest(serve):
    server = serve(range(1, 6), deleted=[3])
    with pytest.warns(UserWarning, match="1 of 5 requested features"):
        gdf = extract_layer(LAYER)
    assert list(gdf["FID"]) == [1, 2, 4, 5]
    assert server.batches == [[1, 2, 3, 4, 5], [3]]


# --- File formats ---------------------------------------------------------


@pytest.mark.parametrize("fmt, name, read", [
    ("geojson", "out.geojson", gpd.read_file),
    ("shapefile", "out.shp", gpd.read_file),
    ("gpkg", "out.gpkg", gpd.read_file),
    ("csv", "out.csv", pd.read_csv),
    ("parquet", "out.parquet", pd.read_parquet),
    ("geoparquet", "out.parquet", gpd.read_parquet),
    ("ndjson", "out.ndjson", lambda p: pd.read_json(p, lines=True)),
])
def test_fetch_writes_dates_in_every_format(serve, tmp_path, fmt, name, read):
    serve([1, 2])
    out = tmp_path / name
    result = CliRunner().invoke(cli, ["fetch", LAYER, "-f", fmt, "-o", str(out)])

    assert out.exists(), result.output
    df = read(out)
    assert len(df) == 2
    if fmt != "ndjson":  # NDJSON nests attributes under "properties"
        assert "2025" in str(df["FILED"].iloc[0])


# --- Bulk export ----------------------------------------------------------


def service(layers, tables=()):
    return {
        "layers": [{"id": i, "name": n, "type": "Feature Layer"} for i, n in layers],
        "tables": [{"id": i, "name": n} for i, n in tables],
    }


@pytest.mark.parametrize("workers", [1, 3])
def test_bulk_export_keeps_layers_with_the_same_name(serve, tmp_path, workers):
    serve([1], service=service([(0, "Parcels"), (1, "parcels"), (2, "Roads")]))
    bulk_export(SERVICE, str(tmp_path), workers=workers)

    written = {p.name: json.loads(p.read_text()) for p in tmp_path.iterdir()}
    assert {
        name: data["features"][0]["properties"]["LAYER"] for name, data in written.items()
    } == {"Parcels_0.geojson": 0, "parcels_1.geojson": 1, "Roads.geojson": 2}


def test_bulk_export_keeps_same_named_layers_in_geopackage(serve, tmp_path):
    serve([1], service=service([(0, "Parcels"), (1, "Parcels")]))
    bulk_export(SERVICE, str(tmp_path), output_format="gpkg")
    layers = gpd.list_layers(tmp_path / "FeatureServer.gpkg")
    assert sorted(layers["name"]) == ["Parcels_0", "Parcels_1"]


def test_bulk_export_includes_tables(serve, tmp_path):
    serve([1, 2], service=service([(0, "Parcels")], [(1, "Owners")]), tables=[1])
    bulk_export(SERVICE, str(tmp_path), output_format="csv")
    assert len(pd.read_csv(tmp_path / "Owners.csv")) == 2
    assert (tmp_path / "Parcels.csv").exists()


def test_bulk_export_reports_tables_it_cannot_write(serve, tmp_path, capsys):
    serve([1], service=service([(0, "Parcels")], [(1, "Owners")]), tables=[1])
    bulk_export(SERVICE, str(tmp_path), output_format="geojson")
    assert "Skipping 1 non-spatial table(s)" in capsys.readouterr().out
    assert [p.name for p in tmp_path.iterdir()] == ["Parcels.geojson"]


def test_unique_names_avoid_existing_names():
    layers = [{"id": 1, "name": "A"}, {"id": 2, "name": "A"}, {"id": 3, "name": "A_1"}]
    names = _unique_layer_names(layers)
    assert names[3] == "A_1"
    assert len({n.lower() for n in names.values()}) == 3
