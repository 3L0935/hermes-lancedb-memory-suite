"""LanceDBStore — vector memory using LanceDB with Ollama embeddings.

CRUD, entity extraction, link building, semantic search.
Embeddings via Ollama (nomic-embed-text), local only.
"""

from __future__ import annotations

import errno
import json
import hashlib
from collections import Counter, deque
from contextlib import contextmanager
from functools import wraps
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import numpy as np

from .memory_contract import (
    ContractIssue,
    MemoryContractError,
    MemoryPatch,
    MemoryWrite,
    write_warnings,
    memory_fingerprint,
    parse_content,
    parse_content_parts,
    render_content,
)

try:  # POSIX
    import fcntl
except ImportError:  # Windows has no fcntl; msvcrt provides byte-range locks
    fcntl = None
    import msvcrt

# errno values msvcrt.locking() raises when another handle holds the range.
_LOCK_HELD_ERRNOS = frozenset({errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)})


def _lock_file_exclusive(lock_file) -> None:
    """Block until this process holds the exclusive advisory lock on lock_file.

    POSIX uses flock(). Windows locks byte 0 with msvcrt; LK_LOCK gives up after
    ten one-second retries, so the non-blocking call is retried until it succeeds.
    Only a held lock is retried: any other OSError (bad descriptor, I/O error)
    propagates instead of spinning forever.
    """
    if fcntl is not None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        return
    while True:
        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if error.errno not in _LOCK_HELD_ERRNOS:
                raise
            time.sleep(0.05)


def _unlock_file(lock_file) -> None:
    if fcntl is not None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        return
    lock_file.seek(0)
    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


logger = logging.getLogger(__name__)
STORE_IMPLEMENTATION_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

# Calibrated on audit/repro/retrieval-questions-calibration.json only.
# No-answer extrema at first calibration: cosine distance 0.3072, BM25 12.7287.
# Re-measured 2026-09-12 after the corpus drifted: the highest BM25 among
# questions that must abstain is final-18 at 12.774338, and the lowest among
# questions that must answer is cal-06 at 12.843929. The old 12.75 sat BELOW
# that empty gap, so final-18 leaked a result. 12.80 sits inside the gap,
# slightly low of centre: losing a real answer is a silent failure, while a
# leaking abstention shows up in the metrics. See retrieval-calibration.json.
SEARCH_MAX_COSINE_DISTANCE = 0.30
SEARCH_MIN_BM25_SCORE = 12.80
# The BM25 score is NOT a property of this code alone: identical code, identical
# rows and identical query produce different scores under different lancedb
# versions (measured 2026-09-12: final-18 scored 12.774 under 0.34.0 but 14.398
# under 0.38.0). The threshold above is therefore only valid for the engine it
# was calibrated on, and a silent engine drift would invalidate it without
# changing a single line here. requirements.txt pins lancedb==0.34.0; this
# constant names that engine so a mismatch is reportable instead of silent.
SEARCH_CALIBRATED_ENGINE = "lancedb==0.34.0"
SEARCH_NEIGHBOR_BUDGET = 5
# A memory that this many others declare part_of is a hub. A hub found by a search
# is a table of contents: its children fill the remaining result slots.
HUB_MIN_CHILDREN = 3
SEARCH_DIAGNOSTIC_HISTORY_LIMIT = 100
PROJECTION_MAX_POINTS = 500
CLUSTER_RANDOM_SEED = 42
CLUSTER_LOW_DISCRIMINATION_SHARE = 0.80

_MUTATION_LOCKS: dict[str, threading.RLock] = {}
_MUTATION_LOCKS_GUARD = threading.Lock()


def _mutation_lock_for(db_path: Path) -> threading.RLock:
    key = str(db_path.expanduser().resolve())
    with _MUTATION_LOCKS_GUARD:
        return _MUTATION_LOCKS.setdefault(key, threading.RLock())


def _serialized_mutation(method):
    """Serialize and batch one public mutation for a resolved LanceDB path."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.write_batch():
            return method(self, *args, **kwargs)
    return wrapped


def engine_version() -> str:
    """Return the installed lancedb version, or 'unknown'.

    Read at call time on purpose: the module-level constant would freeze the
    value at import, which is exactly the drift this guards against.
    """
    try:
        import lancedb
        return f"lancedb=={lancedb.__version__}"
    except Exception:  # pragma: no cover - defensive, import is the normal path
        return "unknown"


def engine_calibration_status() -> dict[str, Any]:
    """Report whether the running engine matches the calibrated one.

    The retrieval thresholds are engine-specific, so a mismatch means the
    abstention gate is running on an uncalibrated score. This is reported, not
    enforced: refusing to search would be worse than a wider gate.
    """
    running = engine_version()
    calibrated = SEARCH_CALIBRATED_ENGINE
    return {
        "calibrated_engine": calibrated,
        "running_engine": running,
        "matches": running == calibrated,
    }


class MemoryEmbeddingError(RuntimeError):
    """Retryable failure raised before a strict write or vector search."""

    retryable = True

    def __init__(
        self,
        detail: str = "embedding service returned no usable vector",
        *,
        field: str = "content",
        fix: str = "",
    ):
        self.detail = detail
        self.fix = fix
        message = (
            "search was not run because embedding failed"
            if field == "query"
            else "memory was not written because embedding failed"
        )
        if fix:
            # Agents relay `message` to the user: it has to name the cause and the fix.
            message = f"{message}: {detail}. {fix}"
        self.issue = ContractIssue(
            code="embedding_failed",
            field=field,
            message=message,
            received=detail,
            expected="a non-zero 768-dimensional embedding",
        )
        super().__init__(self.issue.message)

    def to_dict(self) -> dict[str, Any]:
        return self.issue.to_dict()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def ollama_base_url(raw: str | None) -> str:
    """Normalize OLLAMA_HOST the way the Ollama CLI reads it.

    Ollama accepts "127.0.0.1:11434", "0.0.0.0" or "host" with no scheme; used
    verbatim, every embed failed with "missing an http:// protocol". Without a
    scheme, http:// and port 11434 are implied (an explicit scheme keeps its own
    default port, as in Ollama). The wildcard bind address maps to loopback, and
    a trailing slash is dropped.
    """
    value = (raw or "").strip() or "http://localhost:11434"
    implied_scheme = "://" not in value
    parts = urlsplit(f"http://{value}" if implied_scheme else value)
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(parts.hostname or "", parts.hostname or "localhost")
    netloc = f"[{host}]" if ":" in host else host
    port = parts.port or (11434 if implied_scheme else None)
    if port:
        netloc = f"{netloc}:{port}"
    return f"{parts.scheme}://{netloc}{parts.path.rstrip('/')}"


EMBED_URL = ollama_base_url(os.environ.get("OLLAMA_HOST")) + "/api/embed"
# How long Ollama keeps the embedding model loaded after a call. Every search
# embeds its query, so with the default a search after 30 s idle pays the model
# reload (0.8-2 s). Raise it (e.g. 10m, -1) when VRAM/RAM allows; the provider
# sets it from memory.lancedb-suite.embed_keep_alive.
DEFAULT_EMBED_KEEP_ALIVE = "30s"


def current_embed_keep_alive() -> str:
    return os.environ.get("LANCE_EMBED_KEEP_ALIVE", "").strip() or DEFAULT_EMBED_KEEP_ALIVE


_EMBED_CLIENT = None
_EMBED_CLIENT_LOCK = threading.Lock()


def _embed_client():
    """One pooled HTTP client per process: a new connection per call cost ~5 ms."""
    global _EMBED_CLIENT
    if _EMBED_CLIENT is None:
        import httpx
        with _EMBED_CLIENT_LOCK:
            if _EMBED_CLIENT is None:
                _EMBED_CLIENT = httpx.Client(timeout=30)
    return _EMBED_CLIENT


# A stopped local Ollama makes every write fail until someone starts it again. That is
# routine on Windows, where it is a per-user app and not a supervised service.
OLLAMA_START_TIMEOUT = 15.0
# After a failed start, calls fail fast for this long instead of each waiting again.
OLLAMA_START_COOLDOWN = 60.0
_OLLAMA_START_LOCK = threading.Lock()
_ollama_start_failed_at: float | None = None


def _ollama_is_local() -> bool:
    return urlsplit(EMBED_URL).hostname in {"localhost", "127.0.0.1", "::1"}


def _ollama_responds() -> bool:
    try:
        url = EMBED_URL.removesuffix("/api/embed") + "/api/version"
        return _embed_client().get(url, timeout=2).status_code == 200
    except Exception:
        return False


def _run_quiet(command: list[str], env: dict[str, str] | None = None) -> bool:
    """Run a short command; True when it exits 0.

    No pipes: a background app started by the command inherits these handles and
    would keep them open.
    """
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=OLLAMA_START_TIMEOUT,
        check=False,
    ).returncode == 0


def _find_ollama_windows() -> str | None:
    """ollama.exe from the installer's default directory, else from PATH.

    Not shutil.which: on Windows it looks in the current directory first, so an
    ollama.exe planted in a cloned project would be executed.
    """
    directories = [Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        directories.insert(0, Path(local_app_data) / "Programs" / "Ollama")
    for directory in directories:
        executable = directory / "ollama.exe"
        if directory.is_absolute() and executable.is_file():
            return str(executable)
    return None


def _ollama_env() -> dict[str, str]:
    """Only what Ollama needs: never Hermes' provider keys or tokens.

    The server outlives this process, so anything passed here stays readable in its
    environment. PATH and HOME locate the executable and the default models directory;
    OLLAMA_* carries the user's own server settings.
    """
    keep = {"PATH", "HOME", "TMPDIR", "TEMP", "TMP"}
    if sys.platform == "win32":
        keep |= {"USERPROFILE", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "HOMEDRIVE", "HOMEPATH"}
    env = {key: value for key, value in os.environ.items() if key in keep or key.startswith("OLLAMA_")}
    return env


def _spawn_ollama_serve(executable: str) -> bool:
    """Start the server in the background, detached from this process's console."""
    subprocess.Popen(
        [executable, "serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_ollama_env(),
        creationflags=(
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        ),
        start_new_session=True,
    )
    return True


def _launch_ollama_windows(executable: str) -> bool:
    """Start the Windows app, or the bare server when the app does not bring it up.

    `ollama list` is read-only; on Windows the CLI launches the app when the server is
    down, waits 5 s and exits non-zero if it is still down. The app comes first because it
    applies its own settings (models directory). After an unclean stop, though, it can
    keep running without ever starting its server (seen with 0.40.25).
    """
    return _run_quiet([executable, "list"], env=_ollama_env()) or _spawn_ollama_serve(executable)


def _launch_ollama_linux() -> bool:
    """Start Ollama without ever asking for a password. False when nothing was started."""
    systemctl = shutil.which("systemctl")
    if systemctl:
        for scope in (["--user"], []):
            if _run_quiet([systemctl, *scope, "cat", "ollama.service"]):
                # Never `ollama serve` beside an installed service: it would take the
                # port and look for models in another directory.
                return _run_quiet(
                    [systemctl, *scope, "--no-ask-password", "start", "ollama.service"]
                )
    executable = shutil.which("ollama")
    if executable:
        return _spawn_ollama_serve(executable)
    windows_executable = shutil.which("ollama.exe")  # WSL, Ollama installed on Windows
    return bool(windows_executable) and _launch_ollama_windows(windows_executable)


def _launch_ollama() -> bool:
    try:
        if sys.platform == "win32":
            executable = _find_ollama_windows()
            return bool(executable) and _launch_ollama_windows(executable)
        if sys.platform == "linux":
            return _launch_ollama_linux()
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("Starting Ollama failed: %s", error)
    return False


def _start_ollama() -> bool:
    """Start a stopped local Ollama (Windows, Linux, WSL); True once it answers."""
    global _ollama_start_failed_at
    if not _ollama_is_local():
        return False
    with _OLLAMA_START_LOCK:
        if _ollama_responds():  # another thread or the login startup got there first
            return True
        if (
            _ollama_start_failed_at is not None
            and time.monotonic() - _ollama_start_failed_at < OLLAMA_START_COOLDOWN
        ):
            return False
        logger.warning("Ollama is not running; trying to start it")
        deadline = time.monotonic() + OLLAMA_START_TIMEOUT
        launched = _launch_ollama()
        while launched:
            if _ollama_responds():
                _ollama_start_failed_at = None
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        _ollama_start_failed_at = time.monotonic()
        return False


def _embedding_failure(error: Exception, model: str) -> MemoryEmbeddingError:
    """Turn a failed Ollama call into an error that names the cause and the fix."""
    import httpx

    base_url = EMBED_URL.removesuffix("/api/embed")
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        if not _ollama_is_local():
            fix = "Start Ollama on that host or correct OLLAMA_HOST, then retry"
        elif sys.platform == "win32":
            fix = (
                "Automatic start did not work: launch Ollama from the Start menu "
                "(install it from https://ollama.com if it is missing), then retry"
            )
        elif sys.platform == "darwin":
            fix = "Launch the Ollama app, then retry"
        else:
            fix = (
                "Automatic start did not work: run `sudo systemctl enable --now ollama` "
                "(`ollama serve` without systemd; on WSL with Ollama on Windows, launch it "
                "from the Start menu), then retry"
            )
        return MemoryEmbeddingError(f"Ollama is not reachable at {base_url}", fix=fix)
    if isinstance(error, httpx.TimeoutException):
        return MemoryEmbeddingError(
            f"Ollama at {base_url} did not answer in time",
            fix="It may still be loading the model: retry, and restart Ollama if it happens again",
        )
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status == 404:
            return MemoryEmbeddingError(
                f"Ollama has no model named {model}",
                fix=f"Run `ollama pull {model}`, then retry",
            )
        return MemoryEmbeddingError(
            f"Ollama answered HTTP {status}: {error.response.text[:200]}",
            fix="Check the Ollama logs, then retry",
        )
    return MemoryEmbeddingError(f"{type(error).__name__}: {error}")


EMBED_MODEL = os.environ.get("LANCE_EMBED_MODEL", "nomic-embed-text")
# Embedding dimension of the default model; recorded as pipeline metadata so a
# vector written by a different model can be detected instead of silently mixed.
EMBED_DIMENSION = int(os.environ.get("LANCE_EMBED_DIMENSION", "768"))
# Pipeline metadata version. Bump when the embedding pipeline changes shape
# (model, dimension, or the way text is prepared before the call).
EMBED_PIPELINE_VERSION = int(os.environ.get("LANCE_EMBED_PIPELINE_VERSION", "1"))


def embedding_pipeline() -> dict[str, Any]:
    """Describe the embedding pipeline actually in use, read at call time.

    `initialize` writes LANCE_EMBED_MODEL after the module may already have been
    imported, so a module-level constant silently ignored the configured model.
    Reading the environment here keeps the reported metadata and the value sent
    to Ollama in agreement.

    Nomic task prefixes (search_query / search_document) are deliberately NOT
    applied: the Ollama model's own template is `{{ .Prompt }}`, with no task
    instruction slot, so prefixes would be sent as literal text into the
    embedding. Verified against the installed model, not assumed from the
    upstream card.
    """
    return {
        "model": os.environ.get("LANCE_EMBED_MODEL", EMBED_MODEL),
        "dimension": int(os.environ.get("LANCE_EMBED_DIMENSION", str(EMBED_DIMENSION))),
        "version": int(os.environ.get("LANCE_EMBED_PIPELINE_VERSION", str(EMBED_PIPELINE_VERSION))),
        "task_prefixes": "not_applied",
    }


def current_embed_model() -> str:
    """Resolve the model to call right now, not at import time."""
    return embedding_pipeline()["model"]

# Regex patterns that disqualify an entity/tag — paths, key=value, special chars, etc
_TAG_REJECT_PATTERNS = [
    re.compile(r'[/\\]'),                     # path separators
    re.compile(r'^~'),                        # starts with ~
    re.compile(r'^\.'),                       # starts with .
    re.compile(r'%[a-zA-Z]'),                 # %h, %u env-var patterns
    re.compile(r'='),                         # key=value patterns
    re.compile(r'[()[\]{}<>|&$!?*+@#^`~]'), # special chars
    re.compile(r'[^\x00-\x7F]'),              # non-ASCII
    re.compile(r'^[\d_\-.:]+$'),              # pure numbers/symbols
    re.compile(r'\.(py|yaml|yml|toml|json|md|txt|cfg|ini|conf|sh|bash|fish|html|css|js|ts|vue|svelte|go|rs|cpp|c|h|hpp)$', re.IGNORECASE),  # file extensions
]


def _is_valid_tag(tag: str) -> bool:
    """Reject tags that look like paths, key=value, or garbage patterns."""
    if not isinstance(tag, str) or len(tag) < 2:
        return False
    for pat in _TAG_REJECT_PATTERNS:
        if pat.search(tag):
            return False
    return True


# Words that pass _is_valid_tag but are still worthless as tags — French/English
# generic words, adverbs, verbs, noise from code snippet extraction, etc.
_TAG_NOISE_WORDS: set[str] = {
    # French generics
    "toujours", "jamais", "sans", "plus", "rien", "quand", "avant", "peut",
    "chaque", "doit", "chez", "dans", "avec", "cette",
    "couleurs", "contexte", "cible", "solution", "exact", "chercher",
    "envoyer", "ajouter", "fixé", "fixe", "utilise", "connecte", "couvre",
    "contenu", "priorite", "ancien", "nouveaux", "nouveau",
    "discuter", "fonctionne", "accepter", "confirme", "prefere", "evite",
    "adresse", "assigner", "exclure", "prendre",
    "sarcasme", "obligatoire", "applicable", "creer", "simplifie",
    "adapte", "cree", "reecrit", "modes", "recueil",
    "analyse", "plusieurs", "ordre", "sujet", "sujets",
    "pour", "trois", "ouvre", "titre", "pointage",
    "verifier", "prerequis", "matche", "logique",
    "dictionnaire", "raison", "chemin",
    # English generics
    "setup", "clean", "cleanup", "format", "gateway", "worker", "ghost",
    "root", "magic", "pool", "purge", "poll", "mount", "certs",
    "alldata", "register", "frontmatter", "tasks", "works", "types",
    "default", "broad", "deal", "free", "better", "phase", "only",
    "must", "deep", "object", "stop", "file",
    "access", "score", "scoring", "drive", "sync", "links", "liens",
    "query", "search", "profile", "button", "bouton", "boutons",
    "prev", "next", "back", "home", "page", "list", "view",
    "code", "data", "info", "text", "type", "name", "mode",
    "button", "input", "field", "form", "value", "total",
    "menu", "tab", "tag", "tags", "hover", "click",
    "todo", "note", "notes", "book", "file", "files",
    "left", "right", "top", "bottom", "item", "items",
    "select", "delete", "update", "create", "read", "write",
    "main", "base", "side", "open", "close", "show",
    "account", "manage", "change", "added", "removed",
    "server", "client", "local", "remote", "live", "beta",
    "sample", "test", "demo", "prod",
    "source", "target", "input", "output",
    "check", "auto", "manual", "this", "docs", "script",
}


def _select_tags(entities: list[str]) -> list[str]:
    """Pick curated tags from entities — tech keywords, project names, acronyms.
    Filters out generic noise words (French/English adverbs, verbs, generic nouns).
    Returns max 5 tags, prioritizing tech keywords then meaningful names.
    """
    project_re = re.compile(r'^[A-Z][a-z]+[A-Z]')  # Multi-Capital CamelCase
    acro_re = re.compile(r'^[A-Z]{3,}$')            # ALL CAPS acronyms

    scored = []
    for e in entities:
        if len(e) < 3:
            continue
        e_lower = e.lower()
        if e_lower in _TAG_NOISE_WORDS:
            continue

        # Score: tech keywords highest, project names next, acronyms last
        if e_lower in _TECH_KEYWORDS:
            score = 3
        elif project_re.match(e) and len(e) >= 5:
            score = 2
        elif acro_re.match(e):
            score = 2
        else:
            score = 1  # keep it but lower priority

        scored.append((score, e))

    # Sort by score desc, then by length desc (longer = more specific)
    scored.sort(key=lambda x: (-x[0], -len(x[1])))
    return [e for _, e in scored[:5]]


_STOP_ENTITIES: set[str] = {
    "projet", "projets", "game", "games", "plugin", "plugins",
    "dll", "framework", "cache", "build", "config", "tools",
    "tool", "service", "services", "stack", "support", "app",
    "apps", "mod", "mods", "repo", "repos", "git", "github",
    "url", "cli", "gui", "ui", "ux", "system", "custom",
    "install", "compile", "outils", "map", "maps", "path",
    "go", "code", "type", "notes", "usage", "version", "api",
    "site", "bash", "lib", "vue", "description", "overview",
    "true", "init", "max", "session", "status", "false", "liste",
    "recents", "tous", "vite", "pas", "main", "new", "fix",
    "up", "down", "back", "name", "id", "set", "get", "run",
    "use", "make", "port", "local", "default", "base",
}

_TECH_KEYWORDS: set[str] = {
    # Langages
    "python", "rust", "c++", "c++17", "c++20", "c++23", "c", "typescript",
    "javascript", "js", "ts", "golang", "go-lang", "lua", "gdscript",
    "bash", "sh", "shell", "html", "css", "sql", "kotlin", "java",
    # Outils
    "git", "github", "docker", "podman", "kubernetes", "k8s",
    "vscode", "zed", "neovim", "nvim", "vim", "intellij", "clion",
    "obsidian", "notion", "linear", "jira", "notion",
    "alacritty", "kitty", "wezterm", "tmux", "zellij",
    "fish", "bash", "zsh", "nushell",
    "chocolatey", "winget", "brew", "pip", "cargo", "npm", "yarn",
    "gcc", "clang", "llvm", "cmake", "make", "ninja",
    "gdb", "lldb", "valgrind", "perf", "htop", "btop",
    "ripgrep", "rg", "fd", "bat", "eza", "jq", "yq",
    "curl", "wget", "httpie",
    # Frameworks
    "fastapi", "flask", "django", "svelte", "react", "vue",
    "nextjs", "nuxt", "sveltekit", "tailwind", "bootstrap",
    "pytorch", "tensorflow", "jax", "transformers",
    "bepinex", "harmony", "mono", "net48", "net472",
    # OS
    "linux", "arch", "cachyos", "ubuntu", "debian", "fedora",
    "windows", "macos", "wsl", "wayland", "x11",
    "niri", "hyprland", "kde", "gnome", "plasma", "i3", "sway",
    "systemd", "docker", "podman",
    # Hardware
    "amd", "nvidia", "intel", "ryzen", "threadripper",
    "7900xt", "7900xtx", "4090", "5090", "5070",
    "steamdeck", "rogally", "legion",
    # Media / Gaming
    "beyondallreason", "bar", "bo3", "blackops3",
    "godot", "unity", "unreal", "unrealengine",
    "steam", "proton", "wine", "lutris", "heroic",
    "obs", "ffmpeg", "ffprobe", "gimp", "kdenlive",
    "spotify", "deezer", "tidal", "yt-dlp", "youtube",
    # AI / LLM
    "ollama", "lancedb", "hermes", "openai", "anthropic",
    "claude", "gpt", "llama", "deepseek", "mistral",
    "qwen", "gemma", "phi", "nomic", "nomic-embed-text",
    "gguf", "transformers", "sentence-transformers",
    # Cloud / Hosting
    "hetzner", "aws", "gcp", "azure", "ovh",
    "cloudflare", "vercel", "netlify",
    # Réseau
    "nginx", "caddy", "apache", "traefik",
    "cloudflare", "tailscale", "wireguard", "openvpn",
    "pi-hole", "adguard",
}

# Valid categories (old + new)
VALID_CATEGORIES = {
    "user_pref", "project", "tech", "correction", "fact",
    "decision", "insight", "reference", "pattern", "question",
}

VALID_RELATION_TYPES = {
    "part_of", "depends", "requires", "runs_on", "connects_to",
    "uses", "extends", "supersedes", "invalidates", "contradicts",
}

_MEMORY_ID_RE = re.compile(
    r"(?:[0-9a-f]{8}-[0-9a-f]{3}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)

CONFLICT_REGISTRY_RESOLVED_LIMIT = max(
    0, int(os.environ.get("LANCEDB_CONFLICT_RESOLVED_LIMIT", "1000"))
)


def canonical_subject(content: str) -> str:
    """Return the normalized Domain:Subject key from a memory body."""
    first = (content or "").strip().split(None, 1)[0] if (content or "").strip() else ""
    return first.rstrip(":,.;").lower() if ":" in first else ""


def _sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def is_canonical_memory_id(value: Any) -> bool:
    """Return whether value is a generated 12-character ID or canonical UUID."""
    return isinstance(value, str) and _MEMORY_ID_RE.fullmatch(value) is not None


def _require_memory_id(value: Any, field: str = "memory_id") -> str:
    if is_canonical_memory_id(value):
        return value
    raise MemoryContractError(ContractIssue(
        code="invalid_memory_id",
        field=field,
        message="memory ID must use a canonical repository format",
        received=value,
        expected="a generated 12-character lowercase ID or a lowercase UUID",
    ))


def _require_relation_ids(relations: list[Any]) -> None:
    for relation in relations:
        candidate = relation.to_dict() if hasattr(relation, "to_dict") else relation
        if isinstance(candidate, dict) and candidate.get("target_id"):
            _require_memory_id(candidate["target_id"], "target_id")


def _conflict_key(memory_a_id: str, memory_b_id: str, claim_key: str) -> str:
    """Return a stable logical key for a memory pair and normalized claim key."""
    import hashlib

    pair = sorted((str(memory_a_id), str(memory_b_id)))
    raw = "\x1f".join((pair[0], pair[1], str(claim_key).casefold()))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def route_search_mode(query: str) -> str:
    """Choose a local retrieval strategy using cheap deterministic rules."""
    text = (query or "").strip()
    lower = text.lower()
    lexical_markers = ("exact", "verbatim", "littéral", "literal")
    if (
        (len(text) >= 2 and text[0] == text[-1] == '"')
        or is_canonical_memory_id(lower)
        or re.search(r"(?:^|\s)(?:~/|/)[^\s]+", text)
        or any(re.search(rf"(?<!\w){re.escape(marker)}(?!\w)", lower) for marker in lexical_markers)
    ):
        return "lexical"
    graph_markers = (
        "related", "relation", "connected", "connects", "linked", "links",
        "depends", "dependency", "part of", "requires", "uses",
        "relié", "relie", "relation", "connecté", "connecte", "dépend",
        "depend", "dépendance", "dependance", "nécessite", "necessite",
    )
    if any(re.search(rf"(?<!\w){re.escape(marker)}(?!\w)", lower) for marker in graph_markers):
        return "graph"
    return "hybrid"


_CLAIM_PATTERN = re.compile(
    r"(?<![\w.-])([A-Za-z][A-Za-z0-9_.-]*)\s*=\s*"
    r"(\"[^\"]*\"|'[^']*'|[^\s]+)"
)


def extract_claims(content: str) -> dict[str, str]:
    """Extract explicit key=value claims for conservative conflict checks."""
    from decimal import Decimal, InvalidOperation
    import unicodedata

    claims = {}
    for key, raw_value in _CLAIM_PATTERN.findall(content or ""):
        key = unicodedata.normalize("NFKC", key).casefold()
        if key == "tier":
            continue
        value = raw_value.strip("\"' ,.;")
        value = " ".join(unicodedata.normalize("NFKC", value).split()).casefold()
        if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", value):
            try:
                number = Decimal(value)
                if number.is_finite():
                    value = format(number.normalize(), "f")
                    if value == "-0":
                        value = "0"
            except InvalidOperation:
                pass
        if value:
            claims[key] = value
    return claims

# ---------------------------------------------------------------------------
# Entity extraction
# ---------------------------------------------------------------------------


def _clean_entity(e: str) -> str:
    """Normalize entity for comparison."""
    return e.strip().rstrip(".,;:!?)").lower()


def extract_entities(text: str) -> list[str]:
    """Extract entities from text using keyword + regex patterns."""
    if not text:
        return []
    entities: set[str] = set()
    lower = text.lower()

    # 1. Tech keywords — skip ultra-short (≤2 chars) to avoid substring noise
    for kw in _TECH_KEYWORDS:
        if len(kw) < 3:
            continue
        if kw in lower:
            entities.add(kw)

    # 2. CamelCase / TitleCase words (skip domain prefix and stop list)
    words = text.split()
    start = 1 if words and ":" in words[0] else 0
    for w in words[start:]:
        clean = _clean_entity(w)
        if not clean or len(clean) < 3:
            continue
        if clean in _STOP_ENTITIES:
            continue
        if re.match(r"^[A-Z][a-z]+[A-Z]", w) or re.match(r"^[a-z]+[A-Z]", w):
            entities.add(clean)
        if re.match(r"^[A-Z][a-z]{2,}", w) and len(w) >= 4:
            entities.add(clean)

    # 3. Numbers with units or version suffixes
    for token in lower.split():
        if re.match(r"^\d+(\.\d+)*[a-z]?$", token) and 3 <= len(token) <= 10:
            entities.add(token)

    # 4. Words in ALL CAPS (acronyms) — 3+ chars
    for w in words:
        clean = _clean_entity(w)
        if len(clean) >= 3 and clean.isalpha() and clean.isupper() and clean not in _STOP_ENTITIES:
            entities.add(clean)

    # Filter out tags that look like paths or garbage before returning
    return sorted(e for e in entities if _is_valid_tag(e))


# ---------------------------------------------------------------------------
# LanceDBStore
# ---------------------------------------------------------------------------


def _select_entity_links(signatures: dict[str, set[str]]) -> dict[str, list[str]]:
    """Select up to eight IDs per significant-entity signature, without I/O.

    IDs, not fragment scan order, break ties. This deliberately migrates the
    retained subsets of high-degree memories; it is not a neutral reorder.
    """
    by_entity: dict[str, list[str]] = {}
    for memory_id, signature in signatures.items():
        for entity in signature:
            by_entity.setdefault(entity, []).append(memory_id)

    # Only pairs sharing entities can qualify; avoid a full corpus pair scan.
    pair_counts: dict[tuple[str, str], int] = {}
    for members in by_entity.values():
        members = sorted(members)
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                key = (left, right)
                pair_counts[key] = pair_counts.get(key, 0) + 1

    candidates: dict[str, list[str]] = {memory_id: [] for memory_id in signatures}
    for (left, right), shared in pair_counts.items():
        if shared >= 2:
            candidates[left].append(right)
            candidates[right].append(left)
    return {memory_id: sorted(neighbors)[:8] for memory_id, neighbors in candidates.items()}


class LanceDBStore:
    """Vector memory store using LanceDB with Ollama embeddings."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        embed_model: str | None = None,
        embed_keep_alive: str | int | None = None,
    ):
        """Open (or create) the store at `db_path`.

        `embed_model` / `embed_keep_alive` belong to this store only. The provider
        passes its profile's config here instead of writing LANCE_EMBED_* into
        os.environ, which every profile sharing the process would then read.
        Unset, they fall back to the environment, then to the built-in defaults.
        """
        import lancedb
        self._embed_model = str(embed_model).strip() or None if embed_model else None
        self._embed_keep_alive = (
            str(embed_keep_alive).strip() or None
            if embed_keep_alive not in (None, "")
            else None
        )
        self._path = Path(db_path)
        self._path.mkdir(parents=True, exist_ok=True)
        self._mutation_lock = _mutation_lock_for(self._path)
        self._mutation_depth = 0
        self._db = lancedb.connect(str(self._path))
        self._table_name = "memories"
        self._table: "lancedb.table.LanceTable" = self._init_table()
        self._conflicts_schema_checked = False
        self._db_size = self._compute_db_size()
        self._search_diagnostics = deque(maxlen=SEARCH_DIAGNOSTIC_HISTORY_LIMIT)

    SEARCH_DIAGNOSTIC_HISTORY_LIMIT = SEARCH_DIAGNOSTIC_HISTORY_LIMIT

    @property
    def embed_model(self) -> str:
        """This store's embedding model: its own setting, else the environment's."""
        return getattr(self, "_embed_model", None) or current_embed_model()

    @property
    def embed_keep_alive(self) -> str:
        return getattr(self, "_embed_keep_alive", None) or current_embed_keep_alive()

    @property
    def db_size(self) -> int:
        return self._compute_db_size()

    # -----------------------------------------------------------------------
    # Schema
    # -----------------------------------------------------------------------

    def _get_schema(self):
        import pyarrow as pa
        return pa.schema([
            pa.field("id", pa.string()),
            pa.field("content", pa.string()),
            pa.field("category", pa.string()),
            pa.field("entities", pa.string()),
            pa.field("links", pa.string()),
            pa.field("relations", pa.string()),
            pa.field("tags", pa.string()),          # NEW: libre tags (JSON array)
            pa.field("quality", pa.float64()),       # NEW: 0-1 quality score
            pa.field("type", pa.string()),           # NEW: sub-type (granular)
            pa.field("source", pa.string()),
            pa.field("session_id", pa.string()),
            pa.field("user_id", pa.string()),
            pa.field("created_at", pa.float64()),
            pa.field("updated_at", pa.float64()),
            pa.field("access_count", pa.int64()),
            pa.field("accessed_at", pa.float64()),
            pa.field("vector", pa.list_(pa.float32(), 768)),
        ])

    def _init_table(self):
        try:
            tbl = self._db.open_table(self._table_name)
            if "tags" in tbl.schema.names:
                return tbl
            logger.warning("Table has old schema — missing tags/quality/type")
            return tbl
        except Exception:
            return self._db.create_table(self._table_name, schema=self._get_schema())

    def _ensure_fts_index(self, tbl, *, refresh: bool = False):
        """Ensure content FTS exists, rebuilding partial coverage only on request."""
        try:
            row_count = tbl.count_rows()
            for index in tbl.list_indices():
                if (
                    str(index.index_type).upper() == "FTS"
                    and list(index.columns) == ["content"]
                ):
                    fully_indexed = (
                        index.num_indexed_rows == row_count
                        and index.num_unindexed_rows == 0
                    )
                    if not refresh or fully_indexed:
                        if fully_indexed:
                            logger.info("FTS index already current on content column")
                        else:
                            logger.info(
                                "FTS index refresh deferred with %s unindexed rows",
                                index.num_unindexed_rows,
                            )
                        return True
            try:
                from lancedb.index import FTS
                tbl.create_index("content", config=FTS(), replace=True)
            except (ImportError, TypeError, AttributeError):
                tbl.create_fts_index("content", replace=True)
            logger.info("FTS index ready on content column")
            return True
        except Exception as e:
            logger.warning("FTS index ensure/refresh failed after memory write: %s", e)
            return False

    def refresh_fts_index(self) -> bool:
        """Explicitly refresh content FTS as one cooperating writer operation."""
        with self.write_batch():
            return self._ensure_fts_index(self._table, refresh=True)

    @property
    def mutation_lock_path(self) -> Path:
        """Advisory lock shared by cooperating writers and maintenance."""
        return self._path / ".write.lock"

    @contextmanager
    def write_batch(self):
        """Serialize a writer batch and ensure FTS remains available.

        Nested public mutations share the outer batch. The table version is the
        source of truth, so conflict-only operations do not inspect the memories
        index. Partial FTS coverage remains queryable and is materialized by an
        explicit refresh or periodic maintenance.
        """
        with self._mutation_lock:
            outermost = self._mutation_depth == 0
            lock_file = None
            start_version = None
            if outermost:
                lock_file = self.mutation_lock_path.open("a+")
                locked = False
                try:
                    _lock_file_exclusive(lock_file)
                    locked = True
                    self._fresh()
                    start_version = int(self._table.version)
                except BaseException:
                    # Nothing below owns the lock yet: release it here, or a failed
                    # refresh keeps maintenance and every other writer out.
                    try:
                        if locked:
                            _unlock_file(lock_file)
                    finally:
                        lock_file.close()
                    raise
            self._mutation_depth += 1
            try:
                yield self._table
            finally:
                self._mutation_depth -= 1
                if outermost:
                    try:
                        self._table.checkout_latest()
                        if int(self._table.version) != start_version:
                            self._ensure_fts_index(self._table)
                    finally:
                        _unlock_file(lock_file)
                        lock_file.close()

    def _compute_db_size(self) -> int:
        try:
            total = 0
            for f in self._path.rglob("*"):
                if f.is_file():
                    total += f.stat().st_size
            return total
        except Exception:
            return 0

    # -----------------------------------------------------------------------
    # Relations (typed edges)
    # -----------------------------------------------------------------------

    def _fresh(self) -> None:
        """Re-sync the table handle to the latest version (MVCC).

        Concurrent writers (gateway sessions, kanban workers, viz) each hold a
        table handle pinned to the version it opened. A long-lived handle reads
        a stale snapshot and commits (update/delete) that clobber newer writes.
        Call before every read/write that goes through self._table."""
        try:
            self._table.checkout_latest()
        except Exception:
            self._table = self._init_table()

    def _parse_relations(self, content: str) -> list[dict]:
        """Parse ::relations:: block from content. Returns list of {type, target}.
        Uses the LAST occurrence of ::relations:: (usually after [Tier=N]) to avoid
        matching ::relations:: used as a word in content text.
        """
        import re
        matches = list(re.finditer(r'::relations::\s*', content))
        if not matches:
            return []
        last = matches[-1]
        rest = content[last.end():]
        endline = rest.find('\n')
        if endline >= 0:
            rel_line = rest[:endline]
        else:
            rel_line = rest
        rel_line = rel_line.strip()
        relations = []
        for part in rel_line.split('|'):
            part = part.strip()
            if '=' in part:
                rtype, target = part.split('=', 1)
                rtype = rtype.strip()
                target = target.strip()
                if rtype and target:
                    relations.append({"type": rtype, "target": target})
        return relations

    def _ensure_edges_table(self):
        """Open the edge table and add target_id to legacy schemas."""
        import pyarrow as pa
        try:
            table = self._db.open_table("memory_edges")
            try:
                table.checkout_latest()
            except Exception:
                pass
            if "target_id" not in table.schema.names:
                table.add_columns(pa.field("target_id", pa.string()))
                table.checkout_latest()
            if "edge_key" not in table.schema.names:
                table.add_columns(pa.field("edge_key", pa.string()))
                table.checkout_latest()
            return table
        except Exception:
            schema = pa.schema([
                pa.field("edge_key", pa.string()),
                pa.field("source_id", pa.string()),
                pa.field("relation_type", pa.string()),
                pa.field("target_id", pa.string()),
                pa.field("target_label", pa.string()),
                pa.field("created_at", pa.float64()),
            ])
            return self._db.create_table("memory_edges", schema=schema)

    def _resolve_relation_target(self, relation: dict) -> tuple[str, str]:
        """Resolve a relation target without guessing between duplicate subjects."""
        target_id = str(relation.get("target_id") or "").strip()
        target_label = str(relation.get("target") or relation.get("target_label") or "").strip()
        if target_id:
            _require_memory_id(target_id, "target_id")
        memories = self.get_all()
        by_id = {str(memory["id"]): memory for memory in memories}

        if target_id and target_id in by_id:
            if not target_label:
                target_label = (by_id[target_id].get("content") or "").split(None, 1)[0]
            return target_id, target_label

        wanted = canonical_subject(target_label) or target_label.rstrip(":,.;").lower()
        matches = []
        for memory in memories:
            memory_key = canonical_subject(memory.get("content", ""))
            exact_match = wanted and memory_key == wanted
            short_match = wanted and ":" not in wanted and memory_key.partition(":")[2] == wanted
            if exact_match or short_match:
                matches.append(str(memory["id"]))
        return (matches[0], target_label) if len(matches) == 1 else ("", target_label)

    def _replace_relations(self, mem_id: str, relations: list[dict]) -> list[dict]:
        """Atomically replace outgoing relations and verify the committed state."""
        import hashlib
        import pyarrow as pa

        mem_id = _require_memory_id(mem_id)
        mem_id_literal = _sql_literal(mem_id)
        table = self._ensure_edges_table()
        normalized = []
        now = time.time()
        rows = []
        seen = set()
        for relation in relations:
            if not isinstance(relation, dict):
                continue
            relation_type = str(relation.get("type") or "").strip().lower()
            if relation_type not in VALID_RELATION_TYPES:
                continue
            target_id, target_label = self._resolve_relation_target(relation)
            if not target_id and not target_label:
                continue
            logical_key = (relation_type, target_id, target_label)
            if logical_key in seen:
                continue
            seen.add(logical_key)
            normalized_relation = {
                "type": relation_type,
                "target_id": target_id,
                "target": target_label,
            }
            normalized.append(normalized_relation)
            rows.append({
                "edge_key": hashlib.sha256(
                    "\x1f".join((mem_id, relation_type, target_id, target_label)).encode("utf-8")
                ).hexdigest(),
                "source_id": mem_id,
                "relation_type": relation_type,
                "target_id": target_id,
                "target_label": target_label,
                "created_at": now,
            })

        source = pa.Table.from_pylist(rows, schema=table.schema)
        (
            table.merge_insert("edge_key")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .when_not_matched_by_source_delete(f"source_id = {mem_id_literal}")
            .execute(source)
        )
        table.checkout_latest()
        committed = table.search().where(f"source_id = {mem_id_literal}").to_list()
        committed_keys = {
            (
                str(row.get("relation_type") or ""),
                str(row.get("target_id") or ""),
                str(row.get("target_label") or ""),
            )
            for row in committed
        }
        if len(committed) != len(rows) or committed_keys != seen:
            raise RuntimeError(f"Relation replacement postcondition failed for {mem_id}")
        return normalized

    def _cleanup_edges_for_memory(self, mem_id: str) -> bool:
        """Atomically remove incoming/outgoing edges and verify the result."""
        mem_id = _require_memory_id(mem_id)
        mem_id_literal = _sql_literal(mem_id)
        try:
            table = self._ensure_edges_table()
            table.delete(
                f"source_id = {mem_id_literal} OR target_id = {mem_id_literal}"
            )
            table.checkout_latest()
            remaining = table.search().where(
                f"source_id = {mem_id_literal} OR target_id = {mem_id_literal}"
            ).limit(1).to_list()
            if remaining:
                logger.error("Relation cleanup postcondition failed for %s", mem_id)
                return False
            return True
        except Exception as error:
            logger.warning("Failed to clean relations for %s: %s", mem_id, error)
            return False

    def _write_relations(self, mem_id: str, content: str):
        """Compatibility wrapper for relation blocks embedded in content."""
        return self._replace_relations(mem_id, self._parse_relations(content))

    def _write_relations_list(self, mem_id: str, relations: list[dict]):
        """Replace typed edges from a list of relation dictionaries."""
        return self._replace_relations(mem_id, relations)

    def get_typed_edges(self, include_unresolved: bool = False) -> list[dict]:
        """Return typed edges with a concrete ``to`` ID when resolved."""
        try:
            table = self._ensure_edges_table()
            data = table.to_arrow().to_pydict()
            edges = []
            for i in range(len(data.get("source_id", []))):
                target_id = str((data.get("target_id") or [""])[i] or "")
                if not include_unresolved and not target_id:
                    continue
                edges.append({
                    "from": str(data["source_id"][i]),
                    "to": target_id,
                    "relation_type": str(data["relation_type"][i]),
                    "target_label": str(data["target_label"][i]),
                    "created_at": float(data["created_at"][i]),
                })
            return edges
        except Exception as error:
            logger.warning("Failed to read typed relations: %s", error)
            return []

    def _conflict_schema(self):
        import pyarrow as pa
        return pa.schema([
            pa.field("id", pa.string()),
            pa.field("memory_a_id", pa.string()),
            pa.field("memory_b_id", pa.string()),
            pa.field("subject", pa.string()),
            pa.field("claim_key", pa.string()),
            pa.field("value_a", pa.string()),
            pa.field("value_b", pa.string()),
            pa.field("status", pa.string()),
            pa.field("confidence", pa.float64()),
            pa.field("created_at", pa.float64()),
            pa.field("resolved_at", pa.float64()),
            pa.field("resolution_type", pa.string()),
            pa.field("resolution_note", pa.string()),
            pa.field("resolved_by", pa.string()),
            pa.field("conflict_key", pa.string()),
            pa.field("archived_at", pa.float64()),
        ])

    def _ensure_conflicts_archive_table(self):
        try:
            table = self._db.open_table("memory_conflicts_archive")
            table.checkout_latest()
            return table
        except Exception:
            return self._db.create_table(
                "memory_conflicts_archive", schema=self._conflict_schema()
            )

    @staticmethod
    def _conflict_row_priority(row: dict) -> tuple[int, float, str]:
        human_resolution = (
            row.get("status") == "resolved"
            and row.get("resolution_type") != "auto"
        )
        priority = 3 if human_resolution else 2 if row.get("status") == "open" else 1
        return priority, float(row.get("created_at") or 0.0), str(row.get("id") or "")

    def _normalize_conflict_registry(self, table) -> None:
        """Backfill logical keys and consolidate legacy duplicate records."""
        rows = table.to_arrow().to_pylist()
        for row in rows:
            logical_key = _conflict_key(
                row.get("memory_a_id", ""),
                row.get("memory_b_id", ""),
                row.get("claim_key", ""),
            )
            updates = {}
            if row.get("conflict_key") != logical_key:
                updates["conflict_key"] = logical_key
            if row.get("archived_at") is None:
                updates["archived_at"] = 0.0
            if updates:
                table.update(f"id = {_sql_literal(row['id'])}", updates)

        table.checkout_latest()
        grouped = {}
        for row in table.to_arrow().to_pylist():
            grouped.setdefault(row["conflict_key"], []).append(row)
        for duplicates in grouped.values():
            if len(duplicates) < 2:
                continue
            keep = max(duplicates, key=self._conflict_row_priority)
            for duplicate in duplicates:
                if duplicate["id"] != keep["id"]:
                    table.delete(f"id = {_sql_literal(duplicate['id'])}")

    def _archive_resolved_conflicts(self, table) -> None:
        """Keep the hot resolved ledger bounded while retaining cold audit rows."""
        import pyarrow as pa

        table.checkout_latest()
        resolved = [
            row for row in table.to_arrow().to_pylist()
            if row.get("status") == "resolved"
        ]
        overflow = len(resolved) - CONFLICT_REGISTRY_RESOLVED_LIMIT
        if overflow <= 0:
            return
        resolved.sort(key=lambda row: (
            float(row.get("resolved_at") or row.get("created_at") or 0.0),
            str(row.get("id") or ""),
        ))
        to_archive = []
        archived_at = time.time()
        for row in resolved[:overflow]:
            archived = dict(row)
            archived["archived_at"] = archived_at
            to_archive.append(archived)

        archive = self._ensure_conflicts_archive_table()
        source = pa.Table.from_pylist(to_archive, schema=archive.schema)
        (
            archive.merge_insert("conflict_key")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute(source)
        )
        for row in to_archive:
            table.delete(f"id = {_sql_literal(row['id'])}")

    def _ensure_conflicts_table(self):
        """Create, migrate, and normalize the deterministic contradiction ledger."""
        import pyarrow as pa
        try:
            table = self._db.open_table("memory_conflicts")
            try:
                table.checkout_latest()
            except Exception:
                pass
            audit_fields = (
                pa.field("resolution_type", pa.string()),
                pa.field("resolution_note", pa.string()),
                pa.field("resolved_by", pa.string()),
                pa.field("conflict_key", pa.string()),
                pa.field("archived_at", pa.float64()),
            )
            for field in audit_fields:
                if field.name not in table.schema.names:
                    table.add_columns(field)
                    table.checkout_latest()
        except Exception:
            table = self._db.create_table(
                "memory_conflicts", schema=self._conflict_schema()
            )
        if not self._conflicts_schema_checked:
            self._normalize_conflict_registry(table)
            self._archive_resolved_conflicts(table)
            self._conflicts_schema_checked = True
        return table

    def get_all_conflict_records(self, include_archived: bool = False) -> list[dict]:
        """Return raw conflict records for lossless export and maintenance."""
        active = self._ensure_conflicts_table().to_arrow().to_pylist()
        rows = list(active)
        if include_archived:
            rows.extend(self._ensure_conflicts_archive_table().to_arrow().to_pylist())
        unique = {}
        for row in rows:
            key = row.get("conflict_key") or _conflict_key(
                row.get("memory_a_id", ""), row.get("memory_b_id", ""), row.get("claim_key", "")
            )
            previous = unique.get(key)
            if previous is None or self._conflict_row_priority(row) > self._conflict_row_priority(previous):
                unique[key] = dict(row)
        return sorted(
            unique.values(),
            key=lambda row: (float(row.get("created_at") or 0.0), str(row.get("id") or "")),
        )

    @_serialized_mutation
    def import_conflict_records(self, records: list[dict]) -> int:
        """Restore exported conflict audit rows using their logical unique key."""
        from uuid import uuid4
        import pyarrow as pa

        memory_ids = {str(row["id"]) for row in self.get_all()}
        normalized = []
        for record in records:
            if not isinstance(record, dict):
                continue
            memory_a_id = str(record.get("memory_a_id") or "")
            memory_b_id = str(record.get("memory_b_id") or "")
            conflict_id = str(record.get("id") or str(uuid4())[:12])
            claim_key = str(record.get("claim_key") or "").casefold()
            if (
                not claim_key
                or not is_canonical_memory_id(conflict_id)
                or not is_canonical_memory_id(memory_a_id)
                or not is_canonical_memory_id(memory_b_id)
                or memory_a_id not in memory_ids
                or memory_b_id not in memory_ids
            ):
                continue
            status = record.get("status") if record.get("status") in {"open", "resolved"} else "open"
            normalized.append({
                "id": conflict_id,
                "memory_a_id": memory_a_id,
                "memory_b_id": memory_b_id,
                "subject": str(record.get("subject") or ""),
                "claim_key": claim_key,
                "value_a": str(record.get("value_a") or ""),
                "value_b": str(record.get("value_b") or ""),
                "status": status,
                "confidence": float(record.get("confidence") or 1.0),
                "created_at": float(record.get("created_at") or time.time()),
                "resolved_at": float(record.get("resolved_at") or 0.0),
                "resolution_type": str(record.get("resolution_type") or ""),
                "resolution_note": str(record.get("resolution_note") or ""),
                "resolved_by": str(record.get("resolved_by") or ""),
                "conflict_key": _conflict_key(memory_a_id, memory_b_id, claim_key),
                "archived_at": 0.0,
            })
        if not normalized:
            return 0
        table = self._ensure_conflicts_table()
        source = pa.Table.from_pylist(normalized, schema=table.schema)
        (
            table.merge_insert("conflict_key")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute(source)
        )
        self._archive_resolved_conflicts(table)
        return len(normalized)

    @_serialized_mutation
    def detect_conflicts_for(self, memory_id: str) -> list[dict]:
        """Record explicit same-subject key=value contradictions, without mutation."""
        from uuid import uuid4
        import pyarrow as pa

        memory_id = _require_memory_id(memory_id)
        current = self._get_by_id_raw(memory_id)
        if not current:
            return []
        subject = canonical_subject(current.get("content", ""))
        claims = extract_claims(current.get("content", ""))
        if not subject or not claims:
            return []

        relevant_categories = {"decision", "correction", "project", "user_pref", "tech", "fact"}
        if current.get("category") not in relevant_categories:
            return []

        table = self._ensure_conflicts_table()
        existing_rows = self.get_all_conflict_records(include_archived=True)
        existing_by_key = {
            row.get("conflict_key") or _conflict_key(
                row["memory_a_id"], row["memory_b_id"], row["claim_key"]
            ): row
            for row in existing_rows
        }
        created = []
        to_insert = []
        now = time.time()
        for other in self.get_all():
            other_id = str(other["id"])
            if other_id == memory_id or other.get("category") not in relevant_categories:
                continue
            if canonical_subject(other.get("content", "")) != subject:
                continue
            other_claims = extract_claims(other.get("content", ""))
            for claim_key in sorted(set(claims) & set(other_claims)):
                if claims[claim_key] == other_claims[claim_key]:
                    continue
                dedupe_key = _conflict_key(memory_id, other_id, claim_key)
                existing = existing_by_key.get(dedupe_key)
                if existing:
                    if existing.get("status") == "open":
                        continue
                    # A legacy resolved row has no resolution_type and is treated
                    # as a human decision. Only automatic claim-change closures
                    # may be reopened when the contradiction reappears.
                    if existing.get("resolution_type") != "auto":
                        continue
                    if existing["memory_a_id"] == other_id:
                        values = {
                            "value_a": other_claims[claim_key],
                            "value_b": claims[claim_key],
                        }
                    else:
                        values = {
                            "value_a": claims[claim_key],
                            "value_b": other_claims[claim_key],
                        }
                    values.update({
                        "status": "open",
                        "created_at": now,
                        "resolved_at": 0.0,
                        "resolution_type": "",
                        "resolution_note": "",
                        "resolved_by": "",
                        "conflict_key": dedupe_key,
                        "archived_at": 0.0,
                    })
                    if float(existing.get("archived_at") or 0.0) > 0:
                        restored = dict(existing)
                        restored.update(values)
                        source = pa.Table.from_pylist([restored], schema=table.schema)
                        (
                            table.merge_insert("conflict_key")
                            .when_matched_update_all()
                            .when_not_matched_insert_all()
                            .execute(source)
                        )
                        archive = self._ensure_conflicts_archive_table()
                        archive.delete(f"id = {_sql_literal(existing['id'])}")
                    else:
                        table.update(f"id = {_sql_literal(existing['id'])}", values)
                    existing.update(values)
                    created.append(dict(existing))
                    continue
                row = {
                    "id": str(uuid4())[:12],
                    "memory_a_id": other_id,
                    "memory_b_id": memory_id,
                    "subject": subject,
                    "claim_key": claim_key,
                    "value_a": other_claims[claim_key],
                    "value_b": claims[claim_key],
                    "status": "open",
                    "confidence": 1.0,
                    "created_at": now,
                    "resolved_at": 0.0,
                    "resolution_type": "",
                    "resolution_note": "",
                    "resolved_by": "",
                    "conflict_key": dedupe_key,
                    "archived_at": 0.0,
                }
                created.append(row)
                to_insert.append(row)
                existing_by_key[dedupe_key] = row
        if to_insert:
            source = pa.Table.from_pylist(to_insert, schema=table.schema)
            (
                table.merge_insert("conflict_key")
                .when_not_matched_insert_all()
                .execute(source)
            )
        return created

    def get_conflicts(self, status: str = "", limit: int = 100,
                      memory_id: str = "") -> list[dict]:
        """List contradiction records with current memory content for inspection."""
        if memory_id:
            memory_id = _require_memory_id(memory_id)
        if status == "archived":
            rows = [
                row for row in self.get_all_conflict_records(include_archived=True)
                if float(row.get("archived_at") or 0.0) > 0
            ]
        else:
            table = self._ensure_conflicts_table()
            rows = table.to_arrow().to_pylist()
        memories = {str(row["id"]): row for row in self.get_all()}
        result = []
        for row in rows:
            if status and status != "archived" and row.get("status") != status:
                continue
            if memory_id and memory_id not in {row.get("memory_a_id"), row.get("memory_b_id")}:
                continue
            item = dict(row)
            item["memory_a_content"] = (memories.get(item["memory_a_id"], {}).get("content") or "")
            item["memory_b_content"] = (memories.get(item["memory_b_id"], {}).get("content") or "")
            result.append(item)
        result.sort(key=lambda item: item.get("created_at", 0), reverse=True)
        return result[:max(1, min(int(limit), 500))]

    def _close_conflicts_for_memory(self, memory_id: str,
                                    reason: str = "claims changed") -> bool:
        """Close open conflicts before a memory's claims are rewritten."""
        memory_id = _require_memory_id(memory_id)
        memory_id_literal = _sql_literal(memory_id)
        try:
            table = self._ensure_conflicts_table()
            table.update(
                f"(memory_a_id = {memory_id_literal} OR memory_b_id = {memory_id_literal}) "
                "AND status = 'open'",
                {
                    "status": "resolved",
                    "resolved_at": time.time(),
                    "resolution_type": "auto",
                    "resolution_note": reason,
                    "resolved_by": "system",
                },
            )
            self._archive_resolved_conflicts(table)
            return True
        except Exception as error:
            logger.warning("Failed to close conflicts for %s: %s", memory_id, error)
            return False

    @_serialized_mutation
    def resolve_conflict(self, conflict_id: str, resolution_note: str,
                         resolved_by: str = "user") -> bool:
        """Resolve an open conflict while preserving an explicit audit trail."""
        conflict_id = _require_memory_id(conflict_id, "conflict_id")
        if not resolution_note.strip() or not resolved_by.strip():
            return False
        table = self._ensure_conflicts_table()
        row = next(
            (item for item in table.to_arrow().to_pylist() if item.get("id") == conflict_id),
            None,
        )
        if not row or row.get("status") != "open":
            return False
        table.update(
            f"id = {_sql_literal(row['id'])} AND status = 'open'",
            {
                "status": "resolved",
                "resolved_at": time.time(),
                "resolution_type": "human",
                "resolution_note": resolution_note.strip(),
                "resolved_by": resolved_by.strip(),
            },
        )
        table.checkout_latest()
        updated = next(
            (item for item in table.to_arrow().to_pylist() if item.get("id") == conflict_id),
            None,
        )
        success = bool(
            updated
            and updated.get("status") == "resolved"
            and updated.get("resolution_type") == "human"
            and updated.get("resolution_note") == resolution_note.strip()
            and updated.get("resolved_by") == resolved_by.strip()
        )
        if success:
            self._archive_resolved_conflicts(table)
        return success

    # -----------------------------------------------------------------------
    # Embedding
    # -----------------------------------------------------------------------

    def _embed(self, text: str) -> np.ndarray:
        """Embed text via Ollama. Returns a normalized 768-dim vector or raises
        MemoryEmbeddingError naming what is wrong with Ollama."""
        import httpx

        if len(text) > 4096:
            text = text[:4096]

        def request():
            return _embed_client().post(
                EMBED_URL,
                json={
                    "model": self.embed_model,
                    "input": [text],
                    "keep_alive": self.embed_keep_alive,
                },
                timeout=30,
            )

        try:
            try:
                resp = request()
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if not _start_ollama():
                    raise
                resp = request()
            resp.raise_for_status()
            data = resp.json()
            embedding = data.get("embeddings", [])
            if not embedding:
                raise ValueError("Empty embedding response")
            vec = np.array(embedding[0], dtype=np.float32)
            norm = np.linalg.norm(vec)
            if norm > 0.001:
                vec = vec / norm
            return vec
        except Exception as e:
            failure = _embedding_failure(e, self.embed_model)
            logger.warning("Embedding failed: %s (%s)", failure.detail, e)
            raise failure from e

    def _require_embedding(self, text: str, *, field: str = "content") -> np.ndarray:
        """Return a normalized embedding or fail before vector use."""
        try:
            vector = np.asarray(self._embed(text), dtype=np.float32)
        except MemoryEmbeddingError as error:
            raise MemoryEmbeddingError(error.detail, field=field, fix=error.fix) from error
        if vector.shape != (768,) or not np.isfinite(vector).all():
            raise MemoryEmbeddingError(
                f"invalid vector shape or values: {vector.shape}",
                field=field,
            )
        norm = float(np.linalg.norm(vector))
        if norm < 0.001:
            raise MemoryEmbeddingError("zero vector", field=field)
        return vector / norm

    # -----------------------------------------------------------------------
    # CRUD
    # -----------------------------------------------------------------------

    def _strip_relations_from_content(self, content: str) -> tuple[str, str]:
        """Separate ::relations:: block from content.
        Returns (clean_content, relations_json).
        """
        import re
        matches = list(re.finditer(r'\n::relations::\s*(.+?)(?:\n|$)', content))
        if not matches:
            return content.strip(), '[]'
        last = matches[-1]
        clean = content[:last.start()].strip()
        rel_line = last.group(1).strip()
        relations = []
        for part in rel_line.split('|'):
            part = part.strip()
            if '=' in part:
                rtype, target = part.split('=', 1)
                rtype = rtype.strip()
                target = target.strip()
                if rtype and target:
                    relations.append({"type": rtype, "target": target})
        return clean, json.dumps(relations)

    @staticmethod
    def _contract_error(
        code: str,
        field: str,
        message: str,
        received: Any,
        expected: Any,
    ) -> MemoryContractError:
        return MemoryContractError(ContractIssue(
            code=code,
            field=field,
            message=message,
            received=received,
            expected=expected,
        ))

    @staticmethod
    def _relation_lists_match(
        requested: tuple | list,
        stored: list[dict],
    ) -> bool:
        """Compare requested relations with their persisted, resolved form."""
        if len(requested) != len(stored):
            return False
        remaining = list(stored)
        for relation in requested:
            candidate = relation.to_dict() if hasattr(relation, "to_dict") else relation
            relation_type = str(candidate.get("type") or "")
            target_id = str(candidate.get("target_id") or "").strip()
            target = str(candidate.get("target") or "").strip().casefold()
            match_index = next((
                index
                for index, persisted in enumerate(remaining)
                if str(persisted.get("type") or "") == relation_type
                and (
                    (target_id and str(persisted.get("target_id") or "").strip() == target_id)
                    or (target and str(persisted.get("target") or "").strip().casefold() == target)
                )
            ), None)
            if match_index is None:
                return False
            remaining.pop(match_index)
        return not remaining

    @staticmethod
    def _relations_for_contract(relations: tuple | list) -> list[dict]:
        """Remove storage-only relation fields before contract validation."""
        normalized = []
        for relation in relations:
            candidate = relation.to_dict() if hasattr(relation, "to_dict") else relation
            item = {"type": str(candidate.get("type") or "")}
            target_id = str(candidate.get("target_id") or "").strip()
            if target_id:
                item["target_id"] = target_id
            else:
                item["target"] = str(candidate.get("target") or "").strip()
            normalized.append(item)
        return normalized

    def _preflight_memory_write(
        self,
        memory: MemoryWrite,
        *,
        exclude_id: str = "",
    ) -> tuple[dict | None, list[dict], list[dict]]:
        """Find exact, same-subject, and conflicting rows without embedding."""
        canonical_content = render_content(memory)
        subject = canonical_subject(canonical_content)
        claims = extract_claims(canonical_content)
        exact = None
        same_subject = []
        conflicts = []

        for row in self.get_all():
            if str(row.get("id") or "") == exclude_id:
                continue
            if canonical_subject(str(row.get("content") or "")) != subject:
                continue
            same_subject.append(row)

            stored_relations = row.get("relations")
            if not isinstance(stored_relations, list):
                stored_relations = []
            try:
                stored_memory = parse_content(
                    row.get("content"),
                    category=str(row.get("category") or "fact"),
                    relations=[relation.to_dict() for relation in memory.relations],
                )
            except MemoryContractError:
                stored_memory = None
            if (
                stored_memory is not None
                and self._relation_lists_match(memory.relations, stored_relations)
                and memory_fingerprint(stored_memory) == memory_fingerprint(memory)
            ):
                exact = row
                break

            other_claims = extract_claims(str(row.get("content") or ""))
            for key in sorted(set(claims) & set(other_claims)):
                if claims[key] != other_claims[key]:
                    conflicts.append({
                        "memory_id": str(row.get("id") or ""),
                        "claim_key": key,
                        "existing": other_claims[key],
                        "received": claims[key],
                    })
        return exact, same_subject, conflicts

    def _roll_back_insert(self, mem_id: str) -> None:
        """Remove a just-inserted row and whatever derived state it produced."""
        try:
            self._cleanup_edges_for_memory(mem_id)
            self._table.delete(f"id = {_sql_literal(mem_id)}")
            self._rebuild_all_links()
        except Exception as error:
            logger.error("Rollback of partially written memory %s failed: %s", mem_id, error)

    def _insert_memory(
        self,
        *,
        content: str,
        category: str,
        source: str = "",
        session_id: str = "",
        user_id: str = "",
        tags: list[str] | None = None,
        quality: float | None = None,
        type_: str | None = None,
        relations: list[dict] | None = None,
        warnings: list[str] | None = None,
    ) -> str:
        """Persist already validated content. Callers must run preflight first."""
        self._fresh()
        from uuid import uuid4
        mem_id = str(uuid4())[:12]

        clean_content = content.strip()
        relations_list = relations or []
        _require_relation_ids(relations_list)
        relations_json = json.dumps(relations_list)

        vector = self._require_embedding(clean_content)
        entities = extract_entities(clean_content)
        now = time.time()

        mem_type = type_ or category

        # Auto-tags: curated from entities — tech keywords, project names, acronyms only
        safe_entities = [e for e in entities if _is_valid_tag(e)]
        auto_tags = tags if tags is not None else _select_tags(safe_entities)

        # Auto-quality: start at 0.5, adjust based on context
        auto_quality = quality if quality is not None else 0.5

        self._table.add([{
            "id": mem_id,
            "content": clean_content,
            "category": category,
            "entities": json.dumps(entities),
            "links": json.dumps([]),
            "relations": relations_json,
            "tags": json.dumps(auto_tags),
            "quality": auto_quality,
            "type": mem_type,
            "vector": vector.tolist(),
            "source": source,
            "session_id": session_id,
            "user_id": user_id,
            "created_at": now,
            "updated_at": now,
            "access_count": 0,
            "accessed_at": now,
        }])

        # Links, typed edges and the normalized relations are part of the same
        # write. If one of them fails, take the row back out: a half-written row
        # made the retry answer "idempotent" while memory_edges never got the edge.
        try:
            self._rebuild_links_for(mem_id)
            normalized_relations = self._write_relations_list(mem_id, relations_list)
            self._table.update(
                f"id = {_sql_literal(mem_id)}",
                {"relations": json.dumps(normalized_relations)},
            )
        except Exception:
            self._roll_back_insert(mem_id)
            raise

        # Conservative local contradiction check. This never mutates memories.
        try:
            self.detect_conflicts_for(mem_id)
        except Exception as error:
            warning = f"Conflict detection failed after memory write: {error}"
            logger.warning("%s", warning)
            if warnings is not None:
                warnings.append(warning)

        self._update_db_size()

        return mem_id

    @_serialized_mutation
    def add_memory(
        self,
        memory: MemoryWrite,
        *,
        source: str = "",
        session_id: str = "",
        user_id: str = "",
        tags: list[str] | None = None,
        quality: float | None = None,
        type_: str | None = None,
    ) -> dict[str, Any]:
        """Strict structured write with idempotency and subject preflight."""
        if not isinstance(memory, MemoryWrite):
            raise self._contract_error(
                "invalid_type", "request", "add_memory requires MemoryWrite",
                type(memory).__name__, "MemoryWrite",
            )
        memory = MemoryWrite.from_mapping({
            "domain": memory.domain,
            "subject": memory.subject,
            "facts": list(memory.facts),
            "tier": memory.tier,
            "category": memory.category,
            "relations": [relation.to_dict() for relation in memory.relations],
            "write_mode": memory.write_mode,
        })
        self._fresh()
        canonical_content = render_content(memory)
        warning_dicts = [warning.to_dict() for warning in write_warnings(memory)]
        exact, same_subject, conflicts = self._preflight_memory_write(memory)

        if exact is not None:
            return {
                "success": True,
                "status": "idempotent",
                "memory_id": str(exact["id"]),
                "canonical_content": canonical_content,
                "warnings": warning_dicts,
            }

        if same_subject and conflicts:
            raise self._contract_error(
                "conflicting_claims",
                "facts",
                "same-subject write conflicts with existing explicit claims",
                conflicts,
                "resolve the conflict or update the existing memory by ID",
            )

        if same_subject and memory.write_mode == "create":
            existing = same_subject[0]
            return {
                "success": False,
                "status": "update_suggested",
                "memory_id": str(existing["id"]),
                "existing_content": str(existing.get("content") or ""),
                "canonical_content": canonical_content,
                "warnings": warning_dicts,
            }

        if same_subject and memory.write_mode == "upsert_subject":
            if len(same_subject) != 1:
                raise self._contract_error(
                    "ambiguous_subject",
                    "subject",
                    "subject-level upsert requires exactly one existing memory",
                    [str(row.get("id") or "") for row in same_subject],
                    "one existing memory ID; use update_memory when multiple rows exist",
                )
            existing = same_subject[0]
            result = self.update_memory(MemoryPatch.from_mapping({
                "memory_id": str(existing["id"]),
                "domain": memory.domain,
                "subject": memory.subject,
                "facts": list(memory.facts),
                "tier": memory.tier,
                "category": memory.category,
                "relations": [relation.to_dict() for relation in memory.relations],
            }), _allow_claim_replacement=True)
            result["warnings"] = warning_dicts
            return result

        memory_id = self._insert_memory(
            content=canonical_content,
            category=memory.category,
            source=source,
            session_id=session_id,
            user_id=user_id,
            tags=tags,
            quality=quality,
            type_=type_,
            relations=[relation.to_dict() for relation in memory.relations],
        )
        return {
            "success": True,
            "status": "created",
            "memory_id": memory_id,
            "canonical_content": canonical_content,
            "warnings": warning_dicts,
        }

    @_serialized_mutation
    def add(
        self,
        content: str,
        category: str = "fact",
        source: str = "",
        session_id: str = "",
        user_id: str = "",
        tags: list[str] | None = None,
        quality: float | None = None,
        type_: str | None = None,
        relations: list[dict] | None = None,
        warnings: list[str] | None = None,
        *,
        legacy: bool = False,
    ) -> str:
        """Legacy import/migration adapter; normal callers must use add_memory."""
        if not legacy:
            raise self._contract_error(
                "legacy_api_disabled",
                "content",
                "raw add is fenced; use add_memory(MemoryWrite)",
                content,
                "structured MemoryWrite",
            )
        clean_content, relation_json = self._strip_relations_from_content(content)
        relations_list = relations if relations is not None else json.loads(relation_json)
        parsed = parse_content(
            clean_content,
            category=category,
            relations=relations_list,
        )
        return self._insert_memory(
            content=render_content(parsed),
            category=parsed.category,
            source=source,
            session_id=session_id,
            user_id=user_id,
            tags=tags,
            quality=quality,
            type_=type_,
            relations=[relation.to_dict() for relation in parsed.relations],
            warnings=warnings,
        )

    def _apply_update(self, memory_id: str, **kwargs) -> bool:
        """Apply validated fields to one row."""
        memory_id = _require_memory_id(memory_id)
        memory_id_literal = _sql_literal(memory_id)
        self._fresh()
        try:
            existing = self._get_by_id_raw(memory_id)
            if not existing:
                return False

            updates = {}
            now = time.time()
            relations_to_replace = None

            if "content" in kwargs and kwargs["content"]:
                had_relation_block = bool(re.search(
                    r"::\s*relations\s*::", kwargs["content"], re.IGNORECASE
                ))
                clean_content, relations_json = self._strip_relations_from_content(kwargs["content"])
                updates["content"] = clean_content
                if had_relation_block:
                    relations_to_replace = json.loads(relations_json)
                # Re-extract entities
                updates["entities"] = json.dumps(extract_entities(clean_content))
                # Re-embed
                vector = self._require_embedding(clean_content)
                updates["vector"] = vector.tolist()

            if "relations" in kwargs and isinstance(kwargs["relations"], list):
                relations_to_replace = kwargs["relations"]

            if "category" in kwargs and kwargs["category"] in VALID_CATEGORIES:
                updates["category"] = kwargs["category"]

            if "tags" in kwargs and isinstance(kwargs["tags"], list):
                updates["tags"] = json.dumps(kwargs["tags"])

            if "quality" in kwargs and isinstance(kwargs["quality"], (int, float)):
                updates["quality"] = float(kwargs["quality"])

            if "type" in kwargs and kwargs["type"]:
                updates["type"] = kwargs["type"]

            if "entities" in kwargs and isinstance(kwargs["entities"], list):
                updates["entities"] = json.dumps(kwargs["entities"])

            if not updates and relations_to_replace is None:
                return False

            claims_may_change = "content" in updates or "category" in updates
            if claims_may_change and not self._close_conflicts_for_memory(memory_id):
                raise self._contract_error(
                    "update_not_committed", "update",
                    "update stopped before any change was committed",
                    {"commit_state": "none", "committed": [],
                     "failed_step": "memory_conflicts.close"},
                    "a committed update or a reported partial state",
                )

            if updates:
                updates["updated_at"] = now
                self._table.update(f"id = {memory_id_literal}", updates)

            committed = ["memories.content"] if updates else []

            if claims_may_change:
                try:
                    self.detect_conflicts_for(memory_id)
                except Exception as error:
                    raise self._contract_error(
                        "update_partially_committed", "update",
                        "update committed the main write but a later step failed",
                        {"commit_state": "partial", "committed": list(committed),
                         "failed_step": "memory_conflicts.detect",
                         "failed_error": str(error)},
                        "either a full update or a reported partial commit",
                    ) from error

            if relations_to_replace is not None:
                normalized_relations = self._write_relations_list(memory_id, relations_to_replace)
                self._table.update(
                    f"id = {memory_id_literal}",
                    {"relations": json.dumps(normalized_relations), "updated_at": now},
                )
                committed.append("memories.relations")

            if "entities" in updates and "links_rebuild_done" not in kwargs:
                self._rebuild_all_links()
                committed.append("memory_edges.links")

            return True
        except MemoryEmbeddingError:
            raise
        except MemoryContractError:
            raise
        except Exception as e:
            logger.error("Update failed: %s", e)
            return False

    @_serialized_mutation
    def update_memory(
        self,
        patch: MemoryPatch,
        *,
        _allow_claim_replacement: bool = False,
    ) -> dict[str, Any]:
        """Apply a typed patch while preserving the current memory by default."""
        if not isinstance(patch, MemoryPatch):
            raise self._contract_error(
                "invalid_type", "request", "update_memory requires MemoryPatch",
                type(patch).__name__, "MemoryPatch",
            )
        raw_patch: dict[str, Any] = {"memory_id": patch.memory_id}
        for field in (
            "domain", "subject", "facts", "tier", "category", "relations",
            "tags", "quality", "type",
        ):
            value = getattr(patch, field)
            if value is None:
                continue
            if field in {"facts", "tags"}:
                raw_patch[field] = list(value)
            elif field == "relations":
                raw_patch[field] = [relation.to_dict() for relation in value]
            else:
                raw_patch[field] = value
        patch = MemoryPatch.from_mapping(raw_patch)
        _require_memory_id(patch.memory_id)
        if patch.relations is not None:
            _require_relation_ids(list(patch.relations))
        self._fresh()
        existing = self._get_by_id_raw(patch.memory_id)
        if not existing:
            raise self._contract_error(
                "memory_not_found", "memory_id", "memory does not exist",
                patch.memory_id, "existing memory ID",
            )

        replaced_content = str(existing.get("content") or "")
        existing_category = str(existing.get("category") or "fact")
        stored_relations = existing.get("relations")
        if not isinstance(stored_relations, list):
            stored_relations = []
        content_fields_changed = any(
            value is not None
            for value in (patch.domain, patch.subject, patch.facts, patch.tier)
        )
        kwargs: dict[str, Any] = {}
        warning_dicts: list[dict[str, Any]] = []

        if content_fields_changed or patch.category is not None:
            parts = parse_content_parts(replaced_content)
            candidate_relations = (
                list(patch.relations)
                if patch.relations is not None
                else self._relations_for_contract(stored_relations)
            )
            existing_memory = parse_content(
                replaced_content,
                category=existing_category,
                relations=[
                    relation.to_dict() if hasattr(relation, "to_dict") else relation
                    for relation in candidate_relations
                ],
            )
            if not content_fields_changed:
                candidate = MemoryWrite(
                    domain=existing_memory.domain,
                    subject=existing_memory.subject,
                    facts=existing_memory.facts,
                    tier=existing_memory.tier,
                    category=patch.category or existing_memory.category,
                    relations=existing_memory.relations,
                )
            else:
                candidate = MemoryWrite.from_mapping({
                    "domain": patch.domain if patch.domain is not None else parts.domain,
                    "subject": patch.subject if patch.subject is not None else parts.subject,
                    "facts": list(patch.facts) if patch.facts is not None else list(existing_memory.facts),
                    "tier": patch.tier if patch.tier is not None else parts.tier,
                    "category": patch.category if patch.category is not None else existing_category,
                    "relations": [
                        relation.to_dict() if hasattr(relation, "to_dict") else relation
                        for relation in candidate_relations
                    ],
                })
            canonical_content = render_content(candidate)
            semantic_unchanged = (
                canonical_content == render_content(existing_memory)
                and self._relation_lists_match(candidate.relations, stored_relations)
                and memory_fingerprint(candidate) == memory_fingerprint(existing_memory)
            )
            if not semantic_unchanged:
                exact, same_subject, conflicts = self._preflight_memory_write(
                    candidate,
                    exclude_id=patch.memory_id,
                )
                if exact is not None:
                    raise self._contract_error(
                        "duplicate_memory", "facts", "update would duplicate another memory",
                        str(exact.get("id") or ""), "unique canonical memory",
                    )
                if conflicts and not _allow_claim_replacement:
                    raise self._contract_error(
                        "conflicting_claims",
                        "facts",
                        "update conflicts with another same-subject memory",
                        conflicts,
                        "resolve the conflict before updating",
                    )
                if len(same_subject) > 1 and _allow_claim_replacement:
                    raise self._contract_error(
                        "ambiguous_subject", "subject", "upsert target became ambiguous",
                        [str(row.get("id") or "") for row in same_subject],
                        "one same-subject memory",
                    )
            if content_fields_changed and canonical_content != render_content(existing_memory):
                kwargs["content"] = canonical_content
            if patch.category is not None and candidate.category != existing_category:
                kwargs["category"] = candidate.category
            warning_dicts = [warning.to_dict() for warning in write_warnings(candidate)]
        else:
            canonical_content = replaced_content

        if (
            patch.relations is not None
            and not self._relation_lists_match(patch.relations, stored_relations)
        ):
            kwargs["relations"] = [relation.to_dict() for relation in patch.relations]
        if patch.tags is not None and list(patch.tags) != (existing.get("tags") or []):
            kwargs["tags"] = list(patch.tags)
        if patch.quality is not None and patch.quality != existing.get("quality"):
            kwargs["quality"] = patch.quality
        if patch.type is not None and patch.type != existing.get("type"):
            kwargs["type"] = patch.type

        if not kwargs:
            return {
                "success": True,
                "status": "idempotent",
                "memory_id": patch.memory_id,
                "canonical_content": canonical_content,
                "replaced_content": replaced_content,
                "warnings": warning_dicts,
            }

        if not self._apply_update(patch.memory_id, **kwargs):
            raise self._contract_error(
                "update_failed", "memory_id", "memory update did not commit",
                patch.memory_id, "committed update",
            )
        return {
            "success": True,
            "status": "updated",
            "memory_id": patch.memory_id,
            "canonical_content": canonical_content,
            "replaced_content": replaced_content,
            "warnings": warning_dicts,
        }

    @_serialized_mutation
    def update(self, memory_id: str, *, legacy: bool = False, **kwargs) -> bool:
        """Legacy import/migration adapter; normal callers use update_memory."""
        memory_id = _require_memory_id(memory_id)
        if not legacy:
            raise self._contract_error(
                "legacy_api_disabled",
                "content",
                "raw update is fenced; use update_memory(MemoryPatch)",
                sorted(kwargs),
                "structured MemoryPatch",
            )
        existing = self._get_by_id_raw(memory_id)
        if not existing:
            return False
        if "content" in kwargs and kwargs["content"]:
            had_relation_block = bool(re.search(
                r"::\s*relations\s*::", kwargs["content"], re.IGNORECASE
            ))
            clean_content, relation_json = self._strip_relations_from_content(kwargs["content"])
            relations = kwargs.get("relations", json.loads(relation_json))
            parsed = parse_content(
                clean_content,
                category=kwargs.get("category", str(existing.get("category") or "fact")),
                relations=relations,
            )
            kwargs["content"] = render_content(parsed)
            kwargs["category"] = parsed.category
            if "relations" in kwargs or had_relation_block:
                kwargs["relations"] = [relation.to_dict() for relation in parsed.relations]
        elif "category" in kwargs and kwargs["category"] not in VALID_CATEGORIES:
            raise self._contract_error(
                "invalid_category", "category", "unknown category is rejected",
                kwargs["category"], sorted(VALID_CATEGORIES),
            )
        return self._apply_update(memory_id, **kwargs)

    @_serialized_mutation
    def delete(self, memory_id: str) -> bool:
        """Delete a memory by ID."""
        memory_id = _require_memory_id(memory_id)
        memory_id_literal = _sql_literal(memory_id)
        self._fresh()
        try:
            existing = self._table.search().where(
                f"id = {memory_id_literal}"
            ).limit(2).to_list()
            if len(existing) != 1:
                code = "memory_not_found" if not existing else "non_unique_memory_id"
                raise self._contract_error(
                    code,
                    "memory_id",
                    "delete requires exactly one matching memory",
                    memory_id,
                    "exactly one existing memory",
                )
            if not self._close_conflicts_for_memory(memory_id, reason="memory deleted"):
                return False
            if not self._cleanup_edges_for_memory(memory_id):
                return False
            self._table.delete(f"id = {memory_id_literal}")
            self._rebuild_all_links()
            self._update_db_size()
            return True
        except MemoryContractError:
            raise
        except Exception as e:
            logger.error("Delete failed: %s", e)
            return False

    @_serialized_mutation
    def import_records(self, items: list[dict],
                       conflict_records: list[dict] | None = None,
                       edge_records: list[dict] | None = None) -> dict:
        """Import portable memory rows, then rebuild typed edges and conflicts."""
        from uuid import uuid4

        self._fresh()
        existing_by_id = {
            str(row["id"]): row for row in self.get_all()
        }
        existing_ids = set(existing_by_id)
        imported = 0
        skipped = 0
        errors = []
        now = time.time()
        rows_to_add = []
        relations_by_id = {}

        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            mem_id = str(item.get("id") or "")
            content = str(item.get("content") or "")
            relations = item.get("relations") if isinstance(item.get("relations"), list) else []
            if not content.strip():
                skipped += 1
                continue
            if not mem_id:
                mem_id = str(uuid4())[:12]

            try:
                mem_id = _require_memory_id(mem_id)
                _require_relation_ids(relations)
            except MemoryContractError as error:
                skipped += 1
                errors.append({"memory_id": mem_id, "error": error.to_dict()})
                continue
            if mem_id in existing_ids:
                skipped += 1
                if str(existing_by_id[mem_id].get("content") or "") == content:
                    relations_by_id[mem_id] = relations
                continue

            category = str(item.get("category") or "fact")
            contract_relations = []
            for relation in relations:
                if not isinstance(relation, dict):
                    continue
                normalized_relation = {"type": relation.get("type")}
                if relation.get("target_id"):
                    normalized_relation["target_id"] = relation["target_id"]
                elif relation.get("target"):
                    normalized_relation["target"] = relation["target"]
                contract_relations.append(normalized_relation)
            try:
                parsed = parse_content(
                    content,
                    category=category,
                    relations=contract_relations,
                )
                content = render_content(parsed)
                category = parsed.category
                vector = self._require_embedding(content)
            except MemoryContractError as error:
                skipped += 1
                errors.append({"memory_id": mem_id, "error": error.to_dict()})
                continue
            entities = item.get("entities") if isinstance(item.get("entities"), list) else []
            tags = item.get("tags") if isinstance(item.get("tags"), list) else []
            created_at = float(item.get("created_at") or now)

            rows_to_add.append({
                "id": mem_id,
                "content": content,
                "category": category,
                "entities": json.dumps(entities),
                "links": json.dumps([]),
                "relations": json.dumps(relations),
                "tags": json.dumps(tags),
                "quality": float(item.get("quality") or 0.5),
                "type": str(item.get("type") or category),
                "source": str(item.get("source") or "import"),
                "session_id": str(item.get("session_id") or ""),
                "user_id": str(item.get("user_id") or "hermes-user"),
                "created_at": created_at,
                "updated_at": float(item.get("updated_at") or now),
                "access_count": int(item.get("access_count") or 0),
                "accessed_at": float(item.get("accessed_at") or created_at),
                "vector": vector.tolist(),
            })
            relations_by_id[mem_id] = relations
            existing_ids.add(mem_id)
            imported += 1

        if edge_records is not None:
            for mem_id in relations_by_id:
                relations_by_id[mem_id] = []
            for edge in edge_records:
                if not isinstance(edge, dict):
                    continue
                source_id = str(edge.get("from") or edge.get("source_id") or "")
                if source_id not in relations_by_id:
                    continue
                target_id = str(edge.get("to") or edge.get("target_id") or "")
                if target_id and not is_canonical_memory_id(target_id):
                    continue
                relations_by_id[source_id].append({
                    "type": str(edge.get("relation_type") or edge.get("type") or ""),
                    "target_id": target_id,
                    "target": str(edge.get("target_label") or edge.get("target") or ""),
                })

        if rows_to_add:
            self._table.add(rows_to_add)

        edge_count = 0
        for mem_id, relations in relations_by_id.items():
            normalized = self._write_relations_list(mem_id, relations)
            self._table.update(
                f"id = {_sql_literal(mem_id)}",
                {"relations": json.dumps(normalized)},
            )
            edge_count += len(normalized)

        self._rebuild_all_links()
        for mem_id in relations_by_id:
            self.detect_conflicts_for(mem_id)
        restored = self.import_conflict_records(conflict_records or [])
        self._update_db_size()
        return {
            "success": True,
            "imported": imported,
            "skipped": skipped,
            "relations_rebuilt": edge_count,
            "conflicts_restored": restored,
            "errors": errors,
        }

    @_serialized_mutation
    def bulk_delete(self, memory_ids: list[str]) -> dict:
        """Delete multiple memories. Returns {deleted: N, errors: [...]}."""
        memory_ids = list(dict.fromkeys(_require_memory_id(mid) for mid in memory_ids))
        self._fresh()
        errors = []
        accepted = []
        for mid in memory_ids:
            try:
                rows = self._table.search().where(
                    f"id = {_sql_literal(mid)}"
                ).limit(2).to_list()
                if len(rows) != 1:
                    errors.append(mid)
                    continue
                if not self._close_conflicts_for_memory(mid, reason="memory deleted"):
                    errors.append(mid)
                    continue
                if not self._cleanup_edges_for_memory(mid):
                    errors.append(mid)
                    continue
                accepted.append(mid)
            except Exception as e:
                errors.append(mid)
                logger.error("Bulk delete failed for %s: %s", mid, e)
        if accepted:
            predicate = "id IN (" + ", ".join(
                _sql_literal(mid) for mid in accepted
            ) + ")"
            self._table.delete(predicate)
            self._rebuild_all_links()
            self._update_db_size()
        return {"deleted": len(accepted), "errors": errors}

    @staticmethod
    def _tier(memory: dict) -> int:
        match = re.search(r"\[Tier=([123])\]", str(memory.get("content") or ""))
        return int(match.group(1)) if match else 3

    def _decorate_read_quality(self, memory: dict) -> dict:
        """Expose durable utility and read-time freshness as separate signals."""
        persisted_value = memory.get("persisted_quality", memory.get("quality", 0.5))
        persisted = 0.5 if persisted_value is None else float(persisted_value)
        last_access = float(
            memory.get("accessed_at") or memory.get("created_at") or time.time()
        )
        days_since_access = max(0.0, (time.time() - last_access) / 86400)
        protected = self._tier(memory) == 1
        memory["persisted_quality"] = persisted
        memory["freshness"] = round(0.985 ** days_since_access, 4)
        memory["protected"] = protected
        memory["quality"] = max(0.5, persisted) if protected else persisted
        return memory

    def _compute_quality(self, memory: dict) -> float:
        """Compatibility accessor for the effective read quality."""
        return float(self._decorate_read_quality(dict(memory))["quality"])

    def get_by_id(self, memory_id: str) -> dict | None:
        """Get a memory by ID without mutating activity or quality."""
        memory_id = _require_memory_id(memory_id)
        memory_id_literal = _sql_literal(memory_id)
        self._fresh()
        try:
            result = self._table.search().where(
                f"id = {memory_id_literal}"
            ).limit(1).to_list()
            if not result:
                return None
            mem = dict(result[0])
            mem.pop("vector", None)
            self._parse_json_fields(mem)
            return self._decorate_read_quality(mem)
        except Exception as e:
            logger.error("get_by_id failed: %s", e)
            return None

    def _get_by_id_raw(self, memory_id: str) -> dict | None:
        """Get a memory by ID INCLUDING vector (for similarity computation)."""
        memory_id = _require_memory_id(memory_id)
        self._fresh()
        try:
            result = self._table.search().where(
                f"id = {_sql_literal(memory_id)}"
            ).limit(1).to_list()
            if not result:
                return None
            mem = dict(result[0])
            self._parse_json_fields(mem)
            return mem
        except Exception:
            return None

    def _get_all_raw(self) -> list[dict]:
        """Get all memories WITH vectors."""
        self._fresh()
        try:
            results = self._table.to_arrow()
            memories = []
            for i in range(results.num_rows):
                mem = {}
                for col in results.column_names:
                    val = results.column(col)[i].as_py()
                    mem[col] = val
                self._parse_json_fields(mem)
                memories.append(mem)
            return memories
        except Exception as e:
            logger.error("_get_all_raw failed: %s", e)
            return []

    def get_all(self) -> list[dict]:
        """Get all memories WITHOUT vectors."""
        self._fresh()
        try:
            columns = [name for name in self._table.schema.names if name != "vector"]
            memories = self._table.search().select(columns).to_list()
            for memory in memories:
                self._parse_json_fields(memory)
                self._decorate_read_quality(memory)
            return memories
        except Exception as e:
            logger.error("get_all failed: %s", e)
            return []

    def count(self) -> int:
        self._fresh()
        try:
            return self._table.count_rows()
        except Exception:
            return 0

    def _parse_json_fields(self, mem: dict):
        """Parse JSON string fields in-place."""
        for field in ("entities", "links", "tags"):
            if isinstance(mem.get(field), str):
                try:
                    mem[field] = json.loads(mem[field])
                except (json.JSONDecodeError, TypeError):
                    mem[field] = [] if field != "relations" else "[]"
        # relations is special — keep as JSON string for storage, parse for display
        if isinstance(mem.get("relations"), str):
            try:
                mem["relations"] = json.loads(mem["relations"])
            except (json.JSONDecodeError, TypeError):
                mem["relations"] = []

    def _merge_memory_rows(self, rows: list[dict]) -> int:
        """Replace complete existing memory rows in one Lance commit.

        LanceDB 0.34 exposes only update-all for merge-insert. Callers pass
        complete rows so vectors, timestamps, and unrelated fields survive.
        There is deliberately no insert or delete arm.
        """
        if not rows:
            return 0
        import pyarrow as pa

        json_fields = {"entities", "links", "relations", "tags"}
        encoded = []
        for row in rows:
            stored = {}
            for field in self._table.schema.names:
                value = row.get(field)
                if field in json_fields and not isinstance(value, str):
                    value = json.dumps(value or [])
                stored[field] = value
            encoded.append(stored)
        source = pa.Table.from_pylist(encoded, schema=self._table.schema)
        (
            self._table.merge_insert("id")
            .when_matched_update_all()
            .execute(source)
        )
        self._table.checkout_latest()
        return len(encoded)

    # -----------------------------------------------------------------------
    # Search
    # -----------------------------------------------------------------------

    def _search_hybrid(self, query: str, top_k: int = 10,
                       category: str | None = None) -> list[dict]:
        """Fuse BM25/vector ranks, then gate candidates on calibrated evidence."""
        self._fresh()
        embed_started = time.perf_counter()
        vector = self._require_embedding(query, field="query")
        embedding_ms = (time.perf_counter() - embed_started) * 1000
        search_started = time.perf_counter()
        pool = max(20, min(50, top_k * 5))
        # The vector column is 768 floats per row and is dropped right after:
        # not reading it halves the vector and FTS query time.
        columns = [name for name in self._table.schema.names if name != "vector"]
        try:
            vector_query = (
                self._table.search(vector.tolist()).distance_type("cosine")
                .select([*columns, "_distance"]).limit(pool)
            )
            if category:
                predicate = f"category = {_sql_literal(category)}"
                vector_query = vector_query.where(predicate)
            vector_rows = vector_query.to_list()
        except Exception as e:
            logger.error("Search failed: %s", e)
            return []
        try:
            lexical_query = self._table.search(query, query_type="fts").select([*columns, "_score"]).limit(pool)
            if category:
                lexical_query = lexical_query.where(
                    f"category = {_sql_literal(category)}"
                )
            lexical_rows = lexical_query.to_list()
        except Exception as error:
            logger.warning("Lexical branch failed during hybrid search: %s", error)
            lexical_rows = []
        search_ms = (time.perf_counter() - search_started) * 1000

        candidates: dict[str, dict] = {}
        for rank, row in enumerate(vector_rows, 1):
            item = candidates.setdefault(str(row["id"]), {"row": row, "rrf": 0.0})
            item["rrf"] += 1.0 / (60 + rank)
            item["distance"] = float(row.get("_distance", float("inf")))
        for rank, row in enumerate(lexical_rows, 1):
            item = candidates.setdefault(str(row["id"]), {"row": row, "rrf": 0.0})
            item["rrf"] += 1.0 / (60 + rank)
            item["bm25_score"] = float(row.get("_score", 0.0))

        memories = []
        ordered = sorted(candidates.values(), key=lambda item: (-item["rrf"], str(item["row"]["id"])))
        for item in ordered:
            distance = item.get("distance")
            bm25_score = item.get("bm25_score")
            if not (
                (distance is not None and distance <= SEARCH_MAX_COSINE_DISTANCE)
                or (bm25_score is not None and bm25_score >= SEARCH_MIN_BM25_SCORE)
            ):
                continue
            mem = dict(item["row"])
            mem.pop("vector", None)
            self._parse_json_fields(mem)
            self._decorate_read_quality(mem)
            mem["score"] = item["rrf"]
            mem["score_type"] = "rrf"
            mem["match_type"] = "hybrid" if distance is not None and bm25_score is not None else "vector" if distance is not None else "bm25"
            mem["metric"] = "cosine"
            mem["distance"] = distance
            mem["bm25_score"] = bm25_score
            mem["embedding_ms"] = round(embedding_ms, 3)
            mem["search_ms"] = round(search_ms, 3)
            memories.append(mem)
            if len(memories) >= top_k:
                break
        return memories

    def _search_lexical(self, query: str, top_k: int = 10,
                        category: str | None = None) -> list[dict]:
        """Return explicit best-effort BM25 matches without an admission gate.

        This is a caller-selected text-ranking contract, not a safe substitute
        for hybrid retrieval when embeddings are unavailable. The BM25 score
        distributions of weak and legitimate lexical matches overlap, so the
        embedding-failure path must abstain instead of calling this method.
        """
        self._fresh()
        try:
            base = self._table.search(query, query_type="fts").limit(top_k)
            if category:
                rows = base.where(f"category = {_sql_literal(category)}").to_list()
            else:
                rows = base.to_list()
        except Exception:
            needle = query.strip().strip('"').lower()
            rows = [
                row for row in self.get_all()
                if needle in (row.get("content") or "").lower()
                and (not category or row.get("category") == category)
            ][:top_k]

        memories = []
        for rank, row in enumerate(rows):
            memory = dict(row)
            memory.pop("vector", None)
            self._parse_json_fields(memory)
            self._decorate_read_quality(memory)
            memory["score"] = float(row.get("_score", 1.0 / (rank + 1)))
            memory["score_type"] = "bm25"
            memory["match_type"] = "bm25"
            memory["metric"] = "bm25"
            memory["distance"] = None
            memories.append(memory)
        return memories

    def _search_exact_literals(self, query: str, top_k: int,
                               category: str | None = None) -> list[dict]:
        tokens = []
        for match in re.finditer(
            r"(?:~?/|/)[^\s?]+|(?<![\w.-])[A-Za-z][A-Za-z0-9_.-]*=[^\s?]+",
            query or "",
        ):
            token = match.group(0).rstrip(".,;:!\"')]")
            # [Tier=N] is the rendered marker on every row of that tier, not a claim.
            if len(token) >= 4 and not token.lower().startswith("tier="):
                tokens.append(token)
        if not tokens:
            return []
        # Whole-token match: "port=80" must not hit "port=8080", nor "/opt/app"
        # hit "/opt/app-old". A trailing "/" (path prefix) or sentence dot is fine.
        patterns = [
            re.compile(rf"(?<![\w.-]){re.escape(token)}(?![\w-]|\.\w)") for token in tokens
        ]
        results = []
        for row in self.get_all():
            content = str(row.get("content") or "")
            if category and row.get("category") != category:
                continue
            if any(pattern.search(content) for pattern in patterns):
                item = dict(row)
                item.update({
                    "score": 1.0,
                    "score_type": "exact",
                    "retrieval_source": "direct",
                    "match_type": "exact_literal",
                    "match_field": "content",
                    "metric": "exact",
                    "distance": 0.0,
                })
                results.append(item)
        return results[:top_k]

    def _expand_relation_context(self, direct: list[dict], top_k: int,
                                 category: str | None = None, *,
                                 neighbor_budget: int = SEARCH_NEIGHBOR_BUDGET,
                                 diagnostics: dict | None = None) -> list[dict]:
        """Append one-hop typed neighbors while preserving direct-result priority."""
        results = list(direct[:top_k])
        seen = {str(memory.get("id")) for memory in results}
        budget = max(0, min(int(neighbor_budget), SEARCH_NEIGHBOR_BUDGET, top_k - len(results)))
        if len(results) >= top_k or budget == 0:
            return results

        edges = sorted(
            self.get_typed_edges(),
            key=lambda edge: (
                str(edge.get("from", "")),
                str(edge.get("to", "")),
                str(edge.get("relation_type", "")),
                str(edge.get("target_label", "")),
                float(edge.get("created_at", 0.0)),
            ),
        )
        candidates = []
        suppressed = 0
        for seed in direct:
            seed_id = str(seed.get("id"))
            for edge in edges:
                neighbor_id = ""
                direction = "outgoing"
                if edge["from"] == seed_id:
                    neighbor_id = edge["to"]
                elif edge["to"] == seed_id:
                    neighbor_id = edge["from"]
                    direction = "incoming"
                if not neighbor_id or neighbor_id in seen:
                    continue
                relation_type = str(edge["relation_type"])
                if relation_type in {"supersedes", "invalidates"} and direction == "outgoing":
                    suppressed += 1
                    seen.add(neighbor_id)
                    continue
                neighbor = self._get_by_id_raw(neighbor_id)
                if not neighbor or (category and neighbor.get("category") != category):
                    continue
                neighbor.pop("vector", None)
                self._parse_json_fields(neighbor)
                self._decorate_read_quality(neighbor)
                neighbor["score"] = None
                neighbor["score_type"] = "declared_relation"
                neighbor["retrieval_source"] = "relation"
                neighbor["match_type"] = "declared_relation"
                neighbor["metric"] = "declared_relation"
                neighbor["distance"] = None
                neighbor["relation_type"] = relation_type
                neighbor["relation_direction"] = direction
                neighbor["relation_seed_id"] = seed_id
                neighbor["relation_status"] = (
                    "replacement" if relation_type in {"supersedes", "invalidates"}
                    else "contradiction" if relation_type == "contradicts"
                    else "context"
                )
                candidates.append(neighbor)
                seen.add(neighbor_id)
        results.extend(candidates[:budget])
        if diagnostics is not None:
            diagnostics["suppressed_invalidated_neighbors"] = suppressed
            diagnostics["hidden_neighbors"] = max(0, len(candidates) - budget)
        return results

    def _hub_ids(self) -> set[str]:
        children = Counter(
            str(edge.get("to")) for edge in self.get_typed_edges()
            if edge.get("to") and str(edge.get("relation_type")) == "part_of"
        )
        return {memory_id for memory_id, count in children.items() if count >= HUB_MIN_CHILDREN}

    def _expand_hub_children(self, results: list[dict], top_k: int,
                             category: str | None = None, *,
                             neighbor_budget: int = SEARCH_NEIGHBOR_BUDGET,
                             diagnostics: dict | None = None) -> list[dict]:
        """When a direct result is a hub, fill the free slots with its relations.

        Direct results keep their rank and the abstention gate is untouched: only
        empty slots are filled, and nothing is added when nothing passed the gate.
        """
        try:
            hubs = self._hub_ids()
        except Exception as error:  # an unreadable edge table must not fail the search
            logger.debug("hub expansion skipped: %s", error)
            return results
        seeds = [memory for memory in results if str(memory.get("id")) in hubs]
        if not seeds:
            return results
        expanded = self._expand_relation_context(
            seeds, len(seeds) + (top_k - len(results)), category,
            neighbor_budget=neighbor_budget, diagnostics=diagnostics,
        )
        seen = {str(memory.get("id")) for memory in results}
        for neighbor in expanded[len(seeds):]:
            if len(results) >= top_k:
                break
            if str(neighbor.get("id")) in seen:
                continue
            neighbor["retrieval_source"] = "hub"
            results.append(neighbor)
            seen.add(str(neighbor.get("id")))
        return results

    def get_search_diagnostics(self) -> list[dict]:
        return list(self._search_diagnostics)

    def search_with_diagnostics(
        self, query: str, top_k: int = 10, category: str | None = None,
        mode: str = "auto", relation_depth: int = 1, *,
        neighbor_budget: int = SEARCH_NEIGHBOR_BUDGET,
        diagnostics: bool = False,
    ) -> dict:
        """Return bounded retrieval results and query-free observability data."""
        started = time.perf_counter()
        top_k = max(1, min(int(top_k), 50))
        relation_diagnostics: dict[str, Any] = {}
        exact_id = (query or "").strip().strip('"')
        embedding_ms = 0.0
        degraded = False
        degraded_reason = ""
        abstention_reason = ""
        embedding_error = ""

        if is_canonical_memory_id(exact_id):
            memory = self._get_by_id_raw(exact_id)
            results = []
            if memory and (not category or memory.get("category") == category):
                memory.pop("vector", None)
                self._parse_json_fields(memory)
                self._decorate_read_quality(memory)
                memory.update({"score": 1.0, "score_type": "exact", "retrieval_source": "direct", "search_mode": "lexical", "match_type": "exact_id", "match_field": "id", "metric": "exact", "distance": 0.0})
                results = [memory]
            route = "lexical"
            if not results:
                abstention_reason = "exact_id_not_found"
        else:
            results = self._search_exact_literals(query, top_k, category)
            route = route_search_mode(query) if mode == "auto" else mode
            if results:
                route = "lexical"
            else:
                if route not in {"hybrid", "lexical", "graph"}:
                    route = "hybrid"
                seed_limit = max(1, min(5, (top_k + 1) // 2)) if route == "graph" and relation_depth > 0 else top_k
                if route == "lexical":
                    results = self._search_lexical(query, seed_limit, category)
                else:
                    try:
                        results = self._search_hybrid(query, seed_limit, category)
                        embedding_ms = max((float(row.get("embedding_ms", 0.0)) for row in results), default=0.0)
                    except MemoryEmbeddingError as error:
                        embedding_error = error.issue.message
                        results = []
                        degraded = True
                        degraded_reason = "embedding_unavailable"
                        abstention_reason = "embedding_unavailable"
                for memory in results:
                    memory.setdefault("retrieval_source", "direct")
                    memory["search_mode"] = route
                if route == "graph" and relation_depth > 0:
                    results = self._expand_relation_context(
                        results, top_k, category,
                        neighbor_budget=neighbor_budget,
                        diagnostics=relation_diagnostics,
                    )
                elif relation_depth > 0 and results and len(results) < top_k:
                    results = self._expand_hub_children(
                        results, top_k, category, neighbor_budget=neighbor_budget,
                        diagnostics=relation_diagnostics,
                    )

        if not results and not abstention_reason:
            abstention_reason = "below_calibrated_evidence"
        elapsed_ms = (time.perf_counter() - started) * 1000
        for memory in results:
            memory.setdefault("retrieval_source", "direct")
            memory.setdefault("match_type", "bm25")
            memory.setdefault("metric", "bm25")
            memory.setdefault("distance", None)
            memory["route"] = route
            memory["degraded"] = degraded
            memory["embedding_ms"] = round(float(memory.get("embedding_ms", embedding_ms)), 3)
            memory["search_ms"] = round(elapsed_ms, 3)
        outcome = {
            "success": True,
            "count": len(results),
            "results": results,
            "route": route,
            "degraded": degraded,
            "degraded_reason": degraded_reason,
            "abstained": not results,
            "abstention_reason": abstention_reason,
            "message": embedding_error or (
                "results found" if results else "no reliable result passed calibrated evidence"
            ),
            "timings": {
                "embedding_ms": round(embedding_ms, 3),
                "search_ms": round(elapsed_ms, 3),
            },
        }
        if diagnostics:
            outcome["diagnostics"] = {
                "metric": "cosine",
                "max_cosine_distance": SEARCH_MAX_COSINE_DISTANCE,
                "min_bm25_score": SEARCH_MIN_BM25_SCORE,
                "neighbor_budget": min(max(int(neighbor_budget), 0), SEARCH_NEIGHBOR_BUDGET),
                "history_limit": SEARCH_DIAGNOSTIC_HISTORY_LIMIT,
                "score_semantics": "rrf_rank_not_probability",
                "lexical_policy": "explicit_best_effort_unfiltered",
                "embedding_failure_policy": "abstain",
                **engine_calibration_status(),
                **relation_diagnostics,
            }
            self._search_diagnostics.append({
                "timestamp": time.time(),
                "route": route,
                "result_ids": [str(row.get("id", "")) for row in results],
                "degraded": degraded,
                "abstention_reason": abstention_reason,
                "timings": dict(outcome["timings"]),
            })
        return outcome

    def search(self, query: str, top_k: int = 10, category: str | None = None,
               mode: str = "auto", relation_depth: int = 1) -> list[dict]:
        """Search locally with deterministic routing and optional one-hop expansion."""
        return self.search_with_diagnostics(
            query, top_k=top_k, category=category, mode=mode,
            relation_depth=relation_depth,
        )["results"]

    def graph(self) -> dict:
        """Return all memories as graph nodes + edges (entity-based links)."""
        self._fresh()
        memories = self.get_all()
        nodes = []
        for m in memories:
            content = m["content"]
            # Extract tier from content
            tier = "none"
            for t in ["1", "2", "3"]:
                if f"[Tier={t}]" in content:
                    tier = t
                    break
            nodes.append({
                "id": m["id"],
                "label": content[:30],
                "content": content,
                "category": m.get("category", "fact"),
                "entities": m.get("entities", []),
                "tags": m.get("tags", []),
                "quality": m.get("quality", 0.5),
                "type": m.get("type", m.get("category", "fact")),
                "tier": tier,
                "relations": m.get("relations", []),
                "created_at": m.get("created_at"),
                "access_count": m.get("access_count", 0),
            })
        edges = []
        for m in memories:
            links = m.get("links", [])
            if isinstance(links, str):
                try:
                    links = json.loads(links)
                except (json.JSONDecodeError, TypeError):
                    links = []
            for target in links:
                edges.append({"from": m["id"], "to": target})
        return {"nodes": nodes, "edges": edges}

    # -----------------------------------------------------------------------
    # Tag operations
    # -----------------------------------------------------------------------

    def get_tags(self) -> dict[str, int]:
        """Return all tags with their counts across all memories."""
        memories = self.get_all()
        tag_counts: dict[str, int] = {}
        for m in memories:
            tags = m.get("tags", [])
            if tags is None:
                tags = []
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except (json.JSONDecodeError, TypeError):
                    tags = []
            for tag in tags:
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
        return dict(sorted(tag_counts.items(), key=lambda x: -x[1]))

    @_serialized_mutation
    def update_tags(self, memory_id: str, tags: list[str]) -> bool:
        """Replace tags for a memory."""
        memory_id = _require_memory_id(memory_id)
        try:
            existing = self._get_by_id_raw(memory_id)
            if not existing:
                return False
            if set(tags) == set(existing.get("tags") or []):
                return True
            self._table.update(
                f"id = {_sql_literal(memory_id)}",
                {"tags": json.dumps(tags), "updated_at": time.time()},
            )
            return True
        except Exception:
            return False

    @_serialized_mutation
    def bulk_tag(self, memory_ids: list[str], add_tags: list[str] | None = None,
                 remove_tags: list[str] | None = None) -> dict:
        """Add/remove tags from multiple memories."""
        memory_ids = [_require_memory_id(mid) for mid in memory_ids]
        results = {"updated": 0, "errors": []}
        changed_rows = []
        now = time.time()
        for mid in memory_ids:
            try:
                mem = self._get_by_id_raw(mid)
                if not mem:
                    results["errors"].append(mid)
                    continue
                current_tags = set(mem.get("tags", []))
                if isinstance(current_tags, str):
                    try:
                        current_tags = set(json.loads(current_tags))
                    except (json.JSONDecodeError, TypeError):
                        current_tags = set()
                if add_tags:
                    current_tags.update(add_tags)
                if remove_tags:
                    current_tags.difference_update(remove_tags)
                if current_tags == set(mem.get("tags") or []):
                    continue
                mem["tags"] = sorted(current_tags)
                mem["updated_at"] = now
                changed_rows.append(mem)
            except Exception as e:
                results["errors"].append(mid)
                logger.error("Bulk tag failed for %s: %s", mid, e)
        results["updated"] = self._merge_memory_rows(changed_rows)
        return results

    @_serialized_mutation
    def rename_tag(self, old_name: str, new_name: str) -> int:
        """Rename a tag across all memories. Returns number of memories updated."""
        if old_name == new_name:
            return 0
        memories = self._get_all_raw()
        changed_rows = []
        now = time.time()
        for m in memories:
            tags = m.get("tags", [])
            if tags is None:
                tags = []
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except (json.JSONDecodeError, TypeError):
                    tags = []
            if old_name in tags:
                new_tags = [new_name if t == old_name else t for t in tags]
                if set(new_tags) == set(tags):
                    continue
                m["tags"] = new_tags
                m["updated_at"] = now
                changed_rows.append(m)
        return self._merge_memory_rows(changed_rows)

    @_serialized_mutation
    def delete_tag(self, tag: str) -> int:
        """Remove a tag from all memories. Returns number of memories updated."""
        memories = self._get_all_raw()
        changed_rows = []
        now = time.time()
        for m in memories:
            tags = m.get("tags", [])
            if tags is None:
                tags = []
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except (json.JSONDecodeError, TypeError):
                    tags = []
            if tag in tags:
                new_tags = [t for t in tags if t != tag]
                m["tags"] = new_tags
                m["updated_at"] = now
                changed_rows.append(m)
        return self._merge_memory_rows(changed_rows)

    @_serialized_mutation
    def merge_tags(self, sources: list[str], target: str) -> int:
        """Merge multiple tags into one. Returns number of memories updated."""
        memories = self._get_all_raw()
        changed_rows = []
        now = time.time()
        source_set = set(sources)
        for m in memories:
            tags = m.get("tags", [])
            if tags is None:
                tags = []
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except (json.JSONDecodeError, TypeError):
                    tags = []
            has_source = any(t in source_set for t in tags)
            if has_source:
                new_tags = set(tags)
                new_tags.difference_update(source_set)
                new_tags.add(target)
                if new_tags == set(tags):
                    continue
                m["tags"] = sorted(new_tags)
                m["updated_at"] = now
                changed_rows.append(m)
        return self._merge_memory_rows(changed_rows)

    # -----------------------------------------------------------------------
    # Filtered queries
    # -----------------------------------------------------------------------

    def get_by_filters(self, category: str | None = None, type_: str | None = None,
                       tag: str | None = None, quality_min: float | None = None,
                       quality_max: float | None = None,
                       date_from: float | None = None, date_to: float | None = None,
                       search_query: str | None = None,
                       offset: int = 0, limit: int = 20,
                       tier: str | int | None = None) -> dict:
        """Get memories with filters. Returns {memories, total, offset, limit}."""
        memories = self.get_all()
        if tier not in (None, ""):
            # Tier is the [Tier=N] marker in the content, not a column.
            marker = f"[Tier={int(tier)}]"
            memories = [m for m in memories if marker in str(m.get("content") or "")]

        # Apply filters
        if category:
            memories = [m for m in memories if m.get("category") == category]
        if type_:
            memories = [m for m in memories if m.get("type") == type_]
        if tag:
            memories = [m for m in memories if tag in (m.get("tags") or [])]
        if quality_min is not None:
            memories = [m for m in memories if (m.get("quality") or 0) >= quality_min]
        if quality_max is not None:
            memories = [m for m in memories if (m.get("quality") or 0) <= quality_max]
        if date_from:
            memories = [m for m in memories if (m.get("created_at") or 0) >= date_from]
        if date_to:
            memories = [m for m in memories if (m.get("created_at") or 0) <= date_to]
        if search_query:
            q = search_query.lower()
            memories = [m for m in memories if q in m.get("content", "").lower()]

        # Sort by created_at desc
        memories.sort(key=lambda m: m.get("created_at", 0), reverse=True)

        total = len(memories)
        page = memories[offset:offset + limit]

        return {"memories": page, "total": total, "offset": offset, "limit": limit}

    def get_timeline(self) -> list[dict]:
        """Group memories by day. Returns list of {date, count, memories}."""
        memories = self.get_all()
        from collections import defaultdict
        groups = defaultdict(list)
        for m in memories:
            ts = m.get("created_at", 0)
            day = time.strftime("%Y-%m-%d", time.gmtime(ts))
            groups[day].append(m)

        result = []
        for day in sorted(groups.keys(), reverse=True):
            result.append({
                "date": day,
                "count": len(groups[day]),
                "memories": sorted(groups[day], key=lambda m: m.get("created_at", 0), reverse=True),
            })
        return result

    def get_duplicates(self, threshold: float = 0.9) -> list[dict]:
        """Find duplicate memories by vector similarity. Returns groups of similar memories."""
        raw = self._get_all_raw()
        if len(raw) < 2:
            return []

        vectors = []
        mems = []
        for r in raw:
            vec = r.get("vector")
            if vec is None or not isinstance(vec, (list, np.ndarray)) or len(np.array(vec, dtype=np.float32)) < 2:
                continue
            v = np.array(vec, dtype=np.float32)
            norm = np.linalg.norm(v)
            if norm < 0.001:
                continue
            vectors.append(v / norm)
            mems.append(r)

        if len(vectors) < 2:
            return []

        vec_matrix = np.array(vectors, dtype=np.float32)
        sim_matrix = np.dot(vec_matrix, vec_matrix.T)
        n = len(mems)

        # Find groups using connected components
        visited = set()
        groups = []
        for i in range(n):
            if i in visited:
                continue
            group = [i]
            visited.add(i)
            for j in range(i + 1, n):
                if j in visited:
                    continue
                if float(sim_matrix[i][j]) >= threshold:
                    group.append(j)
                    visited.add(j)
            if len(group) >= 2:
                groups.append([mems[idx] for idx in group])

        result = []
        for g in groups:
            result.append({
                "size": len(g),
                "memories": [{
                    "id": m["id"],
                    "content": m["content"][:200],
                    "category": m.get("category", "fact"),
                    "type": m.get("type", m.get("category", "fact")),
                    "tags": m.get("tags", []),
                    "quality": m.get("quality", 0.5),
                    "created_at": m.get("created_at", 0),
                } for m in g],
            })
        return result

    def get_stale(self, days: int = 90, quality_max: float = 0.3) -> list[dict]:
        """Find stale memories — old + low quality."""
        now = time.time()
        cutoff = now - (days * 86400)
        memories = self.get_all()
        stale = []
        for m in memories:
            created = m.get("created_at", now)
            persisted_quality = m.get("persisted_quality", m.get("quality", 0.5))
            quality = m.get("quality", persisted_quality)
            if not m.get("protected") and created < cutoff and quality <= quality_max:
                item = dict(m)
                item["persisted_quality"] = persisted_quality
                item["quality"] = quality
                stale.append(item)
        stale.sort(key=lambda m: m.get("created_at", 0))
        return stale

    def get_projection(self, n_neighbors: int = 15, min_dist: float = 0.1) -> dict:
        """Compute a bounded UMAP projection with explicit operational state."""
        self._fresh()
        raw = (
            self._table.search()
            .select(["id", "content", "category", "type", "tags", "quality", "created_at", "vector"])
            .limit(PROJECTION_MAX_POINTS)
            .to_list()
        )
        vectors = []
        mems = []
        for r in raw:
            vec = r.get("vector")
            if vec is None or not isinstance(vec, (list, np.ndarray)):
                continue
            v = np.array(vec, dtype=np.float32)
            norm = np.linalg.norm(v)
            if norm < 0.001:
                continue
            vectors.append(v / norm)
            mems.append(r)

        if len(vectors) < 3:
            return {
                "state": "no_data",
                "message": "At least 3 valid embeddings are required.",
                "points": [],
                "budget": PROJECTION_MAX_POINTS,
            }

        try:
            import umap
            vec_matrix = np.array(vectors, dtype=np.float32)
            reducer = umap.UMAP(n_neighbors=min(n_neighbors, len(vectors) - 1),
                                min_dist=min_dist, random_state=42)
            embedding = reducer.fit_transform(vec_matrix)
            points = []
            for i, m in enumerate(mems):
                points.append({
                    "id": m["id"],
                    "x": float(embedding[i][0]),
                    "y": float(embedding[i][1]),
                    "content": m["content"][:100],
                    "category": m.get("category", "fact"),
                    "type": m.get("type", m.get("category", "fact")),
                    "tags": m.get("tags", []),
                    "quality": m.get("quality", 0.5),
                    "created_at": m.get("created_at", 0),
                })
            return {
                "state": "ready",
                "points": points,
                "count": len(points),
                "budget": PROJECTION_MAX_POINTS,
                "truncated": len(raw) >= PROJECTION_MAX_POINTS,
            }
        except ImportError:
            logger.warning("umap-learn not installed — skipping projection")
            return {
                "state": "dependency_missing",
                "dependency": "umap-learn",
                "message": "Install umap-learn to enable the projection.",
                "points": [],
                "budget": PROJECTION_MAX_POINTS,
            }
        except Exception as e:
            logger.warning("UMAP projection failed: %s", e)
            return {
                "state": "projection_failed",
                "error": str(e)[:300],
                "points": [],
                "budget": PROJECTION_MAX_POINTS,
            }

    def get_clusters(self, threshold: float = 0.6, min_size: int = 2) -> dict:
        """Find stable semantic clusters and report their discrimination limits."""
        raw = sorted(
            self._get_all_raw(), key=lambda row: str(row.get("id") or "")
        )
        vectors = []
        mems = []
        for r in raw:
            vec = r.get("vector")
            if vec is None or not isinstance(vec, (list, np.ndarray)):
                continue
            v = np.array(vec, dtype=np.float32)
            norm = np.linalg.norm(v)
            if norm < 0.001:
                continue
            vectors.append(v / norm)
            mems.append(r)

        total_memories = len(raw)
        if len(vectors) < 3:
            return {
                "clusters": [],
                "diagnostics": {
                    "total_memories": total_memories,
                    "vector_memories": len(vectors),
                    "vector_coverage": round(
                        len(vectors) / total_memories, 3
                    ) if total_memories else 0.0,
                    "clustered_memories": 0,
                    "cluster_coverage": 0.0,
                    "isolated_memories": total_memories,
                    "largest_group_size": 0,
                    "largest_group_share": 0.0,
                    "low_discrimination": False,
                },
            }

        vec_matrix = np.array(vectors, dtype=np.float32)
        sim_matrix = np.dot(vec_matrix, vec_matrix.T)
        n = len(mems)

        # Build adjacency
        adj = {i: set() for i in range(n)}
        for i in range(n):
            for j in range(i + 1, n):
                if float(sim_matrix[i][j]) >= threshold:
                    adj[i].add(j)
                    adj[j].add(i)

        # Label propagation
        labels = list(range(n))
        changed = True
        max_iter = 20
        it = 0
        import random
        rng = random.Random(CLUSTER_RANDOM_SEED)
        while changed and it < max_iter:
            changed = False
            it += 1
            order = list(range(n))
            rng.shuffle(order)
            for i in order:
                if not adj[i]:
                    continue
                neighbor_labels = {}
                for nb in sorted(adj[i]):
                    lbl = labels[nb]
                    neighbor_labels[lbl] = neighbor_labels.get(lbl, 0) + 1
                if not neighbor_labels:
                    continue
                best_count = max(neighbor_labels.values())
                best_label = min(
                    label for label, count in neighbor_labels.items()
                    if count == best_count
                )
                if labels[i] != best_label:
                    labels[i] = best_label
                    changed = True

        # Group by label
        groups = {}
        for i, lbl in enumerate(labels):
            if lbl not in groups:
                groups[lbl] = []
            groups[lbl].append(i)

        # Build result
        clusters = []
        for lbl, indices in groups.items():
            if len(indices) < min_size:
                continue
            members = []
            for idx in indices:
                m = mems[idx]
                members.append({
                    "id": m["id"],
                    "content": m["content"][:100],
                    "category": m.get("category", "fact"),
                    "type": m.get("type", m.get("category", "fact")),
                    "tags": m.get("tags", []),
                    "quality": m.get("quality", 0.5),
                    "created_at": m.get("created_at", 0),
                })
            # Centroid = average of member vectors projected
            member_vecs = np.array([vectors[idx] for idx in indices], dtype=np.float32)
            centroid = member_vecs.mean(axis=0)
            clusters.append({
                "id": str(mems[indices[0]]["id"]),
                "size": len(members),
                "members": members,
                "centroid": {"x": float(centroid[0]), "y": float(centroid[1])},
            })

        clusters.sort(key=lambda cluster: (-cluster["size"], cluster["id"]))
        largest_group_size = max((len(indices) for indices in groups.values()), default=0)
        largest_group_share = (
            largest_group_size / len(mems) if mems else 0.0
        )
        clustered_memories = sum(cluster["size"] for cluster in clusters)
        graph_isolates = sum(not neighbors for neighbors in adj.values())
        diagnostics = {
            "total_memories": total_memories,
            "vector_memories": len(mems),
            "vector_coverage": round(
                len(mems) / total_memories, 3
            ) if total_memories else 0.0,
            "clustered_memories": clustered_memories,
            "cluster_coverage": round(
                clustered_memories / total_memories, 3
            ) if total_memories else 0.0,
            "isolated_memories": graph_isolates + (total_memories - len(mems)),
            "largest_group_size": largest_group_size,
            "largest_group_share": round(largest_group_share, 3),
            "low_discrimination": (
                largest_group_size >= min_size
                and largest_group_share >= CLUSTER_LOW_DISCRIMINATION_SHARE
            ),
        }
        return {"clusters": clusters, "diagnostics": diagnostics}

    # -----------------------------------------------------------------------
    # Linking
    # -----------------------------------------------------------------------

    def _rebuild_links_for(self, memory_id: str) -> None:
        """Recalculate this memory and old/new incoming neighbors, without appends."""
        self._rebuild_entity_links(_require_memory_id(memory_id))

    def _rebuild_all_links(self) -> None:
        """Migrate/rebuild derived links using the stable ID policy, differentially."""
        self._rebuild_entity_links()

    def _rebuild_entity_links(self, memory_id: str | None = None) -> None:
        """Write only changed link sets; callers own the existing writer batch."""
        all_memories = self._get_all_raw()
        mem_sigs = {}
        stored_links = {}
        for m in all_memories:
            entities = set(m.get("entities", []))
            sig = {e for e in entities if e not in _STOP_ENTITIES}
            mem_id = str(m["id"])
            mem_sigs[mem_id] = sig
            raw_links = m.get("links") or []
            if isinstance(raw_links, str):
                try:
                    raw_links = json.loads(raw_links)
                except (json.JSONDecodeError, TypeError):
                    raw_links = []
            stored_links[mem_id] = [str(link) for link in raw_links]

        if memory_id is not None and memory_id not in mem_sigs:
            return
        selected = _select_entity_links(mem_sigs)
        changed_rows = []
        rows_by_id = {str(memory["id"]): memory for memory in all_memories}
        for mem_id, targets in selected.items():
            previous = stored_links[mem_id]
            # A target change can affect old or newly selected incoming links,
            # even when that neighbor is outside the target's own eight links.
            if (memory_id is not None and mem_id != memory_id
                    and memory_id not in previous and memory_id not in targets):
                continue
            if set(targets) == set(previous):
                continue
            rows_by_id[mem_id]["links"] = targets
            changed_rows.append(rows_by_id[mem_id])
        changed = self._merge_memory_rows(changed_rows)
        if changed:
            logger.info("links rebuilt for %d of %d memories", changed, len(mem_sigs))

    @_serialized_mutation
    def update_entities(self, memory_id: str, entities: list[str]) -> bool:
        """Update entities/tags for a memory. Rebuilds links."""
        memory_id = _require_memory_id(memory_id)
        try:
            existing = self._get_by_id_raw(memory_id)
            if not existing:
                return False
            if set(entities) == set(existing.get("entities") or []):
                return True
            self._table.update(
                f"id = {_sql_literal(memory_id)}",
                {"entities": json.dumps(entities), "updated_at": time.time()},
            )
            self._rebuild_all_links()
            return True
        except Exception:
            return False

    # -----------------------------------------------------------------------
    # Internal
    # -----------------------------------------------------------------------

    def _update_db_size(self):
        self._db_size = self._compute_db_size()
