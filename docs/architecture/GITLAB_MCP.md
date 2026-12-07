# GitLab MCP

`gitlab-mcp` читает данные из GitLab.com и GitLab Self-Managed через REST API v4. Доступ определяется правами токена в GitLab.

| Инструменты | Данные |
| --- | --- |
| `gitlab_list_projects`, `gitlab_get_project` | Проекты, поиск по имени, основная ветка. |
| `gitlab_list_issues`, `gitlab_get_issue` | Issues проекта, фильтр по состоянию, чтение по `iid`. |
| `gitlab_list_merge_requests`, `gitlab_get_merge_request` | Merge requests, фильтр по состоянию, чтение по `iid`. |
| `gitlab_list_pipelines`, `gitlab_get_pipeline` | Статусы пайплайнов, фильтр по `ref`, чтение по `pipeline_id`. |
| `gitlab_get_file` | Файл UTF-8 до 256 КиБ по `file_path` и `ref`. По умолчанию используется основная ветка. |

Передавайте в `project` числовой ID или путь вида `group/subgroup/project`. Списки возвращают `items` и `next_page`. Поле `per_page` принимает от 1 до 50, по умолчанию 20. Для следующей страницы передайте `next_page` в `page` с исходными фильтрами.

[GitLab REST API](https://docs.gitlab.com/api/rest/) · [Repository files API](https://docs.gitlab.com/api/repository_files/)

## Подключение в Portal

1. Запустите `docker compose up -d --build gitlab-mcp`. В сети Compose зарегистрируйте `http://gitlab-mcp:8080/mcp` как MCP-провайдер. Локальная проверка доступна на `http://127.0.0.1:8022/healthz`. Производственный образ называется `mcp-gitlab:${APP_IMAGE_TAG}`.
2. Создайте отдельный источник данных и привяжите его к MCP-провайдеру через `access_via_instance_id`. В URL источника укажите `https://gitlab.com` или HTTPS-адрес внутреннего GitLab. Поддерживаются префикс установки и явный суффикс `/api/v4`. Для внутреннего центра сертификации смонтируйте PEM-файл в контейнер и укажите его путь в `GITLAB_CA_BUNDLE`.
3. На источнике данных сохраните пользовательские учётные данные с `auth_type=token`, полем `token` и областью доступа GitLab `read_api`. Токен передаётся GitLab в заголовке `PRIVATE-TOKEN`. Для уже выданного OAuth access token поддерживается `auth_type=bearer` с полем `token` или `access_token`. [GitLab REST API authentication](https://docs.gitlab.com/api/rest/authentication/)
4. Выполните discovery, проверьте указанную для операций классификацию `risky`, опубликуйте коллекцию и привяжите её к агенту. Эта классификация ограничивает выбор учётных данных вызывающим пользователем Portal, поскольку даже чтение может раскрывать приватный код и обсуждения.

Сервер получает токен GitLab через [общий MCP-коннектор](MCP_CREDENTIAL_FLOW.md#подключение-нового-mcp-сервера) при каждом вызове инструмента. Исходящий HTTPS-адрес определяется URL источника, который вернул брокер. Для discovery достаточно адреса провайдера. При локальной настройке включите брокер на стороне API.
