"""Structured exports for objects published to Framework Cloud.

The document format is ``framework.artifact/v1``. Tables carry the rows a person
chose to publish. Models carry coefficients, fit statistics, and other aggregates,
never the observations they were fit on or a serialized model. Optional libraries
(numpy aside) are detected by module and class name and imported only when an object
from them is published.
"""

from __future__ import annotations

import ast
import contextlib
import itertools
import json
import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from pandas.api import types as dtypes

from framework.errors import FrameworkError

SCHEMA = "framework.artifact/v1"
SUMMARY_COLUMNS = 200
HISTOGRAM_BINS = 20
TOP_VALUES = 8
TOP_VALUE_LENGTH = 80
SVG_LIMIT = 5 * 1024 * 1024
CONFIDENCE_LEVEL = 0.95


# --------------------------------------------------------------------------- helpers


def scalar(value: Any) -> Any:
    """Return a JSON scalar while preserving missing values and finite numbers."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    if isinstance(value, (pd.Period, pd.Timedelta, pd.Interval)):
        return str(value)
    raise FrameworkError("Only simple scalar values can be shared. Convert the column explicitly.")


def _classes(source: Any) -> list[tuple[str, str]]:
    return [(cls.__module__, cls.__name__) for cls in type(source).__mro__]


def _from(source: Any, *modules: str) -> bool:
    return any(module.split(".")[0] in modules for module, _ in _classes(source))


def _has_class(source: Any, module: str, *names: str) -> bool:
    return any(m.split(".")[0] == module and n in names for m, n in _classes(source))


def _metric(name: str, value: Any) -> dict[str, Any] | None:
    if value is None or isinstance(value, (list, tuple, dict, set)):
        return None
    if not pd.api.types.is_scalar(value):
        return None
    value = scalar(value)
    return None if value is None else {"name": name, "value": value}


def _metrics(pairs: Iterable[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [m for name, value in pairs if (m := _metric(name, value)) is not None]


def _document(source: Any, kind: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "kind": kind,
        "source": {
            "language": "python",
            "class": [
                f"pandas.{name}"
                if module.startswith("pandas.") and name in ("Series", "DataFrame")
                else f"{module}.{name}"
                for module, name in _classes(source)
                if name != "object"
            ],
        },
        "tables": [],
        "metrics": [],
    }


# --------------------------------------------------------------------------- tables


def _column_type(series: pd.Series) -> str:
    dtype = series.dtype
    if isinstance(dtype, pd.CategoricalDtype):
        dtype = series.cat.categories.dtype
    if dtypes.is_bool_dtype(dtype):
        return "boolean"
    if dtypes.is_numeric_dtype(dtype) and not dtypes.is_complex_dtype(dtype):
        # Browser JSON numbers cannot represent large integer identifiers exactly.
        unsafe_integer = dtypes.is_integer_dtype(dtype) and any(
            abs(int(value)) > 2**53 - 1 for value in series.dropna()
        )
        return "string" if unsafe_integer else "number"
    if isinstance(dtype, pd.ArrowDtype) and dtype.kind == "M" and "date" in str(dtype):
        return "date"
    if dtypes.is_datetime64_any_dtype(dtype):
        return "datetime"
    values = series.dropna()
    if len(values) and all(isinstance(v, date) and not isinstance(v, datetime) for v in values):
        return "date"
    if len(values) and all(isinstance(v, datetime) for v in values):
        return "datetime"
    return "string"


def _top(values: pd.Series) -> list[dict[str, Any]]:
    counts = values.value_counts(dropna=True, sort=True).head(TOP_VALUES)
    top = []
    for value, count in counts.items():
        value = scalar(value)
        top.append({"value": value, "count": int(count)})
    return top


def _histogram(values: np.ndarray[Any, Any]) -> dict[str, list[Any]]:
    low, high = float(values.min()), float(values.max())
    if low == high:
        return {"edges": [low, high], "counts": [len(values)]}
    bins = min(HISTOGRAM_BINS, len(np.unique(values)))
    counts, edges = np.histogram(values, bins=bins, range=(low, high))
    return {"edges": [float(e) for e in edges], "counts": [int(c) for c in counts]}


def _summary(series: pd.Series, kind: str) -> dict[str, Any]:
    present = series.dropna()
    if kind == "string":
        present = present.map(str)
    try:
        distinct = int(present.nunique())
    except TypeError:
        distinct = int(present.map(str).nunique())
    summary: dict[str, Any] = {
        "count": len(series),
        "missing": int(series.isna().sum()),
        "distinct": distinct,
    }
    if isinstance(series.dtype, pd.CategoricalDtype):
        summary["top"] = _top(present)
    elif kind == "number":
        values = present.to_numpy(dtype="float64")
        values = values[np.isfinite(values)]
        if len(values):
            q1, median, q3 = np.quantile(values, [0.25, 0.5, 0.75])
            summary |= {
                "mean": float(values.mean()),
                **({"sd": float(values.std(ddof=1))} if len(values) > 1 else {}),
                "min": float(values.min()),
                "q1": float(q1),
                "median": float(median),
                "q3": float(q3),
                "max": float(values.max()),
                "histogram": _histogram(values),
            }
    elif kind in ("string", "boolean"):
        summary["top"] = _top(present)
    elif kind in ("date", "datetime") and len(present):
        summary |= {"min": scalar(present.min()), "max": scalar(present.max())}
    return summary


def _unique(names: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result = []
    for name in names:
        candidate = name
        while candidate in seen:
            candidate += "_"
        seen.add(candidate)
        result.append(candidate)
    return result


def _flat_columns(frame: pd.DataFrame) -> list[str]:
    if isinstance(frame.columns, pd.MultiIndex):
        return [
            "_".join(str(part) for part in key if str(part) != "") or "column"
            for key in frame.columns
        ]
    return [str(name) for name in frame.columns]


def _default_index(index: pd.Index) -> bool:
    return (
        isinstance(index, pd.RangeIndex)
        and index.start == 0
        and index.step == 1
        and index.name is None
    )


def frame_for_export(frame: pd.DataFrame) -> pd.DataFrame:
    """Return the frame with flat column names and any meaningful index as columns."""
    labels = _labels(frame)
    frame = frame.copy(deep=False)
    columns = _flat_columns(frame)
    frame.columns = pd.Index(range(len(columns)))
    if not _default_index(frame.index):
        index = frame.index
        names = [
            str(name) if name is not None else ("index" if index.nlevels == 1 else f"index_{i}")
            for i, name in enumerate(index.names)
        ]
        levels = [index.get_level_values(i) for i in range(index.nlevels)]
        leading = pd.DataFrame({f"i{i}": pd.Series(level) for i, level in enumerate(levels)})
        frame = pd.concat([leading, frame.reset_index(drop=True)], axis=1)
        columns = names + columns
    frame.columns = pd.Index(_unique(columns))
    if labels:
        frame.attrs["column_labels"] = labels
    _check_cells(frame)
    return frame


_ROWS_HELP = (
    "rows takes a count of first rows (rows=20), first and last counts "
    '(rows={"first": 3, "last": 3}), or 0 for the column profile alone.'
)


def rows_slice(rows: Any, count: int) -> dict[str, int] | None:
    """The rows ``publish(rows=)`` sends, as first and last counts within ``count`` rows.

    None means every row: no ``rows``, or a slice that covers them all.
    """
    if rows is None:
        return None

    def whole(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value < 0:
            raise FrameworkError(_ROWS_HELP)
        return int(value)

    if isinstance(rows, Mapping):
        if not rows or set(rows) - {"first", "last"}:
            raise FrameworkError(_ROWS_HELP)
        first, last = whole(rows.get("first", 0)), whole(rows.get("last", 0))
    else:
        first, last = whole(rows), 0
    first = min(first, count)
    last = min(last, count - first)
    if first + last >= count:
        return None
    return {"first": first, "last": last}


class TableSlice:
    """A table-like object with the rows ``publish(rows=)`` sends.

    Its table keeps the full row count and column summaries; see ``table()``.
    """

    def __init__(self, source: Any, frame: pd.DataFrame, rows: dict[str, int]) -> None:
        self.source = source
        self.frame = frame
        self.first = rows["first"]
        self.last = rows["last"]

    def positions(self) -> list[int]:
        count = len(self.frame)
        return list(range(self.first)) + list(range(count - self.last, count))

    def rows(self) -> pd.DataFrame:
        return self.frame.iloc[self.positions()].reset_index(drop=True)


def table_slice(source: Any, rows: Any) -> Any:
    """Wrap a table-like ``source`` for ``publish(rows=)``, or return it when every row is sent."""
    frame = as_frame(source)
    if frame is None or _anova(frame):
        raise FrameworkError(
            "rows applies to DataFrames, Series, and numpy arrays, not "
            f"{'ANOVA tables' if frame is not None else type(source).__name__}."
        )
    exported = frame_for_export(frame)
    sliced = rows_slice(rows, len(exported))
    return source if sliced is None else TableSlice(source, exported, sliced)


def table(
    frame: pd.DataFrame,
    title: str,
    role: str | None = None,
    summarize: bool = False,
    rows: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Return one ``tables[]`` entry. The frame's index is not exported.

    With ``rows``, the entry holds those first and last rows; ``row_count``
    counts them, and ``total_rows`` and the column summaries cover the frame.
    """
    if len(frame.columns) == 0:
        raise FrameworkError("Artifact tables require at least one column.")
    columns: list[dict[str, Any]] = []
    labels = _labels(frame) if summarize else {}
    for position, name in enumerate(frame.columns):
        series = frame.iloc[:, position]
        kind = _column_type(series)
        column: dict[str, Any] = {"name": str(name), "type": kind}
        if str(name) in labels:
            column["label"] = labels[str(name)]
        if summarize and position < SUMMARY_COLUMNS:
            column["summary"] = _summary(series, kind)
        columns.append(column)
    shown = frame
    if rows is not None:
        count = len(frame)
        shown = frame.iloc[list(range(rows["first"])) + list(range(count - rows["last"], count))]
    values = [
        [
            None
            if scalar(value) is None
            else str(value)
            if columns[i]["type"] == "string"
            else scalar(value)
            for i, value in enumerate(row)
        ]
        for row in shown.itertuples(index=False, name=None)
    ]
    result: dict[str, Any] = {"title": title}
    if role is not None:
        result["role"] = role
    result |= {"columns": columns, "rows": values, "row_count": len(shown)}
    if rows is not None:
        result["total_rows"] = len(frame)
        result["slice"] = (
            dict(rows)
            if rows["first"] and rows["last"]
            else {"last": rows["last"]}
            if rows["last"]
            else {"first": rows["first"]}
        )
    return result


def _numpy_frame(array: np.ndarray[Any, Any]) -> pd.DataFrame:
    if array.dtype.names:
        if array.ndim != 1:
            raise FrameworkError("Structured numpy arrays must have one dimension.")
        return pd.DataFrame({name: array[name] for name in array.dtype.names})
    if array.ndim == 1:
        return pd.DataFrame({"value": array})
    if array.ndim == 2:
        return pd.DataFrame(array, columns=[f"V{i + 1}" for i in range(array.shape[1])])
    raise FrameworkError(
        f"publish() accepts numpy arrays with 1 or 2 dimensions, not {array.ndim}."
    )


def _check_cells(frame: pd.DataFrame) -> None:
    for i, name in enumerate(frame.columns):
        series = frame.iloc[:, i]
        if dtypes.is_object_dtype(series.dtype) or isinstance(series.dtype, pd.CategoricalDtype):
            try:
                for value in series:
                    scalar(value)
            except FrameworkError:
                raise FrameworkError(
                    f"Column {str(name)[:80]!r} needs simple scalars. Flatten nested values first."
                ) from None


def as_frame(source: Any) -> pd.DataFrame | None:
    """Convert table-like objects to pandas, or return None."""
    if isinstance(source, TableSlice):
        return source.rows()
    if isinstance(source, (pd.DataFrame, pd.Series, np.ndarray)) and type(source).__module__.split(
        "."
    )[0] not in ("pandas", "numpy"):
        raise FrameworkError(
            "Specialized data may contain individual records. Share an aggregate DataFrame."
        )
    if isinstance(source, pd.DataFrame):
        return source
    if isinstance(source, pd.Series):
        name = "value" if source.name is None or source.name == "" else str(source.name)
        return source.to_frame(name)
    if isinstance(source, np.ndarray):
        if _axes_array(source):
            return None
        return _numpy_frame(source)
    if _has_class(source, "polars", "DataFrame", "Series"):
        if _has_class(source, "polars", "Series"):
            source = source.to_frame(source.name or "value")
        # Arrow-backed columns keep polars dates as dates.
        frame: pd.DataFrame = source.to_pandas(use_pyarrow_extension_array=True)
        return frame
    return None


def _anova(frame: pd.DataFrame) -> bool:
    names = {str(name) for name in frame.columns}
    return (
        "F" in names
        and bool(names & {"PR(>F)", "Pr(>F)"})
        and bool(names & {"df", "df_resid", "df_diff"})
    )


def _table_document(source: Any, frame: pd.DataFrame) -> dict[str, Any]:
    role = "anova" if _anova(frame) else None
    entry = table(frame_for_export(frame), "Table", role=role, summarize=True)
    return _document(source, "table") | {"tables": [entry]}


# --------------------------------------------------------------------------- tests

_ALTERNATIVES = {"two-sided": "two.sided", "less": "less", "greater": "greater"}

# Class name -> (method, statistic name). scipy result classes don't record the
# function that made them, so names describe the class.
_TESTS: dict[str, tuple[str, str]] = {
    "PearsonRResult": ("Pearson correlation", "r"),
    "MannwhitneyuResult": ("Mann-Whitney U test", "U"),
    "WilcoxonResult": ("Wilcoxon signed-rank test", "W"),
    "KruskalResult": ("Kruskal-Wallis rank sum test", "H"),
    "F_onewayResult": ("One-way ANOVA", "F"),
    "Chi2ContingencyResult": ("Chi-squared test of independence", "X-squared"),
    "ShapiroResult": ("Shapiro-Wilk normality test", "W"),
    "KstestResult": ("Kolmogorov-Smirnov test", "D"),
    "BinomTestResult": ("Exact binomial test", "proportion"),
    "Power_divergenceResult": ("Chi-squared goodness-of-fit test", "X-squared"),
    "AndersonResult": ("Anderson-Darling test", "A-squared"),
    "BartlettResult": ("Bartlett test of homogeneity of variances", "K-squared"),
    "LeveneResult": ("Levene test of homogeneity of variances", "W"),
    "FlignerResult": ("Fligner-Killeen test of homogeneity of variances", "X-squared"),
    "NormaltestResult": ("D'Agostino-Pearson normality test", "K-squared"),
    "FriedmanchisquareResult": ("Friedman rank sum test", "X-squared"),
}


def _readable(name: str) -> str:
    name = name.removesuffix("Result").replace("_", " ")
    words, current = [], ""
    for char in name:
        if char.isupper() and current and not current[-1].isupper():
            words.append(current)
            current = char
        else:
            current += char
    words.append(current)
    text = " ".join(w.strip() for w in words if w.strip())
    return (text[:1].upper() + text[1:].lower()) if text else "Hypothesis test"


def _alternative(result: Any) -> str | None:
    value = getattr(result, "alternative", getattr(result, "_alternative", None))
    if isinstance(value, str):
        return _ALTERNATIVES.get(value)
    if isinstance(value, (int, float, np.number)) and not isinstance(value, bool):
        return {-1: "less", 0: "two.sided", 1: "greater"}.get(int(value))
    return None


def _single(value: Any, what: str) -> Any:
    if np.ndim(value) != 0:
        raise FrameworkError(
            f"publish() accepts tests with a single {what}; this result has several."
        )
    return scalar(value)


def _conf_int(result: Any) -> dict[str, Any] | None:
    method = getattr(result, "confidence_interval", None) or getattr(result, "proportion_ci", None)
    if not callable(method):
        return None
    try:
        interval = method(confidence_level=CONFIDENCE_LEVEL)
    except Exception:
        return None
    low: Any = getattr(interval, "low", None)
    high: Any = getattr(interval, "high", None)
    if np.ndim(low) != 0 or np.ndim(high) != 0:
        return None
    return {"level": CONFIDENCE_LEVEL, "low": scalar(low), "high": scalar(high)}


def _test_document(result: Any) -> dict[str, Any]:
    name = type(result).__name__
    if name == "TtestResult":
        df = scalar(getattr(result, "df", None))
        welch = isinstance(df, float) and not float(df).is_integer()
        method, statistic_name = ("Welch's t-test" if welch else "t-test"), "t"
    elif name == "SignificanceResult" and hasattr(result, "correlation"):
        method, statistic_name = "Rank correlation", "correlation"
    else:
        method, statistic_name = _TESTS.get(name, (_readable(name), "statistic"))
    test: dict[str, Any] = {"method": method}
    alternative = _alternative(result)
    if alternative is not None:
        test["alternative"] = alternative
    test["statistic"] = {"name": statistic_name, "value": _single(result.statistic, "statistic")}
    parameters = _metrics(
        (key, getattr(result, attr, None))
        for key, attr in (("df", "df"), ("df", "dof"))
        if hasattr(result, attr)
    )
    if parameters:
        test["parameters"] = parameters[:1]
    test["p_value"] = _single(result.pvalue, "p-value")
    estimates = []
    if name == "TtestResult" and hasattr(result, "_estimate"):
        label = "difference in means" if test["method"] == "Welch's t-test" else "estimate"
        estimates = _metrics([(label, getattr(result, "_estimate", None))])
    elif name == "PearsonRResult" or hasattr(result, "correlation"):
        estimates = _metrics([("correlation", getattr(result, "correlation", result.statistic))])
    elif name == "BinomTestResult":
        estimates = _metrics([("probability of success", result.proportion_estimate)])
    if estimates:
        test["estimates"] = estimates
    interval = _conf_int(result)
    if interval is not None:
        test["conf_int"] = interval
    document = _document(result, "test") | {"test": test}
    expected = getattr(result, "expected_freq", None)
    if isinstance(expected, np.ndarray) and expected.ndim in (1, 2):
        document["tables"] = [table(_numpy_frame(expected), "Expected frequencies")]
    return document


def _is_test(source: Any) -> bool:
    return hasattr(source, "statistic") and hasattr(source, "pvalue")


# --------------------------------------------------------------------------- statsmodels

_FAMILIES = {
    "gaussian": "gaussian",
    "binomial": "binomial",
    "poisson": "poisson",
    "negativebinomial": "negative binomial",
    "gamma": "gamma",
    "inversegaussian": "inverse gaussian",
    "tweedie": "tweedie",
}
_LINKS = {
    "identity": "identity",
    "logit": "logit",
    "probit": "probit",
    "log": "log",
    "inversepower": "inverse",
    "inversesquared": "inverse squared",
    "cloglog": "cloglog",
    "loglog": "loglog",
    "sqrt": "sqrt",
    "cauchy": "cauchy",
    "power": "power",
    "nbinom": "nbinom",
}
_LINEAR = {"OLS", "WLS", "GLS", "GLSAR", "RecursiveLS"}
_DISCRETE = {
    "Logit": ("binomial", "logit"),
    "Probit": ("binomial", "probit"),
    "Poisson": ("poisson", "log"),
    "NegativeBinomial": ("negative binomial", "log"),
    "NegativeBinomialP": ("negative binomial", "log"),
    "GeneralizedPoisson": ("generalized poisson", "log"),
}


def _exponentiate(family: str | None, link: str | None) -> str | None:
    if link == "logit":
        return "Odds ratio"
    if link == "log" and family in ("poisson", "negative binomial", "generalized poisson"):
        return "Rate ratio"
    return None


def _description(model_type: str, **fields: Any) -> dict[str, Any]:
    family, link = fields.get("family"), fields.get("link")
    exponentiate = fields.pop("exponentiate", None)
    if exponentiate is None:
        exponentiate = _exponentiate(family, link)
    return (
        {"type": model_type}
        | {k: v for k, v in fields.items() if v is not None}
        | ({"exponentiate": exponentiate} if exponentiate else {})
    )


def _statsmodels_description(result: Any) -> dict[str, Any]:
    model = result.model
    name = type(model).__name__
    response = getattr(model, "endog_names", None)
    response = response if isinstance(response, str) else None
    if name in _LINEAR:
        return _description("linear", family="gaussian", link="identity", response=response)
    if name in ("GLM", "GEE"):
        family = _FAMILIES.get(type(model.family).__name__.lower(), type(model.family).__name__)
        link_name = type(model.family.link).__name__.lower()
        return _description(
            "glm", family=family.lower(), link=_LINKS.get(link_name, link_name), response=response
        )
    if name in _DISCRETE:
        family, link = _DISCRETE[name]
        return _description("glm", family=family, link=link, response=response)
    if name == "MixedLM":
        return _description("mixed", family="gaussian", link="identity", response=response)
    if name == "QuantReg":
        return _description("quantile", response=response)
    if name == "MNLogit":
        return _description("multinomial", family="multinomial", link="logit", response=response)
    if name == "OrderedModel":
        distr = getattr(model, "distr", None)
        links = {"logistic": "logit", "norm": "probit"}
        return _description(
            "ordinal", link=links.get(getattr(distr, "name", "")), response=response
        )
    if name == "RLM":
        return _description("linear", response=response)
    if name == "PHReg":
        return _description("survival", response=response, exponentiate="Hazard ratio")
    return _description("other", response=response)


def _values(value: Any) -> list[Any]:
    return list(np.asarray(value).ravel(order="F"))


def _coefficients(result: Any, description: dict[str, Any]) -> pd.DataFrame:
    params = result.params
    model = result.model
    if getattr(params, "ndim", 1) == 2:
        # Multi-equation models: one row per equation and term, column by column.
        frame = pd.DataFrame(params)
        labels = getattr(model, "_ynames_map", None) or {}
        names = [
            f"{labels.get(j + 1, frame.columns[j])}: {term}"
            for j in range(frame.shape[1])
            for term in frame.index
        ]
    else:
        names = [
            str(n)
            for n in getattr(
                params,
                "index",
                (getattr(model, "param_names", None) or getattr(model, "exog_names", None) or []),
            )
        ]
        if len(names) != len(params):
            names = [f"term_{i + 1}" for i in range(len(params))]
    confidence = np.asarray(result.conf_int())
    if confidence.ndim == 3:
        confidence = confidence.reshape(-1, 2)
    frame = pd.DataFrame(
        {
            "term": names,
            "estimate": _values(params),
            "std_error": _values(result.bse),
            "statistic": _values(result.tvalues),
            "p_value": _values(result.pvalues),
            "conf_low": confidence[:, 0] if len(confidence) == len(names) else np.nan,
            "conf_high": confidence[:, 1] if len(confidence) == len(names) else np.nan,
        }
    )
    if type(model).__name__ == "MixedLM":
        frame = frame.iloc[: model.k_fe]
    if type(model).__name__.startswith("ZeroInflated"):
        frame["component"] = [
            "inflation" if i < model.k_inflate else "dispersion" if term == "alpha" else "count"
            for i, term in enumerate(frame["term"])
        ]
    if type(model).__name__ == "OrderedModel":
        frame["component"] = [
            "slope"
            if i < model.k_vars
            else "first threshold"
            if i == model.k_vars
            else "log threshold increment"
            for i in range(len(frame))
        ]
    if description.get("family") == "negative binomial" and type(model).__name__ != "GLM":
        frame = frame[frame["term"] != "alpha"]
    return frame.reset_index(drop=True)


def _random_effects(result: Any) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    model = result.model
    cov = pd.DataFrame(result.cov_re)
    names = [str(n) for n in cov.columns]
    exog_re = np.asarray(getattr(model, "exog_re", np.empty((0, 0))))
    intercept = bool(exog_re.size) and bool(np.all(exog_re[:, 0] == 1))
    group = names[0] if intercept and names else "Group"
    matrix = cov.to_numpy(dtype="float64")
    variances = np.diag(matrix)
    rows = []
    for i, name in enumerate(names):
        correlation = None
        if i > 0 and variances[0] > 0 and variances[i] > 0:
            correlation = matrix[0, i] / math.sqrt(variances[0] * variances[i])
        rows.append(
            {
                "group": group,
                "term": "(Intercept)" if i == 0 and intercept else name,
                "variance": variances[i],
                "std_dev": math.sqrt(variances[i]) if variances[i] >= 0 else np.nan,
                "correlation": correlation,
            }
        )
    vc_names = list(getattr(getattr(model, "exog_vc", None), "names", []) or [])
    for name, variance in zip(vc_names, np.ravel(getattr(result, "vcomp", [])), strict=False):
        rows.append(
            {
                "group": str(name),
                "term": "(Intercept)",
                "variance": variance,
                "std_dev": math.sqrt(variance) if variance >= 0 else np.nan,
                "correlation": None,
            }
        )
    scale = float(result.scale)
    rows.append(
        {
            "group": "Residual",
            "term": "",
            "variance": scale,
            "std_dev": math.sqrt(scale),
            "correlation": None,
        }
    )
    frame = pd.DataFrame(rows)
    if frame["correlation"].isna().all():
        frame = frame.drop(columns="correlation")
    return frame, _metrics([(f"n_groups.{group}", getattr(model, "n_groups", None))])


_STATSMODELS_METRICS = (
    "nobs",
    "df_model",
    "df_resid",
    "rsquared",
    "rsquared_adj",
    "aic",
    "bic",
    "llf",
    "llnull",
    "deviance",
    "null_deviance",
    "scale",
    "converged",
)


def _statsmodels_document(result: Any) -> dict[str, Any]:
    if not all(hasattr(result, key) for key in ("params", "bse", "pvalues", "conf_int")):
        raise FrameworkError("This statsmodels result does not expose coefficient statistics.")
    model = result.model
    name = type(model).__name__
    if name not in _LINEAR | set(_DISCRETE) | {
        "GLM",
        "MixedLM",
        "QuantReg",
        "MNLogit",
        "OrderedModel",
        "PHReg",
        "RLM",
        "GEE",
        "ZeroInflatedPoisson",
        "ZeroInflatedNegativeBinomialP",
        "ZeroInflatedGeneralizedPoisson",
        "ARIMA",
        "SARIMAX",
        "AutoReg",
    }:
        raise FrameworkError("Unsupported statsmodels fit. Share a reviewed coefficient table.")
    description = _statsmodels_description(result)
    tables = [table(_coefficients(result, description), "Coefficients", role="coefficients")]
    fields = list(_STATSMODELS_METRICS)
    if name in ("RLM", "GEE"):
        fields = ["nobs", "df_model", "df_resid", "scale", "converged"]
    metrics = _metrics((key, getattr(result, key, None)) for key in fields)
    metrics += _metrics([("method", name), ("covariance", getattr(result, "cov_type", None))])
    if name == "GEE":
        metrics += _metrics(
            [("working_correlation", type(model.cov_struct).__name__), ("groups", model.num_group)]
        )
    if name == "RLM":
        metrics += _metrics([("loss", type(model.M).__name__)])
    if name == "PHReg":
        metrics += _metrics([("ties", model.ties), ("events", int(np.sum(model.status)))])
    if name.startswith("ZeroInflated"):
        metrics += _metrics([("inflation_link", model.inflation)])
    if name in ("ARIMA", "SARIMAX", "AutoReg"):
        metrics += _metrics([("frequency", getattr(model.data, "freq", None))])
        if name == "AutoReg":
            metrics += _metrics([("lag_count", len(model.ar_lags))])
        else:
            for label, order in [("order", model.order), ("seasonal_order", model.seasonal_order)]:
                if all(isinstance(k, (int, np.integer)) for k in order):
                    metrics += _metrics([(label, ", ".join(str(int(k)) for k in order))])
    if name != "MixedLM" and hasattr(result, "prsquared"):
        metrics += _metrics([("pseudo_rsquared", result.prsquared)])
    if description.get("family") == "negative binomial":
        alpha = (
            getattr(model.family, "alpha", None)
            if name == "GLM"
            else dict(zip(model.exog_names, result.params, strict=False)).get("alpha")
        )
        if alpha:
            metrics += _metrics([("alpha", alpha), ("theta", 1 / float(alpha))])
    if name == "MixedLM":
        metrics += _metrics([("estimation", "REML" if result.reml else "ML")])
        random, group_metrics = _random_effects(result)
        tables.append(table(random, "Random effects", role="random_effects"))
        metrics += group_metrics
    if name == "QuantReg":
        metrics += _metrics([("quantile", getattr(result, "q", None))])
    use_t = bool(getattr(result, "use_t", False))
    metrics += [
        {"name": "confidence_level", "value": CONFIDENCE_LEVEL},
        {"name": "interval_method", "value": "wald-t" if use_t else "wald-normal"},
    ]
    document = _document(result, "model") | {
        "model": description,
        "tables": tables,
        "metrics": metrics,
    }
    formula = getattr(model, "formula", None)
    if isinstance(formula, str) and "~" in formula:
        document["formula"] = formula
    if name in ("PHReg", "ARIMA", "SARIMAX", "AutoReg"):
        return document
    # Variables are optional; a design this code can't read leaves them out.
    with contextlib.suppress(Exception):
        document |= _statsmodels_variables(result, tables[0])
    return document


# --------------------------------------------------------------------------- model variables

VARIABLE_LIMIT = 100
LEVEL_LIMIT = 50
TERM_LIMIT = 500
PART_LIMIT = 10
_LABEL_ATTRS = ("column_labels", "variable_labels", "labels")


class _Part:
    """One factor's contribution to a design column: its name piece, variable, and level."""

    def __init__(
        self, name: str, variable: str | None, level: str | None = None, **coding: Any
    ) -> None:
        self.name, self.variable, self.level = name, variable, level
        # A categorical part is mappable only when its column is one level's indicator.
        self.mappable = variable is not None and coding.get("indicator", True)
        self.categories: list[str] | None = coding.get("categories")
        self.reference: str | None = coding.get("reference")


class _Design:
    """What a model's design says about its variables and coefficient terms."""

    def __init__(self, columns: Sequence[str]) -> None:
        self.columns = set(columns)
        self.predictors: list[str] = []
        self.terms: dict[str, list[dict[str, str]]] = {}
        self.categories: dict[str, list[list[str]]] = {}
        self.references: dict[str, set[str | None]] = {}
        self.numeric: set[str] = set()

    def predictor(self, expression: str) -> str | None:
        """Note the variables an expression uses; return the one it transforms, if one."""
        used = _referenced(expression, self.columns)
        for name in sorted(used):
            if name not in self.predictors:
                self.predictors.append(name)
        return next(iter(used)) if len(used) == 1 else None

    def match(
        self, names: Sequence[str], factors: Sequence[Sequence[_Part]], prefix: str = ""
    ) -> None:
        """Map each design column to the parts whose names join to its name."""
        candidates: dict[str, tuple[_Part, ...]] = {}
        for combination in itertools.product(*factors):
            name = prefix + ":".join(part.name for part in combination)
            candidates.setdefault(name, combination)
        for name in names:
            parts = candidates.get(name)
            if parts is None or not all(part.mappable for part in parts):
                continue
            self.add(name, parts)

    def factor(self, variable: str | None, categories: list[str] | None = None) -> None:
        """Note how the model codes a variable: numeric, or categorical with these levels."""
        if variable is None:
            return
        if categories is None:
            self.numeric.add(variable)
        else:
            self.categories.setdefault(variable, []).append(categories)

    def add(self, name: str, parts: Sequence[_Part]) -> None:
        self.terms[name] = [
            {"variable": str(p.variable)} | ({"level": p.level} if p.level is not None else {})
            for p in parts
        ]
        for part in parts:
            if part.categories is not None:
                self.references.setdefault(str(part.variable), set()).add(part.reference)


def _referenced(expression: str, columns: set[str]) -> set[str]:
    """Return the data columns a formula factor reads, or an empty set when unsure."""
    if expression in columns:
        return {expression}
    used = {name for name in re.findall(r"`([^`]+)`", expression)}
    code = re.sub(r"`[^`]+`", "_fw_quoted_", expression)
    try:
        tree = ast.parse(code, mode="eval")
    except SyntaxError:
        return set()
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            skip.add(id(node.func))
            quoted = node.args[0] if len(node.args) == 1 else None
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "Q"
                and isinstance(quoted, ast.Constant)
                and isinstance(quoted.value, str)
            ):
                used.add(quoted.value)
        elif isinstance(node, ast.Attribute):
            skip.add(id(node.value))
    used |= {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and id(node) not in skip and node.id in columns
    }
    return used if used <= columns else set()


def _indicator(column: Any, categories: Sequence[str]) -> str | None:
    """Return the level a contrast column indicates, or None for other codings."""
    values = np.asarray(column, dtype="float64")
    ones = np.flatnonzero(values == 1)
    if len(ones) == 1 and np.all((values == 0) | (values == 1)):
        return categories[int(ones[0])]
    return None


def _coding(matrix: Any, categories: Sequence[str]) -> tuple[list[str | None], str | None]:
    """Return each contrast column's level and the coding's reference level, if any."""
    matrix = np.asarray(matrix, dtype="float64")
    levels = [_indicator(matrix[:, j], categories) for j in range(matrix.shape[1])]
    reference = None
    zero = [i for i in range(matrix.shape[0]) if not np.any(matrix[i])]
    if all(level is not None for level in levels) and len(zero) == 1:
        reference = categories[zero[0]]
    return levels, reference


def _patsy_design(info: Any, design: _Design) -> None:
    for term, subterms in info.term_codings.items():
        if not term.factors:
            continue
        names = info.column_names[info.term_slices[term]]
        variables = {factor: design.predictor(factor.name()) for factor in term.factors}
        for subterm in subterms:
            factors: list[list[_Part]] = []
            for factor in subterm.factors:
                factor_info = info.factor_infos[factor]
                variable = variables[factor]
                if factor_info.type == "categorical":
                    contrast = subterm.contrast_matrices[factor]
                    categories = [str(c) for c in factor_info.categories]
                    levels, reference = _coding(contrast.matrix, categories)
                    design.factor(variable, categories)
                    factors.append(
                        [
                            _Part(
                                factor.name() + suffix,
                                variable,
                                level,
                                indicator=level is not None,
                                categories=categories,
                                reference=reference,
                            )
                            for suffix, level in zip(contrast.column_suffixes, levels, strict=True)
                        ]
                    )
                else:
                    width = factor_info.num_columns
                    design.factor(variable)
                    factors.append(
                        [
                            _Part(
                                factor.name() if width == 1 else f"{factor.name()}[{i}]", variable
                            )
                            for i in range(width)
                        ]
                    )
            design.match(names, factors)


def _formulaic_design(spec: Any, design: _Design) -> None:
    for term in spec.terms:
        names = [spec.column_names[i] for i in spec.term_indices[term]]
        factors: list[list[_Part]] = []
        single_numeric: str | None = None
        for factor in term.factors:
            expression = str(factor.expr)
            state = spec.encoder_state.get(expression)
            kind = getattr(state[0], "value", None) if state else None
            if kind not in ("categorical", "numerical"):
                factors = []
                break
            variable = design.predictor(expression)
            if kind == "numerical":
                design.factor(variable)
                factors.append([_Part(expression, variable)])
                single_numeric = variable if len(term.factors) == 1 else None
                continue
            contrasts = state[1].get("contrasts")
            categories = [str(c) for c in contrasts.levels]
            design.factor(variable, categories)
            parts = []
            for reduced in (True, False):
                coding = contrasts.contrasts.get_coding_matrix(
                    contrasts.levels, reduced_rank=reduced
                )
                template = contrasts.contrasts.get_factor_format(
                    contrasts.levels, reduced_rank=reduced
                )
                levels, reference = _coding(coding.to_numpy(), categories)
                parts += [
                    _Part(
                        template.format(name=expression, field=field),
                        variable,
                        level,
                        indicator=level is not None,
                        categories=categories,
                        reference=reference,
                    )
                    for field, level in zip(coding.columns, levels, strict=True)
                ]
            factors.append(parts)
        if not factors:
            continue
        design.match(names, factors)
        if single_numeric is not None:
            # Multi-column transformations such as poly(x, 2) name columns their own way.
            for name in names:
                if name not in design.terms:
                    design.add(name, [_Part(name, single_numeric)])


def _position(name: str, formula: str) -> int:
    right = formula.split("~", 1)[-1]
    match = re.search(rf"(?<![\w.`]){re.escape(name)}(?![\w`])", right)
    return match.start() if match else len(right)


def _labels(frame: Any) -> dict[str, str]:
    attrs = getattr(frame, "attrs", None)
    if not isinstance(attrs, dict):
        return {}
    for key in _LABEL_ATTRS:
        labels = attrs.get(key)
        if isinstance(labels, dict):
            return {
                str(name): label
                for name, label in labels.items()
                if isinstance(label, str) and label.strip()
            }
    return {}


def _variable(
    name: str,
    series: pd.Series | None,
    role: str,
    design: _Design | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    categories = design.categories.get(name) if design else None
    categorical = bool(categories) and name not in (design.numeric if design else set())
    kind = _column_type(series) if series is not None else "number"
    entry: dict[str, Any] = {"name": name, "role": role}
    if categorical and categories:
        entry["type"] = "boolean" if kind == "boolean" else "categorical"
        if all(levels == categories[0] for levels in categories):
            entry["levels"] = categories[0]
        references = design.references.get(name, set()) if design else set()
        if len(references) == 1 and None not in references:
            entry["reference"] = next(iter(references))
    else:
        entry["type"] = kind
    if label:
        entry["label"] = label
    if series is not None:
        if role == "group":
            # Even the most common group values can identify individual subjects.
            summary = {
                "count": len(series),
                "missing": int(series.isna().sum()),
                "distinct": int(series.nunique()),
            }
        else:
            summary = _summary(series, "string" if entry["type"] == "categorical" else kind)
            summary.pop("histogram", None)
        entry["summary"] = summary
    return entry


def _used_rows(model: Any, frame: Any) -> pd.DataFrame | None:
    """Return the rows of a formula model's data that the fit used, or None if unsure."""
    if not isinstance(frame, pd.DataFrame):
        return None
    count = len(np.asarray(model.endog))
    labels = getattr(model.data, "row_labels", None)
    if (
        labels is not None
        and len(labels) == count
        and frame.index.is_unique
        and pd.Index(labels).isin(frame.index).all()
    ):
        used: pd.DataFrame = frame.loc[labels]
        return used
    return frame if len(frame) == count else None


def _group_values(model: Any, count: int) -> pd.Series | None:
    """Rebuild a mixed model's grouping column from its per-group row positions."""
    rows = getattr(model, "row_indices", None)
    if not isinstance(rows, dict):
        return None
    values = np.empty(count, dtype=object)
    for group, positions in rows.items():
        values[np.asarray(positions, dtype=int)] = group
    series = pd.Series(values)
    return series.infer_objects() if not series.isna().any() else None


def _group_name(model: Any) -> str | None:
    names = list(getattr(model.data, "exog_re_names", None) or [])
    exog_re = np.asarray(getattr(model, "exog_re", np.empty((0, 0))))
    intercept = exog_re.ndim == 2 and exog_re.size > 0 and bool(np.all(exog_re[:, 0] == 1))
    if intercept and names and names[0] != "Group":
        return str(names[0])
    return None


def _statsmodels_variables(result: Any, coefficients: dict[str, Any]) -> dict[str, Any]:
    """Return ``variables`` and ``terms`` for a statsmodels result, or {} when unknown."""
    model = result.model
    data = model.data
    spec = getattr(data, "model_spec", None)
    variables: list[dict[str, Any]] = []
    if spec is not None:
        frame = _used_rows(model, getattr(data, "frame", None))
        if frame is None:
            return {}
        columns = [str(c) for c in frame.columns]
        if isinstance(frame.columns, pd.MultiIndex) or len(set(columns)) != len(columns):
            return {}
        frame = frame.set_axis(columns, axis=1)
        design = _Design(columns)
        if _has_class(spec, "patsy", "DesignInfo"):
            _patsy_design(spec, design)
        elif _has_class(spec, "formulaic", "ModelSpec"):
            _formulaic_design(spec, design)
        else:
            return {}
        labels = _labels(frame)
        formula = getattr(model, "formula", None)
        response = None
        if isinstance(formula, str) and "~" in formula:
            used = _referenced(formula.split("~", 1)[0].strip(), design.columns)
            response = next(iter(used)) if len(used) == 1 else None
        if response is not None:
            variables.append(
                _variable(response, frame[response], "response", label=labels.get(response))
            )
        predictors = design.predictors
        if isinstance(formula, str):
            # Patsy and formulaic sort terms; list predictors as the formula names them.
            predictors = sorted(predictors, key=lambda name: _position(name, formula))
        variables += [
            _variable(name, frame[name], "predictor", design, labels.get(name))
            for name in predictors
            if name != response
        ]
        mapping = design.terms
        if type(model).__name__ == "MixedLM":
            group = _group_name(model)
            values = _group_values(model, len(frame)) if group else None
            if group and values is not None and group not in {v["name"] for v in variables}:
                variables.append(_variable(group, values, "group", label=labels.get(group)))
    else:
        exog = getattr(data, "orig_exog", None)
        endog = getattr(data, "orig_endog", None)
        count = len(np.asarray(model.endog))
        if not isinstance(exog, pd.DataFrame) or len(exog) != count:
            return {}
        const = getattr(data, "const_idx", None)
        names = [str(c) for i, c in enumerate(exog.columns) if i != const]
        if len(set(names)) != len(names):
            return {}
        labels = _labels(exog)
        if isinstance(endog, pd.Series) and endog.name is not None and len(endog) == count:
            variables.append(
                _variable(str(endog.name), endog, "response", label=labels.get(str(endog.name)))
            )
        variables += [
            _variable(str(c), exog.iloc[:, i], "predictor", label=labels.get(str(c)))
            for i, c in enumerate(exog.columns)
            if i != const
        ]
        mapping = {name: [{"variable": name}] for name in names}
    two_way = getattr(result.params, "ndim", 1) == 2
    return _variables_fields(variables, mapping, coefficients, two_way)


def _variables_fields(
    variables: list[dict[str, Any]],
    mapping: dict[str, list[dict[str, str]]],
    coefficients: dict[str, Any],
    prefixed: bool = False,
) -> dict[str, Any]:
    """Deduplicate the variables, then map each coefficient term cell to its parts."""
    seen: set[str] = set()
    kept = []
    for variable in variables:
        if variable["name"] not in seen:
            seen.add(variable["name"])
            kept.append(variable)
    names = {v["name"] for v in kept}
    terms = []
    for row in coefficients["rows"]:
        cell = row[0]
        parts = mapping.get(cell) if isinstance(cell, str) else None
        if parts is None and prefixed and isinstance(cell, str) and ": " in cell:
            # Multi-equation tables label each term "<equation>: <term>".
            parts = next((p for name, p in mapping.items() if cell.endswith(f": {name}")), None)
        if not parts:
            continue
        if any(part["variable"] not in names for part in parts):
            continue
        terms.append({"term": cell, "parts": parts})
    fields: dict[str, Any] = {}
    if kept:
        fields["variables"] = kept
    if terms:
        fields["terms"] = terms
    return fields


# --------------------------------------------------------------------------- machine learning


def _feature_names(model: Any, count: int) -> list[str]:
    names = getattr(model, "feature_names_in_", None)
    if names is not None and len(names) == count:
        return [str(n) for n in names]
    return [f"x{i}" for i in range(count)]


def _params(model: Any, keys: Sequence[str]) -> list[tuple[str, Any]]:
    getter = getattr(model, "get_params", None)
    params = getter(deep=False) if callable(getter) else {}
    return [(key, _hyperparameter(params.get(key))) for key in keys]


def _hyperparameter(value: Any) -> Any:
    """Keep fitted numeric values, including sentinel values for unlimited depth."""
    if isinstance(value, str) and value in ("deprecated", "warn"):
        return None
    return value


def _importance_document(
    source: Any, features: Sequence[str], importance: Sequence[float], importance_type: str
) -> dict[str, Any]:
    frame = pd.DataFrame({"feature": list(features), "importance": list(importance)})
    frame = frame.sort_values("importance", ascending=False, kind="stable").reset_index(drop=True)
    document = _document(source, "model") | {
        "model": _description("tree_ensemble"),
        "tables": [table(frame, "Feature importance", role="importance")],
    }
    document["metrics"] = _metrics([("importance_type", importance_type)])
    return document


def _sklearn_document(model: Any) -> dict[str, Any]:
    from framework._ml_tables import specialized

    name = type(model).__name__
    if (document := specialized(model)) is not None:
        return document
    if name.startswith("HistGradientBoosting"):
        raise FrameworkError(
            f"{name} has no feature_importances_. Compute permutation importance with "
            "sklearn.inspection.permutation_importance() and publish the result as a DataFrame."
        )
    if type(model).__module__.startswith(("sklearn.linear_model.", "sklearn.svm.")) and hasattr(
        model, "coef_"
    ):
        coef = np.atleast_2d(np.asarray(model.coef_, dtype="float64"))
        intercept = np.atleast_1d(np.asarray(getattr(model, "intercept_", 0.0), dtype="float64"))
        features = _feature_names(model, coef.shape[1])
        fit_intercept = bool(getattr(model, "fit_intercept", True))
        classes = list(getattr(model, "classes_", []))
        if len(coef) == 1:
            labels = [""]
        elif len(classes) == len(coef):
            labels = [f"{c}: " for c in classes]
        else:
            labels = [f"y{i}: " for i in range(len(coef))]
        terms, estimates = [], []
        for row, label in enumerate(labels):
            if fit_intercept:
                terms.append(f"{label}(Intercept)")
                estimates.append(float(intercept[row] if len(intercept) > row else intercept[0]))
            terms += [f"{label}{feature}" for feature in features]
            estimates += list(coef[row])
        logistic = name in ("LogisticRegression", "LogisticRegressionCV")
        binary = logistic and len(coef) == 1
        description = _description(
            "linear_ml",
            family="binomial" if binary else "multinomial" if logistic else None,
            link="logit" if logistic else None,
            # Softmax coefficients have no reference class, so they aren't odds ratios.
            exponentiate=None if binary else False,
        )
        frame = pd.DataFrame({"term": terms, "estimate": estimates})
        coefficients = table(frame, "Coefficients", role="coefficients")
        variables: dict[str, Any] = {}
        if getattr(model, "feature_names_in_", None) is not None and features == [
            str(n) for n in model.feature_names_in_
        ]:
            # Linear models fit on a data frame: one numeric input column per coefficient.
            variables = _variables_fields(
                [{"name": f, "role": "predictor", "type": "number"} for f in features],
                {f"{label}{f}": [{"variable": f}] for label in labels for f in features},
                coefficients,
            )
        metrics = _metrics(
            [
                *_params(model, ("alpha", "l1_ratio", "C", "penalty", "fit_intercept")),
                ("n_features", getattr(model, "n_features_in_", None)),
                ("n_classes", len(classes) if classes else None),
                ("negative_class", classes[0] if len(classes) == 2 else None),
                ("positive_class", classes[1] if len(classes) == 2 else None),
            ]
        )
        return (
            _document(model, "model")
            | {
                "model": description,
                "tables": [coefficients],
                "metrics": metrics,
            }
            | variables
        )
    if type(model).__module__.startswith(("sklearn.tree.", "sklearn.ensemble.")) and hasattr(
        model, "feature_importances_"
    ):
        importance = np.asarray(model.feature_importances_, dtype="float64")
        document = _importance_document(
            model, _feature_names(model, len(importance)), list(importance), "impurity"
        )
        document["metrics"] += _metrics(
            [
                *_params(model, ("n_estimators", "max_depth", "learning_rate", "min_samples_leaf")),
                ("n_features", getattr(model, "n_features_in_", None)),
            ]
        )
        return document
    raise FrameworkError(
        f"publish() accepts fitted scikit-learn models with coef_ or feature_importances_; "
        f"Check that {name} is fitted or supply a reviewed aggregate metrics table."
    )


def _xgboost_document(source: Any) -> dict[str, Any]:
    booster = source.get_booster() if hasattr(source, "get_booster") else source
    scores = booster.get_score(importance_type="gain")
    features = list(booster.feature_names or []) or [f"f{i}" for i in range(booster.num_features())]
    document = _importance_document(
        source, features, [float(scores.get(f, 0.0)) for f in features], "gain"
    )
    try:
        config = json.loads(booster.save_config())
        learner = config["learner"]
        tree = learner["gradient_booster"].get("tree_train_param", {})
        objective = learner["objective"]["name"]
    except (KeyError, TypeError, ValueError):
        tree, objective = {}, None
    params = dict(_params(source, ("n_estimators", "max_depth", "learning_rate")))
    document["metrics"] += _metrics(
        [
            ("n_estimators", params.get("n_estimators") or booster.num_boosted_rounds()),
            ("max_depth", params.get("max_depth") or _number(tree.get("max_depth"))),
            ("learning_rate", params.get("learning_rate") or _number(tree.get("eta"))),
            ("n_features", booster.num_features()),
            ("objective", objective),
        ]
    )
    return document


def _number(value: Any) -> float | int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return _hyperparameter(int(number) if number.is_integer() else number)  # type: ignore[no-any-return]


def _lightgbm_document(source: Any) -> dict[str, Any]:
    wrapper = hasattr(source, "booster_")
    booster = source.booster_ if wrapper else source
    importance = [float(v) for v in booster.feature_importance(importance_type="gain")]
    features = _feature_names(source, len(importance)) if wrapper else list(booster.feature_name())
    document = _importance_document(source, features, importance, "gain")
    if wrapper:
        params = _params(
            source,
            ("n_estimators", "max_depth", "learning_rate", "num_leaves", "min_child_samples"),
        )
        objective = source.get_params().get("objective") or getattr(source, "objective_", None)
    else:
        params = [
            (key, _hyperparameter(booster.params.get(key)))
            for key in ("max_depth", "learning_rate", "num_leaves", "min_child_samples")
        ]
        params.insert(0, ("n_estimators", booster.current_iteration()))
        objective = booster.params.get("objective")
    document["metrics"] += _metrics(
        [*params, ("n_features", booster.num_feature()), ("objective", objective)]
    )
    return document


# --------------------------------------------------------------------------- entry points


def structured(source: Any) -> dict[str, Any] | None:
    """Return a typed document for a supported object, or None.

    Model documents carry aggregates only: no observations, residuals, fitted
    values, or serialized model state.
    """
    try:
        document = _structured(source)
    except FrameworkError:
        raise
    except Exception:
        raise FrameworkError(
            "Cannot summarize safely. Use a fitted result or a reviewed aggregate table."
        ) from None
    if document is None:
        return None
    if document.get("kind") in ("model", "test") or (
        document.get("kind") == "table"
        and not isinstance(source, (pd.DataFrame, pd.Series, np.ndarray, TableSlice))
        and not _from(source, "polars")
    ):
        _check_result(document)
    # Readable key order: what it is, then the description, then tables and metrics.
    order = (
        "schema",
        "kind",
        "source",
        "formula",
        "model",
        "test",
        "tables",
        "metrics",
        "variables",
        "terms",
    )
    return {key: document[key] for key in order if key in document} | document


def _check_result(document: dict[str, Any]) -> None:
    """Fail before Cloud would truncate a result or an explicitly selected table."""
    tables = document["tables"]
    for t in tables:
        if t["row_count"] > 1000 or len(t["columns"]) > 50:
            raise FrameworkError(
                "Cloud result tables allow 1,000 rows and 50 columns each. "
                "Select reporting points or a table slice explicitly."
            )
    variables = document.get("variables", [])
    terms = document.get("terms", [])
    if (
        len(tables) > 10
        or len(document["metrics"]) > 50
        or len(variables) > VARIABLE_LIMIT
        or len(terms) > TERM_LIMIT
        or any(len(v.get("levels", [])) > LEVEL_LIMIT for v in variables)
        or any(len(t["parts"]) > PART_LIMIT for t in terms)
        or len(document["source"]["class"]) > 20
        or len(json.dumps(document, allow_nan=False)) > 8_388_608
    ):
        raise FrameworkError("Result exceeds Cloud representation limits. Share a selected table.")

    def check(value: Any, limit: int = 200) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "top":
                    check(item, TOP_VALUE_LENGTH)
                elif key in ("rows", "formula", "value") and limit != TOP_VALUE_LENGTH:
                    check(item, 10000)
                else:
                    check(item, limit)
        elif isinstance(value, list):
            for item in value:
                check(item, limit)
        elif isinstance(value, str) and len(value) > limit:
            raise FrameworkError(
                f"Result exceeds the Cloud limit of {limit} characters for this field."
            )

    check(document)


def _structured(source: Any) -> dict[str, Any] | None:
    if _has_class(source, "networkx", "Graph"):
        from framework import dags

        return dags.structured(source)
    if isinstance(source, TableSlice):
        entry = table(
            source.frame,
            "Table",
            summarize=True,
            rows={"first": source.first, "last": source.last},
        )
        return _document(source.source, "table") | {"tables": [entry]}
    frame = as_frame(source)
    if frame is not None:
        return _table_document(source, frame)
    if _axes_group(source) is not None:
        return None
    if (
        type(source) is dict
        or _from(source, "statsmodels", "lifelines")
        or _has_class(source, "scipy", "TukeyHSDResult")
    ):
        from framework._result_tables import statistical

        if (doc := statistical(source)) is not None:
            return doc
        raise FrameworkError(
            "Unsupported statistical result. Use a fitted model or reviewed aggregate DataFrame."
        )
    if _has_class(source, "xgboost", "XGBModel", "Booster"):
        return _xgboost_document(source)
    if _has_class(source, "lightgbm", "LGBMModel", "Booster"):
        return _lightgbm_document(source)
    if _from(source, "sklearn"):
        return _sklearn_document(source)
    if _is_test(source):
        if _from(source, "scipy"):
            return _test_document(source)
        # A scalar test protocol carries only two numbers. Never call arbitrary
        # summary/interval methods or inspect additional attributes here.
        statistic = _single(source.statistic, "statistic")
        pvalue = _single(source.pvalue, "p-value")
        if (
            not isinstance(statistic, (int, float))
            or not isinstance(pvalue, (int, float))
            or not 0 <= pvalue <= 1
        ):
            raise FrameworkError("Supply a numeric test statistic and p-value.")
        return _document(source, "test") | {
            "test": {
                "method": _readable(type(source).__name__),
                "statistic": {"name": "statistic", "value": statistic},
                "p_value": pvalue,
            }
        }

    return _bayesian_document(source)


def _bayesian_document(source: Any) -> dict[str, Any] | None:
    from framework import _bayesian

    if isinstance(source, _bayesian.BambiFit):
        return _bayesian.bambi_document(source)
    if _bayesian.is_posterior(source):
        return _bayesian.posterior_document(source)
    if _bayesian.is_bambi_model(source):
        raise FrameworkError(
            "Publish the InferenceData that fit() returned, with the model: "
            "publish(idata, model=model)."
        )
    return None


def _axes_array(source: Any) -> bool:
    """Whether an array holds matplotlib Axes, as ArviZ 0.x multi-panel plots return."""
    return (
        isinstance(source, np.ndarray)
        and source.dtype == object
        and source.size > 0
        and all(_has_class(item, "matplotlib", "Axes", "SubFigure") for item in source.flat)
    )


def _parent_figure(item: Any) -> Any:
    figure = item.figure
    while _has_class(figure, "matplotlib", "SubFigure"):
        figure = figure.figure
    return figure


def _axes_group(source: Any) -> Any:
    if _axes_array(source):
        members = list(source.flat)
    elif type(source) in (dict, list, tuple) and source:
        members = list(source.values()) if isinstance(source, dict) else list(source)
        if not all(_has_class(item, "matplotlib", "Axes", "SubFigure") for item in members):
            return None
    else:
        return None
    figures = {_parent_figure(item) for item in members}
    if len(figures) != 1 or None in figures:
        raise FrameworkError("The panels must share one Figure. Compose them before sharing.")
    return figures.pop()


def _plot_collection(source: Any) -> Any:
    """Return the backend figure an ArviZ 1.x PlotCollection draws on, or the source."""
    if not _has_class(source, "arviz_plots", "PlotCollection"):
        return source
    try:
        figure = source.get_viz("figure")
    except Exception:
        return source
    if hasattr(figure, "item") and getattr(figure, "ndim", 1) == 0:
        figure = figure.item()
    return source if figure is None else figure


def _figure(source: Any) -> Any:
    """Return the matplotlib Figure behind an Axes, Figure, or seaborn grid."""
    if (parent := _axes_group(source)) is not None:
        return parent
    if _has_class(source, "matplotlib", "SubFigure", "Axes"):
        return _parent_figure(source)
    figure = source
    for _ in range(3):
        if callable(getattr(figure, "savefig", None)):
            return figure
        figure = getattr(figure, "figure", None) or getattr(figure, "fig", None)
    return None


def is_figure(source: Any) -> bool:
    if _axes_group(source) is not None:
        return True
    return _from(source, "matplotlib", "seaborn") and _figure(source) is not None


BACKGROUNDS = ("transparent", "keep")

_background: ContextVar[str] = ContextVar("framework_figure_background", default="transparent")


def figure_background_choice(background: str | None) -> str:
    """Check a ``background`` argument; ``None`` keeps the current choice."""
    if background is None:
        return _background.get()
    if background not in BACKGROUNDS:
        raise FrameworkError('background must be "transparent" or "keep".')
    return background


@contextlib.contextmanager
def figure_background(background: str | None) -> Iterator[None]:
    """Save figures with this background while the block runs."""
    token = _background.set(figure_background_choice(background))
    try:
        yield
    finally:
        _background.reset(token)


def _white(color: Any) -> bool:
    from matplotlib.colors import to_rgba

    try:
        return tuple(to_rgba(color)) == (1.0, 1.0, 1.0, 1.0)
    except ValueError:
        return False


@contextlib.contextmanager
def _unpainted(figure: Any) -> Iterator[None]:
    """Clear the figure's and axes' white backgrounds while saving, then restore them.

    White is matplotlib's default canvas, so the figure takes the page's color. A face
    the author chose, such as seaborn's grey grid or a dark style, stays.
    """
    # A seaborn grid saves through the matplotlib Figure it holds
    if not hasattr(figure, "patch"):
        figure = getattr(figure, "figure", None) or getattr(figure, "fig", None)
    if not hasattr(figure, "patch"):
        yield
        return
    patches = [figure.patch, *(axes.patch for axes in figure.axes)]
    cleared = [(patch, patch.get_facecolor()) for patch in patches if _white(patch.get_facecolor())]
    edge = figure.patch.get_edgecolor()
    try:
        for patch, _ in cleared:
            patch.set_facecolor("none")
        if _white(edge):
            figure.patch.set_edgecolor("none")
        yield
    finally:
        for patch, color in cleared:
            patch.set_facecolor(color)
        figure.patch.set_edgecolor(edge)


def save_figure(source: Any, directory: Path, svg: bool = True) -> Path:
    """Save a matplotlib-backed figure as SVG, or PNG when SVG is too large.

    The figure has no canvas unless ``publish(background="keep")``: white figure and
    axes backgrounds are cleared, and other colors stay.
    """
    figure = _figure(source)
    if _has_class(figure, "matplotlib", "Figure") and not (
        figure.axes
        or figure.texts
        or figure.artists
        or figure.images
        or figure.legends
        or figure.patches
    ):
        raise FrameworkError("This figure is empty. Draw the panels before sharing.")
    keep = _background.get() == "keep"
    options: dict[str, Any] = {"bbox_inches": "tight", "facecolor": "white" if keep else "auto"}
    with contextlib.nullcontext() if keep else _unpainted(figure):
        if svg:
            path = directory / "figure.svg"
            figure.savefig(path, format="svg", **options)
            if path.stat().st_size <= SVG_LIMIT:
                return path
            path.unlink()
        path = directory / "figure.png"
        figure.savefig(path, format="png", dpi=300 if svg else 150, **options)
    return path


def _plotly_html(source: Any, directory: Path) -> Path:
    path = directory / "figure.html"
    source.write_html(path, include_plotlyjs="cdn", full_html=True)
    return path


def _altair_spec(source: Any, directory: Path) -> Path:
    import altair as alt  # type: ignore[import-not-found,unused-ignore]

    # The default transformer inlines data; lift its row limit for this call only.
    with alt.data_transformers.enable("default", max_rows=None):
        spec = source.to_dict()
    path = directory / "figure.vl.json"
    path.write_text(json.dumps(spec, allow_nan=False, default=str), encoding="utf-8")
    return path


def _styler_html(source: Any, directory: Path) -> Path:
    path = directory / "table.html"
    path.write_text(source.to_html(doctype_html=True), encoding="utf-8")
    return path


def rendered(source: Any, directory: Path, cloud: bool) -> Path | None:
    """Write figures, formatted tables, and charts to their file formats, or return None."""
    if _has_class(source, "matplotlib", "Animation") or _has_class(
        source, "plotnine", "PlotnineAnimation"
    ):
        raise FrameworkError("Render the animation explicitly or provide a single static figure.")
    if _has_class(source, "plotnine", "ggplot", "Compose") or _has_class(source, "seaborn", "Plot"):
        import matplotlib.pyplot as plt
        from matplotlib.figure import Figure

        before = set(plt.get_fignums())
        try:
            if _has_class(source, "seaborn", "Plot"):
                figure = Figure()
                source.on(figure).plot()
            else:
                figure = source.draw(show=False)
            return save_figure(figure, directory, svg=cloud)
        except Exception:
            raise FrameworkError(
                "Could not render the composition. Supply a finished Figure or SVG."
            ) from None
        finally:
            for number in set(plt.get_fignums()) - before:
                plt.close(number)
    source = _plot_collection(source)
    exporters: list[tuple[Callable[[Any], bool], Callable[[Any, Path], Path]]] = [
        (is_figure, lambda s, d: save_figure(s, d, svg=cloud)),
        (lambda s: _has_class(s, "pandas", "Styler"), _styler_html),
        (lambda s: _has_class(s, "plotly", "BaseFigure"), _plotly_html),
        (lambda s: _has_class(s, "altair", "TopLevelMixin"), _altair_spec),
    ]
    for matches, export in exporters:
        if matches(source):
            return export(source, directory)
    return None
