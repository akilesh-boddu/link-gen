import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("link-gen")

ROOT = Path(__file__).resolve().parent
HISTORY = ROOT / ".deployments"
HISTORY.mkdir(exist_ok=True)
DEFAULT_REPO_URL = "https://github.com/akilesh-him/abyss"
_configured_repo = os.getenv("SOURCE_REPO", "").strip()
if _configured_repo.rstrip("/").removesuffix(".git").lower() == "https://github.com/akilesh-boddu/slipstream-fr":
    _configured_repo = ""
REPO_URL = _configured_repo or DEFAULT_REPO_URL
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "")
WISP_URL = os.getenv("WISP_URL", "")
BUILD_TIMEOUT = int(os.getenv("BUILD_TIMEOUT_SECONDS", "1800"))
DEPLOY_TIMEOUT = int(os.getenv("DEPLOY_TIMEOUT_SECONDS", "600"))
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
lock = threading.Lock()
security = HTTPBasic()
app = FastAPI(title="Repository Link Generator")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def normalize_repo_url(value: str) -> str:
    value = value.strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("https", "http") or parsed.netloc.lower() not in ("github.com", "www.github.com"):
        raise ValueError("Use a GitHub repository URL, such as https://github.com/owner/repository")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2 or any(part in (".", "..") for part in parts[:2]):
        raise ValueError("The repository URL must include an owner and repository name.")
    owner, name = parts[:2]
    if name.endswith(".git"):
        name = name[:-4]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise ValueError("That GitHub repository URL is not valid.")
    return f"https://github.com/{owner}/{name}.git"


def auth(credentials: HTTPBasicCredentials = Depends(security)):
    if not ADMIN_PASSWORD or not secrets.compare_digest(credentials.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="Invalid admin password", headers={"WWW-Authenticate": "Basic"})
    return True


def clean_output(value: str, env: dict | None = None) -> str:
    for key, secret in (env or {}).items():
        if secret and (key.endswith("_TOKEN") or key.endswith("_PASSWORD") or key.endswith("_SECRET")):
            value = value.replace(secret, "[redacted]")
    return value


def run(command, cwd, timeout, env=None):
    log.info("Running: %s", " ".join(command[:3]) + (" ..." if len(command) > 3 else ""))
    result = subprocess.run(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=timeout, check=False)
    output = clean_output(result.stdout or "", env)
    if result.returncode:
        raise RuntimeError((output or "Command failed")[-3500:])
    return output


def slug():
    return "abyss-" + datetime.now(timezone.utc).strftime("%y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def provider_env():
    env = os.environ.copy()
    env["CI"] = "1"
    if PUBLIC_API_URL:
        env["PUBLIC_API_URL"] = PUBLIC_API_URL
    if WISP_URL:
        env["WISP_URL"] = WISP_URL
    return env


def deploy_surge(dist, name, env):
    token = env.get("SURGE_TOKEN", "").strip()
    if not token:
        raise RuntimeError("SURGE_TOKEN is missing")
    output = run(["npx", "--yes", "surge", str(dist), name + ".surge.sh", "--token", token],
                 dist.parent, DEPLOY_TIMEOUT, env)
    return {"provider": "Surge", "url": "https://" + name + ".surge.sh", "log": output[-500:]}


def deploy_cloudflare(dist, name, env):
    token = env.get("CLOUDFLARE_API_TOKEN", "").strip()
    account = env.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    project = env.get("CLOUDFLARE_PROJECT", "").strip()
    if not token or not account:
        raise RuntimeError("CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID are required")
    if not project:
        config = dist.parent / "wrangler.jsonc"
        if config.is_file():
            match = re.search(r'"name"\s*:\s*"([a-z0-9-]+)"', config.read_text(encoding="utf-8"))
            project = match.group(1) if match else ""
    project = project or "abyss"
    check = subprocess.run(["npx", "--yes", "wrangler", "pages", "project", "list"],
                           cwd=dist.parent, env=env, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=90)
    if project not in (check.stdout or ""):
        run(["npx", "--yes", "wrangler", "pages", "project", "create", project, "--production-branch", "main"],
            dist.parent, 120, env)
    output = run(["npx", "--yes", "wrangler", "pages", "deploy", str(dist),
                  "--project-name", project, "--branch", name], dist.parent, DEPLOY_TIMEOUT, env)
    urls = re.findall(r"https://[A-Za-z0-9._-]+\.pages\.dev", output)
    if not urls:
        raise RuntimeError("Cloudflare deploy finished but did not return a Pages URL. " + output[-1000:])
    return {"provider": "Cloudflare Pages", "url": urls[-1], "log": output[-500:]}


def ensure_wasmer(env):
    binary = shutil.which("wasmer", path=env.get("PATH"))
    if binary:
        return binary
    installer = "curl -sSfL https://get.wasmer.io | sh"
    run(["sh", "-lc", installer], ROOT, 300, env)
    candidates = [Path.home() / ".wasmer" / "bin" / "wasmer", Path.home() / ".local" / "bin" / "wasmer"]
    for candidate in candidates:
        if candidate.is_file():
            env["PATH"] = str(candidate.parent) + os.pathsep + env.get("PATH", "")
            return str(candidate)
    binary = shutil.which("wasmer", path=env.get("PATH"))
    if not binary:
        raise RuntimeError("Wasmer CLI installation completed but the executable was not found.")
    return binary


def deploy_wasmer(work, name, env):
    token = env.get("WASMER_TOKEN", "").strip()
    if not token:
        raise RuntimeError("WASMER_TOKEN is missing")
    manifest = work / "wasmer.toml"
    if not manifest.is_file():
        raise RuntimeError("The source repository does not contain wasmer.toml.")
    manifest_text = manifest.read_text(encoding="utf-8")
    package_match = re.search(r'(?m)^name\s*=\s*"([^"]+)"', manifest_text)
    if not package_match:
        raise RuntimeError("Could not read the package name from wasmer.toml.")
    namespace, _, package_name = package_match.group(1).partition("/")
    app_owner = env.get("WASMER_OWNER", namespace).strip()
    app_name = env.get("WASMER_APP_NAME", package_name or "abyss-cc").strip()
    # Wasmer publishes package versions. A unique patch component makes every
    # scheduled run a distinct version even though each run starts from a fresh clone.
    version = f"2.0.{int(datetime.now(timezone.utc).timestamp())}"
    if re.search(r'(?m)^version\s*=\s*"[^"]+"', manifest_text):
        manifest_text = re.sub(r'(?m)^version\s*=\s*"[^"]+"',
                               f'version = "{version}"', manifest_text, count=1)
    else:
        raise RuntimeError("wasmer.toml is missing its package version.")
    manifest.write_text(manifest_text, encoding="utf-8")
    app_config = work / "app.yaml"
    if not app_config.is_file():
        raise RuntimeError("The source repository must include app.yaml with its Wasmer app identity.")
    binary = ensure_wasmer(env)
    output = run([binary, "deploy", "--non-interactive"], work, DEPLOY_TIMEOUT, env)
    versioned = re.findall(r"https://[A-Za-z0-9.-]+\.id\.wasmer\.app", output)
    app_urls = re.findall(r"https://[A-Za-z0-9._-]+\.wasmer\.app", output)
    url = versioned[-1] if versioned else (app_urls[-1] if app_urls else "")
    if not url:
        raise RuntimeError("Wasmer deploy finished but no app URL was found in its output. " + output[-1200:])
    return {"provider": "Wasmer Edge", "url": url, "stable_url": app_urls[-1] if app_urls else None,
            "version": version, "log": output[-500:]}


def deploy_all(repo_url=None):
    source = normalize_repo_url(repo_url or REPO_URL)
    if not lock.acquire(blocking=False):
        raise RuntimeError("A deployment is already running. Wait for it to finish.")
    started = datetime.now(timezone.utc).isoformat()
    record = {"id": slug(), "source_repo": source, "started": started, "status": "building", "results": []}
    try:
        with tempfile.TemporaryDirectory(prefix="link-gen-") as temp:
            work = Path(temp) / "source"
            env = provider_env()
            run(["git", "clone", "--depth", "1", source, str(work)], Path(temp), 300, env)
            run(["npm", "ci", "--no-audit", "--no-fund"], work, BUILD_TIMEOUT, env)
            if (work / "package.json").is_file():
                package = json.loads((work / "package.json").read_text(encoding="utf-8"))
                scripts = package.get("scripts", {})
                if "test" in scripts:
                    run(["npm", "test"], work, BUILD_TIMEOUT, env)
                if "build" in scripts:
                    run(["npm", "run", "build"], work, BUILD_TIMEOUT, env)
            dist = work / "dist"
            if not dist.is_dir() or not any(dist.iterdir()):
                raise RuntimeError("Build finished but dist/ is missing or empty. The repository must produce a non-empty dist/ folder.")
            record["status"] = "deploying"
            jobs = {
                "Surge": lambda: deploy_surge(dist, record["id"], env),
                "Cloudflare Pages": lambda: deploy_cloudflare(dist, record["id"], env),
                "Wasmer Edge": lambda: deploy_wasmer(work, record["id"], env),
            }
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = {pool.submit(fn): provider for provider, fn in jobs.items()}
                for future in as_completed(futures):
                    provider = futures[future]
                    try:
                        record["results"].append(future.result())
                    except Exception as exc:
                        log.exception("%s deployment failed", provider)
                        record["results"].append({"provider": provider, "error": clean_output(str(exc), env)[-1800:]})
        successes = sum("url" in result for result in record["results"])
        record["status"] = "complete" if successes == 3 else ("partial" if successes else "failed")
    except subprocess.TimeoutExpired as exc:
        record["status"] = "failed"
        record["error"] = f"Timed out after {exc.timeout} seconds while running a deployment command."
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = str(exc)[-3000:]
        log.exception("Build/deployment failed")
    finally:
        record["finished"] = datetime.now(timezone.utc).isoformat()
        (HISTORY / (record["id"] + ".json")).write_text(json.dumps(record, indent=2), encoding="utf-8")
        lock.release()
    return record


@app.get("/")
def home():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "configured": bool(ADMIN_PASSWORD)}


@app.post("/api/deploy")
def create_deployment(_: bool = Depends(auth)):
    return deploy_all()


@app.get("/api/history")
def history(_: bool = Depends(auth)):
    records = []
    for path in sorted(HISTORY.glob("*.json"), reverse=True)[:20]:
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return records


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
