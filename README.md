# ⚙️ TrioForge

> ### Chat is the input. The board is the output.
>
> A **self-hosted AI workspace where a conversation becomes something you keep**: send any answer to the corkboard, let the model rewrite it there, link it to what you already know. Chat, notes and pins live in one app, on your machine — offline-first, free with local models, no account, no telemetry.

![A chat answer imported onto the corkboard as a pin, rewritten by the local model, then linked to another pin](demo.gif)

**What it does** — local + API models (Ollama, llama.cpp, Groq, DeepSeek, Claude, Gemini, OpenRouter, and the free-tier providers Cerebras, NVIDIA NIM, Requesty, Tencent TokenHub and Alibaba Model Studio), connectors that let the agent read your Gmail, Google Calendar and Obsidian notes, a plugins/skills/MCP system, a file-editing coding agent with a live diff panel, a **full-screen terminal client (`trioforge`)** with its own agent and file tools, full-text search over every message, export/import, local voice-to-voice, document chat (RAG), image/video generation — on Windows / macOS / Linux / WSL / Docker, installable on your phone.

**How it opens** — double-click **`TrioForge-Web.bat`** (Windows) or run **`./run.sh`** (Linux/macOS/WSL): the server starts hidden and the app opens in your browser. Add **`--window`** for a real window of its own. There is **no `.exe` to download** — it's the repo (or Docker), so nothing to install and no SmartScreen dialog.

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://opensource.org/licenses/MIT)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)

**Jump to:** [Start](#-start) · [Quick start](#-quick-start) · [Model folders](#-model-folders) · [Terminal client](#-the-terminal-client--forge) · [Features](#-features) · [Configuration](#-configuration) · [Workspaces](#-workspaces--folder-access) · [Generation](#-image-video--audio-generation) · [Remote access](#-remote-access) · [Docker](#-docker) · [Your data](#-where-your-data-lives) · [Project structure](#-project-structure)

---

## 🆕 What's new in 1.5 — plugins, connectors & DeepSeek Harness

**1.5 turns the agent from "talks about things" into "does things."** It can now read your email, calendar and notes — and hand a whole coding task to DeepSeek Harness:

- **🧩 Plugins, skills & MCP** — one inventory panel. A plugin is a single `.py` file that exposes tools; a skill is a Markdown instruction pack; an MCP server is borrowed as tools. Browse a catalog, enable/disable, install by Git URL or folder.
- **✉️ Gmail connector** — "Sign in with Google" and the agent reads your inbox (`gmail_list_inbox`, `gmail_read_message`).
- **📝 Obsidian connector** — read/search/write notes in a local vault (fully offline).
- **🗓️ Google Calendar connector** — read **and write**: list, create, quick-add, read and delete events (`calendar_list_events`, `calendar_create_event`, `calendar_quick_add`, `calendar_read_event`, `calendar_delete_event`, `calendar_status`).
- **🤖 DeepSeek Harness plugin** — `dsh_run` hands a whole task to the DeepSeek Harness coding agent. Ships disabled by default; enable it in the 🧩 Plugins panel.
- **Offline tools** — local models can use plugins now: a fenced ```tool {…}``` code-block protocol covers models without native function calling, and no workspace folder is required.

### 2.0.0 — the newest release

**This is the release to install.** A jump from 1.9.9, carrying all of it plus:

- **🔎 Search returns what you asked for.** The search library's default backend
  (Bing) was mis-parsing pages into unrelated results; the web app and the `forge`
  terminal now use DuckDuckGo Lite/HTML directly.
- **🗒 "recap" recaps the conversation** instead of searching the word.
- **🧠 Local models remember the whole chat** through a compact digest, so a
  small-context llama.cpp/ollama model can refer back without the full token cost.
- **⏳ The status reads "✨ generating response…"** instead of "working with tools".
- **📂 The chat sidebar is grouped by relative age** (Today → years) and sorted by
  last activity, so a chat you just replied in jumps to the top.

### 1.9.9

> Superseded by **2.0.0** above. A deliberate version jump (1.6.3 -> 1.9.9) to
mark the release where every provider can finally use tools. It carries all of 1.6.3
plus:

- **🔌 Gemini can call plugins and connectors.** Gemini was chat-only: it answered,
  but it could not read your Obsidian vault, list skills, or touch any tool. Its
  native function calling now runs through the same agent loop as Claude and
  DeepSeek. Three things had to be right before it worked:
  - **Thinking models sign their tool calls.** `gemini-3.x-flash` attaches a
    `thoughtSignature` to every `functionCall`; echo it back or the *next* turn is
    rejected with `400 INVALID_ARGUMENT`. It lives next to `functionCall` at the
    part level (camelCase), not inside it.
  - **One bad tool schema used to kill all of them.** The `mcp__memory__*` tools
    carry JSON-Schema (`oneOf`/`anyOf`/`additionalProperties`) that Gemini rejects,
    and because the whole tool list is one object, that silently disabled *every*
    tool — the model just answered "I don't have access". Schemas are sanitised now.
  - **Namespaced call names** (`default:list_skills`) are stripped to match ours.
  - Caveat: `gemini-3.5-flash` is a *thinking* model and is inconsistent about
    **choosing** a tool — the plumbing is reliable, the tool choice is not. Prefer
    `gemini-2.5-pro` / `gemini-3.1-pro` for tool work.
- **👁 DeepSeek can see images.** `deepseek-flash` genuinely reads pictures (verified
  with shape/count/number tests, not just colours). `DeepSeek-V4-Flash-Vision-Exp`
  is selectable and **aliased to `deepseek-flash`** on the wire — DeepSeek's public
  API only serves `deepseek-flash` and `deepseek-v4-pro`, so that catalogue name
  used to return an empty reply. **`deepseek-v4-pro` is text-only.**
- **🎮 Discord is one paste, not seven steps.** The old connector wanted a
  Developer-Portal app, a bot token in a separate `bridge.py`'s `.env`, OAuth2
  scopes and a DM-channel lookup. It now **auto-detects** whether Discord is
  installed/running and posts through a **single channel webhook** — no bot, no
  token, no `.env`, no bridge process. See `plugins/README.md`.
- **⌨️ Ghost-text autocomplete no longer delays your send.** Every completion was a
  full non-streaming model call, and none were cancelled — so several were in
  flight at once. Chrome allows six connections per origin, so the real message
  *queued behind them* and a send could sit for minutes before it was transmitted.
  Completions now abort on send and only one runs at a time (debounce 600 → 900 ms).
- **⏱ The agent loop always ends in an answer.** A thorough turn (a full OS review
  made 38 tool calls) used to burn every step still investigating and then return
  `"The model did not finish within the tool-call limit."` The **last** step now
  withdraws the tools and demands the summary; the budget also went 20 → 30. While a
  tool turn runs the bubble shows `✨ generating response… Ns` (a non-streaming loop
  used to leave it completely blank).
- **🔁 One dropped socket no longer ends the turn.** `10053`/`10054`,
  `RemoteDisconnected` and resets are retried once; real `401`/`429` failures are
  not. The app previously had **no** retry logic anywhere.
- **🧠 Prompt fixes** (these changed what every provider receives):
  - the system prompt is no longer sent **twice** on API providers (it was folded
    into the user turn *and* sent as `system`), which roughly halved prefill;
  - the RAG block no longer says "answer from the documents" and "ask a clarifying
    question" in the same breath;
  - trimming history can no longer slice the `system` message away in long chats
    (which is why a long conversation "forgot" the persona and rules);
  - hosted models keep 40 turns / ~12k tokens of history instead of being cut to
    10 messages / ~3k, which was sized for a small local `n_ctx`.
- **⚡ File tools are bounded.** `read_file` takes `offset`/`limit` (+ reports
  `total_chars`), so a large file is paged instead of shell-sliced; `search_files`
  is capped (150 files / 5 s) and skips binaries and files over 1 MB; recursive
  listing stops at 600 entries; `.venv*`, `site-packages`, `dist`, `build` and
  `node_modules` are excluded. One recursive list over a drive root used to run
  ~13 minutes, and a search over `site-packages` took 48 s.
- **Transport errors are no longer blamed on billing.** `Failed to fetch` (the
  browser's connection dropped) used to be reported as *"this is a paid API; check
  your account/billing"*. It now says the request never reached the server.
- **Workspace folder gotcha, documented.** File tools work inside the workspace
  *folder*. If that folder is a drive root (`C:\`) they scan the whole disk, every
  `read_file` misses, and the agent flails. Set it to your project folder.

### 1.6.2

**It carries all of 1.6.1 plus what landed since:**

- **`/thinking` picks the reasoning effort** — `low` → `mid` → `high` → `max` (and
  `off`), for API models and local ones alike: DeepSeek's `reasoning_effort`,
  Ollama's thinking token budget, and remembered-and-shown elsewhere. A bare
  `/thinking` — or **`ctrl+t`** — opens the same searchable picker as `ctrl+o`, and
  every status line ends with `· think high`.
- **Dropped or deleted models show up without a restart.** The web UI re-scans the
  model folders on every list request (it used to scan once at start-up), and
  ComfyUI's cached `/object_info` refreshes on a 10-second TTL.
- **Model files resolve on every OS** — `.gguf` matching is case-insensitive, and a
  short name such as `qwen2.5-7b-instruct` maps to the real `…-q4_k_m.gguf` instead
  of loading a different model that fits. Vision projectors are skipped there.
- **`trioforge-web` on Linux/macOS**, `run.sh` resolves its own symlink so the
  command works from any directory, and the web UI has **`ctrl+r`** to reload and
  re-scan models.
- **🧹 `clean_disk` — reclaim Windows bloat from chat.** Ask "clean my bloat" and the
  agent calls a native tool instead of inventing shell commands: `scan` reports the
  sizes of browser caches, npm/pip caches, temp files and crash dumps (read-only,
  each folder capped to a few seconds so the answer stays fast); `clean` deletes that
  fixed whitelist and reports the exact GB freed. It never touches AI models, the
  pagefile or hibernation. Deleting requires **Full computer access**, like
  `run_command`. Chrome keeps its cache files open, so close the browser for a full
  clear — the tool then reports `partial` rather than claiming success.
- **❓ Interactive clarifying questions.** When the request is genuinely ambiguous the
  model asks with ONE fenced ` ```ask_user ` block instead of prose, and the chat
  renders a real picker: a header, the question, checkbox (or radio) options with
  descriptions, a **Recommended** pill, a *Type your answer* line, and **Submit** /
  **Skip this question**. The block is stripped before Markdown renders, so the raw
  JSON never appears; a malformed block is left alone rather than swallowed. The
  answer is sent as the next message, so it works on every provider (streaming and
  non-streaming) and needs no server-side pause.

### 1.6.1

> Superseded by **1.9.9** above. It carries all of 1.6.0 plus:

- **`/search` is the web-search switch** — on/off, remembered; when on, the agent's
  live `web_search` tool lets a local llama.cpp model find current articles/docs.
- **Docker builds a native arm64 image** for Apple Silicon (no more Rosetta), and the
  `docker run` one-liner persists uploads.
- **TUI crash fixes** — picker double-dismiss, piped/`--classic` sessions, the locked
  memory vault, a broken command no longer kills the session; an invalid mermaid
  block no longer throws on the web UI.

### 1.6.0

> Superseded by **1.9.9**. Carries all of 1.5.6 (security, terminal client, image quality, packaging) plus:

- **A message box you can resize.** It used to collapse into a 34px-wide sliver on a
  pasted line with no spaces — unreadable, unscrollable, un-resizable. Now it wraps,
  keeps a real minimum width, gets a scrollbar when text overflows, and has a drag
  handle (double-click resets, `↑`/`↓` nudge).
- **Small windows stay usable.** The sidebar drawer closes four ways (✕, click-away,
  Esc, widening), the top bar no longer paints its rows on top of each other, and the
  chrome is capped so the conversation keeps the window — measured: chat area 156px →
  279px on a small window, and Send stays on screen down to 400×300.
- **💡 Suggest Links works.** One click finds the related pins across the whole board
  (embeddings, no LLM) and draws the threads — a button that used to just pop an
  alert.
- **Notes and the Cork Board save again.** They are their own pages and had no CSRF
  token, so every save silently 403'd. A shared wrapper fixed it; the protection is
  still enforced.
- **The terminal client's provider list is opencode's too.** `/setup` now offers 15
  providers — OpenAI, xAI, Mistral, Perplexity, Together, Cerebras, Fireworks join
  the local + TrioForge set, one key each.

- **Security.** CSRF protection on every state-changing route, every dependency floor
  pinned to a tested range, and the **11 Dependabot alerts cleared** — `uv.lock` was
  still resolving `urllib3` 2.7.0, `pypdf` 6.17.0 and `werkzeug` 3.1.8 while the app
  itself already ran fixed versions.
- **`/roles` — a working team, not a crowd.** A senior/junior pair runs one task as a
  pipeline: the senior (`planner`, `reviewer`) plans and reviews strictly, the junior
  (`coder`, `fixer`) builds and fixes, and each job is handed the previous one's output.
- **Slash autocomplete.** Type `/` and the command list drops down over the prompt,
  filtered as you type; `↑`/`↓` pick, `tab` fills the name in, `enter` runs the
  highlighted command.
- **Typing no longer stalls.** The sidebar's GPU reads were freezing the UI thread —
  NVML was re-initialised on every read, and a 1.4–3.3 s device probe ran inline every
  5 s. Worst-case keystroke latency went from **1655 ms to 159 ms**.
- **The sidebar fits, and steps aside.** Long `.gguf` names used to wrap mid-word
  inside the fixed-width panel; they are truncated now (measured in terminal cells,
  so emoji count correctly). Below 80 columns the panel hides and the chat takes the
  full width — at 60 columns it used to leave the transcript just 24.
- **Local images stopped coming out blurry.** The image panel was sending its own
  `Steps` value (4) over every workflow's tuned one, and FHDR-Setup is tuned for 20:
  the same prompt, seed and size gave a soft, featureless mush at 4 and a crisp
  portrait at 20. Blank now means "use the workflow's own". Generated images are also
  *shown* full size — a 240px thumbnail rule was capping them and reading as blur.
- **Your own ComfyUI workflow is the one that runs.** The default used to be
  Z-Image-Turbo because its name says "turbo", so a workflow you saved yourself was
  never selected. A saved workflow now wins the auto-detect (audio too), the image
  panel lists **every** text-to-image workflow the install can run (19 here), the seed
  used is printed under each image, and the choice is remembered.
- **ComfyUI Desktop's models are found without opening ComfyUI** — the shared model
  store Desktop actually uses is now passed to the engine the app starts itself, and a
  missing model is fetched on demand by ComfyUI's own downloader, named if it cannot be.
- **`trioforge-web` on Linux/macOS**, and `run.sh` resolves symlinks.

### 1.5.5 — no console windows, and one command from anywhere

> Superseded by **1.9.9** above — the `v1.5.5` tag was cut before the security and
> performance fixes, so install the newer release.

No console windows, a window that opens, and one command that works from anywhere.

- **Windows stops popping cmd windows.** MCP servers now get one *hidden* console for
  the whole process tree — npm's inner `cmd /d /s /c` shim was allocating a visible one
  of its own — the voice agent's llama-server and speech-to-speech children are hidden
  too, and the dependency upgrade and the update check run silently in the background.
- **`trioforge-web --quit`** stops the server *and* everything it started — llama.cpp,
  the voice agent, the MCP servers — without opening Task Manager.
- **`--window` works again.** It needs `pywebview`, which only the control panel
  installed on demand, so the window exited silently; the launcher now installs it
  (hidden, one time, ~1 MB) and the WebView2 window actually opens.
- **`forge` / `trioforge` / `trioforge-web`, from any directory.** The web launcher is
  now `TrioForge-Web.bat`: as `TrioForge.bat` its name was the same letters as
  `trioforge` to a case-insensitive filesystem, so typing `trioforge` started the web
  app instead of the terminal client. The one-line installers no longer need git.
- **`forge --help` teaches setup** (provider keys, the Docker one-liner, the config
  file), and **⌨️ Help & shortcuts** (Ctrl+/) is a themed getting-started panel.

### 1.5.1 — bug-fix release

- **The Calendar connector writes, not just reads** — and its status check no longer
  reports a bogus `403` (which also made a *successful* sign-in say "this sign-in link
  was already used").
- **A Connectors panel you can fix mistakes in** — **✏️ Change keys** re-opens the
  Client ID/Secret fields at any time (they used to vanish once saved, so a typo was
  unfixable), **Disconnect** shows whenever there is something to clear, and **🔄
  Reload** re-checks every connector without restarting.
- **The terminal's model switch actually sticks** — `/model`, `/start`, `/provider`
  and the `ctrl+l` picker all update the route pool auto-route reads, and llama-server
  is reloaded when it is serving a different model instead of being reused blindly.
- **Model capability labels tell the truth** — a model only claims `text+image` when a
  vision projector (mmproj) is really paired with it.

### 1.5.2 — the terminal can see images

- **Name a path, the model looks.** A terminal has no drag-and-drop, so in `forge`
  the path *is* the attachment: type `what is in ~/Pictures/shot.png?`, or name a
  folder to attach the images inside it. Absolute paths, `./relative`, bare
  filenames and quoted paths with spaces all work, and Forge warns when the loaded
  model has no vision projector instead of letting a text-only GGUF ignore the image.
- **Three bugs that came out of using it** — an absolute path was eaten as a slash
  command; `view` on an image fed the model pixel noise and it invented a
  description; and gemma-3 rejected whole turns with `HTTP 400 — Conversation roles
  must alternate` because the agent loop could emit two user turns in a row.

---

## 🆕 What's new in 1.4 — cross-platform, end to end

**1.4 makes local AI work on whichever machine you sit down at** — Apple, Windows or Linux — with nothing to download and nothing to compile:

- **Hardware is detected, not assumed** — Apple Silicon (Metal), NVIDIA (CUDA/Vulkan), AMD (ROCm/Vulkan), Intel (SYCL/Vulkan) via `llama-server --list-devices` first, then vendor APIs. It no longer *sums* an iGPU's shared RAM with the dGPU's VRAM.
- **llama.cpp is fetched for you** — the right prebuilt build for your OS + GPU is downloaded once and reused. `trioforge --install-llama` / `/llama` control it.
- **`py/llama_cpp.py`** — a stdlib-only `llama_cpp`, no `pip install llama-cpp-python` compile to fail. `python py/llama_cpp.py -p "2+2?"` auto-detects the model, the GPU layers and a free port.
- **The terminal client starts a local model on your first message** — no more "Connection refused" for forgetting `/start`. Pickers work with mouse and arrow keys; `ctrl+y` copies an answer; `ctrl+j` is a newline.
- **Every GPU is listed with its free VRAM and a verdict**, and RAM is reported like a task manager (used/total/%, plus available).
- **CI runs on real Windows and Apple-Silicon runners**, so "works on Windows/macOS" is executed on every push.

*(1.0.3 was the stability release: large attachments stream to disk, a bundled ffmpeg, 4× parallel transcription, a dark 7-theme UI, and a window that falls back to the browser when a GPU can't draw it.)*

---

## ⚡ Start

**One line, Linux / macOS / WSL** — downloads, installs, starts the web app, and puts `forge` / `trioforge` (the TUI) on your PATH (no git, no cd):

```bash
curl -fsSL https://raw.githubusercontent.com/meowmeowsmh/TrioForge/main/bootstrap.sh | sh
```

**One line, Windows (PowerShell)** — same thing: web app (`trioforge-web`) + `forge` / `trioforge` (TUI) on your PATH, no git, no cd:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/meowmeowsmh/TrioForge/main/bootstrap.ps1 | iex"
```

**Or Docker** — nothing to install:

```bash
docker run -d --name trioforge -p 5002:5001 \
  --add-host host.docker.internal:host-gateway \
  -e OLLAMA_BASE_URL=http://host.docker.internal:11434 \
  -v trioforge-data:/app/sqlite_data \
  -v trioforge-config:/app/json_configuration \
  -v trioforge-uploads:/app/static/uploads \
  ghcr.io/meowmeowsmh/trioforge:latest
```

Everything below is the full, manual version of those three one-liners.

**Windows**

Double-click **`TrioForge-Web.bat`** (the web app). It opens in your browser, the server hidden behind it. Add **`--window`** for its own window (WebView2, ~600 MB) instead of a browser tab (~150–300 MB) — same server, same data; the window hands back to the browser automatically if your GPU can't draw it. It creates **`TrioForge`** (browser) and **`TrioForge (window)`** shortcuts per-user, no admin. Skip with `TRIOFORGE_NO_SHORTCUT=1`.

Or run the commands from any terminal (run `.\install.ps1` once, then open a **new** terminal):

```bash
forge               # terminal client
trioforge           # same terminal client
trioforge-web       # web app (windowless launch, opens the browser)
trioforge-web --quit   # stop the running server
```

**Linux / macOS / WSL**

```bash
git clone https://github.com/meowmeowsmh/TrioForge.git
cd TrioForge
./setup.sh            # first time: chmod +x setup.sh
```

**`./setup.sh` does the whole install**: it makes the venv, installs every
dependency (web app *and* terminal client), puts `forge` / `trioforge` on your
PATH and pre-fetches llama.cpp.

**Or skip it entirely — just run `./forge`.** It installs Python if you do not
have 3.12+, creates the venv, installs every library for *both* interfaces, and
starts. Nothing else to remember:

```
$ git clone https://github.com/meowmeowsmh/TrioForge.git && cd TrioForge
$ ./forge
forge: creating a virtual environment (.venv-linux)...
forge: installing dependencies (first run, or requirements changed)...
forge: dependencies ready — both interfaces are installed:
         terminal client   forge
         web app           ./run.sh    (then http://localhost:5003)
```

After that, a plain `git pull` is enough: `forge` re-installs by itself when a
requirement changes, and costs nothing (~0.2s) when nothing has.

For the web app on Linux/macOS: **`./run.sh`** (first time: `chmod +x run.sh`),
then open **http://localhost:5003** (the app prints the exact URL). `run.sh`
installs the web dependencies itself, so `./setup.sh` is only needed if you also
want the `forge` terminal client on your PATH.

**Docker** — one line, if you already run Ollama:

```bash
docker run -d --name trioforge -p 5002:5001 \
  --add-host host.docker.internal:host-gateway \
  -e OLLAMA_BASE_URL=http://host.docker.internal:11434 \
  -v trioforge-data:/app/sqlite_data \
  -v trioforge-config:/app/json_configuration \
  -v trioforge-uploads:/app/static/uploads \
  ghcr.io/meowmeowsmh/trioforge:latest
```

Open **http://localhost:5002**. No Ollama yet? `docker run -d -p 11434:11434 ollama/ollama` then `docker exec ollama ollama pull llama3.2:3b`.

The launcher finds or installs **Python**, creates the venv and installs deps on first run — nothing else to set up.

---

## 🚀 Quick start

```bash
git clone https://github.com/meowmeowsmh/TrioForge.git
cd TrioForge
./run.sh              # Windows: double-click TrioForge-Web.bat
```

<details>
<summary><strong>Prefer it by hand?</strong></summary>

```bash
python -m venv .venv
.venv\Scripts\activate              # Windows
source .venv/bin/activate           # Linux / macOS
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -r requirements-ml.txt   # optional: semantic RAG (~2 GB torch)
python py/app.py
```

Always `python -m pip`, never bare `pip` (which can target a different Python). No Python installed? The launcher installs it — see [INSTALL_PYTHON.md](INSTALL_PYTHON.md).
</details>

Then in the app: **🚀 Setup → ⚡ Auto-install** (llama.cpp) → **⬇** to download a model → pick it → type.

| Your OS | File | Local llama.cpp | Default URL |
|---|---|---|---|
| 🪟 Windows (browser) | `TrioForge-Web.bat` | ⚡ Auto-install | `https://localhost:5003` |
| 🪟 Windows (window) | `TrioForge-Web.bat --window` | ⚡ Auto-install | own window |
| 🐧 Linux | `run.sh` | ⚡ Auto-install | `http://localhost:5003` |
| 🐧 Linux (window) | `run.sh --window` | ⚡ Auto-install | own window |
| 🍎 macOS | `run.sh` | `brew install llama.cpp` or ⚡ Auto-install | `http://localhost:5003` |
| 🍎 macOS (window) | `run.sh --window` | `brew install llama.cpp` or ⚡ Auto-install | own window |
| 🐳 Docker | `docker/application.sh` | host llama-server via `LLAMA_HOST` | `http://localhost:5002` |

**First-run setup checker** (🚀 panel) detects what's present vs missing: Ollama (manual), llama.cpp (⚡ Auto-install), voice-to-voice (⚡ Install), GGUF models (⬇), ComfyUI (optional). Nothing is hand-configured — the GPU backend, `llama-server`, ffmpeg, ComfyUI and the port are all auto-located.

### ⬇ Download a model

**⬇** opens a browser that tags models against *your* hardware:

| Badge | Meaning |
|---|---|
| ✅ GPU | fits entirely in VRAM — fastest |
| ➗ Split | some layers on the GPU, rest in RAM |
| 🐌 RAM | CPU only |
| ❌ Too big | won't fit your free memory |

Search Hugging Face live, pick a repo, its `.gguf` files list best-quant-first (Q4_K_M → Q5 → Q6 → Q8 → f32), one-click download into `models/` (with an optional `mmproj` for vision models).

**Rule of thumb: keep the file under ~60% of your VRAM** so the KV cache and buffers still fit. A 7–8B Q4_K_M (~4.6 GB) is the sweet spot for an 8 GB card; a 12B Q4 (6.8 GB) already needs a GPU/CPU split.

Same thing via API: `GET /api/models/hardware` · `/api/models/recommended` · `/api/models/search?q=…` · `/api/models/files?repo_id=…` · `POST /api/models/download`.

---

## 🗂️ Model folders

llama.cpp loads a text `.gguf`; vision/video models also need a **projector** (`.gguf` with `mmproj` in its name) **in the same folder**. The folder name decides what input the model accepts — create the folder, drop the files in, done.

| Folder | Input it accepts |
|---|---|
| `models` | text, image |
| `video_model` | video only |
| `universal_models_to_text` | text, image, video, audio |

> ⚠️ Names are **exact**: `video_model` (singular), `universal_models_to_text` (underscores).

**Rules:** the projector sits next to the model (no name-matching) · the folder is the restriction (post a video to a `models/` model and you get a clear "can't read video" message) · any `mmproj` filename works · the dropdown lists every `.gguf` under all three roots recursively.

**🔎 Auto-scan — you never name a model path.**

Drop any `.gguf` into one of the three folders above and llama.cpp finds it on its
own. Three things are automatic:

- **Discovery** — the model dropdown scans the folders recursively (every `.gguf`,
  including subfolders), and a vision projector (`mmproj`) is paired with its model
  simply by sitting in the same folder.
- **Self-heal** — if the model you saved is gone (renamed, moved, or a path recorded
  on another machine), llama.cpp does not stay off. It re-scans the folders and starts
  the best model that fits this machine instead.
- **Best-fit choice** — no user in the loop. It picks, in order:
  1. a model that fits **entirely in VRAM** (fastest),
  2. else one that **splits GPU + CPU** (the normal laptop case),
  3. else whatever still **runs on CPU** — only when nothing else is left.

  Ties go to the **larger** model (the one you deliberately kept), and projector
  (`mmproj`/`clip`) files are skipped — they're companions, not models.

  Each choice is logged with its reason, e.g.:

  ```
  auto-scan: saved model 'models/old.gguf' is not here; starting 'qwen-7b.gguf' - splits across GPU and CPU
  ```

  If nothing is found, it says so and points at the download button instead of failing
  silently.

**Memory:** the GPU comes first (all layers offloaded when it fits); what won't fit is refused with an explanation; the model unloads 5 minutes after the last request (`TRIOFORGE_IDLE_UNLOAD=<seconds>`).

**Search and download models from the terminal:**

```bash
/search qwen 7b            # search Hugging Face for GGUF models (browse only)
/download qwen 7b          # search, then pick a repo + file to download
```

`/search` lists the matching GGUF repos and their download counts — no download, just browsing. `/download` goes one step further: pick a repo, see its `.gguf` files with sizes (model first, then any `mmproj` projector), and pull the one you choose into `models/`. Same folder the web UI's download uses, so llama.cpp sees it either way. Load it with `/start <name>`.

---

## ⌨️ The terminal client — `forge`

A full-screen terminal chat (Crush-style) that shares TrioForge's models and keys, plus a coding agent with file tools (`ls`, `view`, `write`, `edit`, `bash`, `grep`, `glob`, `todos`, `memory`), each drawn as its own card.

![The forge terminal client: a user message, a tool-call card and an answer, with a sidebar showing the machine, the offline models and the bot's mood face](forge.png)

**`forge` and `trioforge` are the same program** (the terminal client); `--version` / `--help` print whichever name you typed. On Linux/macOS `trioforge` is a symlink to the `forge` launcher; on Windows it is a `.cmd` shim. **`trioforge-web`** launches the web app.

### Try it without installing anything

The launchers are already in the repo — run one straight from the folder:

| Your shell | Command |
|---|---|
| Linux · macOS · WSL | `./forge` — first time: `chmod +x forge` |
| Windows (PowerShell) | `.\forge.cmd` |
| Windows (cmd), or double-click it in Explorer | `forge.cmd` |

No launcher at all — it is just a Python module:

```bash
PYTHONPATH=py python3 -m tui         # Linux / macOS / WSL
set PYTHONPATH=py && python -m tui   # Windows cmd
$env:PYTHONPATH="py"; python -m tui  # Windows PowerShell
```

That route needs the four packages by hand: `python -m pip install rich prompt_toolkit textual duckdb`. The installers below do it for you.

### Install the command once

| Your machine | Command |
|---|---|
| Windows (PowerShell) | `powershell -ExecutionPolicy Bypass -File .\install.ps1` |
| Linux · macOS · WSL | `./install.sh` |

Both install `rich`, `prompt_toolkit`, `textual` and `duckdb` into the repo's own venv, then put the commands on your PATH:

- **Windows** writes three shims into `%USERPROFILE%\bin` — `forge.cmd` and `trioforge.cmd` (the terminal client) plus `trioforge-web.cmd` (the web app) — and appends that folder to your **user** PATH — **open a new terminal** before they resolve.
- **Linux / macOS** symlinks `forge`, `trioforge` **and `trioforge-web`** into the first writable folder already on your PATH (`~/.local/bin`, `~/bin`, `~/.bin`), falling back to `~/.local/bin`, and prints the exact `export PATH=...` line to add if that folder is not on your PATH yet.

Neither needs admin, and both are safe to re-run. Both also fetch the prebuilt llama.cpp for your GPU (`TRIOFORGE_SKIP_LLAMA=1` skips that). If the packages cannot be installed, **nothing is linked, on purpose** — a `forge` that exists and then dies with `ModuleNotFoundError: textual` is worse than no launcher at all, which is why both scripts verify the imports before they link anything.

**`forge` not recognised?** Windows: open a *new* terminal (the PATH change only applies to new ones), or call it by full path — `& "$env:USERPROFILE\bin\forge.cmd"`. Linux/macOS: run `./forge` from the repo, or run the `export PATH=...` line the installer printed.

### Then just use it

```bash
forge                           # interactive session (terminal client)
forge --echo                    # offline demo: no model contacted
forge --classic                 # plain scroll-back UI, no alternate screen
forge "explain this repo"       # one-shot
forge --specs                   # hardware that was detected, and what fits
forge --version                 # -> forge 1.9.9 (prints the name you typed)
trioforge-web                   # start the web app (same as double-clicking)
trioforge-web --quit            # stop the running server (clean shutdown)
```

Requires **Python 3.12+** — see `pyproject.toml`. 3.10 reached end-of-life and 3.11 is in security-only maintenance, so neither is supported; 3.12 is also what the Docker image ships and the floor the llama.cpp/ffmpeg installers need (`tarfile.extractall(filter=)` is 3.12+). `run.sh` uses the **newest `python3.X` on your PATH**, so a box with 3.14 builds its venv on 3.14 rather than on whatever `python3` aliases to; `TRIOFORGE_PYTHON=python3.12 ./run.sh` forces a specific interpreter, and anything below 3.12 is refused up front. An existing `.venv-linux` keeps its own interpreter — `rm -rf .venv-linux && ./run.sh` rebuilds it on the newest one. The client tracks the web app's version — **1.9.9**. The rest of the flags — `--provider`, `--model`, `--setup`, `--api-key`, `--system`, `--temperature`, `--timeout`, `--base-url`, `--no-banner`, `--install-llama` — are all in `forge --help`.

**llama.cpp is fetched for you** — the right prebuilt build downloads once on first use and is reused. `TRIOFORGE_NO_AUTO_INSTALL=1` disables it. The first message you send on a local model **starts the server automatically**.

**`py/llama_cpp.py`** — a stdlib-only `llama_cpp` (no compile), driving the same `llama-server` over HTTP:

```bash
python py/llama_cpp.py -p "2+2?" -n 40     # model, GPU and port all auto-detected
python py/llama_cpp.py --chat
```
```python
import llama_cpp            # PYTHONPATH=<project>/py
llm = llama_cpp.Llama()     # auto-finds the model
print(llm("Q: 2+2? A:", max_tokens=32)["choices"][0]["text"])
```

`--specs` reports CPU, RAM (task-manager style) and **every GPU with its free VRAM and a verdict** ("in use" / "usable, but shares system RAM"), plus a "can combine" answer for multi-GPU.

| Key | Action |
|---|---|
| `enter` | send (with the `/` list open: run the highlighted command) |
| `ctrl+j` | new line |
| `ctrl+p` | command palette (also edits keys/models) |
| `ctrl+l` / `ctrl+o` | switch model / provider |
| `ctrl+t` | **thinking effort**: `low` / `mid` / `high` / `max` — same picker as `/thinking` |
| `ctrl+y` | copy the last answer |
| `ctrl+a` | **auto-route**: send to local (llama.cpp) or cloud, decided by offline/complexity |
| `/team` | **parallel team**: every model in the pool does the task, first finished answer ships |
| `/roles` | **working team, senior/junior pair**: the senior plans + reviews, the junior codes + fixes (planner → coder → reviewer → fixer) |
| `tab` / `ctrl+n` / `ctrl+q` | focus chat / new session / quit |

Type **`/`** and the command list drops down over the prompt, filtered as you type — the command on the left, what it does on the right. `↑`/`↓` pick, `tab` fills the name in (adding a space when the command takes arguments), `enter` runs the highlighted one, `esc` closes the list (it comes back as soon as you type on). A finished command keeps its row, selected and ready for `enter`. The same list drives `/help`, `/help <command>` and `ctrl+p`, so a command cannot be added without becoming discoverable.

Shift+Enter can't work — a terminal sends the same byte as Enter — so `ctrl+j` is the newline key. Full details in [`py/tui/README.md`](py/tui/README.md).

**It remembers things between sessions.** `/memory` keeps durable facts in a local DuckDB vault with a Bloom filter gate in front of it, so a key that is definitely absent is answered from RAM without touching the disk:

```bash
/memory set my_port = 8080                 # store a fact
/memory recall what was my port again?     # sentence in, matching facts out
/memory                                    # keys, gate stats, recent entries
```

The agent gets the same thing as a tool, so "remember my llama port is 8080" works in plain English. Nothing leaves your machine, and the vault is `sqlite_data/memory.duckdb`.

**`/set token` caps the reply length and the context window:**

```bash
/set token                 # show the current limits
/set token 4096            # cap replies at 4096 tokens
/set token 4096 8192       # cap replies AND use an 8192-token context window
```

The reply cap takes effect on the very next message; the context window applies the next time the local model loads (it needs a llama-server restart). Defaults are 2048 output tokens and a 16384-token context — `0` falls back to the built-in default, and `TRIOFORGE_CTX_SIZE` still overrides the context for one-off runs.

---

## ✨ Features

- **Chat & models** — Ollama, llama.cpp, Groq, DeepSeek, Claude, Gemini, OpenRouter (one key → hundreds of models), plus free-tier OpenAI-compatible providers **Cerebras, NVIDIA NIM, Requesty, Tencent TokenHub (Singapore node) and Alibaba Model Studio** — press the **🆓** button in the toolbar for the free-quota guide; multi-modal vision, file/image/PDF upload, persistent auto-save, personas, per-provider API keys, a local-vs-API badge, classified errors. **Vision per provider:** Claude, Gemini, OpenRouter and DeepSeek (`deepseek-flash` / `DeepSeek-V4-Flash-Vision-Exp`) read images — `deepseek-v4-pro` is text-only.
- **Agent & tools** — a folder-scoped coding agent (`list/search/read/write/edit/run` + `web_search`, up to 30 round-trips, and the last one always produces an answer) with a live diff panel, optional full computer access, multi-agent (6 models) and A/B compare.
- **Knowledge** — Obsidian-style **Notes**, a **Corkboard** knowledge graph, document chat (RAG) over PDF/Word/Markdown/code.
- **Media** — image/video/audio generation (OpenRouter / Gemini / ComfyUI), video/audio → text, local voice-to-voice.
- **Find & keep** — FTS5 full-text search, Markdown/JSON export-import, auto titles.
- **Look & feel** — dark UI, seven themes + custom, one stylesheet across all three screens.
- **Run anywhere** — Windows/macOS/Linux/WSL/Docker, installable PWA, LAN + tunnel remote access, plugins, live RAM/VRAM monitor.

### 🧩 Plugins & connectors — which models can call them

Plugins (Gmail, Obsidian, …) and connectors are exposed to the model as tools. A
cloud model calls them natively; a local model can too, but speed and tool-calling
quality depend on what fits on your hardware:

| Provider | Tool calling | Speed | Offline? |
|---|---|---|---|
| **Claude** | ✅ native, excellent | fast | ❌ cloud |
| **Groq / DeepSeek / OpenRouter** | ✅ native | fast | ❌ cloud |
| **Gemini** | ✅ native (plumbing reliable; tool *choice* is weak on the `flash` thinking models) | fast | ❌ cloud |
| **Ollama + qwen2.5:7b** | ✅ native, good | fast (on GPU) | ✅ offline |
| **llama.cpp (gemma/nemotron 12B)** | ⚠️ weak / text-protocol | ~1 tok/s | ✅ offline |

**HuggingFace** does not forward tools, so plugins are unavailable on that
provider. (Gemini used to be in this list too — see 1.9.9.)

#### The connectors at a glance

| Connector | Reads / writes | Sign-in | Offline? |
|---|---|---|---|
| **Obsidian** | your local vault folder (`.md` notes) | ❌ just a folder path | ✅ fully offline |
| **Gmail** | your Google inbox | ✅ OAuth | ❌ needs Google |
| **Google Calendar** | events (read **and** write) | ✅ OAuth (same Google app) | ❌ needs Google |
| **Discord** | posts to one channel | ❌ one webhook URL | ❌ needs Discord |

The **Obsidian** connector searches, reads and writes plain `.md` notes inside one
vault folder. Nothing leaves your machine and no account is needed — just point it
at the folder that contains `.obsidian`. So with a local model (Ollama or
llama.cpp), Obsidian is **end-to-end offline**.

The **Discord** connector is deliberately a **webhook**, not a bot: paste one channel
webhook URL and the agent can post there. No Developer-Portal app, no bot token, no
`.env`, and no "log in as me" mode (a user token would break Discord's ToS). It also
reports whether Discord is installed/running on the machine. Full walkthrough:
`plugins/README.md`.

#### ☀️ Daily briefing (opt-in plugin)

A reason to open the app before you have a question: once a morning, one pin lands
on the corkboard with **the next 24 hours of Google Calendar**, **your unread Gmail**,
and **a few of your own old pins worth a second look** (a different handful each day).

- **Turn it on:** it ships disabled. Click **☀️** in the top bar and then **Enable it**
  (or enable *Daily Briefing* in the 🧩 Plugins panel), and restart. It then writes the
  pin by itself from 07:00 on, whenever the server is running.
- **Works with nothing connected.** Calendar and Gmail appear only if they are signed
  in; the "second look" section needs neither. The ☀️ panel shows whether today's pin
  exists and which sources are connected, sets **Auto** and the **hour**, and has
  **Write it now** for an on-demand pin. Asking the agent *"make my briefing"* does the
  same thing.
- **One pin per day**, rewritten in place if you run it again — move it where you like
  and it stays there. Old briefings you never touched are removed after 7 days;
  one you edited or kept is never deleted.
- **A model is optional.** Set `provider` (and `model`) in
  `json_configuration/daily_briefing.json` and the pin gains a short *Heads-up* on
  top. If the model is down the plain pin is written anyway. With a **cloud**
  provider, your unread mail's senders and subjects and your event titles are sent to
  it; use a local one (or none) to keep everything on your machine.

```json
{"auto": true, "hour": 7, "provider": "", "model": "", "keep_days": 7, "revisit_days": 14}
```

---

## ⚙️ Configuration

All optional environment variables; the app works out of the box.

| Variable | Purpose | Default |
|---|---|---|
| `TRIOFORGE_PORT` | App port (auto-picks the next free one if busy) | `5003` |
| `TRIOFORGE_SSL` | `1`=HTTPS, `0`=HTTP, unset=auto | *(auto)* |
| `TRIOFORGE_HOST` | Bind address; `0.0.0.0` opens to the LAN | `127.0.0.1` |
| `TRIOFORGE_PASSWORD` | **Host mode**: password-gate every page/API | *(unset)* |
| `TRIOFORGE_ML` | `1` = also install the optional torch/semantic stack | *(unset)* |
| `TRIOFORGE_AUTO_TITLE` | `heuristic` (instant) or `llm` (model-refined) | `heuristic` |
| `TRIOFORGE_CTX_SIZE` | llama.cpp context window (tokens) | `16384` |
| `TRIOFORGE_IDLE_UNLOAD` | Seconds idle before unloading a model; `0` keeps it | `300` |
| `TRIOFORGE_SKIP_RAM_CHECK` | `1` = load even if it won't fit in RAM | *(unset)* |
| `TRIOFORGE_KV_QUANT` | KV cache precision (`q8_0`, `f16`, …); split loads default to `q8_0` | *(auto)* |
| `TRIOFORGE_BASH_TIMEOUT` | Seconds a `bash` tool call may run — raise it for builds/installs | `120` |
| `TRIOFORGE_FFMPEG` | Explicit ffmpeg path (else `tools/ffmpeg`, then `PATH`) | *(auto)* |
| `TRIOFORGE_TRANSCRIBE_WORKERS` | Parallel audio chunks | `4` |
| `LLAMA_SERVER` | Explicit llama-server path | *(auto)* |
| `LLAMA_HOST` / `LLAMA_PORT` | llama-server host (set for Docker remote mode) / port | `127.0.0.1` / `8080` |
| `OLLAMA_BASE_URL` | Ollama server | `http://127.0.0.1:11434` |
| `GROQ_API_KEY` `DEEPSEEK_API_KEY` `ANTHROPIC_API_KEY` `OPENROUTER_API_KEY` `GEMINI_API_KEY` `CEREBRAS_API_KEY` `NVIDIA_API_KEY` `REQUESTY_API_KEY` `TOKENHUB_API_KEY` `DASHSCOPE_API_KEY` | Provider keys (also settable in the UI) | *(unset)* |
| `COMFYUI_URL` / `COMFYUI_INSTALL` | ComfyUI URL / explicit install path | `:8188` / *(auto)* |
| `COMFYUI_EXTRA_MODEL_PATHS` / `TRIOFORGE_AUTO_MODELS` | ComfyUI Desktop model-paths YAML (auto-found) / download missing models without ComfyUI Manager | *(auto)* / `0` |
| `TRIOFORGE_COMFYUI_CACHE` | `ram` keeps models loaded between runs — reproducible seeds, but the RAM stays used | *(unset: unload each run)* |

Keys are never written to disk.

---

## 🎛️ Top-bar panels

| Button | Does |
|---|---|
| ⚔️ **Compare** | two models side-by-side on one prompt |
| 🤝 **Multi-agent** | up to 6 models in parallel |
| 📝 **Live coding** | every file edit / printed code as a colored diff (`sqlite_data/edits.db`) |
| 📚 **Documents** | RAG over uploaded PDF/Word/Markdown/code (keyword, or semantic with the ML stack) |
| 🧠 **Thinking** | live chain-of-thought for reasoning models |
| 🗣️ **Voice** | local speech-to-speech, plus 🎤/🔊 — read-aloud with a picker: 300+ neural voices (incl. Malay) or the PC's own, male/female labelled |
| 📺 **Video & audio → text** | frames (vision) or 4-at-a-time transcription (audio) |
| 🚀 **Setup** | first-run checker + installers |
| 💾 **Monitor** | live RAM/VRAM |

---

## 🗂️ Workspaces & folder access

A workspace scopes a model to one folder (read or read/write) with a thinking-effort hint. Tools: `list_files`, `search_files`, `read_file`, `write_file`, `edit_file` (surgical, unique-match), `run_command` (30 s cap). Paths are resolved against the folder and `..` traversal is blocked.

**Point it at a real project folder, not a drive root.** The file tools are scoped to
this folder and nothing else, so if it is set to `C:\` then:

- every `read_file("py/app.py")` looks in `C:\py\app.py` and reports *file not found*,
- a recursive `list_files` walks the whole disk (it hit `$Recycle.Bin`, ran ~13
  minutes, and overflowed the context before it was capped),
- `search_files` scans every installed package (48 s before it was bounded).

The agent then looks broken — it "cannot find" files sitting in your project and
starts inventing shell one-liners. Check **⚙ Workspaces → folder** first whenever the
agent says a file does not exist. Listing and search are now bounded and skip
`.venv*` / `site-packages` / `node_modules`, but the folder is still the real fix.

**Full computer access** (opt-in): `open_url`, `open_app`, `type_text`, `press_keys`, `screenshot` — needs `pyautogui` for typing/keys/screenshots. Only enable it for a task you trust.

---

## 🔎 Search, export & titles

- **FTS5 search** over every message, ranked + highlighted, prefix-match, click-to-jump, `LIKE` fallback.
- **Export** a chat (⬇, Alt-click = JSON) or everything (Markdown/JSON); **import** is non-destructive (new ids).
- **Titles** are generated on the first exchange (instant by default, model-refined with `TRIOFORGE_AUTO_TITLE=llm`).

---

## 🎬 Image, video & audio generation

| Panel | Backends |
|---|---|
| 🖼️ Images | OpenRouter (52 models), Gemini (Nano Banana / Imagen), ComfyUI (free & offline — every text-to-image workflow on disk) |
| 🎬 Videos | OpenRouter (Kling, Veo 3…), ComfyUI (Wan/LTX, VRAM-hungry) |
| 🎵 Audio | ComfyUI workflows (your own saved one runs first) |

**ComfyUI is optional** — cloud backends need nothing installed. Install ComfyUI Desktop ([comfy.org](https://www.comfy.org)) and the app finds it automatically, including the models Desktop keeps in its own shared store, so **you never have to open ComfyUI** — the app starts the engine itself, hidden, when a generation needs it (the 🖥️ button in the Services panel opens Desktop if you want its UI). A workflow whose models are not installed yet fetches them on demand with ComfyUI's own downloader (ComfyUI Manager ships inside Desktop), taking the URL from the workflow's model metadata first; a file it cannot resolve is reported by name instead of failing later. `COMFYUI_URL` points it at a remote install, `COMFYUI_INSTALL` at an explicit one, and `COMFYUI_EXTRA_MODEL_PATHS` at a Desktop `instance-model-paths` YAML if it is somewhere unusual.

**Which model actually runs.** The image panel lists every text-to-image workflow ComfyUI can really run — 19 of them on ComfyUI Desktop, more once you save your own — fastest first, and the default is **a workflow you saved yourself**: a saved workflow is a deliberate choice, a bundled blueprint is only what ComfyUI happened to ship. Keep an uncensored fine-tune on disk and that is what runs, with nothing to select. Choosing one in the dropdown overrides it, and the choice is remembered across reloads. Audio works the same way, preferring your saved audio workflow over the bundled one.

**The panel's controls are overrides, not defaults.** Leave `Steps` and `Seed` blank and each workflow's own tuned values are used — Z-Image-Turbo is tuned for 8 steps and FHDR-Setup for 20, which is why a generic 4 made local images look blurry and soft in a way the same workflow never did in ComfyUI. The seed the app used is printed under every image (`… · FHDR-Setup · seed 802384471`) so a picture you liked can be asked for again; that reproduces exactly only with `TRIOFORGE_COMFYUI_CACHE=ram`, because a seed only repeats while the models stay loaded — the default unloads them after each run to give the RAM back. Generated images are shown at full size and click to open.

---

## 🔊 Read-aloud voices

The 🔊 button reads replies out loud, and the dropdown beside the country picker chooses the voice. It has two groups:

- **✨ Neural (online)** — 300+ natural voices, male and female, every language the service offers (Malay included: Yasmin and Osman). The default is a multilingual one, so replies that quote Malay or Chinese are not mangled.
- **💻 This PC (offline)** — whatever the operating system has installed. A stock Windows only ships three (David, Mark, Zira); adding more is a Windows Settings job, not an app one.

A neural voice sends the text being read to Microsoft's speech service — that is stated in the group's own label. Nothing else leaves the machine, and the offline voices stay the fallback: if the request fails mid-reply the app either re-reads it with the PC voice (nothing heard yet) or stops cleanly, rather than starting a half-spoken answer over. Without internet, with the optional package missing, or with `TRIOFORGE_TTS=off`, the picker simply lists the PC voices with the reason in its tooltip. `TRIOFORGE_TTS_TIMEOUT` (default 30 s) bounds each request.

---

## 🔒 HTTP vs HTTPS

Default: **plain HTTP on Linux/macOS, HTTPS on Windows** (mkcert auto-CA). `localhost` is already a secure context, so mic/clipboard work either way.

## 🌐 Remote access

The app listens on `127.0.0.1` only. To reach it from elsewhere:

```bash
TRIOFORGE_HOST=0.0.0.0 ./run.sh       # or ./run.sh --host  (adds a password)
cloudflared tunnel --url http://localhost:5003   # or: ngrok http 5003
```

It's an installable **PWA** (Android/iOS/desktop). **Host mode** (`--host`, or `TRIOFORGE_PASSWORD=…`) password-gates everything except the login page. **Plugins** drop into `plugins/` and load on start. The default model is uncensored by default; swap freely.

---

## 🪟 Desktop webview (webview-alt)

For a native desktop window around the app, a thin **`webview-alt`** layer picks
the right platform backend automatically — no source builds, no Docker.

**Open it in a window:**

```bash
./run.sh --window          # Linux / macOS / WSL
TrioForge-Web.bat --window     # Windows
```

Same server, same data as the browser — the window is just a native frame around
the same HTML. Running with `--window` also creates the **`TrioForge (window)`**
shortcut, so next time you can just double-click it.

| Backend | Platform | Native engine | Setup |
|---|---|---|---|
| **`apple-webview`** | macOS / iOS | WKWebView | ✅ built in — nothing to install |
| **`linux-webview`** | Linux | WebKitGTK | `sudo apt install libwebkit2gtk-4.1-dev` |
| **`win-webview`** | Windows | WebView2 (Edge) | ✅ built in |

### Linux

```bash
sudo apt install libwebkit2gtk-4.1-dev
```

This installs the prebuilt WebKitGTK library that `linux-webview` links against
(~200 MB). Do **not** build WebKitGTK from source — the package is the same
library, and a from-source build needs ~50 GB of disk and several hours.

### macOS / iOS

`apple-webview` uses the WKWebView that ships with the OS — there is nothing to
install.

---

## 🔄 Staying up to date

Every launcher checks for a new version on start and applies it before the app comes up — your data is never part of an update (local edits are stashed, not lost).

```bash
launcher.py --status / --update / --no-update / --force-update / --verify
TrioForge-Web.bat --install-autostart      # also: ./run.sh --install-autostart
```

**🛡️ Is my copy untouched?** The 🛡️ button (or `launcher.py --verify`) hashes the app's own files against `integrity-manifest.json` and scans for injected-code fingerprints (`eval`, `atob`, `new Function`, long base64, `curl | sh`…). **0 % = nothing changed.** After your own edits, `--verify-baseline` re-records the baseline.

---

## 🐳 Docker

Recommended for a Linux server / WSL2 / NAS — and one `Dockerfile` builds on **Apple Silicon (arm64) and Linux x86_64** (`python:3.12-slim` is multi-arch, and the image has a healthcheck on `TRIOFORGE_PORT`). The prebuilt image (CI-built on every push) is the one-liner at the top of this README.

### Install Docker (Linux, first time only)

1. Remove any broken Docker repo — a wrong `docker.com` URL 404s `apt update` and blocks everything:

   ```bash
   sudo rm -f /etc/apt/sources.list.d/docker.list
   ```

2. Install from Ubuntu's own repo (Ubuntu 24.04 / Mint 22 call the plugin `docker-compose-v2`):

   ```bash
   sudo apt update
   sudo apt install -y docker.io docker-compose-v2
   ```

3. Add yourself to the `docker` group and activate it without logging out:

   ```bash
   sudo usermod -aG docker $USER
   newgrp docker
   ```

   **macOS** — install Docker Desktop and skip the Linux steps above. If you have
   Homebrew, `brew install --cask docker`; if you **don't** have Homebrew, just
   download Docker Desktop straight from <https://www.docker.com/products/docker-desktop>
   (no command line needed — open the `.dmg`, drag it to Applications, launch it,
   wait for the whale icon to settle). Either way you don't need a `docker` group.

### Start it

```bash
cd TrioForge              # from the PROJECT ROOT, not inside docker/
./docker/application.sh
```

Then open **http://localhost:5002**. `application.sh` checks Docker, creates the host folders, builds on first run, and starts. Host llama.cpp runs in **remote mode** via `LLAMA_HOST=host.docker.internal`; ComfyUI and Ollama likewise run on the host.

### Back up, restore, and find models (these work even without Docker installed)

```bash
./docker/application.sh --backup                 # tar chats/notes/uploads to backups/
./docker/application.sh --restore <backup.tar.gz>  # restore a backup
./docker/application.sh --download "qwen 7b"     # search Hugging Face for GGUF models
```

`--backup` packs `json_configuration`, `sqlite_data`, `static/uploads`, `cert_store`
and `logs` (models are left out — re-pull them). To pull a model, use the app's
model page in the browser, or run `forge` and type `/download <query>`.

---

## 💾 Backing up

`./backup.sh` packs the whole app — source, your settings and chat/notes data —
into one tarball under `backups/`, leaving out the multi-GB model weights, the
venv and the auto-fetched llama.cpp (all re-downloadable). `./backup.sh --all`
adds uploads and generated media; restore with `./backup.sh --restore <file>`.
The archive contains your API keys, so `backups/` is git-ignored and never pushed.

## 🗂️ Where your data lives

| Path | Contents |
|---|---|
| `json_configuration/` | conversations, notes, model config |
| `sqlite_data/` | SQLite DBs (chat, notes, corkboard, RAG, edits) |
| `static/uploads/` | uploaded files & generated media |
| `cert_store/` | auto SSL certs (`TRIOFORGE_SSL=1`) |
| `logs/` | `server.log` + `llamacpp.log` |
| `tools/llama.cpp/` | auto-installed llama.cpp builds |

All git-ignored. **Model weights are never committed** (`/models/`, `*.gguf`, `*.safetensors`, …).

---

## 🧱 Project structure

```
TrioForge/
├── py/                              # all Python
│   ├── app.py                       # Flask web app (chat, routes, API)
│   ├── llamacpp_service.py          # llama-server lifecycle + GPU resolution
│   ├── llama_installer.py           # ⚡ auto-install the right llama.cpp build
│   ├── setup_check.py               # GPU backend detection (CUDA/ROCm/Vulkan/CPU)
│   ├── hardware.py                  # cross-platform CPU/RAM/GPU detection
│   ├── llama_cpp.py                 # stdlib-only llama_cpp driver (terminal)
│   ├── memory.py · rag.py           # agent memory + document search
│   ├── comfyui_service.py           # image/video generation via ComfyUI
│   ├── video_to_text.py · voice_service.py · ffmpeg_installer.py
│   ├── personas.py · plugin_loader.py · backup_store.py · edits_store.py
│   ├── providers/                   # LLM provider definitions
│   ├── features/                    # notes, corkboard, viewer, model browser, OpenAI API
│   ├── tools/                       # launcher, updater, integrity, shortcuts, autostart
│   └── tui/                         # the terminal client (forge / trioforge)
├── tools/                           # dev checks (JS/HTML + undefined-names) + llama.cpp builds
├── tests/                           # the regression suite (tests/regress.py)
├── docker/                          # Dockerfile, compose, application.sh
├── .github/workflows/               # CI incl. real Windows + Apple Silicon smoke tests
├── templates/ · static/             # frontend (Jinja + JS/CSS)
├── forge · forge.cmd · TrioForge-Web.bat · run.sh   # launchers (Linux/macOS · Windows)
├── install.sh · install.ps1 · setup.sh · deps.sh  # one-time setup
├── models/ · video_model/ · universal_models_to_text/   # your GGUFs (git-ignored)
└── requirements.txt · requirements-ml.txt · pyproject.toml · README.md · LICENSE
```

---

## 📄 License

Released under the [MIT License](LICENSE).
