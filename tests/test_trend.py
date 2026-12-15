"""Tests for Sen's slope / Mann-Kendall trend analysis and the annual index series."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from eo_mcp.core.trend import mann_kendall_trend, sens_slope, to_decimal_year
from eo_mcp.core.index_series import (
    annual_index_series,
    scene_index_stat,
    scl_valid_mask,
    season_window,
)
from eo_mcp.server import compute_trend_statistics, analyze_spectral_trend


def test_decimal_year_parsing():
    assert to_decimal_year("2020") == 2020.0
    assert to_decimal_year("2021-01-01") == 2021.0
    assert to_decimal_year("2020-07") == pytest.approx(2020 + 182 / 366)
    assert to_decimal_year("2024-01-01T00:00:00Z") == 2024.0


def test_sens_slope_is_median_of_pairwise_slopes():
    # Pairwise slopes of (0,0),(1,1),(2,10): 1, 5, 9 -> median 5
    assert sens_slope([0, 1, 2], [0, 1, 10]) == 5.0


def test_original_mk_textbook_values():
    # Strictly increasing series of 10: S = 45, Var(S) = 10*9*25/18 = 125
    res = mann_kendall_trend(list(range(10)), list(range(2010, 2020)), test="original")
    assert res["s"] == 45
    assert res["var_s"] == pytest.approx(125.0)
    assert res["z"] == pytest.approx(44 / np.sqrt(125), abs=1e-6)
    assert res["trend"] == "increasing" and res["significant"]
    assert res["slope"] == pytest.approx(1.0)
    assert res["tau"] == pytest.approx(1.0)


def test_ties_reduce_variance():
    res = mann_kendall_trend([1, 1, 2, 2, 3, 3], [1, 2, 3, 4, 5, 6], test="original")
    # n=6: 6*5*17/18 = 28.333; three ties of 2: 3*2*1*9/18 = 3 -> 25.333
    assert res["var_s"] == pytest.approx(25.333333, abs=1e-5)


def test_no_trend_on_flat_series():
    res = mann_kendall_trend([0.5] * 8, list(range(8)), test="original")
    assert res["trend"] == "no trend" and res["slope"] == 0.0


def test_decreasing_per_decade_with_uneven_dates():
    dates = ["2015-06-01", "2016-06-01", "2018-06-01", "2019-06-01", "2023-06-01", "2024-06-01"]
    t = [to_decimal_year(d) for d in dates]
    vals = [0.8 - 0.02 * (ti - t[0]) for ti in t]
    res = mann_kendall_trend(vals, dates, test="original", per="decade")
    assert res["trend"] == "decreasing"
    assert res["slope"] == pytest.approx(-0.2, abs=1e-6)


def test_missing_values_dropped_and_min_points():
    res = mann_kendall_trend([1, None, 2, float("nan"), 3, 4], list(range(6)), test="original")
    assert res["n"] == 4 and res["dropped_missing"] == 2
    with pytest.raises(ValueError):
        mann_kendall_trend([1, 2, None], [1, 2, 3])


def test_hamed_rao_inflates_variance_for_autocorrelated_series():
    rng = np.random.default_rng(42)
    x = np.cumsum(rng.normal(0, 1, 60))  # random walk: strongly autocorrelated
    t = list(range(60))
    orig = mann_kendall_trend(list(x), t, test="original")
    hr = mann_kendall_trend(list(x), t, test="hamed_rao")
    assert hr["var_s"] > orig["var_s"]
    assert hr["p_value"] >= orig["p_value"]
    assert hr["slope"] == orig["slope"]


def test_seasonal_requires_labels_and_sums_seasons():
    n = 48
    x = [np.sin(i / 12 * 2 * np.pi) + 0.01 * i for i in range(n)]
    t = [2000 + i / 12 for i in range(n)]
    with pytest.raises(ValueError):
        mann_kendall_trend(x, t, test="seasonal")
    res = mann_kendall_trend(x, t, test="seasonal", seasons=[i % 12 for i in range(n)])
    # Each of 12 seasons has 4 strictly increasing values: S = 12 * 6
    assert res["s"] == 72
    assert res["slope"] == pytest.approx(0.12, abs=1e-6)


def test_matches_pymannkendall_when_available():
    mk = pytest.importorskip("pymannkendall")
    rng = np.random.default_rng(7)
    x = np.cumsum(rng.normal(0.02, 0.1, 25))
    t = list(range(25))
    for name, fn in (("original", mk.original_test),
                     ("hamed_rao", mk.hamed_rao_modification_test),
                     ("yue_wang", mk.yue_wang_modification_test)):
        ours = mann_kendall_trend(list(x), t, test=name)
        ref = fn(x)
        assert ours["s"] == ref.s
        assert ours["z"] == pytest.approx(ref.z, abs=1e-5)
        assert ours["p_value"] == pytest.approx(ref.p, abs=1e-6)
        assert ours["slope"] == pytest.approx(ref.slope, abs=1e-8)


def test_compute_trend_statistics_tool_json():
    out = json.loads(compute_trend_statistics([0.1, 0.2, 0.3, 0.4, 0.5], ["2020", "2021", "2022", "2023", "2024"],
                                              test="original"))
    assert out["trend"] == "increasing" and out["source"] == "USER_SUPPLIED_SERIES"
    err = json.loads(compute_trend_statistics([1, 2], ["2020", "2021"]))
    assert "error" in err


# ---- annual index series (no network: injected search/read) ----

def test_scl_mask_and_scene_stat():
    assert scl_valid_mask(np.array([0, 3, 4, 5, 6, 7, 8, 9, 10, 11])).tolist() == [
        False, False, True, True, True, True, False, False, False, False]
    nir = np.full((4, 4), 0.5)
    red = np.full((4, 4), 0.1)
    scl = np.full((4, 4), 4)
    scl[0, :] = 9  # one cloudy row, excluded
    nir[0, :] = 0.05
    st = scene_index_stat(nir, red, scl)
    assert st["value"] == pytest.approx((0.5 - 0.1) / 0.6)
    assert st["valid_fraction"] == 0.75
    st2 = scene_index_stat(nir, red, np.full((4, 4), 8))
    assert st2["value"] is None


def test_season_window_rfc3339():
    assert season_window(2024, [6, 7, 8]) == "2024-06-01T00:00:00Z/2024-08-31T23:59:59Z"
    assert season_window(2024, [2]) == "2024-02-01T00:00:00Z/2024-02-29T23:59:59Z"


def _item(iid, day, cloud, nir_dn, bbox=(0, 0, 1, 1)):
    asset = lambda href: SimpleNamespace(
        href=href, extra_fields={"raster:bands": [{"scale": 0.0001, "offset": -0.1}]})
    return SimpleNamespace(
        id=iid, datetime=None, bbox=list(bbox), geometry=None,
        properties={"eo:cloud_cover": cloud, "datetime": f"{day}T10:00:00Z",
                    "s2:processing_baseline": "05.00", "earthsearch:boa_offset_applied": False},
        assets={"nir": asset(f"nir|{nir_dn}"), "red": asset("red|2000"), "scl": SimpleNamespace(href="scl|4", extra_fields={})},
    )


def _reader(href, bbox, factor):
    kind, val = href.split("|")
    return np.full((1, 3, 3), float(val)), {}


def test_annual_series_median_offset_and_coverage():
    items = {
        "2020": [_item("a", "2020-06-10", 5, 5000), _item("b", "2020-07-10", 1, 4000),
                 _item("c", "2020-08-10", 9, 6000),
                 _item("far", "2020-06-11", 0, 9000, bbox=(5, 5, 6, 6))],  # does not cover AOI
        "2021": [],
    }
    series = annual_index_series(
        bbox=[0.2, 0.2, 0.4, 0.4], years=[2020, 2021], months=[6, 7, 8], index="NDVI",
        search_items=lambda w: items[w[:4]], read_window=_reader, scenes_per_year=3, workers=1)
    y20, y21 = series
    # reflectance = DN*1e-4 - 0.1 ; red = 0.1 ; nir = 0.4/0.3/0.5
    expect = sorted([(0.4 - 0.1) / 0.5, (0.3 - 0.1) / 0.4, (0.5 - 0.1) / 0.6])[1]
    assert y20["value"] == pytest.approx(round(expect, 5))
    assert y20["n_scenes"] == 3 and y20["candidates_covering_aoi"] == 3
    assert [s["scene_id"] for s in y20["scenes"]] == ["b", "a", "c"]  # by cloud cover
    assert y21["value"] is None and y21["n_scenes"] == 0


def test_analyze_spectral_trend_validates_inputs():
    assert "error" in json.loads(analyze_spectral_trend([0, 0, 1, 1]))
    assert "error" in json.loads(analyze_spectral_trend([0, 0, 0.1, 0.1], index="FOO"))
    assert "error" in json.loads(analyze_spectral_trend([0, 0, 0.1, 0.1], months=[11, 1]))
    assert "error" in json.loads(analyze_spectral_trend([0, 0, 0.1, 0.1], start_year=2010, end_year=2030))


def test_nonphysical_reflectance_is_masked_and_index_bounded():
    nir = np.array([[0.30, 0.30], [-0.02, 0.30]])
    red = np.array([[0.05, 0.05], [0.019, 0.05]])  # pixel (1,0): a+b ~ 0 -> would explode
    st = scene_index_stat(nir, red, np.full((2, 2), 4))
    assert st["valid_pixels"] == 3
    assert -1 <= st["value"] <= 1


def test_water_excluded_for_vegetation_index_only():
    nir = np.full((2, 2), 0.4); red = np.full((2, 2), 0.1)
    scl = np.array([[4, 4], [6, 6]])
    assert scene_index_stat(nir, red, scl, scl_classes=(4, 5, 7))["valid_fraction"] == 0.5
    assert scene_index_stat(nir, red, scl, scl_classes=(4, 5, 6, 7))["valid_fraction"] == 1.0


def test_offset_not_applied_twice_on_earth_search_harmonized_items():
    from eo_mcp.core.index_series import _scale_offset
    asset = SimpleNamespace(extra_fields={"raster:bands": [{"scale": 0.0001, "offset": -0.1}]})
    assert _scale_offset(asset, {"earthsearch:boa_offset_applied": True, "s2:processing_baseline": "05.00"}) == (0.0001, 0.0)
    assert _scale_offset(asset, {"earthsearch:boa_offset_applied": False, "s2:processing_baseline": "04.00"}) == (0.0001, -0.1)
    assert _scale_offset(asset, {"s2:processing_baseline": "02.09"}) == (0.0001, 0.0)
