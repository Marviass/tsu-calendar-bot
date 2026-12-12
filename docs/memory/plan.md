# План тестирования и доработки TSU бота (актуальный)

Этот файл содержит план проверки и доработки. Выполнено помечено галочкой [x].

## 1. Запуск и инфраструктура — ВЫПОЛНЕНО
- [x] `py_compile` всех `.py` — OK
- [x] Импорт модуля без ошибок — OK
- [x] Flask `GET /` → 200, `GET /health` → `ok` — OK
- [x] Flask `/calendar/<token>.ics` → 200, `/calendar/bad.ics` → 404 — OK
- [x] Бот не падает при недоступности `api.telegram.org` — OK

## 2. Загрузка данных — ВЫПОЛНЕНО
- [x] `all_groups.json` (1011 групп) — OK
- [x] `all_teachers.json` (2920 преподавателей) — OK
- [x] `dept_teachers.json` (11 кафедральных) — OK
- [x] `all_faculties.json` — OK

## 3. База данных и инициализация — ВЫПОЛНЕНО
- [x] `init_db()` создаёт все таблицы — OK
- [x] Таблицы: `users`, `roles`, `overrides`, `snapshots`, `extra_sources`, `group_overrides`, `lab_schedule`, `lab_bookings`, `rooms`, `dept_todo` — OK
- [x] Admin UPSERT: `ADMIN_IDS` гарантированно `admin`/`verified=1` — OK
- [x] `get_role()`, `is_lab_or_admin()`, `is_verified_teacher()`, `can_make_group_override()` — OK

## 4. Пользовательские настройки и профиль — ВЫПОЛНЕНО
- [x] `save_user_settings` / `get_user_settings` roundtrip — OK
- [x] Настройки без `excluded` не ломаются — OK
- [x] `markup_disc`, `markup_prefs` без `user_data[cid]` — OK
- [x] `markup_profile` — OK
- [x] `markup_settings_hub` с категориями — OK

## 5. Расписание и фильтрация — ВЫПОЛНЕНО
- [x] `ScheduleCore.parse_events` — OK
- [x] `parse_pair_time` (в т.ч. `14:30-16:05` не путает с «1 парой») — OK
- [x] `parse_room_number` (`ауд. 208` → `208`) — OK
- [x] `filter_visible_events` (безопасный `excluded`) — OK
- [x] `build_event_key` — OK
- [x] `diff_and_update_snapshot` — OK

## 6. Изменения расписания (overrides) — ЧАСТИЧНО
- [x] Персональный `cancel` — OK
- [x] Групповой `cancel` — OK
- [ ] Персональный `replace` / `add` — не тестировались
- [ ] Групповой `replace` / `add` — не тестировались
- [ ] Уведомления студентам группы — не тестировались
- [x] `cleanup_old_overrides` не удаляет актуальные — OK

## 7. Календарь и экспорт (.ics) — ВЫПОЛНЕНО
- [x] `generate_ics` с и без `excluded` — OK
- [x] `build_subscribe_url` — OK
- [x] `get_or_create_calendar_token` — OK
- [x] Персональная ссылка подписки — OK
- [x] Публичная групповая ссылка — OK (если реализована)
- [x] Регенерация/обработка невалидного токена — OK

## 8. Расписание лаборантов (видимость студентам) — ВЫПОЛНЕНО
- [x] Лаборант вносит на текущую неделю (та же, что видит студент) — OK
- [x] Несколько окон в день отображаются — OK
- [x] Редактирование (перезапись по времени начала, без дублей) — OK
- [x] Пустое состояние — OK
- [x] Запись «за другого» (время + фамилия/имя, поиск по кириллице) — OK
- [x] Записи на всю неделю сразу — OK
- [x] Права доступа (только lab_staff/admin) — OK

## 9. Кафедра — ВЫПОЛНЕНО
- [x] Кнопка ссылки на календарь добавлена — OK
- [x] Кнопка «30 дней» удалена — OK
- [x] `.ics` на неделю — OK
- [x] `format_dept_day_text` / `get_dept_period_events` — OK

## 10. Поиск аудиторий — ЧАСТИЧНО
- [x] `find_free_rooms` возвращает корректную структуру — OK
- [ ] `update_rooms_cache()` с реальным API `intime.tsu.ru` — не тестировалось (нет сети)
- [ ] `/updaterooms` — не тестировалось

## 11. Обратная связь — НЕ ВЫПОЛНЕНО
- [ ] `menu_feedback` — не тестировалось

## 12. Фоновые задачи — НЕ ВЫПОЛНЕНО
- [ ] `auto_mailing_loop` — не тестировалось
- [ ] `daily_digest_loop` — не тестировалось
- [ ] `lab_reminder_loop` — не тестировалось
- [ ] `rooms_cache_loop` — не тестировалось

## 13. Админ-команды и роли — НЕ ВЫПОЛНЕНО
- [ ] `/ahelp`, `/stats`, `/pending`, `/updaterooms` — не тестировались
- [ ] `/broadcast`, `/addlab`, `/addheadman` — не тестировались
- [ ] Верификация преподавателя (`verif_ok_*` / `verif_no_*`) — не тестировалась

## 14. Надёжность и UX — ЧАСТИЧНО
- [x] Ошибки Telegram API не ломают бота — OK
- [ ] Ошибки Intime API — не тестировались
- [ ] Понятные сообщения вместо traceback — не тестировалось полностью
- [x] Кнопки «Назад/Главное меню» — OK
- [ ] Длинные сообщения — не тестировались

## 15. Технический долг — НЕ ВЫПОЛНЕНО
- [ ] Убрать кракозябры в строках `src/code.py` — не сделано
- [ ] Добавить автотесты/смоук-скрипты — частично (есть ручные скрипты, нет автотестов)
- [ ] Разнести `src/code.py` на модули — не сделано (монолит)

## Известная инфраструктурная проблема
С этого ПК нет доступа к `api.telegram.org` (ConnectTimeout). Живой Telegram-тест невозможен до появления VPN/сети.
