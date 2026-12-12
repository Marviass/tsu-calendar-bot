from pathlib import Path
import requests
import json
import logging
import time
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')

BASE_URL = "https://intime.tsu.ru/api/web/v1"

def main():
    logging.info("Начинаем сбор данных с intime.tsu.ru...")
    
    # 1. Сбор преподавателей (эндпоинт работает напрямую)
    try:
        resp = requests.get(f"{BASE_URL}/professors", timeout=10)
        resp.raise_for_status()
        teachers = {t.get('fullName').strip(): t.get('id') for t in resp.json() if t.get('fullName') and t.get('id')}
        
        with open(DATA_DIR / "all_teachers.json", 'w', encoding='utf-8') as f:
            json.dump(teachers, f, ensure_ascii=False, indent=4)
        logging.info(f"Сохранено {len(teachers)} записей в all_teachers.json")
    except Exception as e:
        logging.error(f"Ошибка при получении преподавателей: {e}")

    # 2. Сбор групп (необходим обход через факультеты)
    all_groups = {}
    try:
        fac_resp = requests.get(f"{BASE_URL}/faculties", timeout=10)
        fac_resp.raise_for_status()
        faculties = fac_resp.json()
        
        logging.info(f"Получено {len(faculties)} факультетов. Собираем группы...")
        
        for fac in faculties:
            fac_id = fac.get('id')
            if not fac_id: 
                continue
                
            try:
                g_resp = requests.get(f"{BASE_URL}/faculties/{fac_id}/groups", timeout=10)
                if g_resp.status_code == 200:
                    for g in g_resp.json():
                        name = g.get('name')
                        g_id = g.get('id')
                        if name and g_id:
                            all_groups[name.strip()] = g_id
            except Exception as e:
                logging.error(f"Ошибка при получении групп факультета {fac_id}: {e}")
            
            # Небольшая пауза, чтобы не перегружать сервер ТГУ
            time.sleep(0.1)
            
        with open(DATA_DIR / "all_groups.json", 'w', encoding='utf-8') as f:
            json.dump(all_groups, f, ensure_ascii=False, indent=4)
        logging.info(f"Сохранено {len(all_groups)} записей в all_groups.json")
        
    except Exception as e:
        logging.error(f"Ошибка при получении факультетов/групп: {e}")

if __name__ == "__main__":
    main()