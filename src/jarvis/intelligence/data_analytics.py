from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import tempfile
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


def _try_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if val == val else None
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "na", "n/a", "-"):
        return None
    s_clean = s.replace(",", "") if s.count(",") <= 1 and "." in s else s
    try:
        f = float(s_clean)
        return f if f == f else None
    except ValueError:
        return None


def _stream_rows(path: Path, *, max_rows: int = 250000, sqlite_table: str = "") -> tuple[list[str], list[dict[str, Any]], int]:
    ext = path.suffix.lower()
    rows: list[dict[str, Any]] = []
    cols: list[str] = []
    total_seen = 0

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
            reader = csv.DictReader(fh, delimiter=delim)
            cols = list(reader.fieldnames or [])
            for item in reader:
                total_seen += 1
                if len(rows) < max_rows:
                    rows.append(dict(item))
    elif ext in (".jsonl", ".ndjson"):
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                total_seen += 1
                if len(rows) < max_rows:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(obj)
                        for k in obj:
                            if k not in cols:
                                cols.append(str(k))
    elif ext == ".json":
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(loaded, dict):
            for k in ("rows", "data", "records", "items"):
                if isinstance(loaded.get(k), list):
                    loaded = loaded[k]
                    break
        if isinstance(loaded, list):
            for obj in loaded:
                if isinstance(obj, dict):
                    total_seen += 1
                    if len(rows) < max_rows:
                        rows.append(obj)
                        for k in obj:
                            if k not in cols:
                                cols.append(str(k))
    elif ext in (".db", ".sqlite", ".sqlite3"):
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        try:
            tables = [
                str(r["name"])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
            ]
            if not tables:
                raise ValueError("La base SQLite no contiene tablas de usuario.")
            tbl = sqlite_table.strip() or tables[0]
            if tbl not in tables or not re.fullmatch(r"[A-Za-z0-9_]+", tbl):
                raise ValueError(f"Tabla SQLite inválida o no encontrada: {tbl}")
            cur = conn.execute(f'SELECT * FROM "{tbl}" LIMIT ?', (max_rows,))
            cols = [d[0] for d in cur.description or []]
            for r in cur:
                total_seen += 1
                rows.append(dict(r))
        finally:
            conn.close()
    else:
        raise ValueError(f"Formato no soportado para análisis tabular: '{ext}' (usa csv, tsv, json, jsonl o db/sqlite).")

    return cols, rows, total_seen


def analyze_dataset_core(
    path: Path,
    *,
    target_column: str = "",
    sqlite_table: str = "",
    max_rows: int = 250000,
) -> dict[str, Any]:
    """Vectorized large-scale dataset profiling, anomaly detection, correlation, trend & Ridge drivers."""
    import numpy as np

    cols, rows, total_seen = _stream_rows(path, max_rows=max(10, min(500000, int(max_rows))), sqlite_table=sqlite_table)
    n_rows = len(rows)
    if n_rows == 0 or not cols:
        return {"ok": False, "error": "El conjunto de datos está vacío o sin columnas válidas."}

    numeric_cols: dict[str, Any] = {}
    categorical_stats: dict[str, Any] = {}
    numeric_stats: dict[str, Any] = {}
    outliers: dict[str, Any] = {}

    for col in cols:
        vals_raw = [r.get(col) for r in rows]
        parsed = [_try_float(v) for v in vals_raw]
        valid_nums = [x for x in parsed if x is not None]
        missing = sum(1 for v in vals_raw if v is None or str(v).strip() == "")
        non_empty = max(1, n_rows - missing)

        if len(valid_nums) / non_empty >= 0.75 and len(valid_nums) >= 3:
            arr_full = np.array([x if x is not None else np.nan for x in parsed], dtype=np.float64)
            valid = arr_full[~np.isnan(arr_full)]
            med = float(np.median(valid))
            arr_filled = np.where(np.isnan(arr_full), med, arr_full)
            numeric_cols[col] = arr_filled

            mean_v = float(np.mean(valid))
            std_v = float(np.std(valid, ddof=1)) if valid.size > 1 else 0.0
            p05, q25, q75, p95 = [float(x) for x in np.percentile(valid, [5, 25, 75, 95])]
            iqr = q75 - q25
            skew = float(np.mean(((valid - mean_v) / max(std_v, 1e-9)) ** 3)) if std_v > 1e-9 else 0.0
            kurt = float(np.mean(((valid - mean_v) / max(std_v, 1e-9)) ** 4)) - 3.0 if std_v > 1e-9 else 0.0

            # Structural half-split change & linear trend slope
            half = max(1, valid.size // 2)
            m1, m2 = float(np.mean(valid[:half])), float(np.mean(valid[half:]))
            shift_pct = round(((m2 - m1) / max(abs(m1), 1e-9)) * 100.0, 2)
            idx = np.arange(valid.size, dtype=np.float64)
            slope = float(np.polyfit(idx, valid, 1)[0]) if valid.size >= 4 else 0.0

            numeric_stats[col] = {
                "count": int(valid.size),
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
            freq: dict[str, int] = {}
            for v in vals_raw:
                s = redact_secrets(str(v).strip())
                if s:
                    freq[s] = freq.get(s, 0) + 1
            top = sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:5]
            categorical_stats[col] = {
                "unique_count": len(freq),
                "missing_pct": round((missing / n_rows) * 100.0, 2),
                "top_values": [{"value": k[:60], "count": cnt} for k, cnt in top],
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

    # Multivariate Standardized Ridge Driver Model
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
            x_std = np.where(np.std(x_mat, axis=0) > 1e-9, np.std(x_mat, axis=0), 1.0)
            x_z = (x_mat - x_mean) / x_std
            y_mean = float(np.mean(y_arr))
            y_std = max(float(np.std(y_arr)), 1e-9)
            y_z = (y_arr - y_mean) / y_std

            reg_mat = x_z.T @ x_z + np.eye(len(feat_names)) * 1e-2
            beta = np.linalg.solve(reg_mat, x_z.T @ y_z)
            pred_z = x_z @ beta
            pred_y = pred_z * y_std + y_mean
            ss_res = float(np.sum((y_arr - pred_y) ** 2))
            ss_tot = max(float(np.sum((y_arr - y_mean) ** 2)), 1e-9)
            r2 = round(max(-1.0, min(1.0, 1.0 - (ss_res / ss_tot))), 4)
            rmse = round(float(np.sqrt(ss_res / max(1, n_rows))), 4)
            weights = sorted(
                [{"feature": nm, "standardized_weight": round(float(w), 4)} for nm, w in zip(feat_names, beta)],
                key=lambda d: abs(d["standardized_weight"]),
                reverse=True,
            )
            regression = {
                "target": tgt,
                "r2_score": r2,
                "rmse": rmse,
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
            max_rows=int(args.get("max_rows") or 250000),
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
