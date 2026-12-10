# Квиз-бот «Лампочки Ильича»

Telegram-бот **@damisul_chhk_bot**: задаёт вопросы ЧГК в группе, принимает ответы
свободным текстом, поздравляет угадавшего и сразу задаёт следующий вопрос, ведёт счёт.

## Режим работы

- Окно рассылки: **10:00–20:30** по Уфе (UTC+5). Внутри окна в чате всегда висит
  ровно один вопрос — это «конвейер»:
  - верный ответ → «✅ Верно, @user! +1 очко» и **сразу** следующий вопрос;
  - 30 минут без верного ответа → бот публикует **правильный ответ** и сразу
    задаёт новый вопрос;
  - новый вопрос не начинается позже 20:00, чтобы последний раунд закрылся до 20:30;
  - после 20:30 бот молчит до 10:00 следующего дня.
- Ответ — любое сообщение в чате (бот должен быть **админом группы**, иначе Telegram
  отдаёт ему только реплаи на его сообщения).
- Сверка: нормализация (регистр, ё→е, пунктуация) + сравнение по словам с поправкой
  на морфологию (`шоколадная` ≈ `шоколадной`) + нечёткое сравнение (порог 0.88).
  «Лишние» слова и опечатки прощаются, чужие ответы — нет.
- `/top` — таблица счёта (всем), `/next` — заменить вопрос (всем), `/help` — справка.

## Команды

| Команда | Кто | Что делает |
|---|---|---|
| `/top` | все | таблица счёта |
| `/next` | все | закрыть текущий вопрос с показом ответа и задать другой (не срабатывает на вопросе младше 10 секунд и вне окна) |
| `/help` | все | справка со списком команд |
| `/pause` | админы группы | пауза: текущий вопрос закрывается с показом ответа, новые не задаются; **сама снимается в ближайшие 10:00** |
| `/resume` | админы группы | снять паузу и сразу задать вопрос (если окно открыто) |
| `/stop` | админы группы | остановить бота: вопрос закрывается, новые не задаются до `/start` |
| `/start` | админы группы | запустить снова (снимает стоп и паузу) |
| `/quiz` | админы группы | задать вопрос немедленно |
| `/skip` | админы группы | закрыть текущий вопрос с показом ответа |

Админ определяется двумя способами: id из `QUIZBOT_ADMINS` **или** статус
`creator`/`administrator` в самой группе (проверяется через `getChatMember`), так что
любой админ чата может управлять ботом без правки конфига.

Стоп и пауза — «мягкие»: процесс не завершается (иначе команду `/start` некому было бы
принять), бот просто перестаёт писать и хранит состояние в SQLite, поэтому переживает
перезапуск контейнера.

Меню команд в клиенте: всем показываются `/top`, `/next` и `/help`, админам группы — весь набор.
Обновить меню (например, после добавления бота в группу):

```bash
python3 bot.py --set-commands
```

## Настройки (переменные окружения / `.env`)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `QUIZBOT_TOKEN` | — | токен бота от BotFather (обязателен) |
| `QUIZBOT_CHAT` | `-1001966488076` | id группы |
| `QUIZBOT_START` | `10:00` | первый вопрос дня |
| `QUIZBOT_END` | `20:30` | после этого бот молчит |
| `QUIZBOT_WINDOW` | `1800` | секунд на ответ |
| `QUIZBOT_FUZZY` | `0.88` | порог нечёткого сравнения |
| `QUIZBOT_ADMINS` | `1526118176` | кому доступны `/quiz`, `/skip` |
| `QUIZBOT_DB` | `<каталог бота>/quizbot.db` | путь к SQLite (в контейнере `/data/…`) |
| `QUIZBOT_QUESTIONS` | `<каталог бота>/questions.json` | база вопросов |

Если у хоста нет прямого доступа к `api.telegram.org`, стандартный `urllib` сам берёт
прокси из окружения: достаточно задать `HTTPS_PROXY=http://host:port` (в `.env`
контейнера или в юните systemd) — код менять не нужно. SOCKS без сторонних пакетов
не поддерживается.

## Запуск в podman (рекомендуется)

Образ собирается из `Dockerfile` (python:3.12-alpine, зависимостей нет, запуск от
непривилегированного uid 10001, состояние в томе `/data`). Токен **не** попадает в
образ — `.env` исключён через `.dockerignore` и передаётся в рантайме.

```bash
cd /путь/к/quizbot            # здесь Dockerfile, bot.py, questions.json, compose.yaml, .env
podman build -t localhost/quizbot:1.0 .

# вариант 1: compose
podman-compose up -d          # или: docker compose up -d
podman logs -f quizbot

# вариант 2: без compose
podman volume create quizbot-data
podman run -d --name quizbot --restart=always \
  --env-file .env -e QUIZBOT_DB=/data/quizbot.db \
  -v quizbot-data:/data \
  localhost/quizbot:1.0
```

Автозапуск после перезагрузки (rootless podman) — юнит systemd:

```bash
podman generate systemd --new --name quizbot --files
mkdir -p ~/.config/systemd/user && mv container-quizbot.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now container-quizbot
loginctl enable-linger $USER     # чтобы работало без активного логина
```

Обновление после правок `bot.py` или `questions.json`:

```bash
podman build -t localhost/quizbot:1.0 . && podman restart quizbot
```

Резервная копия счёта — это том с SQLite:

```bash
podman cp quizbot:/data/quizbot.db ./quizbot-backup.db
```

## Сборка образа на GitHub (Actions → GHCR)

Репозиторий уже готов к публикации: `.github/workflows/ci.yml` на каждый push в `master`
и на теги `v*` прогоняет `--selftest` + проверку синтаксиса + скан на утёкший токен, и
собирает мультиарх-образ (`linux/amd64,linux/arm64`) в **GHCR**:
`ghcr.io/<владелец>/<репозиторий>:latest` и `:sha-xxxxxxx`.

Один раз залить репозиторий (`.env` и `*.db` в `.gitignore`, токен в образ не попадает):

```bash
cd /путь/к/quizbot
# вариант с gh CLI:
gh repo create quizbot --private --source=. --remote=origin --push
# вариант вручную: создать пустой репозиторий на github.com, затем
git remote add origin git@github.com:<владелец>/quizbot.git && git push -u origin master
```

Забрать образ на хосте с podman:

```bash
# если пакет в GHCR сделан публичным (Settings → Packages → Change visibility):
podman pull ghcr.io/<владелец>/quizbot:latest

# если приватный — нужен PAT с правом read:packages:
echo "$GHCR_PAT" | podman login ghcr.io -u <владелец> --password-stdin
podman pull ghcr.io/<владелец>/quizbot:latest

podman run -d --name quizbot --restart=always \
  --env-file .env -e QUIZBOT_DB=/data/quizbot.db \
  -v quizbot-data:/data ghcr.io/<владелец>/quizbot:latest
```

Обновление = новый push в `master` → Actions пересобирает `:latest` → на хосте
`podman pull … && podman restart quizbot` (или systemd-юнит с `--new`).

## Запуск без контейнера (supervisor)

В каталоге лежит `quizbot.supervisor.conf` — если контейнер не нужен:

```bash
cat quizbot.supervisor.conf >> /etc/supervisor/supervisord.conf \
 && supervisorctl reread && supervisorctl update && supervisorctl status quizbot
```

## Проверки

```bash
python3 bot.py --selftest    # база вопросов + логика сопоставления ответов
python3 bot.py --ask         # отправить один вопрос в группу прямо сейчас
```

## Файлы

- `bot.py` — вся логика, только стандартная библиотека Python.
- `questions.json` — 464 вопроса из базы ЧГК (db.chgk.info, срез через датасет
  `dim/what_where_when_50k`). У вопроса: `question`, `answer`, `aliases`, `comment`,
  `source`. Пополнять просто: добавлять объекты с уникальным `id`.
- `Dockerfile`, `.dockerignore`, `compose.yaml` — контейнерный запуск.
- `.env` — токен и настройки (права 600, в образ не попадает).
- `quizbot.db` — SQLite: раунды, счёт, offset апдейтов, использованные вопросы.

## Фильтр базы

При сборке `questions.json` отброшены: дуплеты и блицы, вопросы с раздаточным
материалом/картинками/аудио, многочастные («1. … 2. …»), ответы длиннее 60 знаков.

Дополнительно база вычищена от артефактов выгрузки: у ответов сняты висящие кавычки,
скобки и многоточия, из текстов вопросов убраны ремарки «Ведущему/Чтецу», удалены
вопросы, ответ на которые не выводится из самого текста (чёрный ящик, рисунок) или
потерян в исходных данных.

Целостность базы проверяет `--selftest`: он сообщает об ошибке на пустом ответе,
многоточии в ответе, непарной кавычке, ремарке ведущему в тексте вопроса и на ответе,
который не принимается собственной сверкой.