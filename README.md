# NanoCode 1.0.1 Beta

Терминальный ИИ-клиент для Linux и Termux (Android): чат с бесплатным ИИ, создание файлов и проектов обычными словами, режимы Faster / Planner / Worker / Downloader, 12 тем, деревья Thinking и файлов, параллельное создание файлов, команда `/download` и `nanocode dl`.

## Установка

```bash
curl -fsSL https://raw.githubusercontent.com/jarpl-o-pvl/nanocode-improved/main/install.sh | sh
```

Затем откройте новый терминал (или выполните `export PATH="$HOME/.local/bin:$PATH"`) и запустите:

```bash
nanocode
```

Termux: `pkg install python curl`, затем та же команда установки.

## Исходники

Полный исходный код (папка `nanocode/`, скрипты, тесты, скриншоты) лежит в архиве релиза [v1.0.1](https://github.com/jarpl-o-pvl/nanocode-improved/releases/download/v1.0.1/nanocode-1.0.1.tar.gz). Установщик скачивает его сам, если в ветке `main` нет файлов кода.

Удалить: `rm -rf ~/.local/lib/nanocode ~/.local/bin/nanocode`.

Лицензия: MIT.