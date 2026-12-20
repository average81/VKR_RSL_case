import cv2
import numpy as np
import torch
import kornia
from kornia.feature.adalam import AdalamFilter
from kornia_moons import feature as KM
import warnings

# Подавляем предупреждение Adalam о копировании тензоров
warnings.filterwarnings("ignore", message="To copy construct from a tensor")


def calculate_keypoints_area_ratio_cv(kps, img_shape):
    """
    Рассчитывает отношение площади bounding rectangle ключевых точек
    к площади всего изображения (в формате KP_CV).
    """
    if not kps or len(kps) == 0:
        return 0.0

    h, w = img_shape[:2]

    min_x = float('inf')
    min_y = float('inf')
    max_x = float('-inf')
    max_y = float('-inf')
    max_size = 0

    for kp in kps:
        x, y = kp.pt
        size = kp.size

        min_x = min(min_x, x - size / 2)
        min_y = min(min_y, y - size / 2)
        max_x = max(max_x, x + size / 2)
        max_y = max(max_y, y + size / 2)
        max_size = max(max_size, size)

    min_x = max(0, min_x)
    min_y = max(0, min_y)
    max_x = min(w, max_x)
    max_y = min(h, max_y)

    bbox_area = (max_x - min_x) * (max_y - min_y)
    img_area = h * w

    return bbox_area / img_area if img_area > 0 else 0.0


def calculate_keypoints_area_ratio_laf(lafs, responses=None, img_shape=None):
    """
    Рассчитывает отношение площади bounding rectangle ключевых точек
    к площади всего изображения (в формате LAF).
    """
    if lafs is None or lafs.numel() == 0:
        return 0.0

    if lafs.dim() == 4:
        lafs = lafs[0]

    centers = lafs[:, :, 2]

    if centers.numel() == 0:
        return 0.0

    min_x = centers[:, 0].min().item()
    min_y = centers[:, 1].min().item()
    max_x = centers[:, 0].max().item()
    max_y = centers[:, 1].max().item()

    if img_shape is None:
        h = max_y - min_y
        w = max_x - min_x
    else:
        h, w = img_shape[:2]

    bbox_area = (max_x - min_x) * (max_y - min_y)
    img_area = h * w

    return bbox_area / img_area if img_area > 0 else 0.0


def calculate_keypoints_area_ratio(kps, img_shape, kp_type="KP_CV"):
    """
    Универсальная функция для расчета отношения площади bounding rectangle
    ключевых точек к площади всего изображения.
    """
    if kp_type == "KP_CV":
        return calculate_keypoints_area_ratio_cv(kps, img_shape)
    elif kp_type == "LAF":
        lafs, responses = kps
        return calculate_keypoints_area_ratio_laf(lafs, responses, img_shape)
    else:
        raise ValueError(f"Unknown kp_type: {kp_type}")


def calculate_spatial_match_weight(kp_matched, total_kp_count, img_shape, grid_size=10, kp_type="KP_CV"):
    """
    Вычисляет коэффициент поправки сходства на основе пространственного распределения
    совпавших ключевых точек с использованием сетки и коэффициента вариации.

    weight = 1.0 / (1.0 + CV), где CV = std(counts) / mean(counts)
    """
    if total_kp_count == 0 or len(kp_matched) == 0:
        return 1.0

    h, w = img_shape[:2]
    if h == 0 or w == 0:
        return 1.0

    if kp_type == "LAF":
        if kp_matched.dim() == 3:
            centers = kp_matched[0]
        else:
            centers = kp_matched
        xs = centers[:, 0].cpu().numpy()
        ys = centers[:, 1].cpu().numpy()
    else:
        xs = np.array([kp.pt[0] for kp in kp_matched])
        ys = np.array([kp.pt[1] for kp in kp_matched])

    if len(xs) == 0:
        return 1.0

    grid_x = np.minimum((xs / w) * grid_size, grid_size - 1).astype(int)
    grid_y = np.minimum((ys / h) * grid_size, grid_size - 1).astype(int)

    grid_counts = np.zeros(grid_size * grid_size, dtype=np.float64)
    for gx, gy in zip(grid_x, grid_y):
        grid_counts[gy * grid_size + gx] += 1.0

    mean_count = np.mean(grid_counts)
    std_count = np.std(grid_counts)

    if mean_count == 0:
        return 1.0

    cv = std_count / mean_count
    return 1.0 / (1.0 + cv)


# ============================================================================
# Базовый класс матчера
# ============================================================================

class BaseMatcher:
    """
    Базовый класс для всех матчеров.
    
    Определяет общий интерфейс match() и реализует:
    - Инициализацию device
    - Расчёт area_ratio и spatial_weight
    - Построение гомографии через RANSAC
    """
    
    def __init__(self, feature_extractor="SIFT", kp_type="KP_CV", device="cpu", match_area_weight=None):
        self.feature_extractor = feature_extractor
        self.kp_type = kp_type
        self.match_area_weight = match_area_weight
        
        if device == "cuda":
            self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        else:
            self.device = torch.device("cpu")
    
    def match(self, kp1, features1, kp2, features2, hw1, hw2, threshold=0.75):
        """
        Основной метод сопоставления.
        
        Схема: _get_matches → _build_homography → spatial_weight
        
        Возвращает:
        - matchesMask: маска RANSAC или None
        - good_matches: список хороших матчей
        - spatial_weight: вес пространственного распределения
        """
        # Шаг 1: Получаем совпавшие ключевые точки (переопределяется в подклассах)
        kp1_original, kp1_converted, kp2_converted, good_matches = self._get_matches(kp1, features1, kp2, features2, hw1, hw2, threshold)
        
        if not good_matches:
            return None, [], 0.0
        
        # Шаг 2: Строим гомографию через RANSAC
        matchesMask = self._build_homography(kp1_converted, kp2_converted, good_matches)
        
        # Шаг 3: Вычисляем пространственный вес
        spatial_weight = self._compute_spatial_weight(kp1_original, good_matches, hw1)
        
        return matchesMask, good_matches, spatial_weight
    
    def _get_matches(self, kp1, features1, kp2, features2, hw1, hw2, threshold):
        """
        Абстрактный метод: получает совпавшие ключевые точки.
        Переопределяется в подклассах.
        
        Возвращает: (kp1_original, kp1_converted, kp2_converted, good_matches)
        - kp1_original: исходные ключевые точки первого изображения (для spatial_weight)
        - kp1_converted: преобразованные координаты kp1 (для RANSAC)
        - kp2_converted: преобразованные координаты kp2 (для RANSAC)
        - good_matches: список хороших матчей
        """
        raise NotImplementedError
    
    def _build_homography(self, kp1_converted, kp2_converted, good_matches):
        """
        Строит гомографию через RANSAC для good_matches.
        
        Обрабатывает оба формата ключевых точек:
        - KP_CV: cv2.KeyPoint с атрибутом .pt
        - LAF: тензор координат [N, 2]
        
        Возвращает:
        - matchesMask: список масок или None
        """
        if len(good_matches) <= 10:
            return None
        
        if self.kp_type == "LAF":
            # kp1_converted и kp2_converted — тензоры [N, 2]
            src_pts = np.float32([kp1_converted[m.queryIdx].cpu().detach().numpy() for m in good_matches]).reshape(-1, 1, 2)
            dst_pts = np.float32([kp2_converted[m.trainIdx].cpu().detach().numpy() for m in good_matches]).reshape(-1, 1, 2)
        else:
            # KP_CV: cv2.KeyPoint
            src_pts = np.float32([kp1_converted[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
            dst_pts = np.float32([kp2_converted[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)
        
        M, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
        return mask.ravel().tolist()
    
    def _compute_spatial_weight(self, kp1_original, good_matches, hw1):
        """
        Вычисляет пространственный вес на основе match_area_weight.
        """
        if not self.match_area_weight:
            return 1.0
        
        if self.match_area_weight == "area":
            return self._calculate_area_ratio(kp1_original, good_matches, hw1)
        elif self.match_area_weight == "heatmap":
            return self._calculate_spatial_weight(kp1_original, good_matches, hw1)
        
        return 1.0
    
    def _calculate_area_ratio(self, kp1_original, good_matches, hw1):
        """Вычисляет относительную площадь bounding rectangle ключевых точек, имеющих пары."""
        if not good_matches or len(good_matches) == 0:
            return 0.0
        
        if self.kp_type == "LAF":
            indices = [m.queryIdx for m in good_matches]
            lafs = kp1_original[0][0]
            lafs_cpu = lafs.cpu()
            matched_lafs = lafs_cpu[torch.tensor(indices).long()]
            matched_resps = kp1_original[1].cpu().squeeze(0)[torch.tensor(indices).long()] if len(kp1_original) > 1 else None
            return calculate_keypoints_area_ratio_laf(matched_lafs, matched_resps, hw1)
        else:
            matched_kps = [kp1_original[m.queryIdx] for m in good_matches]
            return calculate_keypoints_area_ratio_cv(matched_kps, hw1)
    
    def _calculate_spatial_weight(self, kp1_original, good_matches, hw1):
        """Вычисляет пространственный вес на основе коэффициента вариации распределения."""
        if not good_matches or len(good_matches) == 0:
            return 1.0
        
        if self.kp_type == "LAF":
            indices = [m.queryIdx for m in good_matches]
            lafs = kp1_original[0][0]
            lafs_cpu = lafs.cpu()
            matched_lafs = lafs_cpu[torch.tensor(indices).long()]
            total_kp_count = lafs.shape[1] if lafs.dim() == 3 else lafs.shape[0]
            return calculate_spatial_match_weight(matched_lafs, total_kp_count, hw1, kp_type="LAF")
        else:
            matched_kps = [kp1_original[m.queryIdx] for m in good_matches]
            total_kp_count = len(kp1_original) if kp1_original else 0
            return calculate_spatial_match_weight(matched_kps, total_kp_count, hw1, kp_type="KP_CV")


# ============================================================================
# Конкретные матчеры
# ============================================================================

class BFMatcher(BaseMatcher):
    """
    Матчер на основе OpenCV BFMatcher.
    Поддерживает knnMatch с ratio test и crossCheck.
    """
    
    def __init__(self, feature_extractor="SIFT", kp_type="KP_CV", device="cpu", match_area_weight=None):
        super().__init__(feature_extractor, kp_type, device, match_area_weight)
        
        if feature_extractor in ("SIFT", "KORNIA_SIFT", "KAZE", "AKAZE", "DISK", "ALIKE"):
            params = dict(normType=cv2.NORM_L2)
        else:
            params = dict(normType=cv2.NORM_HAMMING, crossCheck=True)
        self.bf = cv2.BFMatcher(**params)
    
    def _get_matches(self, kp1, features1, kp2, features2, hw1, hw2, threshold):
        # Сохраняем оригинальные kp для расчёта веса
        kp1_original = kp1
        
        # Преобразуем LAF формат
        if self.kp_type == "LAF":
            kp1 = kp1[0][0][:,:,2]
            kp2 = kp2[0][0][:,:,2]
            features1 = features1.detach().cpu().numpy().squeeze(0)
            features2 = features2.detach().cpu().numpy().squeeze(0)
        
        if features1 is None or features2 is None:
            return kp1_original, kp1, kp2, []
        
        good = []
        if features1.size < 2 or features2.size < 2:
            return kp1_original, kp1, kp2, good
        
        # knnMatch или match в зависимости от экстрактора
        if self.feature_extractor in ("SIFT", "KAZE", "AKAZE", "KORNIA_SIFT", "ALIKE"):
            matches = self.bf.knnMatch(features1, features2, k=2)
        else:
            matches = self.bf.match(features1, features2)
        
        # Фильтрация по ratio test или crossCheck
        for match in matches:
            if self.feature_extractor in ("SIFT", "KAZE", "AKAZE", "KORNIA_SIFT", "ALIKE"):
                if len(match) == 2:
                    m, n = match
                    if m.distance < threshold * n.distance:
                        good.append(m)
            else:
                good.append(match)
        
        return kp1_original, kp1, kp2, good


class FLANNmatcher(BaseMatcher):
    """
    Матчер на основе OpenCV FlannBasedMatcher.
    Использует knnMatch с ratio test.
    """
    
    def __init__(self, feature_extractor="SIFT", kp_type="KP_CV", device="cpu", match_area_weight=None):
        super().__init__(feature_extractor, kp_type, device, match_area_weight)
        
        if feature_extractor == "ORB":
            index_params = dict(algorithm=6, table_number=6, key_size=12, multi_probe_level=1)
        else:
            index_params = dict(algorithm=1, trees=5)
        search_params = dict(checks=50)
        self.flann = cv2.FlannBasedMatcher(index_params, search_params)
    
    def _get_matches(self, kp1, features1, kp2, features2, hw1, hw2, threshold):
        kp1_original = kp1
        
        if self.kp_type == "LAF":
            kp1 = kp1[0][0][:,:,2]
            kp2 = kp2[0][0][:,:,2]
            features1 = features1.detach().cpu().numpy().squeeze(0)
            features2 = features2.detach().cpu().numpy().squeeze(0)
        
        if features1 is None or features2 is None:
            return kp1_original, kp1, kp2, []
        
        good = []
        if features1.size < 2 or features2.size < 2:
            return kp1_original, kp1, kp2, good
        
        if self.feature_extractor == "AKAZE":
            matches = self.flann.knnMatch(features1.astype(np.float32), features2.astype(np.float32), k=2)
        else:
            matches = self.flann.knnMatch(features1, features2, k=2)
        
        for match in matches:
            if len(match) == 2:
                m, n = match
                if m.distance < threshold * n.distance:
                    good.append(m)
        
        return kp1_original, kp1, kp2, good


class SymmetricMatcher(BaseMatcher):
    """
    Матчер на основе симметричного взаимно ближайших соседей (SMNN) из kornia.
    
    Источник: Пименов В.Ю., Метод поиска нечетких дубликатов изображений
    на основе выявления точечных особенностей, 2008
    """
    
    def __init__(self, feature_extractor="SIFT", kp_type="KP_CV", device="cpu", match_area_weight=None):
        super().__init__(feature_extractor, kp_type, device, match_area_weight)
        
        if feature_extractor in ("SIFT", "KAZE", "AKAZE", "KORNIA_SIFT", "DISK", "ALIKE"):
            self.calc_distance = self.euclidean_distance
        else:
            self.calc_distance = self.hamming_distance
    
    def euclidean_distance(self, desc1, desc2):
        return np.linalg.norm(desc1 - desc2)
    
    def hamming_distance(self, desc1, desc2):
        if desc1.dtype != np.uint8:
            desc1 = (desc1 > 0).astype(np.uint8)
        if desc2.dtype != np.uint8:
            desc2 = (desc2 > 0).astype(np.uint8)
        xor_result = desc1 ^ desc2
        return np.count_nonzero(xor_result)
    
    def _get_matches(self, kp1, desc1, kp2, desc2, hw1, hw2, threshold):
        kp1_original = kp1
        kp1_converted = kp1
        kp2_converted = kp2
        
        if desc1 is None or desc2 is None or len(desc1) == 0 or len(desc2) == 0:
            return kp1_original, kp1_converted, kp2_converted, []
        
        # Преобразуем LAF формат
        if self.kp_type == "LAF":
            kp1_converted = kp1[0][0][:,:,2]
            kp2_converted = kp2[0][0][:,:,2]
            desc1 = desc1.squeeze(0).float()
            desc2 = desc2.squeeze(0).float()
        
        # Преобразуем дескрипторы в тензоры
        if torch.is_tensor(desc1) and torch.is_tensor(desc2):
            desc1_t = desc1
            desc2_t = desc2
            desc1 = desc1.cpu().detach().numpy()
            desc2 = desc2.cpu().detach().numpy()
        else:
            desc1_np = desc1.cpu().numpy() if torch.is_tensor(desc1) else np.array(desc1)
            desc2_np = desc2.cpu().numpy() if torch.is_tensor(desc2) else np.array(desc2)
            
            desc1_np, desc2_np = self._normalize_descriptors(desc1_np, desc2_np)
            
            desc1_t = torch.from_numpy(desc1_np).float()
            desc2_t = torch.from_numpy(desc2_np).float()
        
        desc1_t = desc1_t.to(self.device)
        desc2_t = desc2_t.to(self.device)
        
        # SMNN matching
        try:
            matches = kornia.feature.match_smnn(desc1_t, desc2_t, threshold)
            
            if not isinstance(matches, tuple) or len(matches) != 2:
                return kp1_original, kp1_converted, kp2_converted, []
            
            distances, indices = matches
            
            if not torch.is_tensor(indices) or indices.ndim != 2 or indices.shape[1] != 2:
                return kp1_original, kp1_converted, kp2_converted, []
            
            matches_indices = indices.cpu().numpy()
            
            del desc1_t, desc2_t, distances, indices
            if self.device.type == "cuda":
                torch.cuda.empty_cache()
        except Exception as e:
            print(f"Kornia matching error: {e}")
            return kp1_original, kp1_converted, kp2_converted, []
        
        # Формируем good_matches
        good_matches = []
        for idx1, idx2 in matches_indices:
            idx1, idx2 = int(idx1), int(idx2)
            if 0 <= idx1 < len(desc1) and 0 <= idx2 < len(desc2):
                match = type('Match', (), {
                    'queryIdx': idx1,
                    'trainIdx': idx2,
                    'distance': float(self.calc_distance(desc1[idx1], desc2[idx2]))
                })()
                good_matches.append(match)
        
        return kp1_original, kp1_converted, kp2_converted, good_matches
    
    def _normalize_descriptors(self, desc1_np, desc2_np):
        """Нормализует форму дескрипторов в (N, D)."""
        for desc_np, name in [(desc1_np, "desc1"), (desc2_np, "desc2")]:
            if desc_np.ndim == 1:
                if desc_np.size == 1:
                    desc_np = desc_np.reshape(-1, 1)
                else:
                    if self.feature_extractor in ("SIFT", "DISK", "KORNIA_SIFT", "ALIKE"):
                        D = 128
                    elif self.feature_extractor == "ORB":
                        D = 32
                    else:
                        D = 64
                    
                    if desc_np.size % D == 0:
                        desc_np = desc_np.reshape(-1, D)
                    else:
                        desc_np = desc_np.reshape(-1, 1)
            elif desc_np.ndim == 2:
                if desc_np.shape[0] == 1 and desc_np.shape[1] > 1:
                    desc_np = desc_np.T
            
            if name == "desc1":
                desc1_np = desc_np
            else:
                desc2_np = desc_np
        
        return desc1_np, desc2_np


class SymmetricAdalamMatcher(BaseMatcher):
    """
    Матчер на основе kornia.feature.match_adalam.
    Симметричное сопоставление с геометрической фильтрацией Adalam.
    """
    
    def __init__(self, feature_extractor="SIFT", kp_type="KP_CV", device="cpu", match_area_weight=None):
        super().__init__(feature_extractor, kp_type, device, match_area_weight)
        
        self.adalam_config = kornia.feature.adalam.get_adalam_default_config()
        self.adalam_config["force_seed_mnn"] = False
        self.adalam_config["search_expansion"] = 16
        self.adalam_config["ransac_iters"] = 256
    
    def _get_matches(self, kp1, desc1, kp2, desc2, hw1, hw2, threshold):
        kp1_original = kp1
        kp1_converted = kp1
        kp2_converted = kp2
        
        if desc1 is None or desc2 is None or len(desc1) == 0 or len(desc2) == 0:
            return kp1_original, kp1_converted, kp2_converted, []
        
        # Преобразуем LAF формат
        if self.kp_type == "LAF":
            desc1 = desc1.squeeze(0).float()
            desc2 = desc2.squeeze(0).float()
        
        # Преобразуем дескрипторы в тензоры
        if torch.is_tensor(desc1) and torch.is_tensor(desc2):
            desc1_t = desc1
            desc2_t = desc2
            desc1 = desc1.cpu().detach().numpy()
            desc2 = desc2.cpu().detach().numpy()
        else:
            desc1_np = desc1.cpu().numpy() if torch.is_tensor(desc1) else np.array(desc1)
            desc2_np = desc2.cpu().numpy() if torch.is_tensor(desc2) else np.array(desc2)
            
            desc1_np, desc2_np = self._normalize_descriptors(desc1_np, desc2_np)
            
            desc1_t = torch.from_numpy(desc1_np).float()
            desc2_t = torch.from_numpy(desc2_np).float()
        
        # Обработка ключевых точек для LAF
        if self.kp_type == "LAF" and isinstance(kp1, tuple):
            lafs1 = kp1[0]
            lafs2 = kp2[0]
            # Извлекаем координаты для RANSAC
            kp1_converted = kp1[0][0][:,:,2]
            kp2_converted = kp2[0][0][:,:,2]
        
        desc1_t = desc1_t.to(self.device)
        desc2_t = desc2_t.to(self.device)
        
        try:
            if self.kp_type == "LAF" and isinstance(kp1, tuple):
                hw1_tensor = torch.tensor(hw1, device=self.device)
                hw2_tensor = torch.tensor(hw2, device=self.device)
                matches = kornia.feature.match_adalam(desc1_t, desc2_t, lafs1, lafs2,
                                                      hw1=hw1_tensor, hw2=hw2_tensor,
                                                      config=self.adalam_config)
            else:
                if self.feature_extractor in ("SIFT", "KORNIA_SIFT"):
                    lafs1 = KM.laf_from_opencv_SIFT_kpts(kp1, device=self.device)
                    lafs2 = KM.laf_from_opencv_SIFT_kpts(kp2, device=self.device)
                elif self.feature_extractor == "ORB":
                    lafs1 = KM.laf_from_opencv_ORB_kpts(kp1, device=self.device)
                    lafs2 = KM.laf_from_opencv_ORB_kpts(kp2, device=self.device)
                else:
                    lafs1 = KM.laf_from_opencv_kpts(kp1, mrSize=1.0, device=self.device)
                    lafs2 = KM.laf_from_opencv_kpts(kp2, mrSize=1.0, device=self.device)
                
                hw1_tensor = torch.tensor(hw1, device=self.device)
                hw2_tensor = torch.tensor(hw2, device=self.device)
                matches = kornia.feature.match_adalam(desc1_t, desc2_t, lafs1, lafs2,
                                                      hw1=hw1_tensor, hw2=hw2_tensor,
                                                      config=self.adalam_config)
            
            if not isinstance(matches, tuple) or len(matches) != 2:
                return kp1_original, kp1_converted, kp2_converted, []
            
            distances, indices = matches
            
            if not torch.is_tensor(indices) or indices.ndim != 2 or indices.shape[1] != 2:
                return kp1_original, kp1_converted, kp2_converted, []
            
            matches_indices = indices.cpu().numpy()
            
            del desc1_t, desc2_t
            if self.device.type == "cuda":
                torch.cuda.empty_cache()
        except Exception as e:
            print(f"Kornia matching error: {e}")
            return kp1_original, kp1_converted, kp2_converted, []
        
        good_matches = []
        for id, (idx1, idx2) in enumerate(matches_indices):
            idx1, idx2 = int(idx1), int(idx2)
            if 0 <= idx1 < len(desc1) and 0 <= idx2 < len(desc2):
                match = type('Match', (), {
                    'queryIdx': idx1,
                    'trainIdx': idx2,
                    'distance': distances[id]
                })()
                good_matches.append(match)
        
        return kp1_original, kp1_converted, kp2_converted, good_matches
    
    def _normalize_descriptors(self, desc1_np, desc2_np):
        for desc_np, name in [(desc1_np, "desc1"), (desc2_np, "desc2")]:
            if desc_np.ndim == 1:
                if desc_np.size == 1:
                    desc_np = desc_np.reshape(-1, 1)
                else:
                    if self.feature_extractor in ("SIFT", "DISK", "ALIKE"):
                        D = 128
                    elif self.feature_extractor == "ORB":
                        D = 32
                    else:
                        D = 64
                    
                    if desc_np.size % D == 0:
                        desc_np = desc_np.reshape(-1, D)
                    else:
                        desc_np = desc_np.reshape(-1, 1)
            elif desc_np.ndim == 2:
                if desc_np.shape[0] == 1 and desc_np.shape[1] > 1:
                    desc_np = desc_np.T
            
            if name == "desc1":
                desc1_np = desc_np
            else:
                desc2_np = desc_np
        
        return desc1_np, desc2_np


class FginnMatcher(BaseMatcher):
    """
    Матчер на основе first geometric inconsistency nearest neighbor (F-GINN).
    
    Использует геометрическую согласованность для фильтрации ложных матчей.
    Источник: MODS (Multi-Order Descriptors for Robust Feature Matching)
    """
    
    def __init__(self, feature_extractor="SIFT", kp_type="KP_CV", device="cpu",
                 th=0.8, spatial_th=10.0, mutual=False, match_area_weight=None):
        super().__init__(feature_extractor, kp_type, device, match_area_weight)
        self.th = th
        self.spatial_th = spatial_th
        self.mutual = mutual
    
    def _get_matches(self, kp1, desc1, kp2, desc2, hw1, hw2, threshold=None):
        kp1_original = kp1
        kp1_converted = kp1
        kp2_converted = kp2
        
        if threshold is None:
            threshold = self.th
        
        if desc1 is None or desc2 is None or len(desc1) == 0 or len(desc2) == 0:
            return kp1_original, kp1_converted, kp2_converted, []
        
        # Преобразуем дескрипторы в тензоры
        if torch.is_tensor(desc1):
            desc1_t = desc1.float()
        else:
            desc1_np = np.array(desc1)
            if desc1_np.ndim == 1:
                desc1_np = desc1_np.reshape(1, -1)
            desc1_t = torch.from_numpy(desc1_np).float()
        
        if torch.is_tensor(desc2):
            desc2_t = desc2.float()
        else:
            desc2_np = np.array(desc2)
            if desc2_np.ndim == 1:
                desc2_np = desc2_np.reshape(1, -1)
            desc2_t = torch.from_numpy(desc2_np).float()
        
        desc1_t = desc1_t.to(self.device)
        desc2_t = desc2_t.to(self.device)
        
        if desc1_t.dim() == 3:
            desc1_t = desc1_t.squeeze(0)
        if desc2_t.dim() == 3:
            desc2_t = desc2_t.squeeze(0)
        
        # Получаем или создаём LAFs
        if self.kp_type == "LAF" and isinstance(kp1, tuple):
            lafs1 = kp1[0]
            lafs2 = kp2[0]
            # Извлекаем координаты для RANSAC
            kp1_converted = kp1[0][0][:,:,2]
            kp2_converted = kp2[0][0][:,:,2]
            if lafs1.dim() == 3:
                lafs1 = lafs1.unsqueeze(0)
            if lafs2.dim() == 3:
                lafs2 = lafs2.unsqueeze(0)
        else:
            if self.feature_extractor in ("SIFT", "KORNIA_SIFT"):
                lafs1 = KM.laf_from_opencv_SIFT_kpts(kp1, device=self.device)
                lafs2 = KM.laf_from_opencv_SIFT_kpts(kp2, device=self.device)
            elif self.feature_extractor == "ORB":
                lafs1 = KM.laf_from_opencv_ORB_kpts(kp1, device=self.device)
                lafs2 = KM.laf_from_opencv_ORB_kpts(kp2, device=self.device)
            else:
                lafs1 = KM.laf_from_opencv_kpts(kp1, mrSize=1.0, device=self.device)
                lafs2 = KM.laf_from_opencv_kpts(kp2, mrSize=1.0, device=self.device)
            
            if lafs1.dim() == 3:
                lafs1 = lafs1.unsqueeze(0)
            if lafs2.dim() == 3:
                lafs2 = lafs2.unsqueeze(0)
        
        try:
            dists, indices = kornia.feature.match_fginn(
                desc1_t, desc2_t, lafs1, lafs2,
                th=threshold,
                spatial_th=self.spatial_th,
                mutual=self.mutual
            )
        except Exception as e:
            print(f"F-GINN matching error: {e}")
            return kp1_original, kp1_converted, kp2_converted, []
        
        good_matches = []
        if len(indices) > 0:
            for id, (idx1, idx2) in enumerate(indices):
                idx1, idx2 = int(idx1), int(idx2)
                if 0 <= idx1 < len(desc1_t) and 0 <= idx2 < len(desc2_t):
                    match = type('Match', (), {
                        'queryIdx': idx1,
                        'trainIdx': idx2,
                        'distance': float(dists[id].item()) if len(dists) > id else 0.0
                    })()
                    good_matches.append(match)
        
        return kp1_original, kp1_converted, kp2_converted, good_matches
