# Бот с заданиями и выводом подарками

1. Создай бота в @BotFather.
2. `pip install -r requirements.txt`
3. `BOT_TOKEN=... ADMIN_ID=твой_id python bot.py`
4. Добавь бота админом в канал рекламодателя (иначе подписку не проверить).
5. `/addtask @channel https://t.me/channel 100` (100 = сколько подписчиков купили)
6. `/topup 100` пополняет звёзды бота, `/stats` показывает долг юзерам и баланс, `/deltask 1` отключает задание.

Настройки наград лежат в начале bot.py. База: bot.db, делай бэкапы.

## DarkBoost
1. Подключи бота в кабинете DarkBoost, скопируй API-ключ (Бот → Интеграция).
2. Запуск: добавь `DARKBOOST_KEY=...` и `DARKBOOST_SECRET=...`.
3. Webhook: `https://твой-домен/darkboost/webhook` (HTTPS через nginx/Caddy на порт 8080). Без него отписки не отслеживаются.
4. Перед запуском проверь на их sandbox, что в ответе /tasks/check есть поле `rewarded` (ответ пишется в лог).
