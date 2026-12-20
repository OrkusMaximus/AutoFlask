# autoFlask — запуск без установки(В АКТИВНОЙ РАЗРАБОТКЕ)

## Быстрый запуск (если Python установлен)
1. Установи зависимости: `pip install -r requirements.txt`
2. Запусти: `python main.py --gui`

## Portable .exe (без установки Python)
1. Установи PyInstaller: `pip install pyinstaller`
2. Собери: `pyinstaller --onefile --windowed --name autoFlask main.py`
3. Готовый файл: `dist/autoFlask.exe` — запускай двойным кликом

## Настройка
- При первом запуске создастся `config.json`
- В GUI настрой порог HP/MP, клавиши (1/2 по умолчанию)
- Сохрани конфиг — при следующем запуске загрузится автоматически
