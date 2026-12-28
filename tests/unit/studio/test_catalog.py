import pytest
import yaml
from fastapi.testclient import TestClient

from metrickite.semantic.loader import load_catalog
from metrickite_studio.app import create_app


@pytest.mark.parametrize("pure", [True, False])
def test_catalog_and_core_audit(tmp_path, monkeypatch, model_yaml_path, pure_ossie_yaml_path, pure):
    monkeypatch.chdir(tmp_path)
    path = pure_ossie_yaml_path if pure else model_yaml_path
    catalog = load_catalog(path, strict_ossie=True)
    with TestClient(create_app(model=path)) as client:
        response = client.get("/api/model")
        assert response.status_code == 200
        model = response.json()
        assert model["version_hash"] == catalog.version_hash
        assert model["validation"]["status"] == "passed"
        assert model["acceptance"]["status"] == "not_checked"
        assert model["acceptance"]["accepted"] is False
        assert len(model["datasets"]) == len(catalog.datasets)
        assert sum(d["role"] == "fact" for d in model["datasets"]) == (1 if pure else 3)
        for d in model["datasets"]:
            assert d["time_policy"]["mode"] == catalog.datasets[d["name"]].time_policy_mode
            assert d["fields"]
        assert len(model["relationships"]) == len(catalog.relationships)
        for edge in model["relationships"]:
            ref = catalog.relationships[edge["name"]]
            assert edge["from_columns"] == list(ref.from_columns)
            assert edge["to_columns"] == list(ref.to_columns)
            assert edge["cardinality"] == ref.cardinality
        assert model["paths"]
        metrics = {m["name"]: m for m in model["metrics"]}
        name = "avg_revenue_per_customer" if pure else "incident_per_100_orders"
        assert len(metrics[name]["root_datasets"]) == (1 if pure else 2)
        assert len(metrics[name]["dependencies"]) == 2
        assert all(metrics[dep]["type"] == "base" for dep in metrics[name]["dependencies"])
        assert metrics[name]["expression"] == catalog.metrics[name].expression_raw


def test_read_only_reload(tmp_path, monkeypatch, model_yaml_path):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "model.yaml"
    original = model_yaml_path.read_text()
    path.write_text(original)
    with TestClient(create_app(model=path)) as client:
        first = client.get("/api/model").json()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert client.request(method, "/api/model", json={"name": "overwrite"}).status_code == 405
        assert path.read_text() == original
        path.write_text(original.replace("commerce_ops_warehouse", "renamed"))
        latest = client.post("/api/model/reload").json()
        assert latest["version_hash"] != first["version_hash"] and latest["model_name"] == "renamed"
        assert client.get("/api/workspace").json()["catalog_version"] == latest["version_hash"]
        for invalid in (
            "name: [",
            original.replace("SUM(gross_sales)", "SUM(dws_orders.undefined_field)"),
        ):
            path.write_text(invalid)
            response = client.post("/api/model/reload")
            assert response.status_code == 422, response.text[:150]
            detail = response.json()["detail"]
            assert detail["code"] and detail["message"] and detail["status"] == "failed"
            assert client.get("/api/model").status_code == 422
        path.write_text(original)
        assert client.post("/api/model/reload").json()["version_hash"] == first["version_hash"]


def test_snowflake_path(tmp_path, monkeypatch, pure_ossie_yaml_path):
    monkeypatch.chdir(tmp_path)
    model = yaml.safe_load(pure_ossie_yaml_path.read_text())
    model["datasets"].append(
        {
            "name": "countries",
            "source": "retail.countries",
            "primary_key": ["country"],
            "fields": [{"name": "country", "expression": {"sql": "country"}, "datatype": "String"}],
        }
    )
    model["relationships"].append(
        {
            "name": "customer_country",
            "from": "dim_customers",
            "to": "countries",
            "from_columns": ["country"],
            "to_columns": ["country"],
            "cardinality": "ManyToOne",
        }
    )
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(model))
    with TestClient(create_app(model=path)) as client:
        body = client.get("/api/model").json()
        assert "paths" in body, body
        assert {
            "from": "fct_orders",
            "to": "countries",
            "relationships": ["orders_to_customers", "customer_country"],
        } in body["paths"]
