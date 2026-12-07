# Outlook MCP

`outlook-mcp` работает с Outlook и Exchange Online через Microsoft Graph v1.0. Для Exchange Server, развёрнутого локально, потребуется отдельная интеграция.

| Инструмент | Действие |
| --- | --- |
| `outlook_list_messages` | Показывает последние письма из «Входящих». `limit` от 1 до 50, по умолчанию 20. Передайте `next_cursor` как `cursor` для следующей страницы. После перезапуска MCP начните с первой страницы. |
| `outlook_get_message` | Читает письмо по `message_id`, включая тело в текстовом формате. |
| `outlook_send_mail` | Отправляет текстовое письмо. Аргументы `to` (массив адресов), `subject`, `body`. `accepted: true` означает, что Graph принял запрос в обработку. Сервер не повторяет отправку автоматически. |

[Список писем в папке](https://learn.microsoft.com/en-us/graph/api/mailfolder-list-messages?view=graph-rest-1.0) · [Чтение письма](https://learn.microsoft.com/en-us/graph/api/message-get?view=graph-rest-1.0) · [Отправка](https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0)

## Подключение в Portal

1. Запустите `docker compose up -d --build outlook-mcp`. Сервис доступен внутри сети Compose по адресу `http://outlook-mcp:8080/mcp`. Для локальной проверки доступен `http://127.0.0.1:8021/healthz`. В production используется образ `mcp-outlook:${APP_IMAGE_TAG}`.
2. Зарегистрируйте URL сервиса как MCP-провайдер. Создайте отдельный источник данных и привяжите его к провайдеру через `access_via_instance_id`. Укажите в URL источника `https://graph.microsoft.com/v1.0/users/<UPN-или-ID>`. Для делегированного токена собственного ящика можно указать `https://graph.microsoft.com/v1.0/me`.
3. Сохраните учётные данные на источнике данных от имени соответствующего пользователя Portal. Все три инструмента публикуются с риском `risky` по умолчанию, поскольку чтение раскрывает содержимое ящика, а отправка создаёт внешнее действие. При этой классификации Portal выбирает только пользовательские учётные данные. После discovery проверьте эффективную классификацию операций, опубликуйте коллекцию и привяжите её к агенту.
4. В локальном окружении включите брокер на стороне API через `MCP_CREDENTIAL_BROKER_ENABLED=true` или `MCP_CREDENTIAL_BROKER_REQUIRED=true`. Если меняете адрес брокера, задайте одинаковые `MCP_CREDENTIAL_BROKER_BASE_URL` и `MCP_CREDENTIAL_BROKER_RESOLVE_PATH` для API и MCP.

## Учётные данные Microsoft Graph

- Для постоянной интеграции Exchange Online используйте `auth_type=oauth` с полями `client_id` и `client_secret`. В окружении сервиса задайте `OUTLOOK_TENANT_ID` равным UUID арендатора Microsoft Entra. Сервер получает access token для `https://graph.microsoft.com/.default` через client credentials. Этот режим использует URL источника с `/users/<UPN-или-ID>`. [Microsoft identity platform](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow)
- Если у вас уже есть токен Microsoft Graph, используйте `auth_type=bearer` с полем `token` (или `access_token` через API). Заменяйте токен в Portal по истечении срока действия.
- Для чтения тела потребуется `Mail.Read`, для отправки — `Mail.Send`. Для режима приложения ограничьте права нужными ящиками в Exchange Online. [Разрешения Microsoft Graph](https://learn.microsoft.com/en-us/graph/permissions-reference) · [Роли приложений Exchange Online](https://learn.microsoft.com/en-us/graph/auth-limit-mailbox-access)

Сервер получает учётные данные из Portal при каждом `tools/call` через [общий MCP-коннектор](MCP_CREDENTIAL_FLOW.md#подключение-нового-mcp-сервера). Адрес ящика берётся из URL источника, возвращённого брокером. `tools/list` доступен без учётных данных Microsoft.
