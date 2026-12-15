"""Non-parametric monotonic trend analysis for Earth observation time series.

Sen's slope with a Mann-Kendall significance test, in four variants:

- ``original``: Mann (1945) / Kendall (1975), for serially independent values.
- ``hamed_rao``: Hamed & Rao (1998) variance correction using the significant
  lags of the autocorrelation of the ranks of the detrended series. This is the
  default because NDVI and temperature series are autocorrelated, and the plain
  test then reports too many significant trends.
- ``yue_wang``: Yue & Wang (2004) effective-sample-size correction from the
  autocorrelation of the detrended series.
- ``seasonal``: Hirsch, Slack & Smith (1982) seasonal Kendall test, which sums
  S and Var(S) over seasons and takes Sen's slope from within-season pairs.

Slopes are computed against real time (decimal years), so unevenly spaced
observations are handled. The workflow (Sen's slope + modified Mann-Kendall
over a stack of index rasters, a minimum count of valid dates) follows the
Trend Analysis tool of RustGIS (https://github.com/opengeos/RustGIS,
Apache-2.0). This module is an independent implementation from the papers
below; no RustGIS or pymannkendall code is copied. The test definitions match
those of pymannkendall (Hussain & Mahmud 2019), ties included, so results can
be cross-checked against it.

References:
- Mann, H. B. (1945). Nonparametric tests against trend. Econometrica, 13(3), 245-259.
  DOI: 10.2307/1907187
- Kendall, M. G. (1975). Rank Correlation Methods. 4th ed. Charles Griffin, London.
- Sen, P. K. (1968). Estimates of the regression coefficient based on Kendall's tau.
  JASA, 63(324), 1379-1389. DOI: 10.1080/01621459.1968.10480934
- Theil, H. (1950). A rank-invariant method of linear and polynomial regression analysis.
  Indagationes Mathematicae, 12, 85-91.
- Hirsch, R. M., Slack, J. R., & Smith, R. A. (1982). Techniques of trend analysis for
  monthly water quality data. Water Resources Research, 18(1), 107-121.
  DOI: 10.1029/WR018i001p00107
- Gilbert, R. O. (1987). Statistical Methods for Environmental Pollution Monitoring.
  Van Nostrand Reinhold, New York. (Sen's slope confidence interval.)
- Hamed, K. H., & Rao, A. R. (1998). A modified Mann-Kendall trend test for
  autocorrelated data. Journal of Hydrology, 204(1-4), 182-196.
  DOI: 10.1016/S0022-1694(97)00125-X
- Yue, S., & Wang, C. Y. (2004). The Mann-Kendall test modified by effective sample size
  to detect trend in serially correlated hydrological series. Water Resources Management,
  18(3), 201-218. DOI: 10.1023/B:WARM.0000043140.61082.60
- Hussain, M. M., & Mahmud, I. (2019). pyMannKendall: a python package for non parametric
  Mann Kendall family of trend tests. JOSS, 4(39), 1556. DOI: 10.21105/joss.01556
- de Jong, R., de Bruin, S., de Wit, A., Schaepman, M. E., & Dent, D. L. (2011).
  Analysis of monotonic greening and browning trends from global NDVI time-series.
  Remote Sensing of Environment, 115(2), 692-702. DOI: 10.1016/j.rse.2010.10.011
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Union

import numpy as np
from scipy.stats import norm, rankdata

TESTS = ("original", "hamed_rao", "yue_wang", "seasonal")
MIN_POINTS = 4

DateLike = Union[str, date, datetime, int, float]


def to_decimal_year(value: DateLike) -> float:
    """Convert an ISO date/datetime string, date, datetime, or number to a decimal year.

    '2024' -> 2024.0, '2024-07' -> July 1 2024, '2024-07-15' and full ISO datetimes as given.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        s = str(value).strip()
        if len(s) == 4 and s.isdigit():
            return float(s)
        if len(s) == 7 and s[4] == "-":
            s = s + "-01"
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None) - (dt.utcoffset() or timedelta(0))
    start = datetime(dt.year, 1, 1)
    end = datetime(dt.year + 1, 1, 1)
    return dt.year + (dt - start).total_seconds() / (end - start).total_seconds()


def _mk_score(x: np.ndarray) -> float:
    n = len(x)
    s = 0.0
    for k in range(n - 1):
        s += np.sign(x[k + 1:] - x[k]).sum()
    return float(s)


def _variance_s(x: np.ndarray) -> float:
    n = len(x)
    _, counts = np.unique(x, return_counts=True)
    tie_term = float(np.sum(counts * (counts - 1) * (2 * counts + 5)))
    return (n * (n - 1) * (2 * n + 5) - tie_term) / 18.0


def _z_score(s: float, var_s: float) -> float:
    if var_s <= 0:
        return 0.0
    if s > 0:
        return (s - 1) / np.sqrt(var_s)
    if s < 0:
        return (s + 1) / np.sqrt(var_s)
    return 0.0


def _pairwise_slopes(t: np.ndarray, x: np.ndarray) -> np.ndarray:
    i, j = np.triu_indices(len(x), k=1)
    dt = t[j] - t[i]
    keep = dt != 0
    return (x[j][keep] - x[i][keep]) / dt[keep]


def _acf(x: np.ndarray, nlags: int) -> np.ndarray:
    y = x - x.mean()
    n = len(x)
    acov = np.correlate(y, y, "full")[n - 1:] / n
    if acov[0] == 0:
        return np.zeros(nlags + 1)
    return acov[: nlags + 1] / acov[0]


def sens_slope(t: Sequence[float], x: Sequence[float]) -> float:
    """Theil-Sen slope: the median of all pairwise slopes (x units per t unit)."""
    slopes = _pairwise_slopes(np.asarray(t, float), np.asarray(x, float))
    return float(np.median(slopes)) if slopes.size else float("nan")


def _slope_confidence(slopes: np.ndarray, var_s: float, alpha: float) -> List[Optional[float]]:
    """Gilbert (1987) rank-based confidence interval of Sen's slope."""
    n_pairs = slopes.size
    if n_pairs == 0 or var_s <= 0:
        return [None, None]
    srt = np.sort(slopes)
    c = norm.ppf(1 - alpha / 2) * np.sqrt(var_s)
    m1 = int(round((n_pairs - c) / 2.0))
    m2 = int(round((n_pairs + c) / 2.0))
    lower = float(srt[m1 - 1]) if 1 <= m1 <= n_pairs else None
    upper = float(srt[m2]) if 0 <= m2 < n_pairs else None
    return [lower, upper]


def mann_kendall_trend(
    values: Sequence[Optional[float]],
    times: Sequence[DateLike],
    test: str = "hamed_rao",
    alpha: float = 0.05,
    seasons: Optional[Sequence[Any]] = None,
    per: str = "year",
) -> Dict[str, Any]:
    """Sen's slope and a Mann-Kendall trend test on one time series.

    Args:
        values: Observations; None/NaN are dropped (with their times and seasons).
        times: One date per value (ISO string, date, or decimal year).
        test: 'original', 'hamed_rao' (default), 'yue_wang', or 'seasonal'.
        alpha: Significance level (default 0.05).
        seasons: Season label per value; required for test='seasonal'
            (e.g. the month number of each observation).
        per: Slope unit: 'year' (default) or 'decade'.

    Returns:
        Dict with trend ('increasing' | 'decreasing' | 'no trend'), significant, p_value,
        z, tau, s, var_s, slope (per year or decade), slope confidence interval,
        intercept, n, and the method/citation.

    Raises:
        ValueError: bad arguments or fewer than 4 valid observations.
    """
    test = (test or "hamed_rao").lower().strip()
    if test not in TESTS:
        raise ValueError(f"Unknown test '{test}'. Use one of {list(TESTS)}.")
    if not 0 < alpha < 1:
        raise ValueError("alpha must be between 0 and 1.")
    per = (per or "year").lower().strip()
    if per not in ("year", "decade"):
        raise ValueError("per must be 'year' or 'decade'.")
    if len(values) != len(times):
        raise ValueError(f"values ({len(values)}) and times ({len(times)}) differ in length.")
    if test == "seasonal":
        if seasons is None or len(seasons) != len(values):
            raise ValueError("test='seasonal' needs one season label per value.")

    t_all = np.array([to_decimal_year(v) for v in times], dtype=float)
    x_all = np.array([np.nan if v is None else float(v) for v in values], dtype=float)
    ok = np.isfinite(x_all) & np.isfinite(t_all)
    t = t_all[ok]
    x = x_all[ok]
    s_lab = None if seasons is None else [seasons[i] for i in np.flatnonzero(ok)]
    order = np.argsort(t, kind="stable")
    t, x = t[order], x[order]
    if s_lab is not None:
        s_lab = [s_lab[i] for i in order]
    n = int(x.size)
    dropped = int(len(values) - n)
    if n < MIN_POINTS:
        raise ValueError(f"Need at least {MIN_POINTS} valid observations, got {n}.")

    notes: List[str] = []
    if test == "seasonal":
        s_total = 0.0
        var_total = 0.0
        slope_parts = []
        n_seasons = 0
        for lab in sorted(set(s_lab), key=str):
            idx = np.array([k for k, v in enumerate(s_lab) if v == lab])
            if idx.size < 2:
                continue
            n_seasons += 1
            xs, ts = x[idx], t[idx]
            s_total += _mk_score(xs)
            var_total += _variance_s(xs)
            slope_parts.append(_pairwise_slopes(ts, xs))
        slopes = np.concatenate(slope_parts) if slope_parts else np.array([])
        s, var_s = s_total, var_total
        var_orig = var_total
        if n_seasons == 0:
            raise ValueError("No season has two or more observations.")
        notes.append(f"{n_seasons} seasons with 2+ observations.")
    else:
        s = _mk_score(x)
        var_orig = _variance_s(x)
        var_s = var_orig
        slopes = _pairwise_slopes(t, x)
        if test in ("hamed_rao", "yue_wang"):
            if n < 3:
                raise ValueError("Autocorrelation corrections need at least 3 observations.")
            # Detrend with Sen's slope on the observation index, as both papers do.
            idx_slope = float(np.median(_pairwise_slopes(np.arange(n, dtype=float), x)))
            detrended = x - np.arange(1, n + 1) * idx_slope
            if test == "hamed_rao":
                r = _acf(rankdata(detrended), n - 1)
                bound = norm.ppf(1 - alpha / 2) / np.sqrt(n)
                acc = 0.0
                used = []
                for lag in range(1, n):
                    if abs(r[lag]) > bound:
                        acc += (n - lag) * (n - lag - 1) * (n - lag - 2) * r[lag]
                        used.append(lag)
                factor = 1 + 2.0 / (n * (n - 1) * (n - 2)) * acc
                notes.append(
                    f"Hamed-Rao correction factor n/n* = {factor:.4f} from significant lags {used or 'none'}."
                )
            else:
                r = _acf(detrended, n - 1)
                lags = np.arange(1, n)
                factor = 1 + 2 * float(np.sum((1 - lags / n) * r[lags]))
                notes.append(f"Yue-Wang effective sample size factor n/n* = {factor:.4f}.")
            var_s = var_orig * factor

    z = _z_score(s, var_s)
    p = float(2 * (1 - norm.cdf(abs(z))))
    significant = bool(p < alpha)
    trend = "no trend" if not significant else ("increasing" if z > 0 else "decreasing")
    tau = float(s / (0.5 * n * (n - 1)))
    slope = float(np.median(slopes)) if slopes.size else float("nan")
    ci = _slope_confidence(slopes, var_orig if test != "seasonal" else var_s, alpha)
    intercept = float(np.median(x) - np.median(t) * slope) if np.isfinite(slope) else None
    fitted = (
        [round(intercept + slope * float(t[0]), 6), round(intercept + slope * float(t[-1]), 6)]
        if intercept is not None else [None, None]
    )
    scale = 10.0 if per == "decade" else 1.0

    return {
        "test": test,
        "trend": trend,
        "significant": significant,
        "alpha": alpha,
        "p_value": float(f"{p:.6g}"),
        "z": round(float(z), 6),
        "tau": round(tau, 6),
        "s": s,
        "var_s": round(float(var_s), 6),
        "slope": round(slope * scale, 8) if np.isfinite(slope) else None,
        "slope_unit": f"per {per}",
        "slope_ci": [None if c is None else round(c * scale, 8) for c in ci],
        "fitted_start_end": fitted,
        "first_time": round(float(t[0]), 4),
        "last_time": round(float(t[-1]), 4),
        "n": n,
        "dropped_missing": dropped,
        "time_span_years": round(float(t[-1] - t[0]), 4),
        "notes": notes,
    }
