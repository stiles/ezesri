"""Tests for the web API handler, run against a fake Esri server."""
import csv
import importlib.util
import io
import json
import sys
import types
from pathlib import Path

import pytest
import requests

HANDLER = Path(__file__).parents[1] / "web" / "lambda" / "handler.py"
LAYER = "https://example.test/FeatureServer/0"
POINTS = {"geometryType": "esriGeometryPoint", "maxRecordCount": 2}
TABLE = {"maxRecordCount": 2}


@pytest.fixture
def handler(monkeypatch):
    # boto3 comes with the Lambda runtime and is not a test dependency
    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda name: None)
    )
    monkeypatch.delenv("EXPORT_BUCKET", raising=False)
    spec = importlib.util.spec_from_file_location("lambda_handler_under_test", HANDLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Response:
    ok = True

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


@pytest.fixture
def export(handler, monkeypatch):
    """Runs /extract for five features. on_batch can replace a batch's response."""

    def run(metadata, fmt="geojson", on_batch=None):
        batches = []

        def get(url, **kwargs):
            if url.endswith("/query"):
                return Response({"objectIds": [1, 2, 3, 4, 5]})
            return Response(metadata)

        def post(url, data, **kwargs):
            ids = [int(i) for i in data["objectIds"].split(",")]
            batches.append(ids)
            if metadata.get("geometryType"):
                features = [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [i, i]},
                        "properties": {"ID": i},
                    }
                    for i in ids
                ]
            else:
                features = [{"attributes": {"ID": i, "NAME": f"Row {i}"}} for i in ids]
            payload = {"features": features}
            if on_batch:
                payload = on_batch(len(batches), payload)
            return Response(payload)

        monkeypatch.setattr(requests, "get", get)
        monkeypatch.setattr(requests, "post", post)
        result = handler.lambda_handler({
            "httpMethod": "POST",
            "path": "/extract",
            "queryStringParameters": {"url": LAYER, "format": fmt},
        }, None)
        return result, batches

    return run


def test_layer_exports_every_feature(export):
    result, batches = export(POINTS)
    features = json.loads(result["body"])["features"]
    assert result["statusCode"] == 200
    assert [f["properties"]["ID"] for f in features] == [1, 2, 3, 4, 5]
    assert batches == [[1, 2], [3, 4], [5]]


def network_error(number, payload):
    if number == 2:
        raise requests.exceptions.ConnectionError("down")
    return payload


def esri_error(number, payload):
    return {"error": {"code": 500, "message": "boom"}} if number == 2 else payload


def truncated(number, payload):
    return {"features": payload["features"][:1], "exceededTransferLimit": True}


def truncated_geojson(number, payload):
    return {
        "features": payload["features"][:1],
        "properties": {"exceededTransferLimit": True},
    }


@pytest.mark.parametrize("fmt", ["geojson", "csv"])
@pytest.mark.parametrize(
    "on_batch", [network_error, esri_error, truncated, truncated_geojson]
)
def test_incomplete_export_is_an_error(export, fmt, on_batch):
    """Missing features must fail the request, not return a partial file."""
    result, _ = export(POINTS, fmt=fmt, on_batch=on_batch)
    body = json.loads(result["body"])
    assert result["statusCode"] == 400
    assert "of 5 features" in body["error"]
    assert "features" not in body


def test_table_csv_has_headers_and_values(export):
    result, _ = export(TABLE, fmt="csv")
    rows = list(csv.DictReader(io.StringIO(result["body"])))
    assert len(rows) == 5
    assert rows[0] == {"ID": "1", "NAME": "Row 1"}


def test_table_geojson_has_valid_features(export):
    result, _ = export(TABLE)
    assert json.loads(result["body"])["features"][0] == {
        "type": "Feature",
        "geometry": None,
        "properties": {"ID": 1, "NAME": "Row 1"},
    }


@pytest.mark.parametrize("metadata", [
    {"geometryType": "esriGeometryPoint", "maxRecordCount": None},
    {"geometryType": "esriGeometryPoint"},
])
def test_missing_max_record_count_uses_default(export, metadata):
    result, batches = export(metadata)
    assert result["statusCode"] == 200
    assert batches == [[1, 2, 3, 4, 5]]
