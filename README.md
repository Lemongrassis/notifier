# Бот ставок YCH + FurAffinity

Бот только читает страницы: ничего не публикует, не ставит и не меняет в аккаунтах.
Раз в 5 минут присылает одну сводку, если появились новые ставки.

## Подготовка
1. В Telegram напиши @BotFather → `/newbot` → получишь токен.
2. Скопируй `.env.example` в `.env` и вставь токен.
3. Для FA: войди в **отдельный** аккаунт FA в браузере → F12 → вкладка
   «Application» (Chrome) / «Хранилище» (Firefox) → Cookies → furaffinity.net →
   скопируй значения `a` и `b` в `.env`. Пароль боту не нужен.

## Запуск на компьютере
    pip install -r requirements.txt
    python -m patchright install chromium
    python bot.py

Потом напиши боту `/start` и присылай ссылки.

## Проверить ссылку без Телеграма
    python bot.py --test https://ych.commishes.com/auction/show/XXXXX/

## Команды в боте
- ссылка — начать следить (аукцион/автор YCH, работа/автор FA)
- `/list` — список
- `/del 2` — убрать пункт
- `/check` — проверить сейчас
