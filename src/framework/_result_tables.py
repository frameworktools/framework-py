"""Small statistical tables. Only named statistics cross the artifact boundary."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from framework._artifacts import (
    _description,
    _document,
    _has_class,
    _metrics,
    _statsmodels_document,
    scalar,
    table,
)
from framework.errors import FrameworkError

Document = dict[str, Any]
_GUIDANCE = "Share a reviewed aggregate DataFrame instead."
_AFT = ("WeibullAFTFitter", "LogNormalAFTFitter", "LogLogisticAFTFitter")


def _curve(x: Any) -> bool:
    return _has_class(x, "lifelines", "KaplanMeierFitter") or _has_class(
        x, "statsmodels", "SurvfuncRight"
    )


def _incidence(fit: Any) -> Document:
    curves = []
    errors = getattr(fit, "cinc_se", None)
    for cause, estimates in enumerate(fit.cinc, start=1):
        frame = pd.DataFrame({"cause": cause, "time": fit.times, "cumulative_incidence": estimates})
        if errors is not None:
            frame["std_error"] = errors[cause - 1]
        curves.append(frame)
    if not curves:
        raise FrameworkError("No fitted cumulative incidence curves. " + _GUIDANCE)
    return _document(fit, "table") | {
        "tables": [table(pd.concat(curves, ignore_index=True), "Cumulative incidence")],
        "metrics": _metrics([("title", fit.title)]),
    }


def _km_frame(fit: Any) -> tuple[Any, pd.DataFrame]:
    if _has_class(fit, "statsmodels", "SurvfuncRight"):
        frame = pd.DataFrame({"time": fit.surv_times, "survival": fit.surv_prob})
        for name, field in (
            ("std_error", "surv_prob_se"),
            ("at_risk", "n_risk"),
            ("events", "n_events"),
        ):
            if getattr(fit, field, None) is not None:
                frame[name] = getattr(fit, field)
        return fit.title, frame

    if fit._censoring_type.name != "RIGHT":
        raise FrameworkError("Use a right-censored Kaplan-Meier curve. " + _GUIDANCE)
    curve = fit.survival_function_
    ci = fit.confidence_interval_survival_function_
    if curve.shape[1] != 1 or ci.shape[1] != 2 or not curve.index.equals(ci.index):
        raise FrameworkError("Expected one survival curve with aligned confidence limits.")
    frame = pd.DataFrame(
        {
            "time": curve.index,
            "survival": curve.iloc[:, 0].to_numpy(),
            "conf_low": ci.iloc[:, 0].to_numpy(),
            "conf_high": ci.iloc[:, 1].to_numpy(),
            "lower_label": ci.columns[0],
            "upper_label": ci.columns[1],
        }
    )
    # A user-specified timeline may omit events or include non-event times.
    # Only attach counts supplied at those exact points.
    counts = fit.event_table.reindex(curve.index)
    for name in ("at_risk", "observed", "censored", "entrance", "removed"):
        frame["events" if name == "observed" else name] = counts[name].to_numpy()
    return curve.columns[0], frame


def _curves(source: Any, fits: dict[Any, Any]) -> Document:
    frames = []
    for key, fit in fits.items():
        label, frame = _km_frame(fit)
        if isinstance(source, dict):
            frame.insert(0, "label", label)
        frame.insert(0, "stratum", key if isinstance(source, dict) else label)
        frames.append(frame)
    return _document(source, "table") | {
        "tables": [table(pd.concat(frames, ignore_index=True), "Kaplan-Meier survival")],
    }


def _survival_fit(fit: Any) -> Document:
    # lifelines exposes coefficient-only frames, including an optional component index.
    params = fit.params_
    if not isinstance(params, pd.Series):
        raise FrameworkError("Expected a fitted survival regression. " + _GUIDANCE)
    cox = _has_class(fit, "lifelines", "CoxPHFitter", "CoxTimeVaryingFitter")
    if cox and isinstance(params.index, pd.MultiIndex):
        raise FrameworkError("Parametric baseline hazards need a separate summary. " + _GUIDANCE)
    stats = fit.summary
    terms = (
        [f"{component}: {term}" for component, term in params.index]
        if isinstance(params.index, pd.MultiIndex)
        else list(params.index)
    )
    intervals = fit.confidence_intervals_
    frame = pd.DataFrame(
        {
            "term": terms,
            "estimate": params.to_numpy(),
            "std_error": fit.standard_errors_.to_numpy(),
            "statistic": stats["z"].to_numpy(),
            "p_value": stats["p"].to_numpy(),
            "conf_low": intervals.iloc[:, 0].to_numpy(),
            "conf_high": intervals.iloc[:, 1].to_numpy(),
        }
    )
    return _document(fit, "model") | {
        "model": _description("survival", exponentiate="Hazard ratio" if cox else False),
        "tables": [table(frame, "Coefficients", role="coefficients")],
        "metrics": _metrics(
            [
                ("method", type(fit).__name__),
                ("confidence_level", 1 - fit.alpha),
                ("interval_method", "wald-normal"),
                ("llf", fit.log_likelihood_),
                ("events", int(fit.event_observed.sum())),
            ]
        ),
    }


def _inference(x: Any) -> Document:
    if _has_class(x, "statsmodels", "WaldTestResults"):
        title = "Wald tests by term"
        # Some statsmodels versions store each statistic in a 1x1 array.
        frame = pd.DataFrame({"term": list(x.table.index)})
        for key in ("statistic", "pvalue", "df_constraint", "df_denom"):
            if key in x.table:
                frame[key] = [float(np.asarray(v).item()) for v in x.table[key]]
        metrics = [("distribution", x.distribution)]
    elif _has_class(x, "scipy", "TukeyHSDResult"):
        title = "Pairwise differences"
        interval = x.confidence_interval(confidence_level=0.95)
        i, j = np.triu_indices(len(x.statistic), 1)
        frame = pd.DataFrame(
            {
                "group_a": i,
                "group_b": j,
                "difference_a_minus_b": x.statistic[i, j],
                "conf_low": interval.low[i, j],
                "conf_high": interval.high[i, j],
                "adjusted_p": x.pvalue[i, j],
            }
        )
        adjustment = "Games-Howell" if np.ndim(x._df) else "Tukey HSD"
        metrics = [("confidence_level", 0.95), ("adjustment", adjustment)]
    elif _has_class(x, "statsmodels", "ContrastResults"):
        dist = x.distribution
        if dist not in ("F", "t", "norm", "chi2"):
            raise FrameworkError("Unsupported contrast distribution. " + _GUIDANCE)
        label = "z" if dist == "norm" else dist
        title = f"{label} contrast"
        frame = pd.DataFrame({"statistic": np.ravel(x.statistic), "p_value": np.ravel(x.pvalue)})
        metrics = [
            ("df_num", getattr(x, "df_num", None)),
            ("df_denom", getattr(x, "df_denom", None)),
        ]
        if x.effect is not None and dist in ("t", "norm"):
            ci = np.asarray(x.conf_int(alpha=0.05)).reshape(-1, 2)
            frame.insert(0, "contrast", x.c_names)
            frame["estimate"] = np.ravel(x.effect)
            frame["std_error"] = np.ravel(x.sd)
            frame["conf_low"], frame["conf_high"] = ci.T
            metrics.append(("confidence_level", 0.95))
    elif _has_class(x, "statsmodels", "TukeyHSDResults"):
        title = "Games-Howell" if np.ndim(x.df_total) else "Tukey HSD"
        control = getattr(x, "group_c", None)
        treatment = getattr(x, "group_t", None)
        if control is None:
            i, j = x._multicomp.pairindices
            control, treatment = x.groupsunique[i], x.groupsunique[j]
        frame = pd.DataFrame(
            {
                "treatment": treatment,
                "control": control,
                "difference": x.meandiffs,
                "conf_low": x.confint[:, 0],
                "conf_high": x.confint[:, 1],
                "adjusted_p": x.pvalues,
                "reject": x.reject,
            }
        )
        metrics = [("confidence_level", 1 - x.alpha), ("adjustment", title)]
    elif _has_class(x, "statsmodels", "DiscreteMargins", "GEEMargins"):
        opts = x.margeff_options
        if opts["at"] != "overall" or np.ndim(x.margeff) != 1:
            raise FrameworkError("Use get_margeff(at='overall') for a single outcome. " + _GUIDANCE)
        title = "Average marginal effects"
        ci = np.asarray(x.conf_int(alpha=0.05))
        frame = pd.DataFrame(
            {
                "term": list(x.summary_frame().index),
                "estimate": x.margeff,
                "std_error": x.margeff_se,
                "statistic": x.tvalues,
                "p_value": x.pvalues,
                "conf_low": ci[:, 0],
                "conf_high": ci[:, 1],
            }
        )
        metrics = [("confidence_level", 0.95), ("method", opts["method"])]
    else:
        methods = {
            "logrank_test": "Log-rank test",
            "multivariate_logrank_test": "Multigroup log-rank test",
            "pairwise_logrank_test": "Pairwise log-rank tests",
            "proportional_hazard_test": "Proportional hazards test",
        }
        title = methods.get(x.test_name, "")
        if not title:
            raise FrameworkError("Unsupported survival test. " + _GUIDANCE)
        frame = pd.DataFrame(
            {"statistic": np.ravel(x.test_statistic), "p_value": np.ravel(x.p_value)}
        )
        if x.test_name == "logrank_test" and len(frame) > 1:
            title = "Pairwise log-rank tests (unadjusted)"
        if x.name is not None:
            if all(isinstance(n, tuple) and len(n) == 2 for n in x.name):
                first, second = (
                    ("term", "transform")
                    if x.test_name == "proportional_hazard_test"
                    else ("group_a", "group_b")
                )
                frame.insert(0, second, [n[1] for n in x.name])
                frame.insert(0, first, [n[0] for n in x.name])
            else:
                frame.insert(0, "term", x.name)
        metrics = [("df", getattr(x, "degrees_of_freedom", None))]
    return _document(x, "table") | {"tables": [table(frame, title)], "metrics": _metrics(metrics)}


def _bayes_mixed(x: Any) -> Document:
    # params also contains one coefficient per subject. Never read that vector.
    model = x.model
    fixed = pd.DataFrame({"term": model.exog_names, "estimate": x.fe_mean, "std_error": x.fe_sd})
    variance = pd.DataFrame(
        {"component": model.vcp_names, "log_sd": x.vcp_mean, "uncertainty": x.vcp_sd}
    )
    return _document(x, "model") | {
        "model": _description(
            "mixed",
            family=type(model.family).__name__.lower(),
            link=type(model.family.link).__name__.lower(),
            inference="bayesian",
        ),
        "tables": [
            table(fixed, "Fixed effects (posterior SD)", role="coefficients"),
            table(variance, "Variance components (log standard deviation)"),
        ],
    }


def _comparison(source: dict[Any, Any]) -> Document:
    from framework._artifacts import _structured

    if not source or any(scalar(k) is None for k in source):
        raise FrameworkError("Give each fitted model or survival curve a name or code.")
    if len({type(scalar(k)) for k in source}) != 1:
        raise FrameworkError("Use one type of label or code for all models or strata.")
    if all(_curve(v) for v in source.values()):
        return _curves(source, source)
    if len(source) < 2 or not all(
        type(v).__module__.split(".")[0]
        in {"statsmodels", "sklearn", "lifelines", "lightgbm", "xgboost"}
        for v in source.values()
    ):
        raise FrameworkError(
            "Use a named dict of fitted models or Kaplan-Meier curves. " + _GUIDANCE
        )
    rows = []
    tables = []
    for label, fit in source.items():
        doc = _structured(fit)
        if doc is None or doc["kind"] != "model":
            raise FrameworkError("Only fitted models can be compared. " + _GUIDANCE)
        rows.append(
            {
                "model": label,
                "method": type(getattr(fit, "model", fit)).__name__,
                **{
                    m["name"]: m["value"]
                    for m in doc["metrics"]
                    if m["name"]
                    in {
                        "nobs",
                        "aic",
                        "bic",
                        "llf",
                        "rsquared",
                        "rsquared_adj",
                        "deviance",
                        "confidence_level",
                        "interval_method",
                        "quantile",
                    }
                },
            }
        )
        for t in doc["tables"]:
            if t.get("role") in ("coefficients", "importance"):
                tables.append({**t, "title": f"{label} — {t['title']}"})
                break
        else:
            raise FrameworkError("Compare fitted models with coefficient or importance tables.")
    return _document(source, "table") | {
        "tables": [table(pd.DataFrame(rows), "Model comparison"), *tables]
    }


def statistical(source: Any) -> Document | None:
    if type(source) is dict:
        return _comparison(source)
    if _has_class(source, "statsmodels", "CumIncidenceRight"):
        return _incidence(source)
    if _has_class(source, "statsmodels", "AnovaResults"):
        frame = source.anova_table[["F Value", "Num DF", "Den DF", "Pr > F"]].copy()
        frame.insert(0, "term", list(frame.index))
        return _document(source, "table") | {
            "tables": [table(frame, "Repeated-measures ANOVA", role="anova")]
        }
    if _curve(source):
        return _curves(source, {None: source})
    if _has_class(source, "lifelines", "CoxPHFitter", "CoxTimeVaryingFitter", *_AFT):
        return _survival_fit(source)
    if (
        _has_class(source, "scipy", "TukeyHSDResult")
        or _has_class(source, "lifelines", "StatisticalResult")
        or _has_class(
            source,
            "statsmodels",
            "WaldTestResults",
            "ContrastResults",
            "TukeyHSDResults",
            "DiscreteMargins",
            "GEEMargins",
        )
    ):
        return _inference(source)
    if _has_class(source, "statsmodels", "BayesMixedGLMResults"):
        return _bayes_mixed(source)
    if type(source).__module__.startswith("statsmodels.") and hasattr(source, "params"):
        return _statsmodels_document(source)
    return None
