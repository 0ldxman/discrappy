# Eclipse Lore 0.1 / MCP 0.6

Надстройка над установленным Scan 0.1 (MCP 0.5). Репозиторий `0ldxman/Eclipse-Protocol-Lore` (ветка main) остаётся **единственным источником утверждённого канона**. Приложение получает только возможность читать его. GitHub API и платный AI API не нужны.

## 1. Создать специальный SSH deploy key на хосте Ubuntu

Выполнять на сервере `ubuntu@omvnic`, не внутри code-server:

```bash
install -d -m 700 "$HOME/.config/discrappy-lore"
test -f "$HOME/.config/discrappy-lore/id_ed25519" || ssh-keygen -t ed25519 -N '' -C "discrappy-lore-readonly" -f "$HOME/.config/discrappy-lore/id_ed25519"
chmod 600 "$HOME/.config/discrappy-lore/id_ed25519"
cat "$HOME/.config/discrappy-lore/id_ed25519.pub"
```

Если ключ уже создан для этого репозитория, не перезаписывать его. Публичный ключ (строка с ssh-ed25519) добавить в GitHub:
https://github.com/0ldxman/Eclipse-Protocol-Lore/settings/keys

Add deploy key → Title: Discrappy Lore → Key: содержимое **.pub**. Галочку **Allow write access НЕ включать**.
Приватный файл без .pub не передавать в чат, не коммитить и не класть в папку сборки Docker.

Официальный публичный host key GitHub:
https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints

```bash
printf '%s\n' 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' > "$HOME/.config/discrappy-lore/known_hosts"
chmod 600 "$HOME/.config/discrappy-lore/known_hosts"
ssh-keygen -lf "$HOME/.config/discrappy-lore/known_hosts"
```

Отпечаток должен совпасть с официальным: SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU. Если GitHub в будущем сменит ключ, использовать новый только после проверки официальной документации. Не отключать StrictHostKeyChecking.

Проверка (должен вывести SHA ветки main):
```bash
GIT_SSH_COMMAND="ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 -i $HOME/.config/discrappy-lore/id_ed25519 -o UserKnownHostsFile=$HOME/.config/discrappy-lore/known_hosts" git ls-remote git@github.com:0ldxman/Eclipse-Protocol-Lore.git refs/heads/main
```

## 2. Сборка

Скопировать из архива в корень исходников `~/projects/discrapp`:
- `lore_reader.py`, `lore_index.py`, `lore_tools.py`;
- `mcp_server.py` (заменить версию 0.5);
- `requirements-lore.txt` и `Dockerfile.lore` (новые отдельные файлы);
- при желании тесты.

Остальные модули не менять. Dockerfile.lore основан на Dockerfile репозитория Discrappy, добавлены git, openssh-client и зависимости лора. Если у тебя есть свои изменения Dockerfile, сравни их и при необходимости перенеси в Dockerfile.lore. Существующий Dockerfile не перезаписывается.

```bash
cd ~/projects/discrapp
df -h /
sudo docker build -f Dockerfile.lore -t discrappy:mcp-local .
```

На локальном Linux x86_64/Python 3.12 проверена LadybugDB 0.24.1 из PyPI. Драйвер содержит нативный код; на другой архитектуре нужно проверять доступность совместимого колеса и сборку. PyYAML 6.0.3. SQLite FTS5 уже предоставляется Python, отдельная СУБД для текста не нужна.

## 3. Portainer: добавить в существующий discrapp-mcp

В существующий список environment и volumes (не заменять их целиком):
```yaml
services:
  discrapp-mcp:
    # ...прежний image, command, OAuth, Discord, сети и остальные настройки...
    environment:
      ECLIPSE_LORE_SSH_KEY: /run/lore-ssh/id_ed25519
      ECLIPSE_LORE_KNOWN_HOSTS: /run/lore-ssh/known_hosts
      ECLIPSE_LORE_REFRESH_SECONDS: "300"
      ECLIPSE_LORE_LBUG_MEMORY_MB: "128"
    volumes:
      - eclipse-chronology:/data/eclipse-chronology
      - /home/ubuntu/.config/discrappy-lore/id_ed25519:/run/lore-ssh/id_ed25519:ro
      - /home/ubuntu/.config/discrappy-lore/known_hosts:/run/lore-ssh/known_hosts:ro
```

Верхнеуровневый volume eclipse-chronology должен остаться прежним. Ключи монтировать **только** в discrapp-mcp, не во frontend/web. Убедиться, что пути существуют на Docker-хосте. Не добавлять новых портов или прокси-маршрутов. Не публиковать базу или SSH ключи. MCP по-прежнему защищён существующим OAuth.

Обновить существующий стек в Portainer без pull из registry (pull_policy: never), пересоздать контейнер. Проверить:
```bash
sudo docker image inspect discrappy:mcp-local --format '{{.Id}}'
sudo docker inspect discrapp-mcp --format '{{.Image}}'
sudo docker logs --tail 30 discrapp-mcp
sudo docker exec nginx_proxy-app-1 nginx -t && sudo docker exec nginx_proxy-app-1 nginx -s reload
curl -i https://discrappy.bot.omc.root.sx/.well-known/oauth-authorization-server
```
ID образов должны совпасть, metadata HTTP 200. Повторно авторизоваться через существующий OAuth при необходимости, обновить список инструментов. Не сбрасывать OAuth callback.

## 4. Первый живой тест

В обычном чате с Eclipse Protocol MCP:

> Вызови eclipse_ping и проверь ECLIPSE-MCP-READY-0.6. Вызови lore_index_status. Затем lore_refresh. Покажи статус, фактический commit SHA, число узлов и связей, ошибки. Если индекс готов, вызови lore_search query="Revolution", entity_type="story_unit", затем lore_get entity_id="eclipse-act-3-part-1" и lore_neighbors entity_id="eclipse-act-3-part-1", depth=2, relation_kinds=["PARENT_UNIT"]. Ни Discord, ни GitHub не изменяй.

Если после последнего утверждённого коммита больше не добавлялись заметки, ожидаем **13 узлов, 8 связей**, без ошибок. Revolution должен найти соответствующий узел, соседние узлы — Act III, Part II Revelation и Eclipse Protocol. Любое отличие нужно проверить по фактическому commit SHA.

## 5. Как работает

- Читает Git main через read-only SSH, хранит неглубокую bare-копию в /data/eclipse-chronology/lore/git. Никаких checkout, push, hooks.
- Индексирует только .md внутри 01 - Канон, не рабочие заметки, вложения, шаблоны, Bases и настройки Obsidian.
- Не загружает содержимое Discord. Из свойств строит типизированные связи, из ссылок в тексте — MENTIONS (это не утверждение об участии). Извлекает URL источников из тела заметок; не открывает внешние сайты.
- Каждая версия индекса — отдельный файл graph.lbdb (Ladybug) и search.sqlite3 (SQLite FTS5). Полнотекстовый индекс использует Unicode-токены, без платных embeddings; он не понимает семантические синонимы и русские падежи автоматически, используйте aliases и варианты поиска.
- Парсинг/проверка выполняются до обновления. При дублированном ID, неверной дате, неразрешённой или неоднозначной типизированной ссылке, неправильном типе или цикле родительских связей прежний хороший индекс остаётся доступен, с предупреждением и commit SHA. В 019 - Другое неформатированные заметки пропускаются с предупреждением. Простые неизвестные ссылки в тексте — предупреждения, не ошибки.
- При запросе к lore_search/get/neighbors сервер проверит свежесть индекса автоматически (по умолчанию раз в 300 секунд). Это ленивое обновление при использовании, **не постоянный фоновый демон**. lore_refresh позволяет обновить принудительно. Индекс сохраняет текущий и предыдущий снимок, остальные его собственные снимки очищает. Не удалять том.
- Записи выполняет один процесс MCP и только в новых производных локальных снимках. Не подключать Explorer к активному файлу на запись. Веб-визуализация графа будет отдельным шагом.

Инструменты: lore_index_status, lore_refresh, lore_search, lore_get, lore_neighbors. Запросы параметризованы и ограничены (глубина 1–3, до 50 соседей, порции текста). Произвольный Cypher и внешние пути не доступны агенту.

## 6. Проверка разработки

Локальные 32 unittest-теста, включая защищённый MCP, прежние функции, Git snapshot parser, Ladybug persistent query, FTS5 search, graph neighbors и сохранение последнего хорошего индекса при ошибках. Отдельно проверены байты 13 фактических сюжетных заметок из GitHub commit 052a31155b8c16869e045c401760550dbc15bee4, построен граф 13 узлов/8 связей, проверен поиск Revolution и переходы по иерархии. Тест использовал локальный Git fixture; SSH-доступ к приватному репозиторию и Docker на твоём хосте ещё нужно проверить. 0.34 MiB приблизительный размер малого тестового индекса, пиковый RSS процесса ~55 MiB в тестовом сценарии, не гарантия для большого лора.
