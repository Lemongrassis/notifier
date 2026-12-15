FROM python:3.12-slim
WORKDIR /app
# xvfb — виртуальный экран: браузер для FA работает «с окном», иначе Cloudflare не пускает.
# Бот сам запускает его, когда впервые нужен браузер.
RUN apt-get update && apt-get install -y --no-install-recommends xvfb \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m patchright install --with-deps chromium
COPY bot.py sources.py ./
# /app/data — постоянная папка (на bothost она сохраняется между обновлениями)
ENV DATA_FILE=/app/data/data.json FA_PROFILE_DIR=/app/data/fa-profile \
    PYTHONUNBUFFERED=1 CHECK_MINUTES=5
CMD ["python", "bot.py"]
