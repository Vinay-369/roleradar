"""Run the release image in a temporary Compose project using synthetic data."""
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OVERRIDE = """
services:
  app:
    image: ${ROLERADAR_SMOKE_IMAGE:-roleradar:smoke}
    ports: !reset []
    environment:
      JOB_SOURCE_MODE: curated
      JOB_REFRESH_INTERVAL_MINUTES: "0"
      PUBLIC_AGGREGATOR_REFRESH_INTERVAL_MINUTES: "0"
      EMBEDDING_PROVIDER: tfidf
      HF_HUB_OFFLINE: "1"
networks:
  default:
    internal: true
"""


PROBE = """
import httpx
import secrets
with httpx.Client(base_url="http://127.0.0.1:8000", timeout=20, trust_env=False) as client:
    assert client.get("/api/health/ready").raise_for_status().json()["status"] == "ok"
    assert 'id="root"' in client.get("/dashboard").raise_for_status().text
    registration = client.post("/api/auth/register", json={
        "email": "smoke@example.com", "full_name": "Smoke Candidate",
        "password": secrets.token_urlsafe(24),
    }).raise_for_status()
    assert registration.headers["cache-control"] == "no-store"
    client.headers["Authorization"] = "Bearer " + registration.json()["access_token"]
    assert client.get("/api/auth/me").raise_for_status().json()["email"] == "smoke@example.com"
    client.get("/api/intelligence/dashboard").raise_for_status()
"""


def main():
    project = "roleradar-smoke-" + secrets.token_hex(8)
    env = dict(os.environ, JWT_SECRET=secrets.token_hex(32),
               MONGO_INITDB_ROOT_USERNAME="smoke", MONGO_INITDB_ROOT_PASSWORD=secrets.token_hex(24),
               MONGO_DB_NAME="smoke", CLOUD_FALLBACK_API_KEY="synthetic-smoke-only",
               CORS_ORIGINS='["http://localhost:8000"]')
    with tempfile.TemporaryDirectory() as folder:
        override = Path(folder) / "smoke.yml"
        override.write_text(OVERRIDE, encoding="utf-8")
        base = ["docker", "compose", "-p", project, "-f", "docker-compose.prod.yml",
                "-f", "docker-compose.gemini.yml", "-f", str(override)]

        def compose(*args):
            return subprocess.run(base + list(args), cwd=ROOT, env=env, check=True,
                                  text=True)

        compose("config", "--quiet")
        try:
            compose("up", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "150")
            compose("exec", "-T", "app", "python", "-c", (
                "import os; from app.core.config import get_settings; s=get_settings(); "
                "assert os.getuid()!=0 and not s.DEBUG and s.ENV=='production'; "
                "assert s.CLOUD_FALLBACK_API_KEY=='synthetic-smoke-only'; "
                "assert 'CLOUD_FALLBACK_API_KEY' not in os.environ"
            ))
            compose("exec", "-T", "app", "python", "-c", PROBE)
            print("Production Compose smoke checks passed.")
        except subprocess.CalledProcessError:
            compose("logs", "--tail", "40", "app")
            raise
        finally:
            # The random project owns only this test's containers and volumes.
            compose("down", "--volumes")


if __name__ == "__main__":
    main()
