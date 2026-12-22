# llamacpp_service.py – manage the llama.cpp server (llama-server) lifecycle.
#
# When the user selects "llama.cpp" in the provider dropdown, the app auto-starts
# the local llama-server with the model chosen in the UI (not a fixed config path);
# when they switch to another provider, it is stopped.
#
# It reuses voiceguide_llama.cpp_guide/config.json for the executable + host/port,
# but the *model* is taken from the UI selection so the server loads exactly what
# the user picked from the models/ folder.

import json
import os
import re
import socket
import subprocess
import shutil
import threading
import time

from paths import root_path


def _nvidia_offload():
    """(prefix, extra_env) that makes llama-server run on the NVIDIA dGPU.

    On a MUX-less hybrid laptop the display panel is wired to the AMD iGPU, so
    Vulkan's *default* device is the AMD - and without this, the model would
    silently load onto the iGPU while the RTX sat idle (VRAM estimates read the
    NVIDIA, the server ran on the AMD). prime-run flips the default to NVIDIA.

    Returns ([] , {}) when there is nothing to offload to, so machines without a
    dGPU keep their working iGPU fallback untouched.
    """
    if os.name == "nt":
        return [], {}
    pr = shutil.which("prime-run")
    if pr is None:
        pr = os.path.expanduser("~/.local/bin/prime-run")
        if not os.access(pr, os.X_OK):
            pr = None
    if pr is None or not os.path.exists("/dev/nvidia0"):
        return [], {}
    return [pr], {
        "__NV_PRIME_RENDER_OFFLOAD": "1",
        "__VK_LAYER_NV_optimus": "NVIDIA_only",
        "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
    }

CONFIG_PATH = root_path("voiceguide_llama.cpp_guide", "config.json")

_process = None
_running_model = None
_running_ctx = None
_lock = threading.Lock()
# Anti-storm: the timestamp of the last spawn we did. While a server is still
# loading, a new request must reuse it instead of starting a second copy.
_last_spawn = 0.0
_SPAWN_COOLDOWN = 20.0
# Idle unload: the model is only needed while you are talking to it.
_last_used = 0.0
_idle_thread_started = False
# Set when the GPU runs out of memory during generation. -1 = let llama.cpp decide,
# otherwise the number of layers to put on the GPU (0 = CPU only).
_gpu_layers_override = -1


def gpu_oom_recovery(error_text: str) -> dict:
    """React to a GPU out-of-memory failure: try again with less on the GPU.

    A Vulkan/CUDA allocation can fail *during generation* even though the model
    loaded, because the decode buffers only need allocating then:

        decode() failed: vk::Device::allocateMemory: ErrorOutOfDeviceMemory

    The model server is then unusable until it is restarted with a smaller GPU
    footprint, so we stop it and remember to put fewer layers there next time -
    fewer layers, then KV in RAM, then the CPU. The next message picks it up.
    """
    global _gpu_layers_override, _last_spawn
    if "outofdevicememory" not in (error_text or "").lower().replace(" ", "") \
            and "failed to allocate" not in (error_text or "").lower() \
            and "out of memory" not in (error_text or "").lower():
        return {"handled": False}
    current = _gpu_layers_override
    if current < 0:
        # We let llama.cpp fit the layers; step down to a deliberately small number
        # so the weights are not the problem any more.
        _gpu_layers_override = 16
        detail = "16 layers on the GPU, the rest on the CPU"
    elif current > 0:
        _gpu_layers_override = 0
        detail = "CPU only (the GPU ran out of memory twice)"
    else:
        _gpu_layers_override = 0
        detail = "CPU only - the GPU is too full right now"
    stop()
    _last_spawn = 0.0                    # allow the next request to start immediately
    _log("GPU out of memory; next start will use {}".format(detail))
    return {"handled": True, "detail": detail}

# Common GGUF quantization suffixes, used to split a model name into its base name
# so the mmproj projector can be paired with the right text model.
_QUANT_TOKENS = {
    "q4_k_m", "q5_k_m", "q6_k", "q8_0", "q4_0", "q5_0", "bf16", "f16", "f32",
    "q2_k", "q3_k", "q8_k", "q4_k_s", "q5_k_s", "q3_k_s", "q2_k_s", "q4_k", "q5_k",
    # XL / L variants (e.g. gemma-4 Q4_K_XL, Q4_K_L) — without these the quant is
    # not stripped, so a gemma-4 model's base name stays full and its mmproj pair
    # ("mmproj-BF16.gguf") fails to match.
    "q4_k_xl", "q5_k_xl", "q6_k_xl", "q4_k_l", "q5_k_l", "q4_k_m_xl",
    "q8_0_xl", "f16_xl",
}
_QUANT_SET = {q.replace("_", "") for q in _QUANT_TOKENS}


def _base_gguf_name(filename: str):
    """Return a model's base name: no .gguf, no mmproj marker, no trailing quant.

    Handles both projector naming styles so the shared base is recoverable:
      - mmproj-MODEL-<quant>.gguf   (prefix)
      - MODEL.mmproj-bf16.gguf      (suffix, e.g. VideoGuard)
    """
    name = os.path.splitext(filename)[0]
    if name.lower().startswith("mmproj-"):
        name = name[len("mmproj-"):]
    # A ".mmproj-…" suffix marks a projector (VideoGuard style); strip it too.
    lower = name.lower()
    idx = lower.find(".mmproj")
    if idx > 0:
        name = name[:idx]
    parts = name.split("-")
    while parts and parts[-1].lower().replace("_", "") in _QUANT_SET:
        parts.pop()
    return "-".join(parts)


def _is_mmproj(basename: str):
    """True if a .gguf basename is a vision projector.

    Supports many naming conventions so nothing is hard-coded:
      - prefix:   mmproj-<model>-<quant>.gguf        (Qwen-VL style)
      - suffix:   <model>.mmproj-bf16.gguf           (VideoGuard style)
      - hyphen:   <model>-mmproj-BF16.gguf           (gemma-4 universal style)
    Any basename containing "mmproj" (as a token) is a projector.
    """
    return "mmproj" in basename.lower()


def _model_roots():
    """The directories scanned for GGUF models (each scanned recursively).

    Each root has a DIFFERENT capability restriction — the folder a model lives in
    declares what input it accepts (see ``model_capabilities``):
      - models/                     → text + image(vision) input
      - video_model/                → video input only
      - universal_models_to_text/   → all inputs (text, image, video, audio) to text
    Keeping them as SEPARATE roots is what stops a video/universal model's projector
    from overlapping with image-text models.
    """
    return [
        os.path.abspath(root_path("models")),
        os.path.abspath(root_path("video_model")),
        os.path.abspath(root_path("universal_models_to_text")),
    ]


def model_capabilities(model_path):
    """Return the set of input capabilities for a model based on its folder.

    The folder is the restriction: it tells the app what the model is allowed to
    read, so a video posted to a models/ model is rejected instead of silently fed
    frames. Returns a set like {"text", "image"} / {"video"} / {"text","image","video","audio"}.

    "Allowed by the folder" is then narrowed by what the GGUF can really do: a model
    only SEES if a vision projector (mmproj) is paired with it, so a projector-less
    model in models/ drops back to {"text"}. Without that, EVERY text-only model in
    models/ advertised "text+image" (qwen2.5-7b-instruct has no projector at all) and
    an image could be attached to a model that cannot read it.
    """
    mp = os.path.abspath(model_path or "")
    models_root = os.path.abspath(root_path("models"))
    roots = {
        models_root: {"text", "image"},
        os.path.abspath(root_path("video_model")): {"video"},
        os.path.abspath(root_path("universal_models_to_text")): {"text", "image", "video", "audio"},
    }
    # Match the deepest root that is an ancestor of the model path.
    best = None
    for root, caps in roots.items():
        if mp == root or mp.startswith(root + os.sep):
            if best is None or len(root) > len(best[0]):
                best = (root, caps)
    if best is None:
        return {"text", "image"}  # default: treat unknown as text+image
    root, caps = best
    if root == models_root and "image" in caps:
        try:
            if not find_mmproj(mp):
                caps = set(caps) - {"image"}
        except Exception:  # noqa: BLE001 - a failed probe must not drop a capability
            pass
    return caps


def _list_gguf_files(subdir=None):
    """All .gguf files under the model roots, recursively, as absolute paths.

    `subdir` (legacy) restricts to a single root; by default every root is scanned.

    The extension is matched case-insensitively on purpose: ``glob("*.gguf")`` is
    case-sensitive on Linux but NOT on Windows/macOS, so a ``Model.GGUF`` file was
    silently invisible on Linux while the identical file appeared on the other two.
    Listing every file and filtering keeps the three platforms behaving the same.
    """
    import glob
    roots = [os.path.abspath(root_path(subdir))] if subdir else _model_roots()
    files = []
    for r in roots:
        if os.path.isdir(r):
            for f in glob.glob(os.path.join(r, "**", "*"), recursive=True):
                if os.path.isfile(f) and os.path.basename(f).lower().endswith(".gguf"):
                    files.append(f)
    return files


def _folder_mmproj(model_path: str):
    """Find a projector (.gguf) in the SAME folder as the model.

    Two layouts are supported (both automatic, no hard-coding):
      - subfolder: models/<name>/<model>.gguf + <name>/<proj>.gguf
      - dedicated root: universal_models_to_text/<model>.gguf + <proj>.gguf
        (the root IS the model folder, so the projector next to it pairs directly)

    Returns None if no projector sits beside the model, or if the folder is
    ambiguous (multiple projectors and it isn't clearly the model's own folder).
    """
    model_dir = os.path.dirname(os.path.abspath(model_path))
    roots = _model_roots()
    # Collect projectors in the same directory as the model.
    same_dir_mmproj = [
        f for f in _list_gguf_files()
        if os.path.dirname(os.path.abspath(f)) == model_dir
        and _is_mmproj(os.path.basename(f))
    ]
    if not same_dir_mmproj:
        return None
    # Subfolder of a root → unambiguous, return the projector there.
    if any(model_dir != r and model_dir.startswith(r + os.sep) for r in roots):
        return same_dir_mmproj[0]
    # Model sits directly in a capability ROOT (e.g. universal_models_to_text/).
    # Pair only when there's exactly one projector beside it (unambiguous).
    if model_dir in roots and len(same_dir_mmproj) == 1:
        return same_dir_mmproj[0]
    return None


def find_mmproj(model_path: str):
    """Find the vision-projector (mmproj-*.gguf) that pairs with a text model.

    Priority (all automatic, none hard-coded):
      1) Same folder as the model (recommended organized layout).
      2) Shared base name across models/ (mmproj-BASE-<quant> pairs with BASE-<quant>.gguf).
      3) Explicit `mmproj_pairs` map in voiceguide_llama.cpp_guide/config.json (optional override).
      4) A generic quant-only projector (mmproj-BF16.gguf) for a known vision model.
    """
    # 1) Folder pairing — matches the "one subfolder per model" layout.
    folder_mp = _folder_mmproj(model_path)
    if folder_mp:
        return folder_mp

    model_base = _base_gguf_name(os.path.basename(model_path))
    if not model_base:
        return None
    model_base_l = model_base.lower()

    # 2) Name-based match across all gguf files.
    for f in _list_gguf_files():
        bn = os.path.basename(f)
        if _is_mmproj(bn):
            mbase = _base_gguf_name(bn)
            mbase_l = mbase.lower() if mbase else ""
            if mbase_l and (mbase_l in model_base_l or model_base_l in mbase_l):
                return f

    # 3) Explicit pairing map (config): { "model_base": "mmproj-file.gguf" }
    cfg = _config() or {}
    pairs = cfg.get("mmproj_pairs") or {}
    for mb, mp in pairs.items():
        if mb.lower() in model_base_l or model_base_l in mb.lower():
            p = os.path.abspath(root_path("models", mp))
            if os.path.isfile(p):
                return p

    # 4) Generic quant-only projector (e.g. mmproj-BF16.gguf) for a known vision
    #    model. Only used when it is UNAMBIGUOUS — i.e. there is exactly one such
    #    generic projector. If several exist we can't tell which belongs to which
    #    model, so we refuse to guess rather than load a wrong projector (which
    #    crashes the server on startup).
    vision_hints = ("vl", "-vl", "vision", "gemma", "llava", "minicpm",
                    "pixtral", "phi-3.5", "phi3", "qwen2.5-vl", "qwen2vl", "smolvlm", "internvl")
    if any(h in model_base_l for h in vision_hints):
        generic = [f for f in _list_gguf_files()
                   if _is_mmproj(os.path.basename(f))
                   and not _base_gguf_name(os.path.basename(f))]
        if len(generic) == 1:
            return generic[0]
    return None


def _config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def resolve_model(value):
    """Resolve a reference to an absolute path on disk — portable across OSes.

    Handles, in order:
      1. an absolute path (normalising both / and \\ separators)
      2. a command name on PATH (e.g. "llama-server" — for executables)
      3. a bare/relative .gguf name, searched under models/, video_model/ and
         universal_models_to_text/
    """
    if not value:
        return None
    value = str(value).strip().strip('"')
    # Normalise separators so a Windows-style "models\\foo.gguf" written in
    # config.json still resolves on Linux, and vice-versa.
    norm = value.replace("\\", os.sep).replace("/", os.sep)
    p = os.path.abspath(norm)
    if os.path.isfile(p):
        return p
    # Command on PATH (for the llama-server executable).
    import shutil
    which = shutil.which(norm) or shutil.which(os.path.basename(norm))
    if which and os.path.isfile(which):
        return which
    # Relative/bare .gguf filename → search the model roots recursively.
    base = os.path.basename(norm)
    for f in _list_gguf_files():
        if os.path.basename(f).lower() == base.lower():
            return f
    # A SHORT name — no .gguf, no quant suffix. The pickers show
    # "qwen2.5-7b-instruct" while the file is "qwen2.5-7b-instruct-q4_k_m.gguf";
    # without this pass resolve_model returned the abspath of a file that does
    # not exist, and start() then fell into the best-fit auto-pick and loaded a
    # DIFFERENT model than the one the user chose.
    if not base.lower().endswith(".gguf"):
        for f in _list_gguf_files():
            # Skip vision projectors: "mmproj-Qwen3.5-9B-Uncensored-…-BF16.gguf"
            # shares the model's base name and sorts BEFORE the model file, so
            # without this guard the short name resolved to the projector and
            # start() loaded a vision stub instead of the language model.
            if _is_mmproj(os.path.basename(f)):
                continue
            if _base_gguf_name(os.path.basename(f)).lower() == base.lower():
                return f
    return p


def _llama_build_version(exe):
    """Build number of a llama-server binary (b13494 / build 13494 -> 13494), or 0.

    Read from the install path first (tools/llama.cpp/b13563/...), otherwise ask
    the binary: `llama-server --version` prints "version: b13563 (hash)" or
    "version: 1.2.0-dev (build 13494, commit ...)". The number is what lets the
    resolver pick the newest build instead of whichever path happened to be
    listed first - a stale WinGet copy used to shadow a newer build, and every
    model with a new architecture failed with "unknown model architecture".
    """
    try:
        parts = os.path.abspath(exe).replace("\\", "/").split("/")
        for part in parts:
            m = re.fullmatch(r"b(\d+)", part)
            if m:
                return int(m.group(1))
    except Exception:
        pass
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=8)
        text = (out.stdout or "") + "\n" + (out.stderr or "")
        m = re.search(r"build\s+(\d+)", text) or re.search(r"version:\s*b?(\d+)", text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 0


def _resolve_llama_server_exe(value):
    """Resolve the llama-server executable portably (Windows, Linux, WSL, Docker).

    The config may hold a Windows-only path or a bare command name. Instead of
    forcing users to hand-edit that path, we fall back through, in order:

      0. the ``LLAMA_SERVER`` env var (e.g. `LLAMA_SERVER=/usr/bin/llama-server`)
      1. the configured path (normalised — ``\\``/``/`` both work)
      2. a command name on PATH ("llama-server" / "llama-server.exe")
      3. common install locations (winget/Program Files on Windows; /usr/local/bin,
         /usr/bin, /opt, ~/.local/bin, ~/llama.cpp, release-tarball dirs on Linux)
    """
    import glob
    import shutil

    # 0) Explicit env override (useful for Docker / non-standard installs).
    env_exe = os.environ.get("LLAMA_SERVER", "").strip()
    if env_exe:
        p = resolve_model(env_exe)
        if p and os.path.isfile(p):
            return p
        for name in ("llama-server", "llama-server.exe"):
            w = shutil.which(name)
            if w and os.path.isfile(w):
                return w

    # 1) Explicit configured path (Windows or POSIX separators).
    p = resolve_model(value)
    if p and os.path.isfile(p):
        return p

    # 2) Command name on PATH (covers a bare "llama-server" in config).
    for name in ("llama-server", "llama-server.exe"):
        w = shutil.which(name)
        if w and os.path.isfile(w):
            return w

    # 3) Common install locations — cross-platform, so Windows globs are harmless
    #    no-ops on Linux and vice-versa.
    home = os.path.expanduser("~")
    cands = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        cands.extend(glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "*", "llama-server.exe")))
    prog = os.environ.get("ProgramFiles", "")
    if prog:
        cands.extend(glob.glob(os.path.join(prog, "*", "llama-server.exe")))
    dirs = (
        # Linux / macOS-Intel Homebrew / Docker
        "/usr/local/bin", "/usr/bin",
        # macOS Apple Silicon: Homebrew installs here, NOT in /usr/local
        "/opt/homebrew/bin", "/opt/homebrew/opt/llama.cpp/bin",
        "/opt/llama.cpp", "/opt/llama.cpp/bin",
        "/opt/llama.cpp/build/bin", "/usr/local/lib/llama.cpp/bin",
        os.path.join(home, ".local", "bin"),
        os.path.join(home, "llama.cpp"), os.path.join(home, "llama.cpp", "bin"),
        os.path.join(home, "llama.cpp", "build", "bin"),
        os.path.join(home, "llama-bin"), os.path.join(home, "llama-bin", "bin"),
    )
    for d in dirs:
        cands.extend(glob.glob(os.path.join(d, "llama-server")))
        cands.extend(glob.glob(os.path.join(d, "llama-server.exe")))
    # Release-tarball layouts like ~/llama-b4790-bin-ubuntu-x64/bin/llama-server.
    cands.extend(glob.glob(os.path.join(home, "llama-b*-bin-*", "bin", "llama-server")))
    cands.extend(glob.glob(os.path.join(home, "llama-b*-bin-*", "bin", "llama-server.exe")))
    # Where the in-app auto-installer (llama_installer.py) extracts builds.
    tools_root = root_path("tools", "llama.cpp")
    cands.extend(glob.glob(os.path.join(tools_root, "**", "llama-server"), recursive=True))
    cands.extend(glob.glob(os.path.join(tools_root, "**", "llama-server.exe"), recursive=True))
    # Newest build wins, not the first path found. A WinGet llama.cpp that is
    # months old sits before tools/llama.cpp in the list and cannot load a model
    # whose architecture was added after it was built.
    seen = set()
    best, best_ver = "", -1
    for c in cands:
        if not os.path.isfile(c):
            continue
        key = os.path.normcase(os.path.abspath(c))
        if key in seen:
            continue
        seen.add(key)
        ver = _llama_build_version(c)
        if ver > best_ver:
            best, best_ver = c, ver
    if best:
        return best

    # Last resort: the original path, so the caller reports a clear, specific error.
    return p


def _port_in_use(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def _listening_pids(port):
    """PIDs holding a LISTEN socket on ``port``, ours or a leftover's.

    ``stop()`` used to terminate only the child THIS process happened to start, so
    a llama-server left behind by an earlier run - or started by the other
    TrioForge front end - could not be stopped at all. It stayed resident (6.2 GB
    of RAM and 6 GB of VRAM were measured on this machine) while ``stop()``
    reported "stopped", and the next load was then refused for want of memory.
    Ask the OS instead of trusting a module global.
    """
    pids = set()
    try:
        import psutil
        for conn in psutil.net_connections(kind="tcp"):
            laddr = getattr(conn, "laddr", None)
            if laddr and getattr(laddr, "port", None) == port and conn.pid:
                if conn.status == psutil.CONN_LISTEN:
                    pids.add(conn.pid)
    except Exception:
        pass          # unprivileged or unsupported: fall back to our own child
    return pids


def _is_llama_server(pid):
    """Whether ``pid`` is a llama-server, so a stranger on the port is never killed."""
    try:
        import psutil
        return "llama" in psutil.Process(pid).name().lower()
    except Exception:
        return False


def _kill_pid(pid, timeout=5.0):
    """Terminate a pid, escalating to kill. True once it is gone."""
    try:
        import psutil
        proc = psutil.Process(pid)
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=timeout)
        return True
    except Exception:
        return False


def _server_model(host, port):
    """Return the absolute model path the running llama-server is serving, or None.

    Queries ``/v1/models`` (OpenAI-compatible) and returns the model id/path, so we
    can tell whether a stale server on the port is serving the WRONG model.
    """
    try:
        import urllib.request
        with urllib.request.urlopen(
            f"http://{host}:{port}/v1/models", timeout=3
        ) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for m in (data.get("data") or []) + ([data] if isinstance(data, dict) else []):
            mid = m.get("id") or m.get("model") or m.get("name")
            if mid:
                # Normalise separators for a stable comparison on Windows.
                return os.path.abspath(str(mid).replace("/", os.sep))
    except Exception:
        pass
    return None


def _kill_stale_llama_server(host, port):
    """Terminate a stale llama-server process listening on (host, port).

    The stale process is the same llama-server.exe we normally manage (just left
    over from an earlier app instance), so we can safely kill it by matching its
    executable name and the --port it was launched with. Returns True if the port
    is freed, False otherwise.
    """
    try:
        import psutil
        for conn in psutil.net_connections(kind="inet"):
            try:
                if conn.laddr and conn.laddr.port == port and conn.status == "LISTEN":
                    proc = psutil.Process(conn.pid)
                    cmdline = " ".join(proc.cmdline() or [])
                    if "llama-server" in cmdline and "--port" in cmdline and str(port) in cmdline:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except Exception:
                            proc.kill()
                        return not _port_in_use(host, port)
            except Exception:
                continue
    except Exception:
        pass
    return False


def server_ready(host, port, timeout=180):
    """Poll /health until the llama-server reports ready (model fully loaded)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s = socket.create_connection((host, port), timeout=1)
            s.sendall(b"GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n")
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = s.recv(512)
                if not chunk:
                    break
                data += chunk
            s.close()
            if b"200" in data.split(b"\r\n")[0] or b"ok" in data.lower():
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def status():
    cfg = _config() or {}
    host = cfg.get("llama_host", "127.0.0.1")
    try:
        port = int(cfg.get("llama_port", 8080))
    except (TypeError, ValueError):
        port = 8080
    running = _port_in_use(host, port)
    model = os.path.basename(_running_model) if _running_model else (cfg.get("model", ""))
    return {"running": running, "host": host, "port": port, "model": model}


def serves_model(host, port, model_ref) -> bool:
    """True when the llama-server on host:port already has ``model_ref`` loaded.

    A local llama-server IGNORES the "model" field of an OpenAI-compatible request
    and answers with whatever GGUF is loaded. So "the server is up" is NOT the same
    as "the model you picked is loaded", and a caller that treats a listening port
    as a match never swaps the model: the user switches models, the old one keeps
    replying. The bare name is resolved to a real path first, because the model
    picker holds short names ("qwen2.5-7b-instruct") while /v1/models reports the
    file name.
    """
    if not model_ref or not server_ready(host, port, timeout=2):
        return False
    want = resolve_model(model_ref) or model_ref
    return _same_model(_server_model(host, port), want)


def server_url():
    """Base URL (…/v1) of the llama.cpp server the app should TALK to.

    Same resolution `start()` uses: LLAMA_HOST / LLAMA_PORT win, then
    voiceguide_llama.cpp_guide/config.json, then 127.0.0.1:8080. This matters in
    remote mode (Docker → the host's llama-server): the provider has to send its
    chat requests to the server the service manager actually connected to,
    instead of posting to 127.0.0.1 inside the container.
    """
    cfg = _config() or {}
    host = os.environ.get("LLAMA_HOST") or cfg.get("llama_host", "127.0.0.1")
    try:
        port = int(os.environ.get("LLAMA_PORT") or cfg.get("llama_port", 8080))
    except (TypeError, ValueError):
        port = 8080
    return "http://{}:{}/v1".format(host, port)


def _default_server_args(model_path=None, ctx_size=None):
    """Stable llama-server defaults for an 8 GB GPU.

    -ngl is intentionally NOT forced to 999: leaving it unset lets llama-server
    auto-fit the number of GPU layers so the model + KV cache + compute buffers all
    fit in VRAM (forcing 999 crashed it). Flash attention + KV-cache quantization
    keep memory low so a 16k context runs comfortably.

    `--image-min-tokens 1024` is applied ONLY for Qwen-VL style vision models,
    which need a high minimum for accurate image reading. Forcing it on every
    model breaks other projectors: e.g. gemma-4's mmproj-BF16 was built with a
    small image_max_pixels, so a 1024-token minimum makes it fail to load
    ("image_max_pixels ... is less than image_min_pixels") and the whole server
    exits. We drop it for non-Qwen-VL models.
    """
    threads = (os.cpu_count() or 4)
    # 16k is stable in ~8 GB of VRAM (32k crashed it). The context is the main lever
    # on KV-cache memory, so it is overridable: TRIOFORGE_CTX_SIZE=4096 on a small
    # machine, or 32768 if you have the room.
    try:
        ctx = int(ctx_size) if ctx_size else int(os.environ.get("TRIOFORGE_CTX_SIZE", "16384") or 16384)
    except Exception:
        ctx = 16384
    args = [
        "--flash-attn", "on",
        "--ctx-size", str(ctx),
        "--cache-type-k", "q8_0",
        "--cache-type-v", "q8_0",
        "--threads", str(threads),
        # Use the GGUF's embedded chat template (Jinja). This is what makes
        # Qwen3.5's separate reasoning/thinking role work: without --jinja the
        # server uses its default formatting and the model's chain-of-thought
        # is NOT surfaced as reasoning_content, so the 🧠 Thinking block is empty.
        "--jinja",
    ]
    mn = os.path.basename(model_path or "").lower()
    if any(h in mn for h in ("qwen2-vl", "qwen2vl", "qwen2.5-vl", "qwen3-vl", "llava", "minicpm-v", "minicpmv", "pixtral")):
        args += ["--image-min-tokens", "1024"]
    return args


def _send_voice_bye():
    """Send /bye to the voice agent so it stops its llama-server (frees port 8080).

    This keeps things to ONE server at a time: when the user picks a llama.cpp model
    that needs vision, the text-only voice-agent server is shut down first.
    """
    cfg = _config() or {}
    log_dir = cfg.get("log_dir", "voiceguide_llama.cpp_guide")
    control = root_path(log_dir, "control.txt")
    try:
        with open(control, "w", encoding="utf-8") as f:
            f.write("/bye")
    except Exception:
        pass


def _voice_agent_running():
    """Return True if a voice_agent.py process is currently running."""
    try:
        import psutil
        for p in psutil.process_iter(['cmdline']):
            try:
                cmdline = ' '.join(p.info.get('cmdline') or [])
                if 'voice_agent.py' in cmdline:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _same_model(a, b):
    """True when two model references mean the same file.

    Compares full paths first, then bare file names. A llama-server frequently
    reports only the file name on /v1/models, and abspath()-ing that against the
    app's working directory gives a path that never equals the real one - which
    made every chat request conclude "wrong model", kill the running server and
    start a new one. Each of those reloaded the whole model into RAM (and opened a
    console window): the machine-ending spawn storm.
    """
    if not a or not b:
        return False
    try:
        if os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b))):
            return True
    except Exception:
        pass
    return os.path.normcase(os.path.basename(str(a))) == os.path.normcase(os.path.basename(str(b)))


# The cache types llama.cpp accepts for --cache-type-k / --cache-type-v. Checked
# rather than passed through, so a typo cannot reach the command line and turn into
# an "invalid argument" exit with no server running.
_KV_CACHE_TYPES = frozenset((
    "f32", "f16", "bf16", "q8_0", "q4_0", "q4_1", "q5_0", "q5_1", "iq4_nl",
))

_device_cache = {}


def _list_vulkan_devices(exe):
    """[(label, name, total_mib, free_mib)] from `llama-server --list-devices`.

    Asked once per executable: the answer cannot change while the machine is up and
    the question costs a process. Any failure returns [] and the callers then leave
    the device choice to llama.cpp, exactly as before.

    On a hybrid laptop this is the only place that says which GPU is which. llama.cpp
    enumerates both and the indices are not stable across machines, so guessing from
    a device number alone is how the layers end up on the iGPU.
    """
    if exe in _device_cache:
        return _device_cache[exe]
    devices = []
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        done = subprocess.run([exe, "--list-devices"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=30, creationflags=flags)
        text = (done.stdout or b"").decode("utf-8", "replace")
        for line in text.splitlines():
            # The backend prefix varies by build and platform: Vulkan0, CUDA0,
            # Metal0, MTL0 (Metal, in some builds), ROCm0, SYCL0. Accept any
            # alphabetic prefix rather than a list that would silently miss one -
            # an empty list used to mean "no devices", which reads identically to
            # "this build has no GPU". The "(N MiB, M MiB free)" tail is what keeps
            # this from matching unrelated lines.
            m = re.search(r"\b([A-Za-z]+)(\d+):\s+(.+?)\s*\((\d+)\s*MiB,\s*"
                          r"(\d+)\s*MiB free\)", line)
            if m:
                devices.append((m.group(1) + m.group(2), m.group(3).strip(),
                                int(m.group(4)), int(m.group(5))))
    except Exception:
        devices = []
    _device_cache[exe] = devices
    return devices


def _device_args(exe):
    """The --device/--split-mode arguments named by TRIOFORGE_LLAMA_DEVICES.

    Why this exists: llama.cpp selects one device on its own, while this module's
    VRAM arithmetic always describes the NVIDIA. When those two disagree the layers
    land on a GPU that was never budgeted for, which surfaces as a load-time
    "failed to allocate Vulkan1 buffer" abort with no obvious cause. Naming the
    device removes the guesswork.

    Naming TWO of them is the only way to use the iGPU's memory, which on a hybrid
    laptop is gigabytes of otherwise idle system RAM sitting behind the panel. It is
    worth measuring rather than assuming: that memory is shared with Windows, it is
    far slower than the dGPU's, and each layer boundary pays a synchronisation cost,
    so it can easily be a loss. Hence opt-in, not a default.

    TRIOFORGE_LLAMA_DEVICES
        unset               leave the choice to llama.cpp (the default)
        "Vulkan1"           that device only
        "Vulkan0,Vulkan1"   both GPUs, layers split across them (--split-mode layer)
        "cpu" / "none"      no GPU offload: everything on the CPU

    The CPU is involved either way - llama.cpp keeps every layer that was not
    offloaded there - so this decides only where the offloaded ones live.
    """
    want = os.environ.get("TRIOFORGE_LLAMA_DEVICES", "").strip()
    if not want:
        return []
    if want.lower() in ("cpu", "none", "off"):
        _log("TRIOFORGE_LLAMA_DEVICES={} -> no GPU offload at all".format(want))
        return ["--device", "none"]
    found = _list_vulkan_devices(exe)
    known = {label: free for label, _name, _total, free in found}
    chosen = [d.strip() for d in want.split(",") if d.strip() in known]
    if not chosen:
        _log("TRIOFORGE_LLAMA_DEVICES={} matched none of [{}]; leaving the device choice "
             "to llama.cpp".format(want, ", ".join(sorted(known)) or "no devices reported"))
        return []
    args = ["--device", ",".join(chosen)]
    if len(chosen) > 1:
        # Layer split keeps each device's weights resident on it. Row split would
        # shave every layer across both devices and pay PCIe for that on every token.
        args += ["--split-mode", "layer"]
    _log("GPU device(s) forced to {} (free: {})".format(
        ", ".join(chosen),
        ", ".join("{} {:.2f} GB".format(c, known.get(c, 0) / 1024.0) for c in chosen)))
    return args


def _free_ram_bytes():
    """Free physical RAM in bytes, or None if it cannot be determined."""
    try:
        import psutil
        return int(psutil.virtual_memory().available)
    except Exception:
        return None


def _free_vram_bytes():
    """Free GPU memory in bytes, or None when no GPU memory can be read.

    Used to decide whether a model can live in VRAM instead of RAM - the difference
    between a few hundred MB of system memory and five gigabytes of it.

    This used to ask NVML directly, which returns None on anything that is not
    NVIDIA: Apple Silicon, AMD and Intel all read as "no GPU", so the offload
    decision silently fell back to the CPU on those machines. hardware.py answers
    the same question for every vendor and platform, using this very binary's own
    --list-devices output when it is available.
    """
    try:
        import hardware
        total = hardware.gpu()
        if total.get("approximate"):
            # The figure is an estimate (e.g. an NVIDIA PCIe BAR read because the
            # driver does not answer), NOT a live free pool a working backend
            # confirmed it can use. Planning offload onto it would promise GPU
            # layers that never land there - the whole model ends up in RAM while
            # the RAM budget was already spent on the imaginary GPU half.
            return None
        free = total.get("free") or 0
        if free:
            return int(free)
        # A unified-memory machine has no separate free figure; its budget is the
        # whole usable pool, and treating it as 0 would disable GPU offload there.
        if total.get("unified"):
            return int(total.get("total") or 0) or None
        return None
    except Exception:
        return None


def _log(message: str) -> None:
    """Write a line to logs/llamacpp.log (the same file the server writes to)."""
    try:
        path = root_path("logs", "llamacpp.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write("[{}] {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except Exception:
        pass


_flag_cache = {}


def _plan_load(size, vram_free, ram_free, mmproj_size=0, ngl_auto=True):
    """Where will the weights live, and does the load fit?

    Pure arithmetic on bytes, kept apart from the spawn so the decision can be
    reasoned about and tested without loading a model. Three outcomes:

    * **offload** - everything fits in VRAM, so ask for all layers (``-ngl 99``).
    * **split** - it fits in neither pool alone but both together, which is the
      normal case on a laptop: llama.cpp keeps as many layers in VRAM as the card
      holds and runs the rest on the CPU (``-ngl auto``, its own default). Only the
      CPU part has to fit in RAM.
    * **neither** - no VRAM to offload to, and the whole file will not fit in RAM
      either. That is the genuine swap case, and the caller refuses it.

    Judging the whole *file* size against free RAM is what refused a 6.3 GB model
    on a box with 6.6 GB of free RAM and 7.0 GB of free VRAM - where a split needs
    about 1.5 GB - and reported it as "would put this machine into swap".
    """
    kv_headroom = int(1.5 * 1073741824)   # KV cache + compute buffers + Windows
    # llama.cpp's VRAM accounting overshoots the file size (layer padding, context,
    # compute buffers); 12% is the margin this file has always used.
    vram_ratio = 1.12
    size = int(size or 0)
    mmproj_size = int(mmproj_size or 0)

    if vram_free and size and vram_free > size * vram_ratio + kv_headroom + mmproj_size:
        return {"offload": True, "split": False, "gpu_bytes": size,
                "cpu_bytes": 0, "ram_needed": 0, "reason": "all layers in VRAM"}

    gpu_bytes = 0
    if vram_free and size and ngl_auto:
        spare = max(0, int(vram_free) - kv_headroom - mmproj_size)
        gpu_bytes = min(size, int(spare / vram_ratio))
    cpu_bytes = max(0, size - gpu_bytes)
    return {
        "offload": False,
        "split": gpu_bytes > 0,
        "gpu_bytes": gpu_bytes,
        "cpu_bytes": cpu_bytes,
        "ram_needed": cpu_bytes + (kv_headroom if size else 0),
        "reason": ("splitting across GPU and CPU: about {:.1f} GB of weights in VRAM, "
                   "{:.1f} GB on the CPU".format(gpu_bytes / 1073741824.0,
                                                 cpu_bytes / 1073741824.0)
                   if gpu_bytes else
                   "no VRAM to offload to, so every layer would sit in RAM"),
    }


def _auto_pick_model(paths):
    """Choose the best GGUF from ``paths`` with no user in the loop.

    This is the auto-scan: a saved model path is only trustworthy while that
    exact file exists, and a path recorded on another machine (or a model renamed
    in place) must not leave llama.cpp permanently off. Score every candidate
    against the hardware with the SAME plan the load itself will use, then pick:

      1. fits entirely in VRAM   - fastest, RAM stays free
      2. splits GPU + CPU        - the normal laptop case
      3. does not fit cleanly    - only when nothing else is left

    Ties go to the larger model, on the reasoning that a bigger local model is
    the one the user deliberately kept around. Returns ``(path, reason)`` or
    ``(None, None)`` when there is nothing to pick from.
    """
    vram = _free_vram_bytes()
    ram = _free_ram_bytes()
    tiers = {0: [], 1: [], 2: []}
    for p in paths:
        name = os.path.basename(p).lower()
        # A vision projector (mmproj/clip) is a companion to a text model, not a
        # model in its own right. Auto-scan must skip them: they are tiny, so
        # they always "fit entirely in VRAM" and would otherwise outrank every
        # real model.
        if "mmproj" in name or "clip" in name:
            continue
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        plan = _plan_load(size, vram, ram, 0, ngl_auto=True)
        tier = 0 if plan["offload"] else (1 if plan["split"] else 2)
        tiers[tier].append((size, p))
    for tier in (0, 1, 2):
        if tiers[tier]:
            _size, path = max(tiers[tier], key=lambda pair: pair[0])
            verb = ("fits entirely in VRAM" if tier == 0
                    else "splits across GPU and CPU" if tier == 1
                    else "does not fit cleanly")
            return path, verb
    return None, None


def _supports_flag(exe, flag):
    """Whether `exe` understands `flag` (cached per executable).

    The launcher accepts whatever llama-server the user has - a distro package, an
    old release tarball, or the bundled build. Older builds predate flags such as
    --no-mmproj-offload, and an unknown flag makes llama-server exit immediately, so
    ask --help once and remember the answer. --help exits before touching the GPU,
    so this is cheap and safe.
    """
    key = (exe, flag)
    if key in _flag_cache:
        return _flag_cache[key]
    supported = True
    try:
        # llama-server is a console program. On Windows, started from this app (which
        # runs windowless via TrioForge-Web.bat), it would pop a terminal window for the probe -
        # the same reason the real spawn further down passes these flags. DETACHED_PROCESS
        # so it cannot attach to, or allocate, a console at all.
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0))
        out = subprocess.run([exe, "--help"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=15, **kwargs)
        supported = flag in (out.stdout or b"").decode("utf-8", "replace")
    except Exception:
        # Could not ask (missing shared libs, odd wrapper, timeout). Assume the flag
        # exists: an unknown-argument exit names itself in the log, whereas dropping
        # the flag silently brings back the projector OOM crash.
        supported = True
    _flag_cache[key] = supported
    return supported


_auto_update_running = threading.Event()
_arch_update_tried = set()          # models for which an auto-update was already attempted


def auto_update_running() -> bool:
    """True while an automatic llama.cpp update + retry is in progress."""
    return _auto_update_running.is_set()


def _upgrade_llama_cpp() -> bool:
    """Bring llama.cpp up to date; True when a newer build is now in use.

    Tries `winget upgrade ggml.llamacpp` on Windows when the resolved binary is a
    WinGet install (that is where most Windows users get llama.cpp, and its package
    includes the CUDA runtime DLLs), then the in-app installer (the newest GitHub
    release into tools/llama.cpp, CUDA runtime included).
    """
    try:
        cfg = _config() or {}
    except Exception:
        cfg = {}
    exe = _resolve_llama_server_exe(cfg.get("llama_server", ""))
    before = _llama_build_version(exe)

    if os.name == "nt" and "winget" in (exe or "").lower():
        try:
            _log("updating llama.cpp with winget (current build {}) ...".format(before or "?"))
            subprocess.run(
                ["winget", "upgrade", "--id", "ggml.llamacpp",
                 "--accept-source-agreements", "--accept-package-agreements",
                 "--disable-interactivity", "--silent"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=900,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            after_exe = _resolve_llama_server_exe(cfg.get("llama_server", ""))
            after = _llama_build_version(after_exe)
            if after > before:
                _log("llama.cpp updated via winget: build {} -> {}".format(before, after))
                return True
            _log("winget reported nothing newer for llama.cpp (build {})".format(after or "?"))
        except Exception as exc:        # noqa: BLE001 - an update is never fatal
            _log("winget upgrade of llama.cpp failed: {}".format(exc))

    try:
        import llama_installer
        _log("downloading the newest llama.cpp build ...")
        res = llama_installer.install_llamacpp()
        if res.get("ok"):
            after_exe = _resolve_llama_server_exe("")
            after = _llama_build_version(after_exe)
            if after > before:
                _log("llama.cpp downloaded: build {} -> {}".format(before, after))
                return True
            _log("the downloaded llama.cpp is not newer (build {}); not retrying".format(after or "?"))
        else:
            _log("llama.cpp download failed: {}".format(res.get("error")))
    except Exception as exc:            # noqa: BLE001
        _log("llama.cpp update failed: {}".format(exc))
    return False


def _auto_update_and_retry():
    """After an 'unknown model architecture' failure: update llama.cpp and try once more."""
    if _auto_update_running.is_set():
        return
    _auto_update_running.set()
    try:
        if not _upgrade_llama_cpp():
            return
        model = _running_model
        ctx = _running_ctx
        if not model:
            return
        try:
            stop()
        except Exception:
            pass
        _log("retrying the model load with the updated llama.cpp")
        try:
            st = start(model=model, ctx_size=ctx)
            if not st.get("running"):
                _log("retry after the llama.cpp update failed: {}".format(st.get("error")))
        except Exception as exc:        # noqa: BLE001
            _log("retry after the llama.cpp update failed: {}".format(exc))
    finally:
        _auto_update_running.clear()


def _watch_for_load_crash(proc, log_offset, delay=20.0):
    """Notice a llama-server that dies while loading, and step the GPU footprint down.

    A load-time allocation failure aborts the process *before* it serves anything, so
    the request that triggered the start fails with a connection error. The OOM
    keywords gpu_oom_recovery() looks for never arrive, so every retry repeats the
    exact same crash - three identical aborts in logs/llamacpp.log, with the user
    left with a model server that never comes up. Reading the bytes the process just
    wrote is the only way to see what happened.
    """
    def _watch():
        try:
            code = proc.wait(timeout=delay)
        except Exception:
            return                      # still alive after `delay`: it is loading/loaded
        if code is None:
            return
        tail = ""
        try:
            with open(root_path("logs", "llamacpp.log"), "r",
                      encoding="utf-8", errors="replace") as fh:
                fh.seek(log_offset)
                tail = fh.read()
        except Exception:
            pass
        low = tail.lower()
        if ("outofdevicememory" in low.replace(" ", "")
                or "failed to allocate" in low
                or "ggml_assert" in low):
            _log("llama-server exited during load with an allocation failure; "
                 "stepping the GPU footprint down for the next start")
            gpu_oom_recovery("failed to allocate: ErrorOutOfDeviceMemory")
        if "unknown model architecture" in low:
            # A new GGUF with an architecture this llama.cpp predates. Instead of
            # making the user update it by hand, fetch the newest build and retry -
            # but only once per model, so a model no build supports cannot loop.
            model_key = _running_model or ""
            if model_key in _arch_update_tried:
                _log("the updated llama.cpp still does not know this model architecture; "
                     "not retrying again - update llama.cpp manually")
            else:
                _arch_update_tried.add(model_key)
                _log("llama-server exited during load: this llama.cpp build does not know "
                     "the model architecture - updating llama.cpp and retrying automatically")
                threading.Thread(target=_auto_update_and_retry, daemon=True).start()
    threading.Thread(target=_watch, daemon=True).start()


def _auto_install_llama_server():
    """Fetch the prebuilt llama.cpp for this machine the first time it is needed.

    This is what "you do not have to install llama.cpp" means in practice: the
    platform- and backend-specific build (Metal on Apple Silicon, CUDA/ROCm/
    Vulkan elsewhere) is downloaded once into tools/llama.cpp and reused.

    Set TRIOFORGE_NO_AUTO_INSTALL=1 to keep anything from being fetched - every
    caller then behaves exactly as before (a clear "not found" error). Returns
    the llama-server path, or None.
    """
    flag = os.environ.get("TRIOFORGE_NO_AUTO_INSTALL", "").strip().lower()
    if flag not in ("", "0", "false", "no", "off"):
        _log("llama-server is missing and TRIOFORGE_NO_AUTO_INSTALL is set - not fetching it")
        return None
    try:
        import llama_installer
        gpu = llama_installer._gpu_backend()
        _log("llama-server not found - downloading the prebuilt {} / {} build once".format(
            gpu.get("os", "?"), gpu.get("backend", "?")))
        result = llama_installer.install_llamacpp()
    except Exception as exc:  # noqa: BLE001 - never let this break a start() call
        _log("automatic llama.cpp install failed: {}".format(exc))
        return None
    if result.get("ok"):
        _log("llama.cpp installed: {}".format(result.get("path")))
        return result.get("path")
    _log("automatic llama.cpp install failed: {}".format(result.get("error")))
    return None


def start(model=None, ctx_size=None, kv_quant=None):
    global _process, _running_model, _last_spawn, _last_used, _running_ctx
    # Resolve the requested context length to a concrete int (the UI's token
    # dropdown passes a value; a missing/invalid one falls back to the env var,
    # then the stable 16k default).
    try:
        if ctx_size is not None and str(ctx_size).strip() not in ("", "None"):
            ctx = int(ctx_size)
        else:
            ctx = int(os.environ.get("TRIOFORGE_CTX_SIZE", "16384") or 16384)
    except (TypeError, ValueError):
        ctx = 16384
    if ctx < 1:
        ctx = 16384
    # Every request (a chat, the UI asking to start it) counts as use, so the idle
    # unload can never take the model away from a session in progress.
    _last_used = time.time()
    ensure_idle_watchdog()
    with _lock:
        cfg = _config()
        if not cfg:
            return {"running": False, "error": "voiceguide_llama.cpp_guide/config.json not found"}
        host = os.environ.get("LLAMA_HOST") or cfg.get("llama_host", "127.0.0.1")
        try:
            port = int(os.environ.get("LLAMA_PORT") or cfg.get("llama_port", 8080))
        except (TypeError, ValueError):
            port = 8080

        # Use the UI-selected model if provided, else fall back to config.
        model_ref = model or cfg.get("model")
        model_path = resolve_model(model_ref)
        if not model_path or not os.path.isfile(model_path):
            # The saved model is gone, or was recorded on another machine with a
            # path that does not exist here. Never let that leave llama.cpp off:
            # scan this machine's model roots and run the best one that fits.
            model_path, why = _auto_pick_model(_list_gguf_files())
            if model_path:
                _log("auto-scan: saved model {!r} is not here; starting {!r} - {}".format(
                    model_ref, os.path.basename(model_path), why))
            else:
                return {"running": False,
                        "error": "model not found: {} - and this machine has no .gguf "
                                 "files yet. Download one (README 'Download a model', or "
                                 "/models) and the next start will pick it up "
                                 "automatically.".format(model_ref)}

        # Remote mode (Docker → host llama-server): when LLAMA_HOST is set, the
        # container just connects to the server running ON THE HOST. It never needs
        # a local llama-server executable, and it doesn't try to start one.
        remote_mode = bool(os.environ.get("LLAMA_HOST"))
        if remote_mode:
            if _port_in_use(host, port):
                return {"running": True, "model": os.path.basename(model_path),
                        "message": "llama.cpp (remote {}:{}) is running".format(host, port)}
            return {"running": False,
                    "error": "llama.cpp server not reachable at {}:{} — start llama-server on the host "
                             "(e.g. LLAMA_HOST=host.docker.internal LLAMA_PORT=8080)".format(host, port)}

        # Pair a vision-projector (mmproj) so the model can read images too.
        mmproj = find_mmproj(model_path)

        # Already running with the requested model AND context → nothing to do.
        if (_process is not None and _process.poll() is None
                and _same_model(_running_model, model_path)
                and _running_ctx == ctx):
            return {"running": True, "model": os.path.basename(model_path),
                    "ctx_size": _running_ctx, "message": "already running"}

        # Stop a previous instance we own (different model, OR same model but a
        # different requested context length — llama-server takes --ctx-size only at
        # startup, so a context change means a restart).
        terminated_ours = False
        if _process is not None and _process.poll() is None:
            old = _process
            _process = None
            try:
                old.terminate()
                terminated_ours = True
                # Reap the child before replacing the handle: Popen's destructor
                # does not wait, so skipping this left a zombie llama-server entry
                # on every model/context switch.
                try:
                    old.wait(timeout=5)
                except Exception:
                    old.kill()
                    try:
                        old.wait(timeout=5)
                    except Exception:
                        pass
            except Exception:
                pass

        # If the port is taken by an external process, figure out whether it is
        # actually serving the requested model. A stale server (e.g. one started
        # earlier with a different model) must be restarted — otherwise the user
        # selects model X but keeps getting answers from a stale model Y.
        if _port_in_use(host, port):
            if terminated_ours:
                # We just stopped OUR server for a model/context change. The port
                # may still be held by the dying process for a moment — wait for it
                # to free, then fall through to a fresh start (reusing it would
                # silently ignore the requested change).
                for _ in range(15):
                    if not _port_in_use(host, port):
                        break
                    time.sleep(1)
                if _port_in_use(host, port):
                    _kill_stale_llama_server(host, port)
                    time.sleep(1)
            else:
                # Anti-storm: if something is listening and we spawned it moments ago,
                # it is still loading. Starting another one would load a second copy of
                # the model into RAM.
                if (time.time() - _last_spawn) < _SPAWN_COOLDOWN:
                    _running_model = model_path
                    _running_ctx = ctx
                    return {"running": True, "model": os.path.basename(model_path),
                            "message": "llama-server is starting (reusing it)"}

                running_model = _server_model(host, port)
                if running_model is None or _same_model(running_model, model_path):
                    # Either it is the model we want, or we cannot tell which model it
                    # is. Reuse it. Only a POSITIVE mismatch justifies killing a server
                    # that may hold gigabytes of loaded model.
                    _running_model = model_path
                    _running_ctx = ctx
                    return {"running": True, "model": os.path.basename(model_path),
                            "message": "llama-server already running with the requested model"}
                # Wrong model on the port → stop the stale llama-server so we can start
                # the requested one. The stale process is a llama-server.exe (same
                # executable we manage), so we can terminate it directly by name.
                _kill_stale_llama_server(host, port)
                # Give the port a moment to free up.
                for _ in range(15):
                    if not _port_in_use(host, port):
                        break
                    time.sleep(1)
                if _port_in_use(host, port):
                    return {"running": False,
                            "error": "port {} is busy with a different model ({}); stop the other llama-server manually".format(
                                port, os.path.basename(running_model) if running_model else "unknown")}

        # Only need the local executable if we actually have to START a server
        # (an already-running one, e.g. on the host for Docker via host.docker.internal,
        # is reused above without requiring the exe on THIS machine).
        exe = _resolve_llama_server_exe(cfg.get("llama_server", ""))
        if not exe or not os.path.isfile(exe):
            # Nobody should have to install llama.cpp by hand before their first
            # local model: fetch the prebuilt build for this machine's backend.
            exe = _auto_install_llama_server()
        if not exe or not os.path.isfile(exe):
            return {"running": False,
                    "error": "llama-server executable not found: {} (run `/llama install` "
                             "to fetch it, or set LLAMA_SERVER=<path>)".format(
                                 cfg.get("llama_server"))}

        # RAM sanity check. Loading a model bigger than the free memory is what
        # turns a working machine into a thrashing one (a 12B model on a 15 GB box
        # with no offload will do it). Only refuse when it clearly cannot fit;
        # GPU offload means the file size overstates the RAM needed, hence the
        # ── Where will the model actually live: VRAM or RAM? ─────────────────
        # llama-server was being started with no -ngl at all, so a 5-6 GB model was
        # loaded into RAM (the "opening the app takes my memory to 86%" report) while
        # a 7 GB GPU sat idle. Decide from the real numbers and say so in the log.
        size = 0
        try:
            size = os.path.getsize(model_path)
        except Exception:
            pass
        # A vision projector (mmproj) is loaded onto the GPU as well, and llama.cpp's
        # auto-fit does NOT reserve room for it. That is what killed the server with
        #     failed to allocate Vulkan1 buffer of size 607815296
        # inside clip_model_loader::load_tensors (libmtmd.so): auto-fit spent the last
        # of the VRAM on text layers, the projector's buffer then could not be
        # allocated, and GGML_ASSERT(buffer) aborted the whole process. Count it here.
        mmproj_size = 0
        if mmproj:
            try:
                mmproj_size = os.path.getsize(mmproj)
            except Exception:
                mmproj_size = 0
        vram_free = _free_vram_bytes()
        ram_free = _free_ram_bytes()
        # Forcing every layer needs room for the weights AND the KV cache AND the
        # compute buffers AND the projector. Without that headroom llama.cpp aborts
        # with "failed to fit params to free device memory" / "failed to allocate
        # Vulkan1 buffer" and the model quietly runs on the CPU instead - which is
        # exactly how a 6 GB model ends up in RAM. When it does not fit comfortably
        # we let llama.cpp auto-fit the layers itself, which is also the CPU+GPU
        # split. _supports_flag asks --help, so this doubles as "can this build
        # auto-fit at all": an old build that cannot would put the whole model in
        # RAM, and the guard below still has to refuse that.
        plan = _plan_load(size, vram_free, ram_free, mmproj_size,
                          ngl_auto=_supports_flag(exe, "'auto'"))
        offload = plan["offload"]

        try:
            _log(("model {:.2f} GB{} · VRAM free {} · RAM free {} -> {}").format(
                size / 1073741824.0,
                "" if not mmproj_size else " + {:.2f} GB projector".format(
                    mmproj_size / 1073741824.0),
                "{:.2f} GB".format(vram_free / 1073741824.0) if vram_free else "unknown",
                "{:.2f} GB".format(ram_free / 1073741824.0) if ram_free else "unknown",
                plan["reason"]))
        except Exception:
            pass

        # Refuse only a load that genuinely cannot fit. The requirement is what has
        # to live in RAM - the layers the GPU cannot hold, plus room for the KV
        # cache and the rest of Windows - not the whole file, which is what made
        # this refuse loads that would have run fine split across both.
        if (plan["ram_needed"] and ram_free and size
                and os.environ.get("TRIOFORGE_SKIP_RAM_CHECK", "").strip() not in ("1", "true", "on")):
            if plan["ram_needed"] > ram_free:
                return {"running": False,
                        "error": "not enough free memory for {}: {} — that needs about "
                                 "{:.1f} GB of RAM and only {:.1f} GB is free, so it would put "
                                 "this machine into swap.\nOptions: close some apps, pick a "
                                 "smaller GGUF, or override with TRIOFORGE_SKIP_RAM_CHECK=1.".format(
                                     os.path.basename(model_path), plan["reason"],
                                     plan["ram_needed"] / 1073741824.0,
                                     ram_free / 1073741824.0)}

        cmd = [exe, "-m", model_path, "--host", host, "--port", str(port)]
        # Which GPU(s) the offloaded layers may live on. Left alone, llama.cpp picks
        # one device by itself; TRIOFORGE_LLAMA_DEVICES names them, and is the only
        # way to put the iGPU's spare memory to work as well (see _device_args).
        cmd += _device_args(exe)
        if mmproj:
            cmd += ["--mmproj", mmproj]
        # Keep the projector on the CPU unless the VRAM budget above clearly had room
        # for it. Its buffer is allocated outside llama.cpp's auto-fit, so leaving it
        # on the GPU is what aborted the server (see the mmproj_size note above).
        # Vision still works; it is just encoded on the CPU.
        if mmproj and not offload:
            if _supports_flag(exe, "--no-mmproj-offload"):
                cmd += ["--no-mmproj-offload"]
                _log("keeping the vision projector on the CPU (no VRAM to spare for it)")
            else:
                # An old llama.cpp keeps the projector on the GPU with nothing reserved
                # for it - the exact abort this fix exists to prevent. Say so, rather
                # than failing again with no explanation in the log.
                _log("warning: {} does not accept --no-mmproj-offload; the projector will "
                     "be placed on the GPU with little VRAM free, so a load-time OOM abort "
                     "is likely - update llama.cpp".format(os.path.basename(exe)))
        # Peak GPU/performance defaults (config llama_args may override).
        cmd += _default_server_args(model_path, ctx)
        forced = _gpu_layers_override
        if forced >= 0:
            # Stepped down after a GPU out-of-memory. This WINS over the VRAM
            # estimate: the estimate said the model fitted and then the decode
            # buffers failed to allocate, so trust the failure, not the arithmetic.
            cmd += ["--n-gpu-layers", str(forced), "--no-kv-offload"]
            _log("using {} GPU layers with the KV cache in RAM (after a GPU OOM)".format(forced))
        elif offload:
            # All layers on the GPU: this is the difference between a 5 GB RAM load
            # and a few hundred MB of RAM + VRAM.
            cmd += ["--n-gpu-layers", "99"]
        else:
            # Split across the GPU and the CPU: no -ngl, so llama.cpp puts as many
            # layers in VRAM as the card holds and runs the rest on the CPU, with the
            # KV cache in system RAM (that is what "decode() failed ...
            # ErrorOutOfDeviceMemory" needs). This is the normal laptop outcome - a
            # 6-7 GB model on an 8 GB card - and it is deliberately reached by
            # letting llama.cpp auto-fit rather than by guessing a layer count here.
            cmd += ["--no-kv-offload"]
        # KV cache precision, opt-in via TRIOFORGE_KV_QUANT. The KV cache is what
        # stops a model fitting a small card: on the machine this was measured on
        # (RTX 5060 Laptop, 7.13 GB free; gemma-4-12B Q4, 6.26 GB; ctx 8192) the
        # same model gave
        #     f16 KV, KV pushed to RAM   5.43 tok/s
        #     q8_0 KV, all layers on GPU 8.85 tok/s
        #     two GPUs (AMD 610M + RTX)  3.10 tok/s
        #     CPU only                   2.62 tok/s
        # so shrinking the cache to 8 bits buys more than adding a second GPU does.
        # A model that fits entirely in VRAM keeps f16 - that is the safe choice and
        # the cache is not what limits it there.
        kv_quant = (kv_quant or "").strip() if kv_quant is not None else os.environ.get(
            "TRIOFORGE_KV_QUANT", "").strip()
        if kv_quant.lower() in ("f16", "none", "off"):
            # _default_server_args() always adds q8_0, so opting back out has to
            # REMOVE those flags - appending f16 left a duplicate the server may
            # resolve either way, and the documented escape hatch did nothing.
            keep, drop_next = [], False
            for arg in cmd:
                if drop_next:
                    drop_next = False
                    continue
                if arg in ("--cache-type-k", "--cache-type-v"):
                    drop_next = True
                    continue
                keep.append(arg)
            cmd = keep
            _log("KV cache left at f16 (TRIOFORGE_KV_QUANT={})".format(kv_quant))
        if not kv_quant and plan["split"]:
            # A split load keeps the KV cache in system RAM, and that - not the
            # weights - is what tips the machine into swap: at ctx 16384 the f16
            # cache for a 12B model is around 3 GB, measured on top of the
            # CPU-resident layers as available RAM falling to 0.3 GB with 3.4 GB of
            # page file in use. Halving it is the cheapest win available, so it is
            # applied by default here and only here: f16 stays the default whenever
            # the whole model fits in VRAM. TRIOFORGE_KV_QUANT=f16 opts back out.
            kv_quant = "q8_0"
            _log("KV cache quantised to q8_0: this load is split across GPU and CPU, so "
                 "the cache sits in RAM (TRIOFORGE_KV_QUANT=f16 to override)")
        if kv_quant and kv_quant.lower() not in ("f16", "none", "off"):
            if kv_quant.lower() in _KV_CACHE_TYPES:
                cmd += ["--cache-type-k", kv_quant, "--cache-type-v", kv_quant]
                _log("KV cache quantised to {} (a smaller cache leaves room for more "
                     "layers on the GPU)".format(kv_quant))
            else:
                _log("TRIOFORGE_KV_QUANT={} is not a cache type llama.cpp accepts "
                     "({}); ignoring".format(kv_quant, ", ".join(sorted(_KV_CACHE_TYPES))))
        cmd += [str(a) for a in cfg.get("llama_args", [])]
        # Run the prebuilt llama-server from ITS OWN directory and point
        # LD_LIBRARY_PATH there: the llama.cpp release tarballs ship libggml.so /
        # libllama.so next to the binaries, and if they aren't on the library path
        # the server dies instantly with "cannot open shared object file". This is
        # a very common Linux failure; setting cwd + LD_LIBRARY_PATH fixes it.
        exe_dir = os.path.dirname(os.path.abspath(exe))
        env = dict(os.environ)
        if os.name != "nt":
            _libp = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = exe_dir + (os.pathsep + _libp if _libp else "")
        # Log the server's stdout/stderr so a crash is diagnosable (instead of
        # being swallowed by DEVNULL). Read logs/llamacpp.log to see WHY it failed.
        log_path = root_path("logs", "llamacpp.log")
        log_offset = 0
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            try:
                log_offset = os.path.getsize(log_path)
            except OSError:
                log_offset = 0
            _out = open(log_path, "ab")
        except Exception:
            _out = subprocess.DEVNULL
        try:
            spawn_kwargs = {}
            if os.name == "nt":
                # No console window for the model server. CREATE_NO_WINDOW alone was
                # not enough here: DETACHED_PROCESS is also needed so the child cannot
                # attach to (or allocate) a console at all - otherwise a model server
                # started by a windowless app still opened a terminal window.
                spawn_kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0))
                spawn_kwargs["close_fds"] = True
            # Offload the model server to the NVIDIA dGPU when one is present:
            # without this, Vulkan picks the AMD iGPU (the panel is wired to it)
            # and the RTX sits unused. prime-run + the NVIDIA-only Vulkan layer
            # make llama.cpp select the RTX instead.
            prefix, offload_env = _nvidia_offload()
            if prefix:
                cmd = prefix + cmd
                env.update(offload_env)
            _process = subprocess.Popen(
                cmd,
                stdout=_out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=exe_dir,
                env=env,
                **spawn_kwargs
            )
        except Exception as e:
            return {"running": False, "error": str(e)}
        _running_model = model_path
        _running_ctx = ctx
        _last_spawn = time.time()
        _last_used = time.time()
        ensure_idle_watchdog()
        # A load-time crash is otherwise silent: watch this child so the next start
        # steps the GPU footprint down instead of repeating the identical abort.
        _watch_for_load_crash(_process, log_offset)
        return {"running": True, "model": os.path.basename(model_path),
                # The load plan goes back to the caller: a split load is roughly an
                # order of magnitude slower per token, and until now that decision
                # was only ever written to logs/llamacpp.log.
                "plan": plan, "size_bytes": size, "mmproj_bytes": mmproj_size,
                "message": "starting llama.cpp with {}".format(os.path.basename(model_path))}


def stop():
    """Stop the model server - whoever started it - and report what really happened.

    Reporting "stopped" without checking is how a leaked llama-server went
    unnoticed: the child survived its parent, kept its ~6 GB of RAM and VRAM, and
    the next load was refused for lack of free memory. The port is the source of
    truth here, not a module global, and a stop that leaves something answering on
    it did not happen.
    """
    global _process, _running_model, _running_ctx
    cfg = _config() or {}
    host = os.environ.get("LLAMA_HOST") or cfg.get("llama_host", "127.0.0.1")
    try:
        port = int(os.environ.get("LLAMA_PORT") or cfg.get("llama_port", 8080))
    except (TypeError, ValueError):
        port = 8080

    targets = set(_listening_pids(port))
    with _lock:
        child = (_process.pid if (_process is not None and _process.poll() is None)
                 else None)
        our_model = _running_model      # the model WE launched, before it is cleared
        _process = None
        _running_model = None
        _running_ctx = None
    if child:
        targets.add(child)

    # A stale server left over from an earlier app instance serves OUR model; only
    # then is killing a foreign pid (that is not our child) ever justified. Port 8080
    # is a popular dev port, so a llama-server the USER started by hand with a
    # different model must survive a "free memory" / idle-unload stop. The idle
    # watchdog calls this automatically, so the old behaviour could silently kill a
    # 6 GB+ hand-launched server.
    serves_ours = None
    if our_model:
        try:
            serving = _server_model(host, port)
            if serving and _same_model(serving, our_model):
                serves_ours = serving
        except Exception:
            serves_ours = None

    killed, refused = [], []
    for pid in sorted(targets):
        # Only llama-server, or the child we spawned ourselves - and a foreign
        # llama-server only when it is serving the model we started.
        if pid == child or (serves_ours and _is_llama_server(pid)):
            if _kill_pid(pid):
                killed.append(pid)
        else:
            refused.append(pid)

    # Wait for the port to come free, then report what is actually true.
    for _ in range(12):
        if not _port_in_use(host, port):
            break
        time.sleep(0.25)
    still_up = _port_in_use(host, port)

    if killed:
        _log("stopped llama-server pid(s) {} - RAM and VRAM released".format(
            ", ".join(str(p) for p in killed)))
    if refused:
        _log("port {} is held by pid(s) {}, which is not llama-server; left alone".format(
            port, ", ".join(str(p) for p in refused)))
    return {"running": still_up,
            "message": "stopped" if not still_up
            else "something else is still answering on port {}".format(port),
            "killed": killed}


def touch() -> None:
    """Mark the model server as used right now (keeps the idle unload away)."""
    global _last_used
    _last_used = time.time()


def _server_busy() -> bool:
    """True when llama-server is mid-request, so the idle watchdog must not unload it.

    A long answer on a slow GPU+CPU split model outlives the 5-minute idle window:
    `_last_used` is only refreshed when a request STARTS, so the watchdog unloaded the
    model (and killed the generation) while it was still writing tokens. /slots
    reports is_processing per slot.
    """
    try:
        import requests
        base = server_url().rsplit("/v1", 1)[0]
        r = requests.get(base + "/slots", timeout=2)
        if r.status_code == 200:
            for s in (r.json() or []):
                if s.get("is_processing") or s.get("state") == "processing":
                    return True
    except Exception:
        pass
    return False


def _idle_watchdog() -> None:
    """Unload the model after a period without use, so memory comes back.

    A 5 GB GGUF kept resident for days is why "opening the app" looked like a memory
    problem: the model is only needed while you are actually talking to it. Ollama
    does the same thing (its models unload after a few idle minutes).
    """
    global _idle_thread_started
    while True:
        time.sleep(30)
        try:
            # Default 5 minutes, like Ollama: long enough not to reload during a
            # normal conversation, short enough that the RAM comes back by itself.
            limit = int(os.environ.get("TRIOFORGE_IDLE_UNLOAD", "300") or 0)
        except Exception:
            limit = 300
        if limit <= 0:
            continue
        with _lock:
            running = _process is not None and _process.poll() is None
            idle_for = time.time() - _last_used
        if running and idle_for > limit:
            if _server_busy():
                touch()
                continue
            name = os.path.basename(_running_model or "model")
            stop()
            _log("unloaded {} after {:.0f} minutes idle - memory freed".format(
                name, idle_for / 60.0))


def ensure_idle_watchdog() -> None:
    global _idle_thread_started
    if _idle_thread_started:
        return
    _idle_thread_started = True
    threading.Thread(target=_idle_watchdog, daemon=True).start()
