# DZ07 — Minutes AI
Редакция 0.3 | 27.11.2026

TASK_ID: DZ07-R1
REVISION: 4

Решение OWNER для ревизии 4: платный анализ записей в публичном приложении, включая действия анонимных посетителей, разрешён в scope `INTERACTIVE` без лимита расходов, количества попыток и срока действия. Платные попытки и фактические или неизвестные списания учитываются в журнале. Авторизация `AUTOMATED_TESTS` остаётся отдельной с ранее согласованными ограничениями.
TASK_EXECUTION_MODE: IMPLEMENT_TO_PROD_READY (после проверки DoR)
STATUS: HANDED_OFF / PENDING_VALIDATION
Baseline: 01–04 rev0.2, TECH_STACK rev3, 06_DECISIONS, 07_DEPLOYMENT_CICD. Стандарт 1.16.8; STANDARD_REF подтвердить локально.
## Задание
Реализовать FR01–FR14 по PRD и технической спецификации; создать независимый Media Service если отсутствует совместимый; интегрировать существующий ASR; обеспечить Docker local, публичный CI и автоматический deploy по разрешению OWNER. Не создавать новую ASR модель. R2 вне scope.
## Критерии приёмки
| ID | Проверка | Evidence |
|---|---|---|
| AC01 | MP3/M4A/MP4A/MP4/WebM, корректное определение формата, потоковая загрузка до лимита; отклонение превышений и пустых/битых файлов | pytest + реальный media fixtures, browser test |
| AC02 | Публичная ссылка и OAuth выбор только верхнего каталога; отказ недоступным ссылкам/SSRF | mock + реальный разрешённый API |
| AC03 | Автоматические статусы и переходы, видео extraction, понятные ошибки | Playwright, stage logs |
| AC04 | FFmpeg/FFprobe inventory, install-if-missing, reusable API; независимый клиент и private port | local integration + deployment evidence |
| AC05 | Реальный GigaAM API, границы ≤60с/8МиБ, VAD и overlap, нет пропусков из-за сегментации | manifest, annotated boundary comparison |
| AC06 | 120 мин, целевой ≤12ч, 1 CPU/2GB, отсутствие OOM и деградации соседних сервисов | measured VPS report (разрешённое испытание) |
| AC07 | Kill/restart на разных этапах, продолжение с checkpoint; повторная доставка без duplicate | failure-injection tests |
| AC08 | LLM JSON, пять разделов + обсуждение, нет выдуманных решений/ответственных/сроков; prompt injection не исполняется | эталонные тексты, mock + real budget-approved evaluation |
| AC09 | Карточка, DOCX и TXT, mobile/desktop, скачивание актуальной версии | Playwright + docx parse |
| AC10 | Повторный анализ с инструкцией после TTL без ASR, TXT unchanged; при ошибке старый DOCX сохранён | integration + artifact hashes |
| AC11 | Удаление карточки отменяет jobs/cleanup; TTL 48ч включая media copies; cloud marker сохраняется | clock-controlled tests, file inventory |
| AC12 | Scanner baseline, новые при выключении, стабильность, no-repeat даже после удаления/изменения файла, backoff и видимый интервал | mock + real OAuth test |
| AC13 | Публичный доступ по HTTPS без регистрации и аутентификации по решению OWNER. Любой посетитель видит все записи, скачивает TXT и DOCX и может удалить любую запись. CSRF/XSS/SSRF, аутентификация внутренних сервисов, секреты и данные исключены из Git | HTTPS smoke без credentials, скачивание и удаление синтетической записи, negative tests, secret scan, network checks |
| AC14 | Docker local, existing ASR network, dependency parity, no changes to shared model | compose integration evidence |
| AC15 | push/PR Checks: тест новой функции, сборка пакета и Docker startup, fail blocks CD | GitHub run URLs + SHA |
| AC16 | OWNER-triggered exact SHA deploy, first install/reuse media, backup/migrations, post-deploy and rollback; повтор без переустановки исправного сервиса | deploy logs, dry-run/isolated rollback, actual postdeploy after authorization |
| AC17 | Лицензии/lockfiles, инструкции OAuth/операции, independent review/QA evidence, final local commit | docs/evidence/ + SHA |
| AC18 | Ledger расходов scopes, retries, unknown charges, запрет неподтверждённых расходов | sanitized ledger tests and report |
## Must Not Change
Другие проекты, ASR model/service/config, чужие токены и Docker network, глобальный Git/ACL, исходники Яндекс Диска; системные настройки вне утверждённого deployment layout. Не передавать медиа внешним сервисам; не публиковать реальные данные. Не изменять согласованную функциональность и prompt policy без revision.
## Выполнение
После утверждения layout и DoR Codex VALIDATED, немедленно Secrets & Budget Gate (имена/пути без значений, физические попытки/стоимость по scopes). Lead/Developer/Reviewer/QA, автономный цикл тестов и исправлений. Обязательные AC FAIL/NOT_RUN блокируют готовность; реальные тесты не заменять mock. Для AC16 разделять pre-deploy readiness и post-deploy completion: до разрешения OWNER проверяется пакет/изолированный rollback, реальные production действия только после разрешения; не объявлять production verification заранее. Финальный локальный commit, статус, evidence, ограничения; push/publication отдельно OWNER. После приёмки ретроспектива.
## DoR и автономное продолжение
Требования согласованы. Архитектор утверждает допустимые варианты 11 и карту путей TECH_STACK rev3. Codex проверяет их применимость read-only до VALIDATED: GIT_ROOT, STANDARD_REF, ресурсы, API, версии, пути/порты, права и лицензии. PoC — часть реализации после gate, а не требование готового результата до валидации. Если инфраструктура соответствует утверждённым границам, продолжать самостоятельно. Если не соответствует, не расширять пути/права, адресно эскалировать. Не требовать штатного возврата отчёта архитектору. Применять 10_EXECUTION_AND_DEPLOY_GATES.md для разграничения pre-deploy и post-deploy доказательств. Полный scope AC01–AC18 сохраняется.
