# process_images_cli.py

import logging
import argparse
import utils.utils as utils
import os
import shutil
import pandas as pd

# Set PyTorch CUDA memory management to avoid fragmentation
os.environ['PYTORCH_CUDA_ALLOC_CONF'] = 'expandable_segments:True'
from repository.sql_repository import SQLProcessedRepository, Processed_table, create_sqlengine
import datetime
from processor.duplicates_processor import DuplicatesProcessor, matchers, extractors,quality_methods
import cv2
import re
import time
from processor.preprocess import preprocess_image

logger = logging.getLogger(__name__)

default_config = {
"db_path": "processed_images.db",
"match_threshold": 0.75,
"duplicate_threshold": 0.7,
"match_area_weight": None  # None/False - без поправки, "area" - по площади bounding box, "heatmap" - по пространственному распределению (CV)
}

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("input_dir", type=str, help="Input directory containing images to process.")
    parser.add_argument("--output_dir", type=str, default="output", help="Output directory to save processed images.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging.")
    parser.add_argument("-m", "--metrics", action="store_true", help="Enable metrics logging.")
    parser.add_argument("--config_path", type=str, default="config.yml", help="Path to the configuration file.")
    #parser.add_argument("--db_path", type=str, default="processed_images.db", help="Path to the SQLite database.")
    #parser.add_argument("--cthreshold", type=float, default=0.7, help="Threshold for duplicate detection.")
    #parser.add_argument("--match_threshold", type=float, default=0.75, help="Threshold for matching.")
    args = parser.parse_args()
    if args.verbose:
        logging.basicConfig(level=logging.INFO)
    else:
        logging.basicConfig(level=logging.WARNING)
    logger.info("Starting image processing...")
    if not os.path.exists(args.input_dir):
        logger.error(f"Input directory {args.input_dir} does not exist.")
        exit()
    if not os.path.exists(args.output_dir):
        os.makedirs(args.output_dir)
        logger.info(f"Created output directory {args.output_dir}.")
    if not os.path.exists(args.output_dir + "/duplicates/"):
        os.makedirs(args.output_dir + "/duplicates/")
        logger.info(f"Created output directory {args.output_dir}/duplicates/.")
    logger.info("Connecting to or creating database...")
    # Читаем или создаем конфигурацию
    if os.path.exists(args.config_path):
        config = utils.open_yaml(args.config_path)
    else:
        config = default_config
        utils.save_yaml(args.config_path, config)
    sqlengine = create_sqlengine(config["db_path"])
    logger.info("Getting list of images...")
    input_images,__ = utils.open_dataset(args.input_dir)
    input_images = pd.DataFrame(input_images, columns=['filename'])
    # Сортировка с учетом длины имени файла
    logger.info("Sorting images...")
    max_len = input_images['filename'].apply(len).max()
    input_images['filename_max'] = input_images['filename']
    for i in input_images.index:
        # Извлекаем номер из названия файла
        num_match = re.search(r"(\d+)", input_images.loc[i, 'filename'])
        prefix = input_images.loc[i, 'filename'][:num_match.start()]
        postfix = input_images.loc[i, 'filename'][num_match.end():]
        num = num_match.group()
        input_images.loc[i, 'filename_max'] = prefix + "0"*(max_len-len(input_images.loc[i, 'filename'])) + num + postfix
    input_images = input_images.sort_values(by='filename_max').reset_index(drop=True)
    input_images = input_images.drop(columns=['filename_max'])

    # Поиск по базе уже обработанных изображений и удаление их из списка
    logger.info("Searching for processed images...")
    processed_repository = SQLProcessedRepository(sqlengine)
    processed_images = processed_repository.get_proc_images()
    processed_images = pd.DataFrame(processed_images)
    if len(processed_images) > 0:
        #processed_images = processed_images.sort_values(by='filename').reset_index(drop=True)
        input_images = input_images[~input_images['filename'].isin(processed_images['filename'])]
    logger.info("Processing images...")
    start_idx = 0   # Индекс последней записи в таблице обработанных изображений (с него начинаем сравнение)
    # Последняя запись в таблице обработанных изображений
    if len(processed_images) > 0:
        last_processed_image = processed_images.iloc[-1]['filename']
        last_processed_image_path = processed_images.iloc[-1]['path']
        processed_images['id'] = processed_images['id'].astype(int)
        processed_images['timestamp'] = pd.to_datetime(processed_images['timestamp'])
        start_idx = processed_images.index[-1]

    else:
        # Создаем пустую таблицу
        processed_images = pd.DataFrame(columns=['id','filename', 'path', 'timestamp', 'user', 'duplicates', 'main_double', 'enhanced_path'])
        # duplicates преобразуем в int
        processed_images['duplicates'] = processed_images['duplicates'].astype(int)
        processed_images['id'] = processed_images['id'].astype(int)
        # Добавляем строку с первой записью
        processed_images.loc[0] = [0,input_images.loc[0, 'filename'], args.output_dir, datetime.datetime.now(), os.getlogin(),
                                   0, input_images.loc[0, 'filename'], ""]
        # Добавляем строку с первой записью
        last_processed_image = input_images.iloc[0]['filename']
        last_processed_image_path = args.input_dir
        # Добавляем в базу данных
        processed_images.loc[0, 'id'] = processed_repository.add_proc_image(Processed_table(filename=input_images.loc[0, 'filename'], path=args.output_dir,
                                                            timestamp = processed_images.iloc[0].timestamp, user = os.getlogin(),
                                                            duplicates = 0, main_double = input_images.loc[0, 'filename'],
                                                            enhanced_path = ""))

        input_images = input_images.drop(0).reset_index(drop=True)
        # Копируем в выходную папку
        if not os.path.exists(args.output_dir + "/" + processed_images.loc[0, 'filename']):
            shutil.copy2(os.path.join(args.input_dir, processed_images.loc[0, 'filename']),
                         os.path.join(args.output_dir, processed_images.loc[0, 'filename']))
            logger.info(f"Copied {processed_images.loc[0, 'filename']} to {args.output_dir}.")

    last_img = cv2.imread(last_processed_image_path + "/" + last_processed_image)

    # Создаем объект сравнения
    matcher = list(matchers.keys())[0]
    extractor = list(extractors.keys())[0]
    quality_method = list(quality_methods.keys())[0]

    if "matcher" in config.keys():
        matcher = config["matcher"]
    if "feature_extractor" in config.keys():
        extractor = config["feature_extractor"]
    if "quality_method" in config.keys():
        quality_method = config["quality_method"]
    if "nfeatures" in config.keys():
        nfeatures = config["nfeatures"]
    else:
        nfeatures=None
    if "kp_type" in config.keys():
        kp_type = config["kp_type"]
    else:
        kp_type=None
    if "device" in config.keys():
        device = config["device"]
    else:
        device="cpu"
    if "match_area_weight" in config.keys():
        match_area_weight = config["match_area_weight"]
    else:
        match_area_weight = False
    if "max_size" in config.keys():
        max_size = config["max_size"]
    else:
        max_size = None
    Dprocessor = DuplicatesProcessor(extractor, nfeatures, matcher, quality_method, kp_type, device, match_area_weight, max_size)
    logger.info(f"Using {matcher} matcher and {extractor} extractor with nfeatures={nfeatures}, kp_type={kp_type} and device={Dprocessor.feature_extractor.device}.")
    logger.info(f"Using {quality_method} quality method and match_threshold={config['match_threshold']}.")
    duplicate_series_name = ''
    metrics = pd.DataFrame(columns=['image', 'score'])
    # Метрики времени
    total_compare_time = 0.0
    total_quality_time = 0.0
    start_time = time.time()
    local_duplicates = []   # тут будет список текущей серии дубликатов
    num_duplicates = 0
    for i in input_images.index:
        img = cv2.imread(args.input_dir + "/" + input_images.loc[i, 'filename'])
        img = preprocess_image(img)
        if Dprocessor.last_kp is None:
            t0 = time.time()
            score = Dprocessor.compare(last_img,img, config["match_threshold"])
            total_compare_time += time.time() - t0
        else:
            t0 = time.time()
            score = Dprocessor.compare_w_last(img, config["match_threshold"])
            total_compare_time += time.time() - t0
        logger.info(f"Image {input_images.loc[i, 'filename']} has a score of {score} for comparison with {last_processed_image}.")
        if args.metrics:
            metrics.loc[len(metrics)] = [input_images.loc[i, 'filename'], score]
        if score > config["duplicate_threshold"]:
            # Добавляем запись в таблицу
            last_idx = processed_images.index[-1]
            if processed_images.loc[last_idx].duplicates == 0:
                # Это первый обнаруженный дубликат в серии

                if not os.path.exists(args.output_dir + "/duplicates/" + processed_images.loc[last_idx].filename.split(".")[0]):
                    os.mkdir(args.output_dir + "/duplicates/" + processed_images.loc[last_idx].filename.split(".")[0])
                # Перемещаем предыдущий файл в папку дубликатов с его названием
                shutil.move(f"{processed_images.loc[last_idx].path}/{processed_images.loc[last_idx].filename}", f"{args.output_dir}/"
                          f"duplicates/{processed_images.loc[last_idx].filename.split('.')[0]}/{processed_images.loc[last_idx].filename}")
                # Изменяем адрес файла в таблице
                processed_images.loc[last_idx, 'path'] = os.path.join(
                    args.output_dir,
                    "duplicates",
                    processed_images.loc[last_idx].filename.split(".")[0]
                )
                local_duplicates.append(last_idx)
                # Изменяем запись в базе
                processed_repository.update_proc_image(int(processed_images.loc[last_idx].id),
                                                       {'path': processed_images.loc[last_idx].path})
                duplicate_series_name = processed_images.loc[last_idx].filename.split(".")[0]
            # Копируем текущее изображение в папку дубликатов
            src = os.path.join(args.input_dir, input_images.loc[i, 'filename'])
            dst = os.path.join(args.output_dir, "duplicates", duplicate_series_name, input_images.loc[i, 'filename'])
            shutil.copy2(src, dst)
            dst = os.path.join(args.output_dir, "duplicates", duplicate_series_name)

            processed_images.loc[len(processed_images)] = dict(id = 0,filename = input_images.loc[i, 'filename'], path =dst, timestamp = datetime.datetime.now(),
                                                           user = os.getlogin(), duplicates = int(processed_images.loc[last_idx].duplicates) + 1,
                                                           main_double = processed_images.loc[last_idx]['filename'], enhanced_path = "")
            local_duplicates.append(last_idx + 1)
            # Добавляем в базу данных
            processed_images.loc[last_idx + 1, 'id'] = processed_repository.add_proc_image(Processed_table(filename=input_images.loc[i, 'filename'], path=dst,
                                                                timestamp = processed_images.loc[last_idx + 1].timestamp, user = os.getlogin(),
                                                                duplicates = int(processed_images.loc[last_idx + 1].duplicates),
                                                                main_double = processed_images.loc[last_idx]['filename'], enhanced_path = ""))
            logger.info(f"Image {input_images.loc[i, 'filename']} is a duplicate of {last_processed_image}.")
        else:
            # Проверяем, был ли найден список дубликатов
            if len(local_duplicates) > 0:
                num_duplicates += len(local_duplicates)
                local_dup_imgs = []
                for dup in local_duplicates:
                    img = cv2.imread(processed_images.loc[dup,'path'] + "/" + processed_images.loc[dup,'filename'])
                    local_dup_imgs.append(img)
                t0 = time.time()
                best_img_id = Dprocessor.get_best_quality_image(local_dup_imgs)
                total_quality_time += time.time() - t0
                # копируем лучшее изображение в выходную папку
                src = (processed_images.loc[local_duplicates[best_img_id],'path'] + "/" +
                       processed_images.loc[local_duplicates[best_img_id],'filename'])

                dst = os.path.dirname(processed_images.loc[local_duplicates[best_img_id],'path'])
                dst = os.path.dirname(dst)
                shutil.copy2(src, dst)
                # Исправляем запись в таблице
                processed_images.loc[local_duplicates[best_img_id],'path'] = dst
            local_duplicates = []
            # Добавляем запись в таблицу
            last_idx = processed_images.index[-1]
            processed_images.loc[len(processed_images)] = dict(id = 0,filename = input_images.loc[i, 'filename'], path=args.output_dir, timestamp = datetime.datetime.now(),
                                                           user = os.getlogin(), duplicates = 0,
                                                           main_double = processed_images.loc[last_idx]['filename'], enhanced_path = "")
            processed_images.loc[last_idx + 1, 'id'] = processed_repository.add_proc_image(Processed_table(filename=input_images.loc[i, 'filename'], path=args.output_dir,
                                                                timestamp = processed_images.loc[last_idx + 1].timestamp, user = os.getlogin(), duplicates = 0,
                                                                main_double = input_images.loc[i, 'filename'], enhanced_path = ""))
            # Копируем в выходную папку
            shutil.copy2(os.path.join(args.input_dir, input_images.loc[i, 'filename']),
                         os.path.join(args.output_dir, input_images.loc[i, 'filename']))
        last_img = img
        last_processed_image = input_images.loc[i, 'filename']
    end_time = time.time()
    logger.info(f"Processing time: {end_time - start_time} seconds.")
    if len(input_images)>0:
        logger.info(f"Average time per image: {(end_time - start_time)/len(input_images)} seconds.")
    logger.info(f"Total compare time: {total_compare_time} seconds.")
    if len(input_images)>0:
        logger.info(f"Average time per compare: {total_compare_time/len(input_images)} seconds.")
    logger.info(f"Total quality time: {total_quality_time} seconds.")
    if num_duplicates > 0:
        logger.info(f"Average time per quality check: {total_quality_time/num_duplicates} seconds.")
    if args.metrics:
        # Сохраняем метрики в файл
        metrics.to_csv(f"{args.output_dir}/metrics.csv", index=False)
    logger.info("Image processing completed.")
    exit()