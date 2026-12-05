# TG Jam SoundCloud (Telegram Mini App)

Совместное прослушивание музыки из SoundCloud в реальном времени внутри Telegram Mini App (аналог Spotify Jam).
Стек оптимизирован под связку **GitHub -> Render (Free) + UptimeRobot + Neon SQL**.

## Архитектура
- **FastAPI + WebSockets**: синхронизация состояния комнат, очереди и времени трека в RAM (`--workers 1`).
- **aiogram 3 (Webhook)**: команды `/start`, `/new` и добавление треков по ссылкам SoundCloud.
- **yt-dlp + Audio Proxy**: поиск по SoundCloud (`scsearch`), извлечение MP3/HLS потоков и проксирование с поддержкой HTTP `Range` и переписыванием `.m3u8` (без CORS-блокировок).
- **Neon PostgreSQL (`asyncpg`)**: хранение пользователей, избранного и истории треков. Таблицы создаются автоматически при старте.
- **UptimeRobot**: пингует `GET /health` без обращения к БД, удерживая Render активным и позволяя Neon засыпать при простое.

## Быстрый деплой на Render
1. Загрузите файлы репозитория на GitHub.
2. Создайте базу данных в **Neon** (регион `eu-central-1` / Frankfurt) и скопируйте **Pooled connection string**.
3. В **Render** выберите *New -> Blueprint* (или *Web Service*) и подключите ваш GitHub-репозиторий.
4. Задайте переменные окружения в Render (`Environment`):
   - `BOT_TOKEN` — токен от `@BotFather`
   - `DATABASE_URL` — строка подключения из Neon
   - `WEBAPP_URL` — итоговый URL вашего сервиса Render (например, `https://tg-jam-soundcloud.onrender.com`)
   - `WEBHOOK_SECRET` — любая длинная случайная строка
5. В `@BotFather` настройте Mini App (`/newapp` или кнопку меню) на ваш `WEBAPP_URL`.
6. В **UptimeRobot** создайте HTTP(s)-монитор на `https://<ваш-домен>.onrender.com/health` с интервалом 5 минут.

## Локальный запуск
```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Установите ALLOW_DEV_AUTH=true в .env для теста в обычном браузере
uvicorn app.main:app --reload --port 8000
```
