# Схема базы данных TSU бота

## Таблицы

### users
| Колонка | Тип | Описание |
|---------|-----|----------|
| user_id | INTEGER PRIMARY KEY | ID пользователя Telegram |
| group_id | TEXT | ID группы (для студентов) |
| subgroup | TEXT | Подгруппа |
| excluded | TEXT | Исключённые предметы (JSON/список) |
| short_fio | INTEGER DEFAULT 0 | Короткое ФИО (вкл/выкл) |
| reminder | INTEGER DEFAULT 0 | Напоминания (вкл/выкл) |
| auto_day | INTEGER DEFAULT 6 | День авторассылки (0-6, -1 = выкл) |
| auto_time | INTEGER DEFAULT 13 | Время авторассылки (час) |
| digest_enabled | INTEGER DEFAULT 0 | Ежедневный дайджест (вкл/выкл) |
| digest_time | INTEGER DEFAULT 8 | Время дайджеста (час) |
| calendar_token | TEXT DEFAULT NULL | Токен для подписки на календарь |

### roles
| Колонка | Тип | Описание |
|---------|-----|----------|
| user_id | INTEGER PRIMARY KEY | ID пользователя |
| role | TEXT DEFAULT 'student' | student / headman / teacher / lab_staff / admin |
| verified | INTEGER DEFAULT 0 | Подтверждён (0/1) |
| verified_by | INTEGER | Кто подтвердил (ID админа/лаборанта) |
| full_name | TEXT | Полное имя |
| dept | TEXT | Кафедра |
| group_id | TEXT | ID группы |
| created_at | TEXT | Дата создания |

### overrides (личные изменения пользователя)
| Колонка | Тип | Описание |
|---------|-----|----------|
| id | INTEGER PRIMARY KEY AUTOINCREMENT | |
| user_id | INTEGER | ID пользователя |
| target_date | TEXT | Дата изменения (YYYY-MM-DD) |
| action | TEXT | cancel / replace / add |
| old_subject | TEXT | Старый предмет |
| old_time | TEXT | Старое время (HH:MM) |
| new_subject | TEXT | Новый предмет |
| new_time | TEXT | Новое время |
| new_loc | TEXT | Новое место |
| new_type | TEXT | Новый тип |
| new_teacher | TEXT | Новый преподаватель |
| week_end | TEXT | Дата автоочистки (YYYY-MM-DD) |

### group_overrides (групповые изменения)
| Колонка | Тип | Описание |
|---------|-----|----------|
| id | INTEGER PRIMARY KEY AUTOINCREMENT | |
| created_by | INTEGER | Кто создал (ID пользователя) |
| group_id | TEXT | ID группы |
| target_date | TEXT | Дата изменения |
| action | TEXT | cancel / replace / add |
| old_subject | TEXT | Старый предмет |
| old_time | TEXT | Старое время |
| new_subject | TEXT | Новый предмет |
| new_time | TEXT | Новое время |
| new_loc | TEXT | Новое место |
| new_type | TEXT | Новый тип |
| new_teacher | TEXT | Новый преподаватель |
| week_end | TEXT | Дата автоочистки |
| created_at | TEXT | Дата создания |

### snapshots
| Колонка | Тип | Описание |
|---------|-----|----------|
| user_id | INTEGER | ID пользователя |
| ev_key | TEXT | Ключ события |
| title | TEXT | Название |
| ev_date | TEXT | Дата события |
| ev_time | TEXT | Время события |
| loc | TEXT | Место |
| type | TEXT | Тип события |

### lab_schedule
| Колонка | Тип | Описание |
|---------|-----|----------|
| id | INTEGER PRIMARY KEY AUTOINCREMENT | |
| lab_user_id | INTEGER | ID лаборанта |
| week_start | TEXT | Начало недели (YYYY-MM-DD) |
| day_of_week | INTEGER | День недели (0-4) |
| time_from | TEXT | Время начала |
| time_to | TEXT | Время окончания |
| is_absent | INTEGER DEFAULT 0 | Отсутствует (0/1) |
| note | TEXT | Примечание |

### lab_bookings
| Колонка | Тип | Описание |
|---------|-----|----------|
| id | INTEGER PRIMARY KEY AUTOINCREMENT | |
| user_id | INTEGER | ID студента |
| group_id | TEXT | ID группы студента |
| date | TEXT | Дата записи (YYYY-MM-DD) |
| time_from | TEXT | Время начала |
| time_to | TEXT | Время окончания |
| note | TEXT | Примечание |
| created_at | TEXT | Дата создания |

### rooms
| Колонка | Тип | Описание |
|---------|-----|----------|
| room_id | TEXT PRIMARY KEY | ID аудитории |
| room_name | TEXT | Название аудитории |
| building_id | TEXT | ID корпуса |
| building_name | TEXT | Название корпуса |

### extra_sources
| Колонка | Тип | Описание |
|---------|-----|----------|
| id | INTEGER PRIMARY KEY AUTOINCREMENT | |
| user_id | INTEGER | ID пользователя |
| source_entity_id | TEXT | ID источника (группа/преподаватель) |
| source_label | TEXT | Метка источника |
| subject | TEXT | Предмет |

### dept_todo
| Колонка | Тип | Описание |
|---------|-----|----------|
| id | INTEGER PRIMARY KEY AUTOINCREMENT | |
| created_by | INTEGER | Кто создал |
| text | TEXT | Текст задачи |
| done | INTEGER DEFAULT 0 | Выполнено (0/1) |
| created_at | TEXT | Дата создания |
| done_at | TEXT | Дата выполнения |
| done_by | INTEGER | Кто выполнил |
