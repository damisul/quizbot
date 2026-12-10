# Квиз-бот для группы: Python 3.12, только стандартная библиотека — зависимостей нет.
FROM python:3.12-alpine

LABEL org.opencontainers.image.title="lampochki-quizbot" \
      org.opencontainers.image.description="ЧГК-викторина в Telegram-группе: вопросы, ответы текстом, счёт" \
      org.opencontainers.image.version="1.0"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    QUIZBOT_DB=/data/quizbot.db \
    QUIZBOT_START=10:00 \
    QUIZBOT_END=20:30 \
    QUIZBOT_WINDOW=1800

WORKDIR /app
COPY bot.py questions.json README.md ./

RUN adduser -D -u 10001 -h /app quizbot \
 && mkdir -p /data \
 && chown -R quizbot:quizbot /data /app

USER quizbot
VOLUME ["/data"]

# Проверка живости: процесс в long polling — достаточно, что файл БД открывается.
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD python -c "import os,sqlite3; sqlite3.connect(os.environ['QUIZBOT_DB']).execute('select 1')"

CMD ["python", "bot.py"]