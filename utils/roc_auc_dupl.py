from visualize import draw_roc_curve, draw_clusters_bar_chart
import utils
import argparse
import pandas as pd
import numpy as np


def compute_quality_index(df: pd.DataFrame) -> dict:
    """
    Рассчитывает агрегированный индекс качества на основе данных ROC-анализа.

    Формула: quality = mean_dist × ratio × (1 + min_dist)

    Где:
        - mean_dist = tpmean - fpmean (расстояние между средними кластеров TP и FP);
        - ratio = max_th / min_th (отношение границ кластеров);
        - min_dist = max_th - min_th (минимальное расстояние между кластерами).

    Возвращает словарь с метриками.
    """
    tpmean = df[df['true_dupl'] == 1]['score'].mean()
    fpmean = df[df['true_dupl'] == 0]['score'].mean()

    max_th = df[df['true_dupl'] == 1]['score'].min()
    min_th = df[df['true_dupl'] == 0]['score'].max()

    mean_dist = tpmean - fpmean
    ratio = max_th / min_th if min_th != 0 else np.nan
    min_dist = max_th - min_th

    quality = mean_dist * ratio * (1.0 + min_dist)

    return {
        'mean_dist': mean_dist,
        'ratio': ratio,
        'min_dist': min_dist,
        'quality': quality,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--table_path', type=str, default='./output/metrics.csv', help='table path')
    df = pd.read_csv(parser.parse_args().table_path)
    # Создаем колонку true_dupl
    df['true_dupl'] = df['image'].apply(lambda x: x.split('-')[1].split('.')[0] != '1')
    df['true_dupl'] = df['true_dupl'].astype(int)
    fpr, tpr, thresholds = utils.get_roc_auc_curve_data(df)
    draw_roc_curve(fpr, tpr, thresholds)

    max_th = df[df['true_dupl'] == 1]['score'].min()
    min_th = df[df['true_dupl'] == 0]['score'].max()
    tpmean = df[df['true_dupl'] == 1]['score'].mean()
    fpmean = df[df['true_dupl'] == 0]['score'].mean()
    optimal_threshold = (max_th + min_th) / 2

    print(f'max_th: {max_th}, min_th: {min_th}')
    print(f"Threshold difference: {max_th - min_th}")
    print(f'tpmean: {tpmean}, fpmean: {fpmean}')
    print(f'tpmean - fpmean: {tpmean - fpmean}')
    print(f'max_th / min_th: {max_th / min_th}')
    print(f'Optimal threshold: {optimal_threshold}')

    # Агрегированный индекс качества
    quality = compute_quality_index(df)
    print("\n--- Агрегированный индекс качества ---")
    print(f"mean_dist (расстояние между средними): {quality['mean_dist']:.4f}")
    print(f"ratio (max_th / min_th):                {quality['ratio']:.4f}")
    print(f"min_dist (минимальное расстояние):      {quality['min_dist']:.4f}")
    print(f"Агрегированный индекс качества:          {quality['quality']:.4f}")

    draw_clusters_bar_chart(df, optimal_threshold)
