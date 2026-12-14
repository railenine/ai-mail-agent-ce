#!/usr/bin/env bash
set -euo pipefail

# The native picker writes configuration immediately. Keep inference paused until
# the owner confirms the newly saved settings, including on later model changes.
docker exec hermes-mail /opt/hermes/.venv/bin/python -c '
from pathlib import Path
Path("/opt/data/.mail-provider-enabled").unlink(missing_ok=True)'
docker restart hermes-mail >/dev/null
docker exec -it hermes-mail hermes model
docker exec hermes-mail /opt/hermes/.venv/bin/python -c '
from pathlib import Path
from ruamel.yaml import YAML
config = YAML(typ="safe").load(Path("/opt/data/config.yaml"))
model = config.get("model", {})
if not isinstance(model, dict) or not model.get("default") or not model.get("provider"):
    raise SystemExit("В профиле ещё не сохранены провайдер и модель.")
print("Сохранённая модель:", model["default"], "Провайдер:", model["provider"])'
echo 'Провайдеру передаётся контекст запросов, а при включённом фоновом анализе — и фрагменты рабочей почты для изучения терминов.'
read -r -p 'Начать обработку рабочей переписки этой моделью? Введите ДА: ' choice
if [[ "$choice" != ДА ]]; then
    echo 'Обработка почты приостановлена до подтверждения.'
    exit 0
fi
docker exec hermes-mail touch /opt/data/.mail-provider-enabled
docker restart hermes-mail >/dev/null
for ((i=0; i<75; i++)); do
    status=$(docker inspect -f '{{.State.Health.Status}}' hermes-mail)
    case "$status" in
      healthy) echo 'Hermes готов к работе.'; exit 0 ;;
      unhealthy) break ;;
    esac
    sleep 2
done
echo 'Hermes не прошёл проверку запуска. Проверьте конфигурацию провайдера.' >&2
exit 1
