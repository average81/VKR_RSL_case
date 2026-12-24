"""
Скрипт визуализации соотношения качества и скорости связок алгоритмов
извлечения и сопоставления ключевых точек.

Читает CSV-таблицу с метриками алгоритмов, агрегирует качество в единый
индекс, строит диаграмму «качество vs скорость» с кривой Парето и
выводит таблицу алгоритмов на фронтенте для разных порогов скорости.

Usage:
    python algorithm_performance.py doc/table4_duplicates.csv
    python algorithm_performance.py doc/table4_duplicates.csv --output perf.png
"""

import argparse
import os
import sys
from dataclasses import dataclass
from typing import List, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# Константы имён колонок (русские заголовки из CSV)
# ---------------------------------------------------------------------------
COL_ALGO = "Алгоритмы"
COL_TIME_COMP = "Среднее время сравнения 2 изображений на предмет дубликатов, с"
COL_TIME_PROC = "Среднее время обработки 1 изображения, с"
COL_MIN_DIST = "Минимальное расстояние между кластерами TP и FP"
COL_MEAN_DIST = "Расстояние между средними значениями кластеров TP и FP"
COL_RATIO = "Отношение max_th/min_th (границы кластеров дубликатов и уникальных изображений)"

# ---------------------------------------------------------------------------
# Утилиты парсинга чисел (запятая — десятичный разделитель, «-» = пропуск)
# ---------------------------------------------------------------------------


def _parse_val(raw: str) -> float:
    """Парсит строку в float; возвращает NaN для '-»."""
    s = raw.strip()
    if s == "-" or s == "":
        return np.nan
    return float(s.replace(",", "."))


# ---------------------------------------------------------------------------
# Агрегация качества
# ---------------------------------------------------------------------------


@dataclass
class AlgoMetrics:
    """Единая запись с агрегированными метриками алгоритма."""

    name: str
    time_proc: float
    time_comp: float
    min_dist: float
    mean_dist: float
    ratio: float
    quality: float  # агрегированный индекс качества


def compute_quality(row: pd.Series) -> float:
    """
    Агрегирует три метрики качества в один индекс:

        quality = mean_dist * ratio * (1 + min_dist)

    Где:
        - mean_dist — расстояние между средними кластеров TP и FP (чем больше,
          тем лучше разделимость);
        - ratio — отношение max_th / min_th (чем больше, тем шире зазор между
          кластерами дубликатов и уникальных);
        - min_dist — минимальное расстояние между кластерами (учитывается как
          множитель 1 + min_dist, чтобы отрицательные значения не инвертировали
          знак, но всё равно влияли на итоговый балл).

    Если хотя бы одна метрика равна NaN, возвращает NaN.
    """
    md = row[COL_MEAN_DIST]
    r = row[COL_RATIO]
    mn = row[COL_MIN_DIST]

    if np.isnan(md) or np.isnan(r) or np.isnan(mn):
        return np.nan

    return md * r * (1.0 + mn)


def compute_optimal_threshold(row: pd.Series) -> float:
    """
    Рассчитывает оптимальный порог разделения дубликатов и уникальных.

    Использует формулу: optimal_threshold = (max_th + min_th) / 2,
    где max_th и min_th восстанавливаются из ratio и min_dist:

        min_th = min_dist / (ratio - 1)
        max_th = ratio * min_th

    См.: visualize.py, draw_clusters_bar_chart — аналогичный расчёт
    оптимального порога как среднего между max_th и min_th.

    Возвращает NaN, если ratio <= 1 (кластеры перекрываются или вырождены).
    """
    r = row[COL_RATIO]
    mn = row[COL_MIN_DIST]

    if np.isnan(r) or np.isnan(mn):
        return np.nan
    if r <= 1.0:
        return np.nan

    min_th = mn / (r - 1.0)
    max_th = r * min_th
    return (max_th + min_th) / 2.0


def aggregate_metrics(df: pd.DataFrame) -> pd.DataFrame:
    """Добавляет столбцы quality и optimal_threshold и возвращает очищенный DataFrame."""
    df = df.copy()
    df["quality"] = df.apply(compute_quality, axis=1)
    df["optimal_threshold"] = df.apply(compute_optimal_threshold, axis=1)
    return df


# ---------------------------------------------------------------------------
# Кривая Парето (Pareto frontier)
# ---------------------------------------------------------------------------


def _pareto_frontier(
    df: pd.DataFrame,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """
    Возвращает два DataFrames: frontier и dominated.

    Frontier — точки, которые нельзя улучшить по одному критерию, не ухудшив
    другой (минимум времени, максимум quality).
    """
    sub = df.dropna(subset=["quality", COL_TIME_PROC]).copy()
    sub = sub.sort_values(COL_TIME_PROC).reset_index(drop=True)

    frontier_idx: List[int] = []
    max_q = -np.inf

    for idx, row in sub.iterrows():
        q = row["quality"]
        if np.isnan(q):
            continue
        # Точка на фронтенте, если её quality >= максимума quality всех точек
        # с меньшим или равным временем
        if q >= max_q:
            frontier_idx.append(idx)
            max_q = q

    frontier = sub.loc[frontier_idx].sort_values(COL_TIME_PROC)
    dominated = sub.drop(frontier_idx)
    return frontier, dominated


# ---------------------------------------------------------------------------
# Визуализация
# ---------------------------------------------------------------------------


def plot_performance(
    df: pd.DataFrame,
    frontier: pd.DataFrame,
    dominated: pd.DataFrame,
    output_path: str,
    dpi: int = 150,
):
    """Строит и сохраняет диаграмму «качество vs скорость»."""

    fig, ax = plt.subplots(figsize=(14, 9))

    # --- Основной scatter: все алгоритмы ---
    sc = ax.scatter(
        df[COL_TIME_PROC],
        df["quality"],
        c=df[COL_TIME_PROC],
        cmap="YlOrRd_r",
        s=80,
        alpha=0.75,
        edgecolors="gray",
        linewidth=0.5,
        zorder=5,
    )

    # --- Подписи точек ---
    for _, row in df.iterrows():
        if np.isnan(row["quality"]):
            continue
        ax.annotate(
            row[COL_ALGO],
            (row[COL_TIME_PROC], row["quality"]),
            fontsize=7,
            xytext=(5, 5),
            textcoords="offset points",
            zorder=10,
        )

    # --- Кривая Парето ---
    if not frontier.empty:
        ax.plot(
            frontier[COL_TIME_PROC],
            frontier["quality"],
            color="darkgreen",
            linewidth=2.5,
            linestyle="-",
            label="Кривая Парето (оптимальные)",
            zorder=6,
        )
        ax.scatter(
            frontier[COL_TIME_PROC],
            frontier["quality"],
            color="darkgreen",
            s=120,
            marker="o",
            edgecolors="white",
            linewidths=1,
            zorder=7,
        )

    # --- Доминируемые точки ---
    if not dominated.empty:
        ax.scatter(
            dominated[COL_TIME_PROC],
            dominated["quality"],
            color="coral",
            s=60,
            alpha=0.6,
            marker="x",
            linewidths=1.5,
            label="Неоптимальные",
            zorder=4,
        )

    # --- Цветовая шкала ---
    cbar = fig.colorbar(sc, ax=ax)
    cbar.set_label(
        f"Время обработки 1 изображения, с", rotation=270, labelpad=15
    )

    # --- Оси, сетка, заголовок ---
    ax.set_xlabel("Время обработки 1 изображен��я, с", fontsize=12)
    ax.set_ylabel("Агрегированный индекс качества", fontsize=12)
    ax.set_title(
        "Соотношение качества и скорости связок алгоритмов\n"
        "(размер и цвет точки — время обработки; зелёные — на кривой Парето)",
        fontsize=14,
    )
    ax.grid(True, alpha=0.3, linestyle="--")
    ax.legend(loc="lower right", fontsize=10)

    plt.tight_layout()
    fig.savefig(output_path, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    print(f"График сохранён: {output_path}")


# ---------------------------------------------------------------------------
# Таблица алгоритмов на кривой Парето
# ---------------------------------------------------------------------------


def _percentile_thresholds(values: np.ndarray, n: int = 5) -> np.ndarray:
    """Возвращает n равномерно распределённых квантилей от минимума до максимума."""
    vmin, vmax = np.nanmin(values), np.nanmax(values)
    return np.linspace(vmin, vmax, n)


def build_pareto_table(
    df: pd.DataFrame, n_buckets: int = 5
) -> pd.DataFrame:
    """
    Для заданного количества порогов скорости (квантилей) выбирает из
    кривой Парето алгоритм с максимальным качеством в каждом интервале.

    Возвращает DataFrame:
        time_bucket  — верхняя граница интервала времени
        algo         — лучший алгоритм в этом интервале
        quality      — его качество
        time_proc    — время обработки
    """
    frontier, _ = _pareto_frontier(df)
    if frontier.empty:
        print("Предупреждение: кривая Парето пуста.", file=sys.stderr)
        return pd.DataFrame()

    times = frontier[COL_TIME_PROC].values
    thresholds = _percentile_thresholds(times, n_buckets)

    rows: List[dict] = []
    for i, t_max in enumerate(thresholds):
        t_min = thresholds[i - 1] if i > 0 else 0.0
        subset = frontier[
            (frontier[COL_TIME_PROC] >= t_min)
            & (frontier[COL_TIME_PROC] <= t_max)
        ]
        if subset.empty:
            continue
        best = subset.loc[subset["quality"].idxmax()]
        th = best["optimal_threshold"]
        rows.append(
            {
                "Время (с)": round(t_max, 2),
                "Интервал (с)": f"[{round(t_min, 2)}; {round(t_max, 2)}]",
                "Алгоритм": best[COL_ALGO],
                "Качество": round(best["quality"], 4),
                "Время обработки (с)": round(best[COL_TIME_PROC], 2),
                "Оптимальный порог": round(th, 4) if not np.isnan(th) else "-",
            }
        )

    return pd.DataFrame(rows)


def print_pareto_table(table: pd.DataFrame):
    """Выводит таблицу в stdout в читаемом виде."""
    if table.empty:
        print("Нет данных для отображения.")
        return
    print("\n" + "=" * 90)
    print("АЛГОРИТМЫ НА КРИВОЙ ПАРЕТО ПО РАЗНЫМ ПОРОГАМ СКОРОСТИ")
    print("=" * 90)
    print(table.to_string(index=False))
    print("=" * 90 + "\n")


def print_all_thresholds(df: pd.DataFrame):
    """
    Выводит таблицу всех алгоритмов с оптимальными порогами,
    отсортированную по времени обработки.
    """
    sub = df.dropna(subset=["optimal_threshold"]).copy()
    sub = sub.sort_values(COL_TIME_PROC)

    print("\n" + "=" * 100)
    print("ОПТИМАЛЬНЫЕ ПОРОГИ РАЗДЕЛЕНИЯ ДУБЛИКАТОВ И УНИКАЛЬНЫХ (все алгоритмы)")
    print("=" * 100)
    print(sub.to_string(
        index=False,
        columns=[COL_ALGO, COL_TIME_PROC, "optimal_threshold", "quality"],
        formatters={
            COL_TIME_PROC: lambda x: f"{x:.2f}",
            "optimal_threshold": lambda x: f"{x:.4f}",
            "quality": lambda x: f"{x:.4f}",
        },
    ))
    print("=" * 100 + "\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Визуализация соотношения качества и скорости алгоритмов "
            "извлечения и сопоставления ключевых точек."
        ),
    )
    parser.add_argument(
        "csv_path",
        help="Путь к CSV-файлу с метриками алгоритмов",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Путь для сохранения графика (по умолчанию: algorithm_performance.png)",
    )
    parser.add_argument(
        "--n-buckets",
        type=int,
        default=5,
        help="Количество интервалов скорости для таблицы (по умолчанию: 5)",
    )
    args = parser.parse_args()

    # --- Чтение CSV ---
    csv_path = args.csv_path
    if not os.path.isfile(csv_path):
        print(f"Ошибка: файл не найден — {csv_path}", file=sys.stderr)
        sys.exit(1)

    # CSV с русскими заголовками, разделитель — точка с запятой,
    # десятичный разделитель — запятая
    df = pd.read_csv(csv_path, sep=";", encoding="utf-8")

    # --- Парсинг числовых колонок ---
    numeric_cols = [
        COL_TIME_COMP,
        COL_TIME_PROC,
        COL_MIN_DIST,
        COL_MEAN_DIST,
        COL_RATIO,
    ]
    for col in numeric_cols:
        if col not in df.columns:
            print(
                f"Ошибка: колонка '{col}' не найдена в CSV.",
                file=sys.stderr,
            )
            sys.exit(1)
        df[col] = df[col].apply(_parse_val)

    # --- Агрегация качества ---
    df = aggregate_metrics(df)

    # --- Кривая Парето ---
    frontier, dominated = _pareto_frontier(df)

    # --- Визуализация ---
    csv_dir = os.path.dirname(os.path.abspath(csv_path))

    if args.output is None:
        base = os.path.splitext(os.path.basename(csv_path))[0]
        output_img = os.path.join(csv_dir, f"{base}_performance.png")
    else:
        output_img = args.output
        csv_dir = os.path.dirname(os.path.abspath(output_img))

    plot_performance(df, frontier, dominated, output_img)

    # --- Таблица алгоритмов на кривой Парето ---
    table = build_pareto_table(df, n_buckets=args.n_buckets)
    print_pareto_table(table)

    # Сохранение таблицы Парето в CSV (рядом с графиком)
    table_csv = os.path.join(csv_dir, os.path.splitext(os.path.basename(output_img))[0] + "_pareto_table.csv")
    if not table.empty:
        table.to_csv(table_csv, sep=";", index=False, encoding="utf-8")
        print(f"Таблица сохранена: {table_csv}")

    # --- Таблица всех алгоритмов с порогами ---
    print_all_thresholds(df)

    # Сохранение таблицы порогов в CSV
    thresholds_csv = os.path.join(csv_dir, os.path.splitext(os.path.basename(output_img))[0] + "_thresholds.csv")
    sub = df.dropna(subset=["optimal_threshold"])[[COL_ALGO, COL_TIME_PROC, "optimal_threshold", "quality"]].copy()
    sub = sub.sort_values(COL_TIME_PROC)
    sub.to_csv(thresholds_csv, sep=";", index=False, encoding="utf-8")
    print(f"Таблица порогов сохранена: {thresholds_csv}")


if __name__ == "__main__":
    main()
