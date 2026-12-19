"""Общие настройки тестов: база — во временной папке, без сети и без настоящих токенов."""
import os
import sys
import tempfile

# До импорта модулей бота: storage.py выбирает папку данных при импорте.
os.environ["BOT_DATA_DIR"] = tempfile.mkdtemp(prefix="wb-bot-tests-")
for name in ("USN_RATE", "USN_FIXED_CONTRIB", "USN_EMPLOYEES", "USN_VAT_LIMIT"):
    os.environ.pop(name, None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
