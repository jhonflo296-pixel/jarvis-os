from __future__ import annotations

import csv
import json
import math
import os
import re
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".da_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


_MISSING_STRINGS = frozenset({"", "nan", "none", "null", "na", "n/a", "-"})


def _try_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip()
    if not s or s.lower() in _MISSING_STRINGS:
        return None
    s_clean = s.replace(",", "") if s.count(",") <= 1 and "." in s else s
    try:
        f = float(s_clean)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _dedupe_columns(raw_cols: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    out: list[str] = []
    for i, c in enumerate(raw_cols):
        base = str(c).strip() if c is not None and str(c).strip() else f"col_{i}"
        n = counts.get(base, 0) + 1
        counts[base] = n
        out.append(base if n == 1 else f"{base}_{n}")
    return out


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _stream_columns(
    path: Path,
    *,
    max_rows: int = 250000,
    sqlite_table: str = "",
) -> tuple[list[str], dict[str, list[Any]], int, int]:
    """Columnar streaming ingestion avoiding O(R*C) per-row dict overhead and O(R*C^2) column scans."""
    ext = path.suffix.lower()
    cols: list[str] = []
    col_data: dict[str, list[Any]] = {}
    total_seen = 0
    n_rows = 0

    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            sample = fh.read(4096)
            fh.seek(0)
            if ext == ".csv":
                try:
                    delim = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
                except Exception:
                    delim = ","
            reader = csv.reader(fh, delimiter=delim)
            header = next(reader, None)
            if not header:
                return [], {}, 0, 0
            cols = _dedupe_columns([str(c) if c is not None else "" for c in header])
            buckets: list[list[Any]] = [[] for _ in cols]
            n_cols = len(cols)
            for row in reader:
                total_seen += 1
                if n_rows < max_rows:
                    rlen = len(row)
                    for ci in range(n_cols):
                        buckets[ci].append(row[ci] if ci < rlen else None)
                    n_rows += 1
            col_data = dict(zip(cols, buckets))
    elif ext in (".jsonl", ".ndjson"):
        seen_cols: set[str] = set()
        raw_objs: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                total_seen += 1
                if len(raw_objs) < max_rows:
                    try:
                        obj = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        raw_objs.append(obj)
                        for k in obj:
                            ks = str(k)
                            if ks not in seen_cols:
                                seen_cols.add(ks)
                                cols.append(ks)
        n_rows = len(raw_objs)
        col_data = {c: [obj.get(c) for obj in raw_objs] for c in cols}
    elif ext == ".json":
        try:
            loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON malformado en '{path.name}': {exc.msg}") from exc
        if isinstance(loaded, dict):
            for k in ("rows", "data", "records", "items"):
                if isinstance(loaded.get(k), list):
                    loaded = loaded[k]
                    break
        seen_cols = set()
        raw_objs = []
        if isinstance(loaded, list):
            for obj in loaded:
                if isinstance(obj, dict):
                    total_seen += 1
                    if len(raw_objs) < max_rows:
                        raw_objs.append(obj)
                        for k in obj:
                            ks = str(k)
                            if ks not in seen_cols:
                                seen_cols.add(ks)
                                cols.append(ks)
        n_rows = len(raw_objs)
        col_data = {c: [obj.get(c) for obj in raw_objs] for c in cols}
    elif ext in (".db", ".sqlite", ".sqlite3"):
        conn = sqlite3.connect(str(path))
        try:
            tables = [
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
            ]
            if not tables:
                raise ValueError("La base SQLite no contiene tablas de usuario.")
            tbl = sqlite_table.strip() or tables[0]
            if tbl not in tables or not re.fullmatch(r"[A-Za-z0-9_]+", tbl):
                raise ValueError(f"Tabla SQLite inválida o no encontrada: {tbl}")
            cur = conn.execute(f'SELECT * FROM "{tbl}" LIMIT ?', (max_rows,))
            cols = [d[0] for d in cur.description or []]
            buckets = [[] for _ in cols]
            n_cols = len(cols)
            for r in cur:
                total_seen += 1
                for ci in range(n_cols):
                    buckets[ci].append(r[ci])
                n_rows += 1
            col_data = dict(zip(cols, buckets))
        finally:
            conn.close()
    else:
        raise ValueError(f"Formato no soportado para análisis tabular: '{ext}' (usa csv, tsv, json, jsonl o db/sqlite).")

    return cols, col_data, n_rows, total_seen


def analyze_dataset_core(
    path: Path,
    *,
    target_column: str = "",
    sqlite_table: str = "",
    max_rows: int = 250000,
) -> dict[str, Any]:
    """Vectorized large-scale dataset profiling, anomaly detection, correlation, trend & GCV-Ridge drivers."""
    import numpy as np

    try:
        cols, col_data, n_rows, total_seen = _stream_columns(
            path,
            max_rows=max(10, min(500000, _safe_int(max_rows, 250000))),
            sqlite_table=sqlite_table,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if n_rows == 0 or not cols:
        return {"ok": False, "error": "El conjunto de datos está vacío o sin columnas válidas."}

    numeric_cols: dict[str, Any] = {}
    categorical_stats: dict[str, Any] = {}
    numeric_stats: dict[str, Any] = {}
    outliers: dict[str, Any] = {}

    for col in cols:
        vals_raw = col_data[col]
        # Fast probe on first 64 non-empty values to skip float parsing on pure categorical columns
        probe_checked = 0
        probe_num = 0
        for v in vals_raw:
            if v is None:
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                probe_checked += 1
                probe_num += 1
            else:
                sv = str(v).strip()
                if not sv:
                    continue
                probe_checked += 1
                if _try_float(sv) is not None:
                    probe_num += 1
            if probe_checked >= 64:
                break

        likely_numeric = probe_checked > 0 and (probe_num / probe_checked) >= 0.50
        parsed_arr: Any = None
        valid_count = 0
        missing = 0

        if likely_numeric:
            try:
                arr_fast = np.asarray(vals_raw, dtype=np.float64)
                bad_fast = ~np.isfinite(arr_fast)
                if np.any(bad_fast):
                    arr_fast = np.where(bad_fast, np.nan, arr_fast)
                missing = int(np.count_nonzero(bad_fast))
                valid_count = int(n_rows - missing)
                parsed_arr = arr_fast
            except (ValueError, TypeError):
                arr_full = np.full(n_rows, np.nan, dtype=np.float64)
                for idx_r, v in enumerate(vals_raw):
                    if v is None:
                        missing += 1
                        continue
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        fv = float(v)
                        if math.isfinite(fv):
                            arr_full[idx_r] = fv
                            valid_count += 1
                        else:
                            missing += 1
                        continue
                    sv = str(v).strip()
                    if not sv:
                        missing += 1
                        continue
                    fval = _try_float(sv)
                    if fval is not None:
                        arr_full[idx_r] = fval
                        valid_count += 1
                    else:
                        missing += 1
                parsed_arr = arr_full
        else:
            missing = sum(1 for v in vals_raw if v is None or (not isinstance(v, (int, float)) and not str(v).strip()))

        non_empty = max(1, n_rows - missing)
        if likely_numeric and valid_count / non_empty >= 0.75 and valid_count >= 3:
            nan_mask = np.isnan(parsed_arr)
            valid = parsed_arr[~nan_mask]
            p05, q25, med, q75, p95 = [float(x) for x in np.percentile(valid, [5, 25, 50, 75, 95])]
            arr_filled = np.where(nan_mask, med, parsed_arr)
            numeric_cols[col] = arr_filled

            mean_v = float(np.mean(valid))
            std_v = float(np.std(valid, ddof=1)) if valid.size > 1 else 0.0
            iqr = q75 - q25
            if std_v > 1e-9:
                z_valid = (valid - mean_v) / std_v
                z2 = z_valid * z_valid
                skew = float(np.mean(z2 * z_valid))
                kurt = float(np.mean(z2 * z2)) - 3.0
            else:
                skew = 0.0
                kurt = 0.0

            # Structural half-split change & exact closed-form O(N) linear trend slope (no SVD polyfit)
            half = max(1, valid.size // 2)
            m1, m2 = float(np.mean(valid[:half])), float(np.mean(valid[half:]))
            shift_pct = round(((m2 - m1) / max(abs(m1), 1e-9)) * 100.0, 2)
            nv = valid.size
            if nv >= 4:
                x_centered = np.arange(nv, dtype=np.float64) - (nv - 1) * 0.5
                slope = float(np.dot(x_centered, valid - mean_v) / (nv * (nv * nv - 1) / 12.0))
            else:
                slope = 0.0

            numeric_stats[col] = {
                "count": int(nv),
                "missing_pct": round((missing / n_rows) * 100.0, 2),
                "mean": round(mean_v, 4),
                "std": round(std_v, 4),
                "min": round(float(np.min(valid)), 4),
                "p05": round(p05, 4),
                "median": round(med, 4),
                "p95": round(p95, 4),
                "max": round(float(np.max(valid)), 4),
                "iqr": round(iqr, 4),
                "skewness": round(skew, 3),
                "excess_kurtosis": round(kurt, 3),
                "trend_slope": round(slope, 5),
                "structural_shift_pct": shift_pct,
            }

            # Robust MAD Z-score + IQR outlier scan
            mad = float(np.median(np.abs(valid - med)))
            robust_scale = max(1.4826 * mad, std_v * 0.25, 1e-9)
            z_mad = np.abs(arr_filled - med) / robust_scale
            iqr_mask = (arr_filled < (q25 - 1.5 * max(iqr, 1e-9))) | (arr_filled > (q75 + 1.5 * max(iqr, 1e-9)))
            anom_idx = np.where((z_mad > 3.5) | iqr_mask)[0]
            if anom_idx.size > 0:
                outliers[col] = {
                    "count": int(anom_idx.size),
                    "pct": round((int(anom_idx.size) / n_rows) * 100.0, 2),
                    "sample_row_indices": [int(i) for i in anom_idx[:8]],
                }
        else:
            # Count raw strings first, redact secrets ONLY on unique top values (O(U) instead of O(N))
            raw_counts = Counter(
                sv for v in vals_raw if v is not None and (sv := str(v).strip())
            )
            top_raw = raw_counts.most_common(5)
            categorical_stats[col] = {
                "unique_count": len(raw_counts),
                "missing_pct": round((missing / n_rows) * 100.0, 2),
                "top_values": [{"value": redact_secrets(k)[:60], "count": cnt} for k, cnt in top_raw],
            }

    # Pearson Correlation Matrix across top 20 numeric columns
    num_names = list(numeric_cols.keys())[:20]
    top_correlations: list[dict[str, Any]] = []
    if len(num_names) >= 2:
        mat = np.column_stack([numeric_cols[name] for name in num_names])
        with np.errstate(divide="ignore", invalid="ignore"):
            corr = np.corrcoef(mat, rowvar=False)
        pairs: list[tuple[float, str, str, float]] = []
        for i in range(len(num_names)):
            for j in range(i + 1, len(num_names)):
                r_val = float(corr[i, j])
                if r_val == r_val:
                    pairs.append((abs(r_val), num_names[i], num_names[j], round(r_val, 3)))
        pairs.sort(key=lambda x: x[0], reverse=True)
        top_correlations = [{"col_a": a, "col_b": b, "pearson_r": r} for _, a, b, r in pairs[:10]]

    # Multivariate Standardized Ridge Driver Model with exact LOO-GCV alpha selection
    regression: dict[str, Any] = {}
    tgt = target_column.strip()
    if not tgt and len(num_names) >= 2:
        tgt = num_names[-1]
    if tgt and tgt in numeric_cols and len(num_names) >= 2:
        feat_names = [nm for nm in num_names if nm != tgt]
        if feat_names:
            y_arr = numeric_cols[tgt]
            x_mat = np.column_stack([numeric_cols[nm] for nm in feat_names])
            x_mean = np.mean(x_mat, axis=0)
            raw_std = np.std(x_mat, axis=0)
            x_std = np.where(raw_std > 1e-9, raw_std, 1.0)
            x_z = (x_mat - x_mean) / x_std
            y_mean = float(np.mean(y_arr))
            y_std = max(float(np.std(y_arr)), 1e-9)
            y_z = (y_arr - y_mean) / y_std

            xtx = x_z.T @ x_z
            xty = x_z.T @ y_z
            eigvals, eigvecs = np.linalg.eigh(xtx)
            eigvals = np.maximum(eigvals, 0.0)
            ut_xty = eigvecs.T @ xty
            y_norm_sq = float(np.dot(y_z, y_z))

            best_alpha = 1e-2
            best_gcv = float("inf")
            best_beta = np.zeros(len(feat_names), dtype=np.float64)
            n_f = float(max(2, n_rows))
            for alpha in (1e-3, 1e-2, 1e-1, 1.0, 10.0):
                denom = eigvals + alpha
                w_eig = ut_xty / denom
                beta_cand = eigvecs @ w_eig
                # RSS_z = ||y_z||^2 - 2 beta^T xty + beta^T xtx beta
                rss_z = max(
                    0.0,
                    y_norm_sq - 2.0 * float(np.dot(beta_cand, xty)) + float(np.dot(w_eig * w_eig, eigvals)),
                )
                df = float(np.sum(eigvals / denom))
                gcv_den = max(1e-6, (1.0 - df / n_f) ** 2)
                gcv = (rss_z / n_f) / gcv_den
                if gcv < best_gcv:
                    best_gcv = gcv
                    best_alpha = alpha
                    best_beta = beta_cand

            pred_z = x_z @ best_beta
            pred_y = pred_z * y_std + y_mean
            ss_res = float(np.sum((y_arr - pred_y) ** 2))
            raw_ss_tot = float(np.sum((y_arr - y_mean) ** 2))
            constant_target = raw_ss_tot <= 1e-12
            r2 = 0.0 if constant_target else round(max(-1.0, min(1.0, 1.0 - (ss_res / raw_ss_tot))), 4)
            rmse = round(float(np.sqrt(ss_res / max(1, n_rows))), 4)
            weights = sorted(
                [{"feature": nm, "standardized_weight": round(float(w), 4)} for nm, w in zip(feat_names, best_beta)],
                key=lambda d: abs(d["standardized_weight"]),
                reverse=True,
            )
            regression = {
                "target": tgt,
                "r2_score": r2,
                "rmse": rmse,
                "ridge_alpha": best_alpha,
                "constant_target": constant_target,
                "top_drivers": weights[:8],
            }

    return {
        "ok": True,
        "file_path": str(path),
        "rows_analyzed": n_rows,
        "rows_total_seen": total_seen,
        "columns_count": len(cols),
        "numeric_columns": list(numeric_cols.keys()),
        "categorical_columns": list(categorical_stats.keys()),
        "numeric_stats": numeric_stats,
        "categorical_stats": categorical_stats,
        "outliers": outliers,
        "top_correlations": top_correlations,
        "regression_model": regression,
    }


def register_data_analytics_tool(registry: InMemoryToolRegistry, *, sandbox: PathSandbox) -> None:
    def analyze_dataset_handler(args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("file_path") or "").strip()
        if not raw_path:
            return {"ok": False, "error": "Se requiere 'file_path' dentro del workspace autorizado."}
        safe_path = sandbox.validate(raw_path)
        if not safe_path.exists():
            return {"ok": False, "error": f"No existe el archivo: {safe_path}"}

        export_raw = str(args.get("export_report_path") or "").strip()
        safe_export = sandbox.validate(export_raw) if export_raw else None

        res = analyze_dataset_core(
            safe_path,
            target_column=str(args.get("target_column") or ""),
            sqlite_table=str(args.get("sqlite_table") or ""),
            max_rows=_safe_int(args.get("max_rows"), 250000),
        )
        if res.get("ok") and safe_export is not None:
            md_lines = [
                f"# Informe Analítico de Datos: {safe_path.name}",
                f"- Filas analizadas: **{res['rows_analyzed']}** | Columnas: **{res['columns_count']}**",
                f"- Columnas numéricas: {', '.join(res['numeric_columns'])}",
                "\n## Top Correlaciones (Pearson)",
            ]
            for c in res.get("top_correlations", []):
                md_lines.append(f"- `{c['col_a']}` vs `{c['col_b']}`: r = **{c['pearson_r']}**")
            if res.get("regression_model"):
                rm = res["regression_model"]
                md_lines.append(f"\n## Modelo Predictivo sobre `{rm['target']}` (R² = {rm['r2_score']}, RMSE = {rm['rmse']})")
                for w in rm.get("top_drivers", []):
                    md_lines.append(f"- `{w['feature']}`: peso estandarizado **{w['standardized_weight']}**")
            if res.get("outliers"):
                md_lines.append("\n## Anomalías Detectadas (MAD / IQR)")
                for k, v in res["outliers"].items():
                    md_lines.append(f"- `{k}`: {v['count']} valores atípicos ({v['pct']}%)")
            _atomic_write_text(safe_export, "\n".join(md_lines) + "\n")
            res["report_exported_path"] = str(safe_export)
        return res

    def verify_dataset(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and int(out.get("rows_analyzed", 0)) > 0
        return VerificationResult(
            verified=ok,
            strategy="dataset_statistical_profile_verified",
            evidence={
                "rows_analyzed": (out or {}).get("rows_analyzed", 0),
                "columns_count": (out or {}).get("columns_count", 0),
                "has_regression": bool((out or {}).get("regression_model")),
            },
        )

    registry.register(
        ToolSpec(
            name="analyze_complex_dataset",
            description=(
                "Analiza grandes volúmenes de datos complejos (CSV, TSV, JSON/JSONL, SQLite) con NumPy vectorizado: "
                "estadísticas robustas, asimetría/curtosis, anomalías MAD+IQR, matriz de correlaciones, tendencia estructural "
                "y regresión Ridge multivariable."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="dataset_statistical_profile_verified",
            parameters_schema={
                "file_path": "string",
                "target_column": "string",
                "sqlite_table": "string",
                "max_rows": "integer",
                "export_report_path": "string",
            },
        ),
        analyze_dataset_handler,
        verify_dataset,
    )
