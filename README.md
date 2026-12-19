# Kot Free Stars: бот заданий со звёздами

Задания: MGram (первым) → DarkBoost → свои. Звёзды сразу на баланс. Вывод: заявка уходит тебе и в канал выплат с юзернеймом, подарок отправляешь ты вручную и жмёшь «Отправил».

## Переменные на хостинге (название и значение в разных полях)
| Название | Значение |
|---|---|
| BOT_TOKEN | токен бота |
| ADMIN_ID | 69161199799 (только этот ID видит админку и команды) |
| MGRAM_API_KEY | ключ из @mgram (скрин «Как подключить API»), только сюда, в чат не слать |
| PUBLIC_URL | https://bot-1797318368-1420-kot-stars.bothost.tech |
| PAYOUT_CHANNEL | @юзернейм канала выплат (бот админ канала) |
| REQUIRED_CHANNEL | @юзернейм канала обязательной подписки (необязательно) |
| DATA_DIR | /app/data |
| PORT | 8080 |
Необязательные: DARKBOOST_KEY, DARKBOOST_SECRET, SUPPORT_USERNAME, BOT_USERNAME, MGRAM_WEBHOOK_SECRET.

## Проверка
`/myid` (кто ты для бота), `/mgram_test` (отвечает ли MGram), `/mgram_webhook` (отписки), `/status`.

## Команды админа
`/admin` панель, `/xpanel` награды и настройки, `/profit` прибыль, `/payouts` заявки на вывод, `/payout номер done|cancel`, `/nfts`, `/nft номер цена|done|no`, `/user`, `/give`, `/partner`, `/export`, `/addtask @канал ссылка 100`, `/deltask`, `/topup`, `/cancel`.
