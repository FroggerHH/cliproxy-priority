# cliproxy-priority

Пользовательская служба для CLIProxyAPI 8.1.17. Выбирает приоритет для новых сеансов Codex. Работает через Management API на 127.0.0.1:8317. Запросы к моделям через неё не проходят. Если служба остановлена, CLIProxy продолжает работать с последними записанными приоритетами.

## Правила выбора

1. При первой регистрации enroll включает активные файловые аккаунты Codex с исходным приоритетом группы или без поля priority. Затем каждый запуск observe и apply автоматически добавляет включённые аккаунты Codex без priority, в том числе после включения ранее отключённой записи. Любое явно заданное число у новой записи, даже 0 или -5, считается ручным выбором. Другие провайдеры и виртуальные записи исключены. Идентификатор записи — SHA-256 от индекса и идентификатора аккаунта.
2. Берём более свежую из двух оценок — наблюдение CLIProxy или локальный кеш. Срок жизни 30 минут, максимум до ближайшего сброса. Для отсутствующих данных запрашиваем usage через сам CLIProxy. Временная ошибка откладывает следующую попытку на 15 минут. Для недоступных аккаунтов не запрашиваем usage. После HTTP 403 от chatgpt.com внешние проверки прекращаются до ручного resume-probes. Проверьте маршрутизацию и причину отказа перед возобновлением.
3. Главный критерий — ближайший час UTC, в котором сбрасывается недельный лимит. При совпадении сравниваем четверти часа UTC пятичасового сброса. Это сознательный компромисс с точностью до секунды. В одной группе действует штатный round-robin. Уровни от исходного приоритета +1 до +N, больше значит предпочтительнее. При одинаковых исходных -5 и пяти разных сроках получаются 0, -1, -2, -3, -4.
4. Неизвестная квота получает исходный приоритет, исчерпание любого окна — на единицу ниже. Если нет подтверждённых доступных квот, возвращаем всей группе исходное значение. Встроенные cooldown и failover остаются за CLIProxy. Включённая session-affinity удерживает текущие диалоги, поэтому распределение активных запросов может отличаться от расчёта.
5. Пишем только изменившийся priority. Перед каждым PATCH повторно читаем аккаунт, затем проверяем результат. API не предоставляет транзакцию на весь пул или условную запись. Между чтением и PATCH возможна гонка. Для ручной настройки предварительно остановите таймер. Обнаруженное постороннее изменение пропускаем и сообщаем о нём в журнале.

Состояние и незавершённое намерение записи сохраняются через fsync и атомарную замену в ~/.local/state/cliproxy-priority/state.json. После сбоя допустимы только старое и ожидаемое значения. Параллельные запуски исключает flock. При повреждении состояния автоматической перерегистрации нет. Не удаляйте файл при активном управлении.

## Проверка и обновление

Нужны Python 3.13+, uv, rsync, SSH и пользовательский systemd. На сервере проверено с Python 3.14 и uv 0.13.13. Единственная прямая зависимость времени выполнения — HTTPX (BSD-3-Clause). Служба запускает установленную точку входа без доступа к реестру пакетов.

```sh
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked mypy
uv run --locked pytest
uv build --no-sources
./deploy.sh HOST
```

Сценарий обновляет зарегистрированную установку, проверяет systemd и запускает plan. Он не меняет ключи и не перезапускает CLIProxy. Для первого развёртывания перенесите src, pyproject.toml, uv.lock и systemd в ~/.local/share/cliproxy-priority и выполните на сервере следующие шаги.

## Первая установка

Ключ управления имеет полные административные права. Файл ~/.config/cliproxy-priority/management-key должен принадлежать пользователю службы и иметь режим 0600. CLIProxy хранит в конфигурации только хеш. Если доступен исходный ключ, можно записать его в этот файл и пропустить весь следующий блок.

Для отдельного ключа один раз выполните блок ниже. Дополнительный MANAGEMENT_PASSWORD разрешает сетевое управление даже при allow-remote=false. Применяйте только при допустимом сетевом доступе к панели. В этом варианте отдельный пароль также находится в окружении процесса CLIProxy. Доступ к нему ограничивается правами пользователя ОС. При удалении env-файла CLIProxy сможет запуститься с прежним ключом. Для смены ключа нужны согласованная замена обоих файлов и перезапуск прокси в паузе между запросами.

```sh
set -eu
cd ~/.local/share/cliproxy-priority
umask 077
mkdir -p ~/.config/cliproxy-priority ~/.config/systemd/user/cli-proxy-api.service.d
python3 - <<'PY'
from pathlib import Path
import secrets
folder = Path.home() / ".config/cliproxy-priority"
key = secrets.token_urlsafe(48)
with (folder / "management-key").open("x") as f:
    f.write(key + "\n")
with (folder / "cli-proxy.env").open("x") as f:
    f.write("MANAGEMENT_PASSWORD=" + key + "\n")
PY
install -m 644 systemd/priority.conf ~/.config/systemd/user/cli-proxy-api.service.d/
systemctl --user daemon-reload
systemctl --user restart cli-proxy-api.service
```

Регистрация и запуск выполняются отдельно. Вместо -5 укажите общий исходный приоритет группы. Проверьте состав и квоты после observe перед запуском apply.

```sh
cd ~/.local/share/cliproxy-priority
uv sync --locked --no-dev --no-editable
systemd-analyze --user verify systemd/*.service systemd/*.timer
install -m 644 systemd/*.service systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
.venv/bin/cliproxy-priority enroll --baseline=-5
.venv/bin/cliproxy-priority observe
```

```sh
systemctl --user start cliproxy-priority.service
systemctl --user enable --now cliproxy-priority.timer
```

Таймер запускается вместе с cli-proxy-api.service. Первая проверка через 20 секунд, затем через пять минут после завершения предыдущей. Служба oneshot обычно находится в состоянии inactive между проверками. Прокси не зависит от успешного выполнения проверок.

## Эксплуатация

```sh
cd ~/.local/share/cliproxy-priority
.venv/bin/cliproxy-priority plan
systemctl --user list-timers cliproxy-priority.timer
journalctl --user -u cliproxy-priority.service -n 30
```

plan читает локальный Management API без запросов к провайдеру и изменений приоритетов. observe обновляет кеш, apply применяет расчёт. В журнале проценты означают расход, reset_in — оставшиеся минуты. При ошибке отдельных аккаунтов остальные могут обновиться. Проверяйте сводку managed, fresh, changed и код завершения. Если после обновления CLIProxy пропали наблюдения, проверьте формат quota.signals и совместимость служебного endpoint usage.

## Откат и изменение состава

```sh
systemctl --user disable --now cliproxy-priority.timer
systemctl --user stop cliproxy-priority.service
cd ~/.local/share/cliproxy-priority
.venv/bin/cliproxy-priority restore
```

restore возвращает исходный приоритет зарегистрированным аккаунтам, включая отключённые, сохраняя статус отключения. Пропущенные и вручную изменённые записи требуют сверки. Для автоматически добавленных записей restore снимает приоритет через PATCH с null. На версии 8.1.17 в JSON при этом остаётся null, в Management API поле отсутствует. История хранит эффективный числовой приоритет (0 при отсутствии). Повторный enroll для новых подписок не нужен. При первой записи состояние v1 обновляется до v2. Перед возвратом к старой программе выполните restore новой версией и восстановите резервную копию состояния v1. Для отзыва дополнительного ключа после отката удалите только установленный priority.conf, выполните daemon-reload и перезапустите CLIProxy в паузе. Затем удалите два файла ключа.

## Наблюдение и история

Команда `status` показывает управляемые записи, подробный разбор решений даёт `plan`, `history` печатает последние наблюдения без имён аккаунтов, `doctor` сверяет состав credential-пула и свежесть квот.

История хранится в `~/.local/state/cliproxy-priority/history.sqlite3`. В ней нет email, токенов или имён файлов. Она предназначена для анализа сгорающих лимитов и проверки алгоритма. Базу можно удалить после остановки таймера.

```sh
cliproxy-priority status
cliproxy-priority history
cliproxy-priority doctor
cliproxy-priority plan
```

## Согласованные настройки CLIProxyAPI

На сервере применены и проверены конфигурационные значения:

```yaml
routing:
  strategy: round-robin
  session-affinity: true
  session-affinity-ttl: 4h
  session-affinity-subagents: false
  session-affinity-rebind-on: any
  retry:
    request-retry: 1
    max-retry-credentials: 0
    max-retry-interval: 30
  cooldown:
    save-cooldown-status: true
upstream:
  codex:
    stream-bootstrap-buffering: true
    stream-bootstrap-timeout: 20s
```

В `~/.codex/config.toml` клиента включён `supports_websockets = true`. Постоянный debug CLIProxy отключён. Текущие и дочерние сессии не принудительно переводятся на новую подписку: session affinity сохраняет уже выбранный аккаунт, а перегрузка остаётся поводом для failover.

История не является источником маршрутизации. Это намеренно. Сначала нужно накопить измерения, затем отдельно менять политику и сравнивать её с фактом.

## Почему bootstrap ограничен 20 секундами

Буферизация начала потока позволяет заменить ответ при server_is_overloaded, пока клиент ещё не получил содержательный вывод. Таймаут 20 секунд ограничивает задержку заголовков при зависшем upstream. После этого окна поздняя ошибка передаётся клиенту без повторной генерации.
