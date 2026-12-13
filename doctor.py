"""LiveCaption environment doctor — stdlib only.

Run:  python doctor.py
Checks Python, dependencies, GPU, Ollama, models and API-key files,
then prints a plain-language fix for every problem it finds.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "Data"
ok = warn = fail = 0


def report(level, msg, fix=None):
    global ok, warn, fail
    icon = {"OK": "[ OK ]", "WARN": "[WARN]", "FAIL": "[FAIL]"}[level]
    if level == "OK":
        ok += 1
    elif level == "WARN":
        warn += 1
    else:
        fail += 1
    print(f"{icon} {msg}")
    if fix:
        print(f"       -> Fix: {fix}")


print("=" * 56)
print(" LiveCaption doctor")
print("=" * 56)

# Python
v = sys.version_info
if v >= (3, 11):
    report("OK", f"Python {v.major}.{v.minor}.{v.micro}")
else:
    report("FAIL", f"Python {v.major}.{v.minor} is too old",
           "Install Python 3.11+ from python.org and tick 'Add python.exe to PATH'")

# Dependencies
for pkg, label in [("numpy", "numpy"), ("httpx", "httpx"), ("requests", "requests"),
                   ("sounddevice", "sounddevice"), ("assemblyai", "AssemblyAI SDK")]:
    if importlib.util.find_spec(pkg):
        report("OK", f"Dependency installed: {label}")
    else:
        report("FAIL", f"Dependency missing: {label}",
               "Run setup.bat, or: pip install -r requirements.txt (inside the venv)")
if importlib.util.find_spec("sherpa_onnx"):
    report("OK", "Dependency installed: sherpa-onnx (local ASR + VAD engine)")
else:
    report("WARN", "sherpa-onnx missing — local ASR and VAD endpointing will be disabled",
           "pip install sherpa-onnx (inside the venv)")
if importlib.util.find_spec("onnxruntime"):
    report("OK", "Dependency installed: onnxruntime (Smart Turn endpointing)")
else:
    report("WARN", "onnxruntime missing — Smart Turn semantic endpointing will be disabled",
           "pip install onnxruntime (inside the venv)")

# GPU
smi = shutil.which("nvidia-smi")
vram_gb = 0.0
if smi:
    try:
        out = subprocess.run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        name, mem = out.split(",")
        vram_gb = int(mem.strip().split()[0]) / 1024
        report("OK", f"NVIDIA GPU: {name.strip()} with {vram_gb:.0f} GB VRAM")
        if vram_gb <= 4.5:
            print("       -> Recommended local model: hy-mt3:1.8b (the default)")
        elif vram_gb <= 8.5:
            print("       -> Recommended local model: hy-mt3:1.8b or qwen3.5:2b")
        else:
            print("       -> Recommended local model: any, incl. gemma3:4b")
    except Exception:
        report("WARN", "nvidia-smi found but GPU query failed")
else:
    report("WARN", "No NVIDIA GPU detected — local translation will be slow",
           "Use a cloud engine (DeepSeek / Groq) in Settings instead of Ollama")

# Ollama
try:
    with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2) as r:
        models = [m["name"] for m in json.loads(r.read()).get("models", [])]
    report("OK", "Ollama is running")
    if any(m.startswith("hy-mt") for m in models):
        report("OK", "Translation model present: " + ", ".join(m for m in models if m.startswith("hy-mt")))
    else:
        report("WARN", "No hy-mt translation model pulled yet",
               "Run: ollama pull hy-mt3:1.8b")
except Exception:
    report("WARN", "Ollama is not reachable (only matters for the local engine)",
           "Install Ollama from ollama.com and launch it, or use a cloud engine")

# VAD model
vad_paths = [ROOT / "models" / "silero_vad.onnx", DATA / "models" / "silero_vad.onnx"]
if any(p.exists() for p in vad_paths):
    report("OK", "Silero VAD model found")
else:
    report("WARN", "silero_vad.onnx not found — VAD endpointing will be disabled",
           "Run setup.bat, or download it into models\\ — link in SETUP.md step 3")

# Local ASR models (5.1 default engine; model files are not in the repo)
for name in ("xasr_stream", "xasr_offline"):
    if any((p / name).exists() for p in (ROOT / "models", DATA / "models")):
        report("OK", f"Local ASR model found: {name}")
    else:
        report("WARN", f"{name} not found — local ASR unavailable, cloud ASR still works",
               "Put the model folder in models\\ or Data\\models\\ (see SETUP.md)")
if any((p / "smart-turn-v3.2-cpu.onnx").exists() for p in (ROOT / "models", DATA / "models")):
    report("OK", "Smart Turn model found")
else:
    report("WARN", "smart-turn-v3.2-cpu.onnx not found — semantic endpointing off, VAD cuts still work",
           "Optional: put the model file in models\\ (see SETUP.md)")

# API keys (existence only — contents are never read or printed)
if (DATA / "assemblyai.key").exists():
    report("OK", "AssemblyAI key file found (Data\\assemblyai.key)")
else:
    report("WARN", "No AssemblyAI key file (only needed for the optional cloud ASR) — or paste it in Settings",
           "Free key at https://www.assemblyai.com")

print("=" * 56)
print(f" Result: {ok} OK, {warn} warning(s), {fail} failure(s)")
print(" If everything FAIL/WARN is explained above, you are ready to run:")
print("   python LiveCaption.py")
print("=" * 56)
sys.exit(1 if fail else 0)
