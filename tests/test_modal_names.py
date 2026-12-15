from tps.modal_names import modal_names


def test_modal_name_defaults_and_environment_overrides(monkeypatch):
    names = (
        "TPS_VOLUME",
        "TPS_APP_NAME",
        "TPS_INDEX_APP",
        "TPS_REFRESH_APP",
        "TPS_KEYS_SECRET",
        "TPS_BROWSER_APP",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)

    assert modal_names() == {
        "TPS_VOLUME": "target-poc-data",
        "TPS_APP_NAME": "target-product-search",
        "TPS_INDEX_APP": "target-product-search",
        "TPS_REFRESH_APP": "target-product-refresh",
        "TPS_KEYS_SECRET": "target-search-keys",
        "TPS_BROWSER_APP": "tps-browser",
    }

    monkeypatch.setenv("TPS_VOLUME", "isolated-data")
    monkeypatch.setenv("TPS_BROWSER_APP", "isolated-browser")
    assert modal_names()["TPS_VOLUME"] == "isolated-data"
    assert modal_names()["TPS_BROWSER_APP"] == "isolated-browser"
