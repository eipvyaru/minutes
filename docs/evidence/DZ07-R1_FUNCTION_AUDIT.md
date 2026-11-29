# DZ07-R1 — ревизия функций

Дата: 2026-11-28. Основание: FR01–FR14, AC01–AC18, код, 46 локальных Docker-теста и реальный предпросмотр. `PARTIAL` означает, что часть сценария работает, но обязательная приёмка не закрыта. Статус релиза — `BLOCKED`.

| FR | Статус | Проверено | Остаётся |
|---|---|---|---|
| FR01 — файл | PARTIAL | MP3/M4A/MP4/WebM, возобновляемый upload и проверка размера, 46/46 тестов | Большая загрузка и отмена UI |
| FR02 — публичный Яндекс Диск | PARTIAL | API импорта, проверки URL/редиректов и mock-тесты | Реальный импорт по публичной ссылке |
| FR03 — личный Яндекс Диск | PARTIAL | API/UI выбора, пагинация, read-only папка ответила HTTP 200 | Реальный импорт файла через OAuth |
| FR04 — выделение аудио | PARTIAL | FFmpeg/FFprobe, реальные контейнеры форматов; локальный MP3 7198 с обработан за 11.6 с при 0.5 CPU/512 МиБ | Длинное видео на целевом VPS |
| FR05 — ASR | PARTIAL | Реальный GigaAM, 48/48 фрагментов и TXT для 39:57 записи, детерминированное удаление точных повторов на объявленных overlap | Оценка WER и стыков на размеченной записи |
| FR06 — анализ | PARTIAL | Реальная модель вернула схему; точное списание по request ID; DOCX создан; один синтетический prompt-injection сценарий прошёл уточнённые проверки | Расширенный набор эталонов, длинная стенограмма до 120 минут, безопасный постоянный денежный предел |
| FR07 — карточка | PARTIAL | Резюме, разделы, дата/длительность, по одной ссылке TXT/DOCX в HTML | Итоговая мобильная визуальная проверка после последнего изменения |
| FR08 — повторный анализ | PARTIAL | API/UI, уникальные задания, старый DOCX остаётся при ошибке | Реальный повтор после 48 ч, проверка неизменности TXT и атомарной замены DOCX |
| FR09 — удаление | PARTIAL | Tombstone, локальная очистка, outbox Media, компонентные тесты | Kill/restart и облачные гонки в полной цепочке |
| FR10 — сканер | PARTIAL | Baseline/двойное наблюдение, toggle, backoff, mock-тесты | Реальное OAuth наблюдение и восстановление после ошибок |
| FR11 — очередь | PARTIAL | SQLite lease/checkpoint, kill-тесты, атомарные медиа переходы | Полный crash recovery на ASR/LLM/Cloud и временные сбои SQLite bind mount |
| FR12 — CI/CD | PARTIAL | CI workflow и immutable release archive/readiness workflow | GitHub проверка и автоматический CD/rollback |
| FR13 — Media Service | PARTIAL | Отдельный контейнер и API, локальная интеграция | First-deploy install/reuse на VPS |
| FR14 — хранение | PARTIAL | 48-часовой TTL в данных, удаление исходника и карточки | Доказательство строгого срока при длительном занятости worker, production backup/tombstones |

Платный бюджет: `INTERACTIVE` — 2 попытки, 0.77 RUB фактически учтено; `AUTOMATED_TESTS` — 2 попытки, 0.18 RUB. Первая автоматическая проверка имела слишком строгий критерий для упоминания цитаты в обсуждении; вторая подтвердила отсутствие неподтверждённого решения и внедрённой задачи. До согласованного production gate push, CI на GitHub, VPS deployment и rollback не выполнялись. Последний локальный preview показал статус COMPLETED, TXT 57 591 байт и валидный DOCX 38 308 байт. Релиз пока не имеет финального commit SHA.



## Git/release readiness follow-up — 2026-11-29

Новая проверка текущего дерева: Docker regression 67/67; app/media runtime targets собраны и import smoke пройден; deploy shell scripts прошли `bash -n` в Linux container. Логгер перенесён внутрь `minutes` package, query string URL теперь целиком редактируется, worker не прекращает работу при отказе миграции старой платной авторизации, release venv создаётся в конечном immutable пути. У drain timeout явно возвращается предыдущая конфигурация и запускаются остановленные службы.

Ограничение статуса: чистая release wheel установка до финального commit и запуска `prepare-release.sh` ещё не подтверждена. Git remote отсутствует, поэтому GitHub CI/CD не запускались; VPS bootstrap, public HTTPS/Basic Auth, first deployment и production rollback не проверялись. Обязательные AC, требующие GitHub/VPS или реального внешнего импорта/нагрузки, остаются NOT_RUN; статус задачи остаётся BLOCKED, production deployment readiness не заявляется.
Runtime smoke после финальных изменений: app `/readyz` и `/` ответили 200; media `/ready` ответил 200; worker запущен в изолированном контейнере и инициализировал SQLite таблицы `jobs` и `recordings`. Smoke-контейнеры удалены после проверки.

Exact local code commit package verification: `df32ce56f86ef8864bcd07ffe1175e54c142718c`. `prepare-release.sh` в Linux x86_64 собрал wheel, установил все runtime зависимости из wheelhouse в новый venv без сети, проверил imports `minutes.main`, `minutes.worker`, `media_service.main`, затем проверил release manifest. Artifact: `.runtime/artifacts/minutes-df32ce56f86ef8864bcd07ffe1175e54c142718c.tar.gz`, 9 601 546 bytes; SHA256 `842dee5e8a58a38fd67492c6904a2fba5a63a581383b0b5fc554071370f9a128`. Artifact ignored by Git. Это не заменяет GitHub CI, production readiness, TLS/Basic Auth, VPS install/rollback и external integrations; эти AC остаются NOT_RUN.
