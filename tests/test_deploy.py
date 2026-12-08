from pathlib import Path
import re

ROOT = Path(__file__).parent.parent
COMPOSE = (ROOT / "deploy" / "docker-compose.yml").read_text()


def test_compose_pulls_the_published_image():
    assert "image: ghcr.io/yinoni/verilays:latest" in COMPOSE
    assert "build:" not in COMPOSE


def test_worker_reaches_the_compose_store():
    assert "VERILAYS_DSN: postgresql://verilays:verilays@postgres:5432/verilays" in COMPOSE
    assert "POSTGRES_USER: verilays" in COMPOSE
    assert "POSTGRES_PASSWORD: verilays" in COMPOSE
    assert "POSTGRES_DB: verilays" in COMPOSE
    assert "VERILAYS_DSN" not in (ROOT / ".env.example").read_text()


def test_compose_refuses_to_start_without_verilays_postgres():
    assert "VERILAYS_POSTGRES: ${VERILAYS_POSTGRES:?" in COMPOSE


def test_readme_downloads_files_that_exist():
    urls = re.findall(r"raw\.githubusercontent\.com/yinoni/verilays/main/([^\s)]+)", (ROOT / "README.md").read_text())
    assert "deploy/docker-compose.yml" in urls
    for path in urls:
        assert (ROOT / path).exists(), path
