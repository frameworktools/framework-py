"""Local object preparation only. Inspect all files a recipient would receive."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from framework import FrameworkError, _artifacts, storage
from framework.publish_bundle import build_bundle

PRIVATE = "PRIVATE_SUBJECT_682917"


def prepare(source: Any, root: Path) -> dict[str, Any]:
    folder = root / "bundle"
    manifest = build_bundle(source, folder)
    doc = json.loads((folder / "representation.json").read_text(encoding="utf-8"))
    assert doc["schema"] == "framework.artifact/v1"
    assert doc == json.loads((folder / manifest["original"]).read_text(encoding="utf-8"))
    assert not (folder / "data.csv").exists()
    for cloud in (True, False):
        path = storage._artifact_file(source, root, cloud=cloud)
        assert json.loads(path.read_text(encoding="utf-8")) == doc
    for path in folder.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert PRIVATE not in text and str(root) not in text
    for t in doc["tables"]:
        assert t["row_count"] == len(t["rows"])
        assert all(len(row) == len(t["columns"]) for row in t["rows"])
    return doc


def metrics(doc: dict[str, Any]) -> dict[str, Any]:
    return {m["name"]: m["value"] for m in doc["metrics"]}


def frame(doc: dict[str, Any], i: int = 0) -> pd.DataFrame:
    t = doc["tables"][i]
    return pd.DataFrame(t["rows"], columns=[c["name"] for c in t["columns"]])


@pytest.fixture
def data() -> pd.DataFrame:
    rng = np.random.default_rng(123)
    n = 120
    x = rng.normal(size=n)
    group = np.repeat(np.arange(12), 10)
    return pd.DataFrame(
        {
            "x": x,
            "y": x + rng.normal(size=n) + group / 2,
            "binary": rng.binomial(1, 0.5, n),
            "subject": [f"{PRIVATE}-{i}" for i in group],
            "time": rng.uniform(1, 50, n),
            "hidden": PRIVATE,
        },
        index=[f"{PRIVATE}/{i}" for i in range(n)],
    )


def test_km_exact_and_cox(data: pd.DataFrame, tmp_path: Path) -> None:
    sm = pytest.importorskip("statsmodels.api")
    km = sm.SurvfuncRight(data.time, data.binary, title="A/B; 1")
    curve = frame(prepare(km, tmp_path))
    assert curve.stratum.unique().tolist() == [km.title]
    for field, values in [
        ("time", km.surv_times),
        ("survival", km.surv_prob),
        ("std_error", km.surv_prob_se),
        ("events", km.n_events),
        ("at_risk", km.n_risk),
    ]:
        np.testing.assert_array_equal(curve[field], values)
    fit = sm.duration.PHReg(data.time, data[["x"]], status=data.binary).fit()
    doc = prepare(fit, tmp_path / "ph")
    assert doc["model"]["exponentiate"] == "Hazard ratio"
    assert frame(doc).estimate.iloc[0] == pytest.approx(fit.params[0])
    assert metrics(doc)["events"] == data.binary.sum()
    assert "variables" not in doc


def test_lifelines_strata_and_tests(data: pd.DataFrame, tmp_path: Path) -> None:
    ll = pytest.importorskip("lifelines")
    from lifelines.statistics import logrank_test, pairwise_logrank_test

    a, b = data.iloc[:60], data.iloc[60:]
    fits = {
        name: ll.KaplanMeierFitter().fit(g.time, g.binary, label=f"Arm/{name}")
        for name, g in [(11, a), (21, b)]
    }
    doc = prepare(fits, tmp_path)
    for label, part in frame(doc).groupby("stratum"):
        fit = fits[label]
        assert part.label.unique().tolist() == [fit.label]
        np.testing.assert_array_equal(part.time, fit.survival_function_.index)
        np.testing.assert_array_equal(part.survival, fit.survival_function_.iloc[:, 0])
        np.testing.assert_array_equal(part[["conf_low", "conf_high"]], fit.confidence_interval_)
        np.testing.assert_array_equal(part.at_risk, fit.event_table.at_risk)
        np.testing.assert_array_equal(part.events, fit.event_table.observed)
    small = ll.KaplanMeierFitter().fit(
        [1, 2, 3],
        [1, 0, 1],
        weights=[2, 1, 1],
        label="tiny/A",
        timeline=[1, 1.324567890123, 3],
        alpha=0.2,
        ci_labels=["lower/80%", "upper/80%"],
    )
    out = frame(prepare(small, tmp_path / "small"))
    np.testing.assert_array_equal(out.time, small.timeline)
    np.testing.assert_array_equal(out.survival, small.survival_function_.iloc[:, 0])
    np.testing.assert_array_equal(out[["conf_low", "conf_high"]], small.confidence_interval_)
    assert out.lower_label.iloc[0] == "lower/80%" and out.stratum.iloc[0] == "tiny/A"
    assert out.at_risk.iloc[0] == 4 and pd.isna(out.at_risk.iloc[1])
    pairs = pairwise_logrank_test(data.time, np.where(data.binary, 12, 97))
    assert frame(prepare(pairs, tmp_path / "pairs"))[["group_a", "group_b"]].values.tolist() == [
        [12, 97]
    ]
    test = logrank_test(a.time, b.time, a.binary, b.binary, secret=PRIVATE)
    assert frame(prepare(test, tmp_path / "test")).p_value.iloc[0] == pytest.approx(test.p_value)


@pytest.mark.parametrize("name", ["CoxPHFitter", "WeibullAFTFitter", "LogNormalAFTFitter"])
def test_lifelines_fits(name: str, data: pd.DataFrame, tmp_path: Path) -> None:
    ll = pytest.importorskip("lifelines")
    fit = getattr(ll, name)(alpha=0.1).fit(data[["x", "time", "binary"]], "time", "binary")
    doc = prepare(fit, tmp_path)
    np.testing.assert_allclose(frame(doc).estimate, fit.params_)
    np.testing.assert_allclose(frame(doc).conf_low, fit.confidence_intervals_.iloc[:, 0])
    assert metrics(doc)["confidence_level"] == pytest.approx(0.90)
    if name != "CoxPHFitter":
        assert "exponentiate" not in doc["model"]
        assert ":" in frame(doc).term.iloc[-1]


def test_inference_and_comparison(data: pd.DataFrame, tmp_path: Path) -> None:
    smf = pytest.importorskip("statsmodels.formula.api")
    from statsmodels.stats.multicomp import pairwise_tukeyhsd

    ols = smf.ols("y ~ x", data).fit()
    robust = smf.rlm("y ~ x", data).fit()
    # The old storage path invoked an HTML summary, which can include arbitrary text.
    ols.summary = lambda: pytest.fail("raw summary called")
    ols.model.secret = PRIVATE
    doc = prepare({"OLS": ols, "Robust": robust}, tmp_path)
    assert list(frame(doc).model) == ["OLS", "Robust"]
    np.testing.assert_allclose(frame(doc, 2).std_error, robust.bse)
    for i, contrast in enumerate([ols.t_test(np.eye(2)), ols.f_test("x=0")]):
        result = frame(prepare(contrast, tmp_path / str(i)))
        np.testing.assert_allclose(result.p_value, np.ravel(contrast.pvalue))
        if i == 0:
            np.testing.assert_allclose(result.conf_low, contrast.conf_int()[:, 0])
    tukey = pairwise_tukeyhsd(data.y, np.arange(len(data)) % 3, alpha=0.1)
    doc = prepare(tukey, tmp_path / "tukey")
    assert metrics(doc)["confidence_level"] == 0.9
    np.testing.assert_allclose(frame(doc).difference, tukey.meandiffs)
    np.testing.assert_allclose(frame(doc).adjusted_p, tukey.pvalues)
    logit = smf.logit("binary ~ x", data).fit(disp=False)
    margins = logit.get_margeff()
    np.testing.assert_allclose(
        frame(prepare(margins, tmp_path / "effects")).estimate, margins.margeff
    )
    with pytest.raises(FrameworkError, match="overall"):
        _artifacts.structured(logit.get_margeff(at="all"))
    with pytest.raises(FrameworkError, match="named dict"):
        _artifacts.structured({"fit": ols, "rows": data})


def test_mixed_and_correlated(data: pd.DataFrame, tmp_path: Path) -> None:
    smf = pytest.importorskip("statsmodels.formula.api")
    fit = smf.mixedlm("y ~ x", data, groups="subject").fit()
    assert PRIVATE in next(iter(fit.random_effects))
    doc = prepare(fit, tmp_path)
    np.testing.assert_allclose(frame(doc).estimate, fit.fe_params)
    assert frame(doc, 1).variance.iloc[0] == pytest.approx(fit.cov_re.iloc[0, 0])
    assert set(doc["variables"][-1]["summary"]) == {"count", "missing", "distinct"}
    gee = smf.gee("y ~ x", "subject", data).fit()
    doc = prepare(gee, tmp_path / "gee")
    assert metrics(doc)["working_correlation"] == "Independence"
    np.testing.assert_allclose(frame(doc).std_error, gee.bse)


def test_bayes_mixed_excludes_subject_parameters(data: pd.DataFrame, tmp_path: Path) -> None:
    mixed = pytest.importorskip("statsmodels.genmod.bayes_mixed_glm")
    fit = mixed.BinomialBayesMixedGLM.from_formula(
        "binary ~ x", {"intercepts": "0+C(subject)"}, data
    ).fit_vb()
    assert len(fit.vc_mean) == 12
    doc = prepare(fit, tmp_path)
    np.testing.assert_allclose(frame(doc).estimate, fit.fe_mean)
    np.testing.assert_allclose(frame(doc, 1).log_sd, fit.vcp_mean)
    assert sum(t["row_count"] for t in doc["tables"]) == 3


def test_time_series_and_raw_forecasts(data: pd.DataFrame, tmp_path: Path) -> None:
    sm = pytest.importorskip("statsmodels.api")
    y = pd.Series(
        data.x.values, index=pd.date_range("2024-01-01", periods=len(data), tz="UTC"), name="signal"
    )
    fit = sm.tsa.ARIMA(y, order=(1, 0, 0)).fit()
    doc = prepare(fit, tmp_path)
    assert metrics(doc)["order"] == "1, 0, 0"
    assert list(frame(doc).term) == fit.param_names
    assert str(y.iloc[0]) not in json.dumps(doc)
    with pytest.raises(FrameworkError):
        storage._artifact_file(fit.get_forecast(5), tmp_path, cloud=True)
    # Explicit series sharing is data sharing and keeps the index.
    table = _artifacts.structured(y)
    assert table["tables"][0]["rows"][0][0] == y.index[0].isoformat()


def test_ml_summaries(data: pd.DataFrame, tmp_path: Path) -> None:
    pytest.importorskip("sklearn")
    from sklearn.cluster import KMeans
    from sklearn.decomposition import PCA
    from sklearn.linear_model import Ridge
    from sklearn.model_selection import GridSearchCV
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.svm import SVC

    features = data[["x", "time"]]
    pipe = Pipeline([(PRIVATE, StandardScaler()), ("fit", Ridge())], memory=str(tmp_path / PRIVATE))
    search = GridSearchCV(pipe, {"fit__alpha": [0.1, 1.0]}, cv=3, return_train_score=True).fit(
        features, data.y
    )
    doc = prepare(search, tmp_path / "search")
    assert metrics(doc)["best_mean_cv_score"] == pytest.approx(search.best_score_)
    np.testing.assert_allclose(frame(doc).estimate.iloc[1:], search.best_estimator_[-1].coef_)
    assert "split0" not in json.dumps(doc)
    pca = PCA().fit(features)
    doc = prepare(pca, tmp_path / "pca")
    np.testing.assert_allclose(frame(doc, 1).weight, pca.components_.ravel())
    svm = SVC().fit(features, data.binary)
    doc = prepare(svm, tmp_path / "svm")
    assert metrics(doc)["support_vector_count"] == len(svm.support_)
    assert str(svm.support_vectors_[0, 0]) not in json.dumps(doc)
    kmeans = KMeans(n_clusters=3, random_state=1).fit(features)
    doc = prepare(kmeans, tmp_path / "clusters")
    assert not doc["tables"] and metrics(doc)["inertia"] == pytest.approx(kmeans.inertia_)


def test_ml_displays(data: pd.DataFrame, tmp_path: Path) -> None:
    m = pytest.importorskip("sklearn.metrics")
    import matplotlib.pyplot as plt

    try:
        score = data.x.to_numpy()
        roc = m.RocCurveDisplay.from_predictions(
            data.binary, score, name="ROC/A", drop_intermediate=False
        )
        roc.ax_.set_title(PRIVATE)
        doc = prepare(roc, tmp_path / "roc")
        assert metrics(doc)["roc_auc"] == roc.roc_auc
        assert metrics(doc)["name"] == "ROC/A"
        np.testing.assert_array_equal(frame(doc).fpr, roc.fpr)
        np.testing.assert_array_equal(frame(doc).tpr, roc.tpr)
        assert str(score[0]) not in json.dumps(doc)
        pr = m.PrecisionRecallDisplay.from_predictions(data.binary, score)
        doc = prepare(pr, tmp_path / "pr")
        assert metrics(doc)["average_precision"] == pr.average_precision
        np.testing.assert_array_equal(frame(doc).precision, pr.precision)
        np.testing.assert_array_equal(frame(doc).recall, pr.recall)
        codes = m.ConfusionMatrixDisplay(np.array([[1, 0], [0, 1]]), display_labels=[19, 93])
        assert frame(prepare(codes, tmp_path / "codes")).Actual.tolist() == [19, 93]
        large = m.RocCurveDisplay(fpr=np.arange(1001), tpr=np.arange(1001))
        with pytest.raises(FrameworkError, match="1,000 rows"):
            _artifacts.structured(large)
        cm = m.ConfusionMatrixDisplay.from_predictions(
            data.binary, score > 0, display_labels=["No", "Yes"]
        )
        matrix = frame(prepare(cm, tmp_path / "cm"))
        assert matrix.columns.tolist() == ["Actual", "Predicted No", "Predicted Yes"]
        np.testing.assert_array_equal(matrix.iloc[:, 1:], cm.confusion_matrix)
    finally:
        plt.close("all")


def test_panels_and_graphics(tmp_path: Path) -> None:
    figure = pytest.importorskip("matplotlib.figure").Figure
    f = figure()
    axes = f.subplot_mosaic([["a", "b"]])
    for name, ax in axes.items():
        ax.plot([1, 2], [3, 4])
        ax.set_title("Panel " + name)
    for obj in (axes, list(axes.values()), tuple(axes.values())):
        svg = storage._artifact_file(obj, tmp_path, cloud=True).read_text(encoding="utf-8")
        assert "Panel a" in svg and "Panel b" in svg
    with pytest.raises(FrameworkError, match="one Figure"):
        storage._artifact_file([axes["a"], figure().subplots()], tmp_path, cloud=True)
    with pytest.raises(FrameworkError, match="empty"):
        storage._artifact_file(figure(), tmp_path, cloud=True)


def test_plotnine_composition(data: pd.DataFrame, tmp_path: Path) -> None:
    p = pytest.importorskip("plotnine")
    import matplotlib.pyplot as plt

    before = plt.get_fignums()
    chart = p.ggplot(data, p.aes("x", "y")) + p.geom_point()
    combo = (chart + p.ggtitle("First panel")) | (chart + p.ggtitle("Second panel"))
    text = storage._artifact_file(combo, tmp_path, cloud=True).read_text(encoding="utf-8")
    assert "First panel" in text and "Second panel" in text and PRIVATE not in text
    assert plt.get_fignums() == before


def test_seaborn_objects(data: pd.DataFrame, tmp_path: Path) -> None:
    so = pytest.importorskip("seaborn.objects")
    plot = so.Plot(data, x="x", y="y").add(so.Dot())
    path = storage._artifact_file(plot, tmp_path, cloud=True)
    assert path.stat().st_size > 1000 and PRIVATE not in path.read_text(encoding="utf-8")


def test_reject_ambiguous_inputs(tmp_path: Path) -> None:
    raw = np.array([(True, 12.34)], dtype=[("event", bool), ("time", float)])
    assert _artifacts.structured(raw)["tables"][0]["rows"] == [[True, 12.34]]
    for cloud in (True, False):
        for obj in [pd.DataFrame({"unsafe": [{"secret": PRIVATE}]}), [object()]]:
            with pytest.raises(FrameworkError) as exc:
                storage._artifact_file(obj, tmp_path, cloud=cloud)
            assert PRIVATE not in str(exc.value)
    assert not list(tmp_path.iterdir())
    data = pd.DataFrame({"note": ["seen", PRIVATE, PRIVATE]})
    full = _artifacts.structured(data)["tables"][0]
    for rows in [0, 1]:
        sliced = _artifacts.table_slice(data, rows)
        root = tmp_path / f"slice{rows}"
        build_bundle(sliced, root)
        result = json.loads((root / "representation.json").read_text(encoding="utf-8"))["tables"][0]
        assert result["columns"] == full["columns"]
        assert result["columns"][0]["summary"]["top"][0] == {"value": PRIVATE, "count": 2}
        assert result["rows"] == full["rows"][:rows]
        if (root / "data.csv").exists():
            assert PRIVATE not in (root / "data.csv").read_text(encoding="utf-8")


def test_term_tests_and_scipy_pairwise(data: pd.DataFrame, tmp_path: Path) -> None:
    smf = pytest.importorskip("statsmodels.formula.api")
    stats = pytest.importorskip("scipy.stats")
    wald = smf.ols("y ~ x + binary", data).fit().wald_test_terms(scalar=True)
    doc = prepare(wald, tmp_path)
    assert list(frame(doc).term) == ["Intercept", "x", "binary"]
    np.testing.assert_allclose(frame(doc).statistic, wald.table.statistic.astype(float))
    tukey = stats.tukey_hsd(*np.split(data.x.values, 3))
    doc = prepare(tukey, tmp_path / "pairwise")
    assert frame(doc).difference_a_minus_b.iloc[0] == pytest.approx(tukey.statistic[0, 1])
    assert frame(doc).adjusted_p.iloc[0] == pytest.approx(tukey.pvalue[0, 1])


def test_specialized_regression_components(data: pd.DataFrame, tmp_path: Path) -> None:
    sm = pytest.importorskip("statsmodels.api")
    from statsmodels.miscmodels.ordinal_model import OrderedModel

    rng = np.random.default_rng(2)
    counts = rng.poisson(np.exp(0.4 * data.x)) * (rng.random(len(data)) > 0.3)
    fit = sm.ZeroInflatedPoisson(counts, sm.add_constant(data.x)).fit(disp=False)
    doc = prepare(fit, tmp_path / "counts")
    assert frame(doc).component.tolist() == ["inflation", "count", "count"]
    np.testing.assert_allclose(frame(doc).estimate, fit.params)
    ordinal = OrderedModel(pd.cut(data.y, 3).cat.codes, data[["x"]], distr="logit").fit(disp=False)
    doc = prepare(ordinal, tmp_path / "ordinal")
    assert frame(doc).component.tolist() == ["slope", "first threshold", "log threshold increment"]
    assert frame(doc).term.tolist() == ordinal.params.index.tolist()
    np.testing.assert_array_equal(frame(doc).estimate, ordinal.params)


def test_stored_paths_commands_and_text_summaries(data: pd.DataFrame, tmp_path: Path) -> None:
    smf = pytest.importorskip("statsmodels.formula.api")
    model = smf.ols("y~x", data).fit()
    model.model.formula = f"run --input /private/{PRIVATE}"
    model.model.command = PRIVATE
    model.model.file = str(tmp_path / PRIVATE)
    model._results.resid[:] = 936627.193
    doc = prepare(model, tmp_path)
    assert "formula" not in doc and "936627.193" not in json.dumps(doc)
    with pytest.raises(FrameworkError, match="reviewed"):
        _artifacts.structured(model.summary())
    names = ["A/B; Trial", "Ajusté (β)"]
    comparison = prepare(dict.fromkeys(names, model), tmp_path / "comparison")
    assert frame(comparison).model.tolist() == names


def test_competing_risks_and_repeated_measures(data: pd.DataFrame, tmp_path: Path) -> None:
    duration = pytest.importorskip("statsmodels.duration.survfunc")
    from statsmodels.stats.anova import AnovaRM

    status = np.arange(len(data)) % 3
    status[np.argmax(data.time.to_numpy())] = 0
    fit = duration.CumIncidenceRight(data.time, status, title="Risk A/B")
    doc = prepare(fit, tmp_path)
    assert metrics(doc)["title"] == fit.title
    curves = frame(doc)
    assert set(curves.cause) == {1, 2}
    for cause, part in curves.groupby("cause"):
        np.testing.assert_array_equal(part.time, fit.times)
        np.testing.assert_array_equal(part.cumulative_incidence, fit.cinc[cause - 1])
        np.testing.assert_array_equal(part.std_error, fit.cinc_se[cause - 1])
    repeated = data.assign(occasion=np.arange(len(data)) % 10)
    anova = AnovaRM(repeated, "y", "subject", within=["occasion"]).fit()
    doc = prepare(anova, tmp_path / "rm")
    assert frame(doc)["F Value"].iloc[0] == pytest.approx(anova.anova_table.iloc[0, 0])


def test_explicit_panel_and_animation_boundary(tmp_path: Path) -> None:
    from matplotlib.animation import ArtistAnimation
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure()
    left, right = fig.subfigures(1, 2)
    line = left.subplots().plot([1, 2, 3])
    right.subplots().set_title("Other panel")
    svg = storage._artifact_file(left, tmp_path, cloud=True)
    assert "Other panel" in svg.read_text(encoding="utf-8")
    FigureCanvasAgg(fig)
    animation = ArtistAnimation(fig, [line])
    fig.canvas.draw()
    with pytest.raises(FrameworkError, match="animation"):
        storage._artifact_file(animation, tmp_path, cloud=True)


def test_category_codes_and_profile_labels(tmp_path: Path) -> None:
    data = pd.DataFrame(
        {"arm": pd.Categorical([11, 11, 32]), "note": ["a" * 100, "b", "c"]},
        index=pd.Index([101, 102, 103], name="case"),
    )
    data.attrs["column_labels"] = {"arm": "  Trial arm / code  "}
    full = _artifacts.structured(data)["tables"][0]
    assert full["columns"][1]["label"] == data.attrs["column_labels"]["arm"]
    assert full["columns"][1]["summary"]["top"] == [
        {"value": 11, "count": 2},
        {"value": 32, "count": 1},
    ]
    assert full["columns"][2]["summary"]["top"][0]["value"] == "a" * 100
    with pytest.raises(FrameworkError, match="80 characters"):
        storage._artifact_file(
            _artifacts.table_slice(data, 0), tmp_path, cloud=True, check_table_limits=True
        )
    assert not list(tmp_path.iterdir())
    for selection in [0, {"last": 1}]:
        doc = _artifacts.structured(_artifacts.table_slice(data, selection))
        assert doc["tables"][0]["columns"] == full["columns"]
        assert doc["tables"][0]["rows"] == ([[103, 32, "c"]] if selection else [])


def test_model_retains_rare_levels_and_parameter_names(data: pd.DataFrame, tmp_path: Path) -> None:
    smf = pytest.importorskip("statsmodels.formula.api")
    data["arm"] = pd.Categorical(["A/B; one"] + ["Other"] * (len(data) - 1))
    data.attrs["column_labels"] = {"arm": "  Trial / arm  "}
    fit = smf.ols("y ~ C(arm) + I(x / 3)", data).fit()
    doc = prepare(fit, tmp_path)
    assert doc["formula"] == fit.model.formula
    assert frame(doc).term.tolist() == fit.params.index.tolist()
    np.testing.assert_array_equal(frame(doc).estimate, fit.params)
    arm = next(v for v in doc["variables"] if v["name"] == "arm")
    assert arm["levels"] == data.arm.cat.categories.tolist()
    assert arm["label"] == data.attrs["column_labels"]["arm"]
    assert {v["value"]: v["count"] for v in arm["summary"]["top"]}["A/B; one"] == 1
