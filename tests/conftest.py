import os
import tempfile
from pathlib import Path

_test_database_directory = tempfile.TemporaryDirectory(
    prefix="url-shortener-pytest-"
)
os.environ["URL_SHORTENER_DB"] = str(
    Path(_test_database_directory.name) / "url_shortener.db"
)


def pytest_unconfigure(config):
    _test_database_directory.cleanup()
