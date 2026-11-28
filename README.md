# Minutes AI — DZ07 Release 1

Локальный сервис создания стенограммы и протокола из MP3, M4A, MP4 и WebM. Веб-приложение, worker и Media Service работают раздельно. Распознавание использует существующий GigaAM, анализ — KodikRouter. Данные записей хранятся в `data/` и не входят в Git.

## Локальный запуск

1. Заполните `.env` по `.env.example`. Не коммитьте секреты. Для Яндекс Диска требуется OAuth-токен с правом чтения папки `/minutes-ai-run`.
2. Убедитесь, что Docker и внешний сервис ASR доступны, а сеть `ai-run-internal-services` существует.
3. Выполните `docker compose up -d --build` из корня проекта.
4. Откройте [локальный предпросмотр](http://127.0.0.1:8797/). `docker compose ps` должен показать healthy для app и Media Service.

Платный анализ по умолчанию выключен (`LLM_PAID_ENABLED=false`). Его включение требует действующей авторизации расходов, проверенного предела одной попытки в копейках и доступного журнала точного рублёвого списания. Код сверяет расход по request ID через `/v1/usage/activity` до публикации результата. Неизвестное списание блокирует новые вызовы данного scope.

## Тесты

Тесты используют проектный каталог `.runtime/test-scratch`; контейнеру требуется более 256 МиБ свободного места из-за проверки реальных медиафайлов.

```powershell
New-Item -ItemType Directory -Force .runtime/test-scratch | Out-Null
docker build --target test -t dz07-minutes-test:local .
docker run --rm --read-only --mount type=bind,source=C:\_Codex\minutes\.runtime\test-scratch,target=/scratch dz07-minutes-test:local
```

## Эксплуатация

Краткие статусы карточки: получение файла, выделение аудио, распознавание фрагментов, анализ, готовый протокол или ожидание бюджета. TXT доступен после полной транскрибации; DOCX — после проверенного анализа. Для исходного файла установлен срок хранения 48 часов; worker удаляет его по истечении срока. TXT и DOCX удаляются вместе с карточкой. Повторный анализ берёт сохранённый TXT и не запускает ASR.

Канонические требования и ограничения: `docs/tasks/05_TECHNICAL_ASSIGNMENT_R1.md`, `TECH_STACK.md`. План deployment: `docs/deployment/07_DEPLOYMENT_CICD.md`. Публикация и работа на production VPS требуют отдельного решения OWNER для точного Git SHA и операций из утверждённого layout.
