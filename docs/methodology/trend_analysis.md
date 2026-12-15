# Multi-Year Spectral Trend Analysis (Sen's Slope + Mann-Kendall)

Tools: `analyze_spectral_trend`, `compute_trend_statistics`
Code: `src/eo_mcp/core/trend.py`, `src/eo_mcp/core/index_series.py`

## What it answers

Is this place greening or browning (or wetting/drying, or recovering from fire) over the
years, how fast, and how sure is that? The answer is a monotonic trend over one value per
year, not a forecast and not a per-pixel map.

## Series construction (`analyze_spectral_trend`)

1. For each year, Sentinel-2 L2A items (Earth Search v1) inside a fixed seasonal window
   (default June-August) under a scene-level `eo:cloud_cover` limit are searched.
2. Items whose footprint does not cover the AOI are dropped, one item per acquisition date
   is kept, and items are ranked by cloud cover, then id (deterministic).
3. For each candidate the two index bands and SCL are read as COG windows. Pixels are kept
   where SCL is 4, 5 or 7 (vegetation, not-vegetated, unclassified; 6 water is also kept for
   NDWI) and both reflectances are in (0, 1.5]. A scene needs at least 50% such pixels.
4. Reflectance = DN x scale (+ offset only for processing-baseline 04.00+ items that Earth
   Search has not already harmonized, i.e. `earthsearch:boa_offset_applied` is not true).
5. A scene's value is the mean index over its valid pixels; a year's value is the median of
   up to `scenes_per_year` scene values. Years with no clear scene are missing, never filled.

Indices: NDVI (Rouse et al. 1974), NDMI (Gao 1996), NBR (Key & Benson 2006),
NDWI (McFeeters 1996).

## Trend test (`compute_trend_statistics` and the second step above)

- **Sen's slope** (Theil 1950; Sen 1968): median of all pairwise slopes, computed against
  real dates (decimal years), so uneven spacing and missing years are handled. Confidence
  interval after Gilbert (1987).
- **Mann-Kendall** S, Var(S) with the tie correction, continuity-corrected Z, two-sided p
  (Mann 1945; Kendall 1975).
- **Hamed & Rao (1998)** modified test (default): Var(S) is multiplied by
  n/n* = 1 + 2/(n(n-1)(n-2)) * sum (n-i)(n-i-1)(n-i-2) rho_i over lags i whose rank
  autocorrelation of the Sen-detrended series is significant at alpha.
- **Yue & Wang (2004)**: n/n* = 1 + 2 * sum (1 - i/n) rho_i of the detrended series.
- **Seasonal Kendall** (Hirsch et al. 1982): S and Var(S) summed over seasons, Sen's slope
  from within-season pairs (`compute_trend_statistics` only, needs season labels).

The definitions match `pymannkendall` (Hussain & Mahmud 2019); the unit tests cross-check
S, Z, p and slope against it when it is installed.

## Provenance

The workflow (summarise a data cube per year, then Sen's slope with a modified
Mann-Kendall test, a minimum number of valid dates) follows the Trend Analysis and
Summarise-over-time tools of [RustGIS](https://github.com/opengeos/RustGIS) (Apache-2.0,
`cube.trend` / `cube.reduce`). EO-MCP's code is an independent Python implementation from
the papers; no RustGIS code was copied. Annual-aggregate trend testing for greening and
browning follows de Jong et al. (2011) and Forkel et al. (2013).

## Limits

- An AOI mean hides contrasts inside the box; keep the box to one land cover.
- 8-10 annual values give a low-power test; treat a non-significant result as "not
  shown", not "no change".
- S2A/S2B/S2C are not cross-calibrated here; the SCL is Sen2Cor's and misses some thin
  cloud and haze; the season window is fixed across years.

## References

- Mann, H. B. (1945). Econometrica 13(3), 245-259. DOI: 10.2307/1907187
- Kendall, M. G. (1975). Rank Correlation Methods. Griffin, London.
- Theil, H. (1950). Indagationes Mathematicae 12, 85-91.
- Sen, P. K. (1968). JASA 63(324), 1379-1389. DOI: 10.1080/01621459.1968.10480934
- Hirsch, R. M., Slack, J. R., & Smith, R. A. (1982). WRR 18(1), 107-121. DOI: 10.1029/WR018i001p00107
- Gilbert, R. O. (1987). Statistical Methods for Environmental Pollution Monitoring. Van Nostrand Reinhold.
- Hamed, K. H., & Rao, A. R. (1998). J. Hydrology 204, 182-196. DOI: 10.1016/S0022-1694(97)00125-X
- Yue, S., & Wang, C. Y. (2004). Water Resources Management 18, 201-218. DOI: 10.1023/B:WARM.0000043140.61082.60
- Hussain, M. M., & Mahmud, I. (2019). JOSS 4(39), 1556. DOI: 10.21105/joss.01556
- de Jong, R., et al. (2011). RSE 115(2), 692-702. DOI: 10.1016/j.rse.2010.10.011
- Forkel, M., et al. (2013). Remote Sensing 5(5), 2113-2144. DOI: 10.3390/rs5052113
- Main-Knorn, M., et al. (2017). Sen2Cor for Sentinel-2. Proc. SPIE 10427. DOI: 10.1117/12.2278218
- Wu, Q., et al. (2026). RustGIS. Zenodo. https://github.com/opengeos/RustGIS
