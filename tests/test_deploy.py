from pathlib import Path
import re

ROOT = Path(__file__).parent.parent
COMPOSE = (ROOT / "deploy" / "docker-compose.yml").read_text()


def test_compose_pulls_the_published_image():
    assert "image: ghcr.io/yinoni/verilays:latest" in COMPOSE
    assert "build:" not in COMPOSE


def test_env_example_reaches_the_compose_store():
    dsn = re.search(r"^VERILAYS_DSN=(.*)$", (ROOT / ".env.example").read_text(), re.M).group(1)
    assert dsn == "postgresql://verilays:verilays@postgres:5432/verilays"
    assert "POSTGRES_USER: verilays" in COMPOSE
    assert "POSTGRES_PASSWORD: verilays" in COMPOSE
    assert "POSTGRES_DB: verilays" in COMPOSE


def test_readme_downloads_files_that_exist():
    urls = re.findall(r"raw\.githubusercontent\.com/yinoni/verilays/main/(\S+)", (ROOT / "README.md").read_text())
    assert "deploy/docker-compose.yml" in urls
    for path in urls:
        assert (ROOT / path).exists(), path
