---
id: publishing
title: Publishing
description: Publishing notebooks, datasets, figures, models, and files to storage buckets, Framework Cloud, GitHub Pages, and named destinations
section: features
position: 10
---

## Overview

Framework publishes rendered notebooks, datasets, models, figures, and files to shareable URLs across three destination types:

- **Storage buckets:** AWS S3 and S3-compatible services (such as MinIO or DigitalOcean Spaces) configured under `connections.storage_buckets`.
- **Framework Cloud:** `framework.pub` (1 GB free artifact storage) or a self-hosted Framework Cloud server.
- **GitHub Pages:** the project's GitHub repository via `to="github"`.

Every publishing function checks file paths and warns before uploading from restricted folders. See [Private paths](#private-paths).

## Destination selection

Without an explicit `to=` or `publish.default`, [publish()](ref:publish) and [publish_notebook()](ref:publish_notebook) resolve destinations in order:

1. Storage bucket when `connection` is passed or `connections.storage_buckets` defines at least one bucket.
2. Framework Cloud when `FW_PROJECT_TOKEN` is set.
3. Error explaining how to configure a destination.

Pass `to="cloud"` to target Framework Cloud even when buckets are configured, `to="bucket"` for raw bucket uploads, `to="github"` for GitHub Pages, or a destination key from `publish.destinations` (see [Named destinations](#named-destinations)).

[storage_test()](ref:storage_test) tests S3 buckets only. [publish_data()](ref:publish_data), [publish_dir()](ref:publish_dir), and [publish_list()](ref:publish_list) honor `to` and `publish.default`.

## Bucket configuration

Configure buckets under `connections.storage_buckets` (stored in `settings/connections.yml` in standard and privacy-sensitive projects):

```yaml
connections:
  default_storage_bucket: reports
  storage_buckets:
    reports:
      bucket: my-reports-bucket
      region: us-east-1
      prefix: projects/vaccine-study
      static_hosting: true
    minio:
      bucket: shared
      endpoint: https://minio.example.org:9000
```

| Field | Meaning |
|-------|---------|
| `bucket` | S3 bucket name |
| `region` | AWS region (`us-east-1` default) |
| `prefix` | Key prefix prepended to every upload |
| `endpoint` | Custom S3-compatible URL (`http://` disables TLS) |
| `static_hosting` | Uploads notebooks to `<dest>/index.html` when `true` |
| `default` | Marks the bucket as default when `default_storage_bucket` is omitted |

Install the `s3` extra for S3 uploads:

```sh
uv add "framework-py[s3]"
```

### S3 credentials

Store credentials in `.env`:

```sh
# .env (gitignored)
S3_ACCESS_KEY=AKIA...
S3_SECRET_KEY=...
```

Environment variables override bucket settings in order:

| Setting | Environment variables |
|---------|-----------------------|
| Access key | `S3_ACCESS_KEY`, `AWS_ACCESS_KEY_ID` |
| Secret key | `S3_SECRET_KEY`, `AWS_SECRET_ACCESS_KEY` |
| Session token | `S3_SESSION_TOKEN`, `AWS_SESSION_TOKEN` |
| Bucket | `S3_BUCKET` |
| Endpoint | `S3_ENDPOINT` |
| Region | `S3_REGION`, `AWS_REGION`, `AWS_DEFAULT_REGION` |

Leave `S3_BUCKET` unset in `.env` when configuring multiple buckets so it does not override per-bucket names. Verify connectivity with [storage_test()](ref:storage_test):

```python
import framework as fw

fw.storage_test()
fw.storage_test("minio")
```

## Bucket publishing

Raw bucket uploads apply a `public-read` ACL (falling back to bucket policy when ACLs are disabled) and return the uploaded URL.

### Notebooks

[publish_notebook()](ref:publish_notebook) renders `.qmd` or `.ipynb` files through Quarto and uploads the HTML output:

```python
fw.publish_notebook("notebooks/exploration.qmd")
fw.publish_notebook("notebooks/exploration.qmd", dest="reports/2026-q4")
fw.publish_notebook("notebooks/exploration.qmd", connection="minio")
```

With `static_hosting: false`, notebooks upload as self-contained `<dest>.html`. With `static_hosting: true`, they upload as `<dest>/index.html` (returning a trailing-slash URL), and `self_contained=False` uploads external `<name>_files/` assets alongside `index.html`.

### Data, files, and directories

[publish_data()](ref:publish_data) uploads a DataFrame (`csv`, `parquet`, or `json`) or an existing data file (`compress=True` gzips the upload and appends `.gz`):

```python
fw.publish_data(results, "datasets/results.csv")
fw.publish_data(results, "datasets/results.parquet", format="parquet")
fw.publish_data(results, "datasets/results.csv", compress=True)
fw.publish_data("outputs/public/tables/summary.csv", "datasets/summary.csv")
```

[publish_dir()](ref:publish_dir) uploads matching files in a directory (`pattern` filters relative paths by regex; `recursive=False` skips subdirectories), and [publish()](ref:publish) uploads a single file or directory:

```python
fw.publish_dir("outputs/figures", dest="figures/2026-q4")
fw.publish_dir("outputs/figures", pattern=r"\.png$")
fw.publish("outputs/reports/quarterly_report.html", dest="reports/final.html")
```

[publish_list()](ref:publish_list) lists bucket objects or folder-destination artifacts:

```python
fw.publish_list()
fw.publish_list(prefix="reports")
```

When targeting a folder, GitHub Pages, or Framework Cloud destination, `publish_data()` and `publish_dir()` delegate to `publish()` using a slug derived from `dest` (`tables/results.csv` becomes `tables-results`).

## Framework Cloud publishing

Projects linked via `FW_PROJECT_TOKEN` in `.env` publish artifacts directly to Framework Cloud (`framework.pub` includes 1 GB of free artifact storage):

```python
fw.publish_notebook("notebooks/exploration.qmd")
fw.publish("outputs/notebooks/exploration.html")
```

Supported file inputs:

- Self-contained `.html` files or `.html` files paired with sibling `<name>_files/` asset directories
- Directories of rendered output (`index.html` or first HTML file serves as entry point)
- `.qmd` and `.ipynb` notebooks (rendered to HTML before upload)
- Images, PDFs, CSV, JSON, text, and binary files

### Fitted results

Pass a fitted result directly to `publish()`. Framework extracts selected statistics locally and sends a `framework.artifact/v1` JSON document. Folder bundles use the same document for the reader and download. Storage buckets now receive the same JSON for statsmodels results, replacing the full HTML summary.

Model summaries omit training rows, subject effects, individual predictions, residual vectors, posterior draws, and stored commands or paths. Framework preserves labels, codes, small cells, and fitted curve points. To inspect the exported fields before sharing, publish to a local folder.

| Input | Shared information |
| --- | --- |
| statsmodels OLS, WLS, GLS, GLM, discrete, and quantile regression | Coefficient statistics, intervals, fit measures, formulas, and selected variable metadata when available. |
| MixedLM and Bayesian mixed GLMs | Fixed effects and variance summaries. Bayesian mixed GLMs report posterior means and SDs for fixed effects and log SDs for variance components. |
| Robust linear models, GEE, ordinal, and zero-inflated fits | Loss or working correlation when applicable. Ordinal thresholds retain the fitted parameterization. Count, inflation, and dispersion terms are distinguished. |
| ARIMA, SARIMAX, and AutoReg | Parameter estimates and model metadata such as order or lag count, with frequency when available. |
| SciPy and statsmodels inference | Scalar tests, t/F contrasts, Wald tests by term, repeated-measures ANOVA, Tukey or Games-Howell comparisons, and single-outcome average marginal effects. |
| Scikit-learn linear and tree models, XGBoost, and LightGBM | Coefficients or feature importance and selected hyperparameters. |
| Pipelines and refitted grid or randomized searches | Final estimator in transformed feature space, plus split count and best mean score when available. Step names, cache locations, search grids, and fold results stay local. |
| PCA, incremental PCA, and truncated SVD | Explained variance and component directions. Scores stay local. |
| K-means and kernel SVMs | Counts, inertia, or kernel information. Assignments, centroids, and support vectors stay local. |
| Scikit-learn metric displays | Labeled confusion matrix or every point in a single ROC or precision-recall display, with AUC or average precision when available. The display determines which points exist. |

For a comparison, supply a dictionary of two or more fitted models keyed by name or code. Each model needs a coefficient or importance table. The report includes selected fit statistics and the main table from each model. Check that the samples, outcomes, and likelihoods make the statistics comparable.

```python
fw.publish({"Unadjusted": simple_fit, "Adjusted": adjusted_fit})
fw.publish(adjusted_fit.t_test("treatment = 0"))
fw.publish(logit_fit.get_margeff(at="overall"))
fw.publish(confusion_display)
```

Cloud accepts up to 10 result tables, 1,000 rows per table, 50 columns per table, and 50 metrics in an 8 MiB document. A result exceeding these limits fails locally. Select reporting times in the estimator or supply a custom table to control the included fields.

Use the fit itself for statsmodels. An arbitrary list, a printed summary, a prediction object, or an unsupported estimator needs a manually reviewed aggregate table. Converting a fitted object to text, a pickle, or a DataFrame of its attributes can expose private data.

### Survival analysis

Right-censored `lifelines.KaplanMeierFitter` and statsmodels `SurvfuncRight` fits retain each estimator's time points and survival probabilities. A dictionary keeps its stratum names or codes alongside each fit's label. There is no minimum stratum size or common time grid.

Statsmodels supplies event times, standard errors, and counts when available. Lifelines supplies its fitted timeline and confidence bounds, including custom reporting times and interval labels. Counts come from the event table only at exact matching times. Exact times and small counts can reveal individual events.

```python
fw.publish({"Control": control_km, "Treatment": treatment_km}, title="Survival by week")
fw.publish(cox_fit)
fw.publish(logrank_result)
```

Statsmodels also supports `CumIncidenceRight` estimates at every fitted time by cause code and `PHReg`. Lifelines supports Cox regression, Weibull, log-normal, and log-logistic accelerated failure time models, standard log-rank tests, and proportional hazards tests. AFT coefficients retain their distribution component. For interval-censored curves, supply a custom summary table. For a custom curve and risk table, review and share the complete figure.

### Explicit tables and figures

Passing a table or figure deliberately shares its contents. The protections for fitted models do not apply to extracted arrays, prediction Series, rendered reports, or plots. A scatter plot can show individual records. SVG contains positions, text, and possibly links. Interactive Plotly HTML and Altair Vega-Lite JSON can embed underlying data, including tooltip fields. Review the complete figure, including other panels and annotations.

- Pandas and Polars tables, Series, and ordinary one- or two-dimensional NumPy arrays include rows. Meaningful pandas indexes become columns, including dates and timezone offsets. Specify the time unit and frequency when sharing a series. A pandas Styler carries formatted HTML.
- Matplotlib figures, axes, subfigures, subplot mosaics, and sequences of axes from one figure share the **whole parent figure**. Seaborn grids and objects, plotnine plots and compositions, and ArviZ plots use the same static formats. Cloud and bundles use SVG with PNG fallback above 5 MB. Buckets use PNG. Render animations separately.
- Pass a supported metric display to share only the metrics. Passing its Matplotlib figure shares the rendered figure instead.

```python
fw.publish(figure, to="cloud", slug="treatment-effect", title="Treatment effect")
fw.publish(results_table, to="cloud", slug="estimates")
fw.publish(fitted_model, to="cloud", slug="adjusted-model", password="reviewer-password")
```

`rows` publishes some of a table's rows. The row count and column profiles still cover every row, and the reader names the rows it shows:

```python
fw.publish(penguins, rows=20)                         # The first 20 rows
fw.publish(penguins, rows={"first": 3, "last": 3})    # Both ends, with a gap row between them
fw.publish(penguins, rows={"last": 5})                # The last 5 rows
fw.publish(penguins, rows=0)                          # The column profile alone, with no rows
```

Every slice, including `rows=0`, keeps the full column profiles. Cloud limits frequent-value entries to 80 characters. The exporter rejects longer entries before upload. Frequent values, ranges, and dates may reveal information about omitted rows. To restrict profiles to an approved subset, pass the subset itself. Sensitive projects still require confirmation.

### Bayesian models

ArviZ InferenceData or DataTree shares parameter means, SDs, equal-tailed 95% intervals, and available diagnostics. Named parameter dimensions retain their coordinate labels. Standard coefficient vectors such as `beta` use their indexes when unlabeled. Observation dimensions, recognized subject effects, and unidentified latent vectors are excluded. ArviZ alone cannot establish the meaning of arbitrary custom dimensions. For model-aware terms, pass the Bambi model that produced the posterior. This adds population effects, group-level standard deviations, priors, and variable information. Inspect the parameter and level names before sharing.

```python
model = bmb.Model("heavy ~ flipper_length_mm + species + (1|island)", penguins, family="bernoulli")
idata = model.fit(random_seed=1)
fw.publish(idata, model=model, to="cloud", slug="heavy-penguins")
fw.publish(az.plot_forest(idata, var_names=["flipper_length_mm"]), to="cloud", slug="heavy-penguins-forest")
```

Each publish creates a new artifact version. Metadata arguments include `title`, `description`, `kind`, `password` (minimum 8 characters), and `visibility` (`"public"`, `"unlisted"`, or `"private"`). New string-slug artifacts default to `"unlisted"`, existing artifacts retain their visibility unless `visibility` is set, `slug=True` enables a public slug derived from the filename, and `slug=False` reverts to unlisted. Public artifacts resolve at `/@handle/project/slug` once a handle is set under **Account > Account details**.

### Code snippets

A code snippet holds a cell's code and the text it printed: standard output, standard error, results, and errors. Plots and other images are left out. Blog posts and reports embed snippets beside the results the code produced. Framework Cloud highlights the code, shows ANSI colors, and folds output longer than 12 lines.

In Jupyter, VS Code, and Quarto notebooks, load the extension once, then mark a cell with the `%%fw_snippet` cell magic:

```python
%load_ext framework
```

```python
%%fw_snippet fit-ols --link notebook=https://example.org/analysis
model = smf.ols("score ~ income", data=df).fit()
print(model.summary())
```

The magic runs the cell, shows its outputs as usual, and publishes the cell's code and outputs. Standard output and results become output blocks, and standard error becomes a message block. A data frame is recorded as its plain-text form. An output that carries an image, such as a matplotlib figure, is skipped whole. A result hidden with a trailing `;` is not recorded. When the cell raises an error, the snippet ends with the traceback, is published, and the cell fails with the error. The `%%fw_snippet` line and Quarto `#|` option lines are left out of the code.

A notebook that was run and saved publishes without running again, through the `fw` command line tool. The cell is found by tag or by its Quarto `#| label:` line:

```sh
fw snippet publish notebooks/analysis.ipynb --cell fit-ols
```

In a script, `fw.snippet()` publishes a `with` block's code and what it printed:

```python
with fw.snippet("fit-ols"):
    model = smf.ols("score ~ income", data=df).fit()
    print(model.summary())
```

A script shows no expression values, so none are recorded. When the block raises an error, the snippet ends with the traceback, is published, and the error continues.

The magic and `fw.snippet()` take these options:

| Magic option | `fw.snippet()` argument | Effect |
|--------------|-------------------------|--------|
| `--no-output` | `output=False` | Publishes the code without its output |
| `--folded`, `--unfolded` | `folded=True`, `folded=False` | Folds or opens the output blocks |
| `--link notebook=URL`, `--link model=SLUG` | `links={"notebook": "https://...", "model": "model-slug"}` | Links shown with the snippet; a model is a slug in the same project or an https URL |
| `--slug`, `--title` | `slug`, `title` | Default to the label |
| `--repository URL` | `repository` | Repository URL to name in the snippet |
| `--to`, `--visibility`, `--collection` | `to`, `visibility`, `collection` | As in `publish()` |
| `--display links=off` (repeatable) | `display={"links": False}` | Embed display settings, as in `publish()` |
| `--no-publish` | `publish=False` | Runs and records without publishing |

The snippet names its file (from the git repository's top, else the project root), the label, and the commit checked out. A script snippet and a Quarto cell also name their lines. The magic finds its notebook through VS Code or Jupyter. Elsewhere it looks for `%%fw_snippet LABEL` in the notebooks of the working folder, and `--file` names the notebook. The snippet names the repository only when it is passed or `publish.repository` is set in `settings.yml`:

```yaml
publish:
  repository: https://github.com/owner/study
```

With a GitHub repository, Framework Cloud links the snippet to its lines at that commit. Each run publishes again. When the snippet matches its newest version, Framework Cloud adds no version and Framework reports `Unchanged, still version N`.

### DAGs

A DAG is a causal diagram with the DAGitty model text that defines it. Framework Cloud draws it, lists its roles, and shows the DAGitty text and the code that built it, each with a copy button. R's dagitty and ggdag and dagitty.net read the same text. [publish_dag()](ref:publish_dag) publishes a `networkx.DiGraph` or DAGitty text:

```python
import networkx as nx

dag = nx.DiGraph()
dag.add_node("education", role="exposure", label="Years of education")
dag.add_node("health", role="outcome", label="Self-rated health")
dag.add_node("neighborhood", role="latent")
dag.add_edges_from([
    ("neighborhood", "parental SES"), ("neighborhood", "health"),
    ("parental SES", "education"), ("parental SES", "health"),
    ("education", "income"), ("income", "health"), ("education", "health"),
])
dag.add_edge("income", "health", bidirected=True)  # an unmeasured common cause

fw.publish_dag(
    dag,
    slug="education-health",
    title="Education and health",
    code=open("dag.py").read(),
    analysis={"effect": "total", "adjustment_sets": [["parental SES"]]},
)
```

The graph's attributes say what DAGitty needs:

| Attribute | Effect |
|-----------|--------|
| Node `role` | `"exposure"`, `"outcome"`, `"latent"`, `"adjusted"`, or `"selected"`, or a list of them |
| Node `pos` | An `(x, y)` position, as `nx.draw(G, pos)` takes it, with y pointing up |
| Node `label` | The name shown in the drawing |
| Edge `bidirected=True` | `a <-> b`: a latent common cause. Direction doesn't matter |

Framework Cloud draws a graph with positions as `nx.draw(G, pos)` does: DAGitty's y points down, so the DAGitty text negates y. DAGitty text passed as a string or a file is sent as written.

A pgmpy `DAG` is a `networkx.DiGraph`, and its `latents` are latent. [dagitty()](ref:dagitty) returns the text without publishing it. Names that aren't plain identifiers, such as `parental SES`, are double-quoted. A graph with a directed cycle or a node that points to itself is refused before anything is sent. Framework Cloud refuses more than 100 nodes or 400 edges.

A string is DAGitty text, sent as it is. A `Path` names a `.dagitty` file:

```python
fw.publish_dag("dag { smoking [exposure] cancer [outcome] age -> smoking -> cancer age -> cancer }",
               slug="smoking-cancer")
```

| Argument | Effect |
|----------|--------|
| `labels` | Display labels by node name; they win over `label` attributes |
| `code` | The Python code that built the graph |
| `analysis` | `effect` (`"total"` or `"direct"`), `adjustment_sets`, and `implications`, from another tool. `[[]]` means no adjustment is needed, and `[]` means no set works |
| `pos` | Positions by node, such as `{"age": (0, 0)}` or a networkx layout; they win over `pos` attributes |
| `y` | `"up"` (default) reads positions as networkx and matplotlib draw them; `"down"` reads them as DAGitty does |
| `slug`, `title`, `visibility`, `to`, `display` | As in `publish()`. The slug defaults to the title, else `dag` |

Framework computes no adjustment sets or implications. `fw.publish(dag)` publishes a networkx graph too, without code or analysis.

The reader page shows everything. An embed shows the drawing alone until `display` turns on its description, analysis, DAGitty code, or code. See [Embed display settings](#embed-display-settings).

### Project structure

A project structure artifact is a folder tree, with notes on its paths, for a tutorial or course page that explains how the code is laid out. Ignored paths show the `.gitignore` rule that hides them. [structure()](ref:structure) prints the tree and uploads nothing. [publish_structure()](ref:publish_structure) publishes it:

```python
fw.structure()
fw.publish_structure(
    notes={"R/": "Reusable functions", "README.md": "Start here"},
    highlight="README.md",
)
```

```text
my-project/
├── data/
│   ├── private/  private · 1 file
│   └── raw/      ignored by data/raw/ (.gitignore:1) · 2 files
├── outputs/
│   ├── table.csv
│   └── *.rds     ignored by *.rds (.gitignore:2) · 2 files
├── R/            Reusable functions
│   └── clean.R
├── .gitignore
└── README.md     Start here
Published version 1.
Share:  https://framework.pub/d/…
Manage: https://framework.pub/artifacts/…
```

Ignored names never publish. An ignored folder is a stub with its rule and a file count. Ignored files in a folder that isn't ignored are one row per rule, with a count. `structure()` lists them by name, up to 20 per folder and rule, to show what the `.gitignore` does. A private folder is a stub with a file count. `.git/` is left out, and symbolic links are files, never followed.

In a git work tree git decides what is ignored, and nested `.gitignore` files count. A rule from the global excludes file or `.git/info/exclude` names its source `global` or `info/exclude`. Outside git, only the root `.gitignore` is read.

| Argument | Effect |
|----------|--------|
| `path` | A folder, or a list of folders, relative to the project root. Several folders publish as one tree named for the project. Default: the project root |
| `depth` | Levels to list. Deeper folders are stubs with a file count |
| `exclude` | Globs, as `.gitignore` writes them, for paths to leave out with no stub |
| `notes` | Notes by path, up to 500 characters each. A folder may end in `/` |
| `open` | Folders that start open in an embed. Default: the top level |
| `highlight` | Paths drawn as highlighted |
| `ignored` | `"rules"` (default) shows ignored stubs and rows; `"hide"` leaves them out. Private stubs stay, unless the private folder is ignored too |
| `slug`, `title`, `visibility`, `to`, `display` | As in `publish()`. The slug defaults to `structure`, or `structure-<folder>` for a subfolder. The title defaults to `<root> structure` |

A note, `open`, or `highlight` path that isn't in the published tree is refused before anything is sent. File counts stop at 10,000. Framework Cloud takes up to 5,000 entries.

### Embed display settings

Each artifact on Framework Cloud has display settings that decide what its embeds show on other sites. Settings are on by default, except that a DAG embeds as its drawing alone: its `description`, `analysis`, `dagitty`, and `code` start off. A project structure's `description` starts off too. The owner changes them on the artifact's **Settings** tab, or `display` sets them at publish:

```python
fw.publish_dag(dag, slug="education-health", display={"code": True, "analysis": True})
fw.publish(fitted_model, to="cloud", slug="adjusted-model", display={"variable_tips": False})
```

`display` maps setting names to `True` or `False`. `True` shows an item and `False` hides it. Settings it leaves out keep their value, and the settings apply to every version. `publish()`, `publish_dag()`, `publish_structure()`, `publish_notebook()`, `publish_data()`, `publish_dir()`, and `fw.snippet()` take it, and the `%%fw_snippet` magic takes `--display SETTING=on|off`. An unknown name or a value other than `True` or `False` is refused before anything is sent. Other destinations ignore `display` with a message.

| Setting | Kinds | Off means |
|---------|-------|-----------|
| `title`, `description`, `author` | All | No title, description, or author name |
| `credit` | All | No link back to the artifact on Framework Cloud |
| `details` | Model, test | No details section |
| `variable_tips` | Model | No tips on terms |
| `column_summaries` | Table | No column summaries in tips |
| `output` | Code snippet | The output starts hidden |
| `links` | Code snippet | No notebook and model links |
| `legend`, `analysis`, `dagitty`, `code` | DAG | No role legend, analysis, DAGitty code, or source code. Only `legend` starts on |
| `interactive` | Vega-Lite chart | The static image shows instead |
| `notes`, `ignored` | Project structure | No notes, or no ignored stubs and rows. Private stubs stay |

The reader page on Framework Cloud shows everything.

### Share and manage links

After a publish to Framework Cloud, Framework prints the version and two links:

```text
Published version 3.
Share:  https://framework.pub/go/az7h
Manage: https://framework.pub/artifacts/123
```

**Share** is the link people open, and the link to paste into a blog or site that takes Framework embeds. A public artifact's is its short link, and an unlisted artifact's is its own link. A private artifact, or one with a password, has no share link. **Manage** is the artifact's page for its owner, with its versions and settings. The returned URL carries both: `fw.publish(...).embed_link` and `.artifact_url`, with `version` beside them.

### Version flattening

Each publish adds a version. [flatten_versions()](ref:flatten_versions) keeps only the newest, as version 1:

```python
fw.flatten_versions("education-health")
```

```text
Flatten "education-health" on framework.pub? Older versions and their files are deleted for good. [y/N] y
Flattened education-health to version 1; removed 4 older versions.
Manage: https://framework.pub/artifacts/123
```

Older versions and their files are deleted for good, the Trash included. Links and embeds of old versions go to the latest. Collection and report pins move to version 1. The next publish continues after the highest old number, so version 6 follows a flattened version 5. Every kind flattens. An external publication is refused.

In a console Framework asks first, and the default answer is No. A script passes `confirm=True`; without a console and without it, nothing is sent. A project token flattens the project's own artifacts. With an account token, pass `project` when several of your projects have an artifact with the slug. It returns the artifact's page, or None when cancelled.

### Collection attachment

Pass `collection` (slug or ID) to attach a published artifact to an existing Framework Cloud collection:

```python
fw.publish("outputs/effect.png", to="cloud", collection="main-findings", share_unlisted=True)
```

Public collections require public artifacts, and attaching an unlisted artifact to an unlisted collection requires `share_unlisted=True`. If collection attachment fails after upload, `publish()` warns and returns the artifact URL so you can attach it from the project **Artifacts** tab.

## GitHub Pages publishing

`to="github"` publishes portable HTML bundles directly from your machine to the repository's GitHub Pages site without sending content through Framework Cloud:

```python
fw.publish("outputs/report.html", to="github")
fw.publish_notebook("notebooks/analysis.qmd", to="github", slug="main-results")
```

GitHub Pages sites are public even on private repositories (unless GitHub Enterprise private Pages is verified via `gh`). Interactive sessions print that notice and prompt `Publish it? [y/N]` before modifying files; non-interactive scripts proceed automatically while still enforcing [private-path checks](#private-paths). Enable **Publish with GitHub Pages** on the project page in Framework Cloud before first publish to provision Pages and commit the deployment workflow for `published/`.

Each `to="github"` call:

1. Resolves the GitHub remote (branch upstream, `origin`, or another GitHub remote).
2. Renders `.qmd`/`.ipynb` inputs and builds a portable bundle under `published/<slug>/v/<number>/` and `published/<slug>/`, updating `published/index.html` and `published/index.json`.
3. Rejects sites exceeding 1 GB (warning above 800 MB).
4. Commits only `published/<slug>/` and the site index (`Publish <slug>`), leaving unrelated staged changes untouched, and pushes to the remote.

## Private paths

Publishing never runs automatically, and every publishing call checks candidate paths before upload. A path counts as private when:

- Inside the project, a folder below the root has `private`, `confidential`, or `sensitive` in its name (case-insensitive, such as `inputs/private_raw` or `inputs/Confidential`), as the catalog and `git_security_audit()` read it,
- Outside the project, a directory segment equals `private` or ends with `_private` (case-insensitive, ignoring macOS's `/private/tmp` and `/private/var` system prefixes),
- A configured `directories` key contains `private` without `public` (such as `outputs_private_tables: results/held`), or
- The data catalog marks the file `private: true`.

Two additional checks trigger the same confirmation prompt:

- **Notebooks referencing private data:** `.qmd` and `.ipynb` code cells containing string literals for private paths (`"inputs/private/raw/ids.csv"`) or private catalog keys (`"inputs.private.raw.ids"`).
- **Sensitive projects:** any notebook or in-memory object (`DataFrame`, model, or figure) published from a project with `security.sensitive: true`.

Interactive sessions warn and prompt `[y/N]`; non-interactive sessions raise `FrameworkError` unless `include_private=True` is passed after human review:

```text
Warning: 1 file(s) to upload are in private folders:
  /home/me/study/outputs/private/tables/detail.csv
FrameworkError: Not uploading files from private folders without confirmation.
Review it, then pass include_private=True to upload it.
```

In sensitive projects, save reviewed outputs with `public=True` and publish from `outputs/public/`:

```python
fw.save_table(aggregated, "summary", public=True)
fw.publish_data("outputs/public/tables/summary.csv", "datasets/summary.csv")
```

## Named destinations

Define reusable destinations under `publish` in `settings.yml`:

```yaml
publish:
  default: lab
  destinations:
    lab:
      driver: folder
      path: /Volumes/research/published
      url: https://research.example.org/published
      visibility: public
    pages:
      driver: github
    cloud:
      driver: cloud
    results:
      driver: s3
      bucket: reports
```

```python
fw.publish(table, to="lab", slug="study-table", title="Study table")
fw.publish(model, to="pages", slug="adjusted-model")
```

Folder, GitHub, and named S3 destinations write self-contained portable bundles (`artifact.json` with byte sizes and SHA-256 checksums, offline `index.html`, original export, CSV for tables, and `representation.json`), retaining versions under `<slug>/v/<number>/` alongside a site index. A republish removes only the files the previous publish listed. A `<slug>/` folder Framework did not publish, or an `index.html` or `index.json` it did not write, stops the publish. Destination credentials must use `env("...")` references rather than literal secrets.

A published folder never includes `.git/`, `.env`, or `.env.*`, at any depth.

Static destinations reject `password`, `collection`, and `"unlisted"` visibility. Private S3 destinations require `visibility: private` (verified against bucket policy before upload), and linked projects record publication metadata (excluding artifact contents and local paths) on Framework Cloud after delivery.

### Site-root folder layout

Set `layout: site-root` on a `folder` destination to write only the latest artifact directly at the root directory (such as `docs/index.html` for GitHub Pages) without `<slug>/` subdirectories, version history, or a multi-artifact index:

```yaml
publish:
  destinations:
    pages:
      driver: folder
      path: docs
      url: https://me.github.io/my-talk
      visibility: public
      layout: site-root
```

```python
fw.publish_notebook("presentation.qmd", to="pages")
```

`site-root` tracks its managed files in `.framework-site.json` so subsequent publishes clean up prior assets while leaving manual files such as `CNAME` or `.nojekyll` untouched. Set `visibility: public` on committed site folders so `.gitignore` and `git_security_audit()` allow git tracking.
