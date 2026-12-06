# BabelBridge (LiveCaption) — Deployment Guide (beginner-friendly)

New here? Start at the top and answer three questions. In about 10 minutes you will be captioning.
If anything goes wrong, run `python doctor.py` — it checks your whole setup and tells you what to fix.

---

## Step 0 — Three questions that decide your setup

**Q1. What GPU does your PC have?**
How to check: press `Ctrl+Shift+Esc` (Task Manager) → **Performance** tab → **GPU**. Look at "Dedicated GPU memory".
No NVIDIA GPU at all? That's fine — just use a cloud engine (Q2).

**Q2. Do you want translation to stay on your PC, or is the cloud OK?**
On-device = private and free, needs an NVIDIA GPU. Cloud = no GPU needed, costs a little, text leaves your PC.

**Q3. Your answers → your configuration:**

| Your situation | Translation engine | Model / service |
|---|---|---|
| NVIDIA GPU, 4 GB VRAM (e.g. RTX 3050 laptop) | Local Ollama | `hy-mt3:1.8b` — the default, measured ~0.19 s per sentence |
| NVIDIA GPU, 6–8 GB VRAM | Local Ollama | `hy-mt3:1.8b`, or try `qwen3.5:2b` |
| NVIDIA GPU, 12 GB+ VRAM | Local Ollama | Any of the above, or `gemma3:4b` for broader language coverage |
| No NVIDIA GPU / weak CPU laptop | Cloud | DeepSeek (cheap, good) or Groq (fastest) |
| Mac / Linux | — | Not supported yet (Windows only) |

Speech recognition always uses **AssemblyAI** (cloud, needs a free API key) — there is no fully-offline ASR in this version. A DeepSeek-ASR backup mode is built in.

**What will it cost?** Starting is free: AssemblyAI gives free credit to new accounts, the local engine is free forever. Typical cloud costs if you go that route: AssemblyAI streaming English ≈ **$0.15 per hour** of audio; DeepSeek translation for a 1-hour meeting is a few cents.

---

## Words in plain English

| Term | What it actually means |
|---|---|
| **Ollama** | A free program that runs AI models on your own PC. LiveCaption talks to it in the background. Install it, and it just sits in your system tray |
| **Model** | The AI brain file Ollama runs. Bigger ≠ better here — translation wants a small, purpose-built model |
| **VAD** | "Voice Activity Detection" — a tiny model that notices when you *finished* a sentence, so captions don't lag. Optional but recommended |
| **API key** | A password-for-programs. You register on a website, copy a long string, paste it into LiveCaption once |
| **venv** | An isolated folder for this app's Python libraries, so they can't clash with anything else. `setup.bat` makes it for you |

---

## Step 1 — Install the two prerequisites

1. **Python 3.11 or newer** — <https://www.python.org/downloads/>
   ⚠️ During install, tick **"Add python.exe to PATH"**. This is the #1 beginner mistake — without it nothing works.
   (Avoid the Microsoft Store Python; it causes strange errors.)
2. **Ollama** (only if you picked the local engine) — <https://ollama.com/download>
   After installing, you should see a small llama icon in your system tray. Leave it running.

## Step 2 — Get the code (no git needed)

- **Easy way:** on the GitHub page, click the green **Code** button → **Download ZIP**, unzip anywhere (e.g. `D:\LiveCaption`).
- Or with git: `git clone <this-repo-url>`

## Step 3 — One-click setup

Double-click **`setup.bat`**. It will:

1. Check your Python version
2. Create the venv and install libraries (1–3 minutes)
3. Download the VAD model (0.6 MB) into `models\`
4. Detect your GPU and pull the right translation model (local engine only, ~1.2 GB download)

✅ **Checkpoint:** the window ends with "Setup done". If it stops with an error, copy the error into `python doctor.py` output and check Troubleshooting below.

## Step 4 — Get your AssemblyAI key (2 minutes, free)

1. Sign up at <https://www.assemblyai.com>
2. On the dashboard, copy your **API key**
3. You will paste it into LiveCaption in the next step — nowhere else

## Step 5 — First run

```bat
.venv\Scripts\activate
python LiveCaption.py
```

1. The app opens. Go to **Settings** and paste your AssemblyAI key. (Stored encrypted on your PC via Windows DPAPI — never in the code, never uploaded by us.)
2. Pick your translation engine (from Step 0) and your microphone. To caption *the other side* of a call, pick the system-audio (loopback) source instead.
3. Click Start and speak English.

✅ **First-run checklist — you should see:**
- [ ] Your English words appearing within ~1 second
- [ ] Chinese translation right under each sentence
- [ ] No red error banner. If the VAD model is missing you'll only lose snappy sentence cuts, everything else still works

## Step 6 — Optional settings (all ON by default)

| Toggle | Turn it off if… |
|---|---|
| VAD endpointing | Captions cut sentences in odd places on your mic |
| Denoise | Your voice sounds distorted (it only helps with steady background noise like fans) |
| Prefix commit | You prefer full re-translation of every sentence (slower, sometimes smoother) |

## Troubleshooting

Run `python doctor.py` first — it pinpoints most problems. Common ones:

| Symptom | Cause & fix |
|---|---|
| `'python' is not recognized` | Python wasn't added to PATH. Reinstall Python and tick the PATH box |
| PowerShell says scripts are disabled | Use `setup.bat` / Command Prompt instead of PowerShell, or run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once |
| Translation extremely slow | The model is running on CPU. Check Task Manager → GPU is being used; close other GPU apps; on 4 GB cards stick to `hy-mt3:1.8b` |
| "Ollama not reachable" | Ollama isn't running — launch it from the Start menu, check the tray icon |
| "VAD not enabled: silero_vad.onnx not found" | Step 3's download failed. Manually download from the link in the repo README and put it in `models\` |
| No transcription at all | Wrong/empty AssemblyAI key, or no internet. AssemblyAI is *not* routed through proxies by design |
| Captions show only my voice | You selected the microphone. For the other party, select the system-audio/loopback source |
| Antivirus complains about the packaged exe | Known false-positive pattern for PyInstaller apps. Running from source (this guide) avoids it |

---

*中文速览：先看任务管理器确认显卡显存 → 4GB 选本地 `hy-mt3:1.8b`，没独显就用 DeepSeek 云端 → 装 Python（勾 PATH）和 Ollama → 下载 ZIP 解压 → 双击 `setup.bat` → 注册 AssemblyAI 把密钥粘进软件设置 → 运行。出问题先跑 `python doctor.py`。*
