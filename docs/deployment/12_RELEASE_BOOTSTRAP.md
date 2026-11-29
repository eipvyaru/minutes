# DZ07-R1 — подготовка автоматического deployment

Этот документ описывает одноразовую подготовку VPS и GitHub protected environment. Он не является разрешением на запись. Все действия выполняются только после решения OWNER для точного release SHA и адресных операций. На 28.11.2026 production не изменялась.

## Перед запуском CD

- DNS `minutes.ai-run.ru` указывает на VPS, TLS-сертификат и ключ доступны в `/etc/letsencrypt/live/minutes.ai-run.ru/` по утверждённой карте.
- Python 3.12, FFmpeg/FFprobe и shared ASR readiness на `127.0.0.1:8796` проверены. Установка FFmpeg и зависимостей, если отсутствуют, требует отдельной адресной авторизации.
- `/etc/minutes/app.env` и `/etc/media-service/app.env` заполнены OWNER и имеют минимальные права. В `app.env` указаны `MINUTES_DATA_DIR=/var/lib/minutes`, локальные адреса Media/ASR, секреты и бюджетные параметры. GitHub секреты не входят в release archive.
- Для первой установки OWNER разрешил начать production с пустой таблицей `paid_attempts`. До запуска worker создать в production действующую авторизацию `INTERACTIVE` для публичного анализа без ограничения суммы, числа попыток и срока. История локальных попыток и неизвестных списаний остаётся в локальном журнале. Авторизацию `AUTOMATED_TESTS` на VPS не создавать: ранее согласованные лимиты и накопленные расходы продолжают учитываться локально. При последующих обновлениях сохранять production-журнал. В production не добавлять переменную `LLM_PAID_ENABLED` как переключатель приложения.
- Проверены свободное место, порт 8798 и текущий SHA `/var/www/minutes/current`. При неизвестном владельце Media на 8798 deployment должен завершиться ошибкой без изменения сервиса.

## Ограниченный SSH приёмник

Для каждой разрешённой публикации оператор записывает в root-owned `staging/tools/approved-release` одну строку `<SHA> <SHA256 архива> <ожидаемый предыдущий SHA|none>`. Digest берётся из проверенного артефакта финального commit. Deploy-пользователь может лишь читать файл. Без этого независимого одобрения приёмник и root helper прекращают работу.

После адресного разрешения создать отдельную учётную запись `minutes-deploy`. Каталог `/var/www/minutes/staging` принадлежит `root:minutes-deploy`, режим `1770`; `/var/www/minutes/staging/tools` принадлежит `root:root`, режим `0755`. Это не даёт deploy-пользователю заменить root-owned helper. Установить из проверенного commit в `tools` файлы `receive-release.sh`, `remote-deploy.sh`, `verify-release.py`, root-owned и с режимами `0755`, `0755`, `0644` соответственно. `receive-release.sh` ограничивает входную команду SHA/digest и размером 256 МиБ; архив проверяется перед активацией. SSH-ключ должен иметь forced command `/var/www/minutes/staging/tools/receive-release.sh` и запреты forwarding/PTY. Sudo разрешает только запуск root-owned `remote-deploy.sh`, который повторно проверяет SHA, digest, текущую ссылку, пути и readiness; аргументы скрипт валидирует самостоятельно. Изменения SSH и sudoers вне layout требуют отдельного разрешения OWNER.

В GitHub `production` environment включить обязательную проверку OWNER. Установить `DZ07_RELEASE_OWNER`, `DZ07_RELEASE_BRANCH`, `DZ07_DEPLOY_HOST`, `DZ07_DEPLOY_USER` в variables, а private SSH key и pinned known_hosts в `DZ07_DEPLOY_SSH_KEY`, `DZ07_DEPLOY_KNOWN_HOSTS` как protected secrets. CI не получает эти секреты. Workflow `release-readiness.yml` требует SHA текущего и предыдущего релиза, успешный push CI и защищённую ветку. Он передаёт только точный проверенный архив через forced SSH command; на VPS выполняется backup SQLite и действующих DOCX, атомарное переключение `current`, health и rollback на предыдущий SHA при ошибке.

## Проверки до разрешения публикации

Сборка архива из локального commit прошла в Linux-контейнере, включая offline install в чистый venv и `verify-release.py`. Синтаксис shell scripts проверен `bash -n`. Реальное создание пользователей, unit-файлов, TLS, SSH bootstrap, системный FFmpeg, GitHub Actions и rollback на VPS ещё не испытаны. Поэтому AC16 остаётся NOT_RUN, а запуск workflow нельзя считать готовым production доказательством.
