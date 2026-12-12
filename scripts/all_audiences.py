from pathlib import Path
import json
import requests
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

with open(DATA_DIR / "all_groups.json", "r", encoding="utf-8") as f:
    groups = json.load(f)

# Берём первые 10 групп для теста
sample = list(groups.items())[:10]

seen = set()
for name, gid in sample:
    try:
        r = requests.get(
            "https://intime.tsu.ru/api/web/v1/schedule/group",
            params={"id": gid, "dateFrom": "2026-12-01", "dateTo": "2026-12-14"},
            timeout=10
        )
        data = r.json()
        for day in data.get("grid", []):
            for lesson in day.get("lessons", []):
                aud = lesson.get("audience")
                if isinstance(aud, dict):
                    # Выводим весь словарь аудитории как есть
                    key = json.dumps(aud, ensure_ascii=False, sort_keys=True)
                    if key not in seen:
                        seen.add(key)
                        print(key)
    except Exception as e:
        print(f"Ошибка для {name}: {e}")

print(f"\nВсего уникальных форматов аудиторий: {len(seen)}")
