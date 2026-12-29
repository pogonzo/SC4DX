"""
SC 4DX — Star Citizen Haptic Controller
Copyright (C) PoG DoW — licence GNU GPL v3 ou ultérieure (voir LICENSE)
Logiciel libre SANS AUCUNE GARANTIE ; projet de fan non officiel, sans lien avec
Cloud Imperium Games, Roberts Space Industries ni Corsair.
Editeur : PoG DoW
Pilote des transducteurs haptiques via ampli USB/AUX
Source d'events : télémétrie gRPC locale (ou Game.log) + keybinds hooks

Architecture :
  - HapticEngine   : génère des signaux audio basse fréquence
  - LogWatcher     : tail Game.log en temps réel
  - TelemetryService : flux gRPC local du jeu (SC 4.10.2+/5.0), schéma lu dans l'exe
  - KeyHook        : écoute les touches/clics du jeu
  - AudioRouter    : envoie l'audio sur le device NS-10G
  - TrayApp        : icône systray + config UI (tkinter)
"""

import sys
import os
import time
import math
import queue
import threading
import json
import urllib.error
import urllib.request
import webbrowser
import logging
import struct
import ctypes
import wave
import tempfile
import re
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional, Callable

# ── Logging ────────────────────────────────────────────────────────────────────
def _priv(p) -> str:
    """Chemin pour le journal, sans le nom d'utilisateur Windows (le journal peut être partagé)."""
    t = str(p)
    for base in {str(Path.home()), os.environ.get("USERPROFILE", "")}:
        if base and base != "." and t.lower().startswith(base.lower()):
            t = "~" + t[len(base):]
    return t


LOG_PATH = Path(os.environ.get("APPDATA", ".")) / "SC4DX" / "sc_4dx.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

# ── Singleton mutex Windows (empêche double lancement + permet relance propre) ─
_MUTEX_HANDLE = None

def _acquire_singleton() -> bool:
    """
    Crée un mutex nommé Windows.
    Retourne True si cette instance est la seule, False si déjà lancé.
    Le mutex est automatiquement libéré à la mort du process.
    """
    global _MUTEX_HANDLE
    try:
        import ctypes
        _MUTEX_HANDLE = ctypes.windll.kernel32.CreateMutexW(None, True, "SC4DXManager_v1_Mutex")
        err = ctypes.windll.kernel32.GetLastError()
        if err == 183:  # ERROR_ALREADY_EXISTS
            ctypes.windll.kernel32.CloseHandle(_MUTEX_HANDLE)
            _MUTEX_HANDLE = None
            return False
        return True
    except Exception:
        return True  # pas Windows → on laisse passer

def _release_singleton():
    global _MUTEX_HANDLE
    try:
        if _MUTEX_HANDLE:
            import ctypes
            ctypes.windll.kernel32.ReleaseMutex(_MUTEX_HANDLE)
            ctypes.windll.kernel32.CloseHandle(_MUTEX_HANDLE)
            _MUTEX_HANDLE = None
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger("SC4DX")
# Logger iCUE en DEBUG pour diagnostiquer les effets LED
log_icue = logging.getLogger("SC4DX.iCUE")
log_icue.setLevel(logging.DEBUG)

# ── Config ─────────────────────────────────────────────────────────────────────
CONFIG_PATH = Path(os.environ.get("APPDATA", ".")) / "SC4DX" / "config.json"

DEFAULT_CONFIG = {
    "update_check": False,       # vérification automatique des mises à jour (contacte github.com) : désactivée par défaut
    "update_last_check": 0.0,    # horodatage de la dernière vérification automatique
    "audio_device": "",          # "" = auto-detect NS-10G / premier USB audio
    "master_volume": 0.8,        # 0.0 – 1.0
    "log_path": "",              # "" = auto-detect SC game.log
    # Source des events de jeu : "telemetry" (gRPC local) | "gamelog" | "both"
    # (repli automatique sur Game.log si grpcio/protobuf sont absents)
    "event_source": "telemetry",
    "telemetry": {
        "host": "127.0.0.1", "port": 2942,   # 50051 est aussi essayé
        "exe_path": "",                      # "" = auto (Bin64/StarCitizen.exe du canal récent)
        "desc_path": "",                     # schéma .desc fourni à la main (optionnel)
        "passphrase": "",                    # mot de passe de télémétrie ; "" = lecture automatique dans le profil du jeu
        "dump": False,                       # écrit telemetry_dump.jsonl (diagnostic ; contient santé, solde UEC… : désactivé par défaut)
    },
    "keybinds": {
        # Format: {"primary": "<binding>", "alt": "<binding_alt>"}
        # Clavier : "shift" "b" "n" "r"  |  Souris : "mouse_left" "mouse_right"
        # Joystick: "js0_btn4" "js0_ax2>0.7"  |  Manette: "xi0_btn5" "xi0_ax0>0.8"
        # Combo : "ctrl+shift", "alt+b"  — Long press : "r:long" (>0.4s)
        "afterburner":   {"primary": "shift",      "alt1": "", "alt2": ""},
        "fire":          {"primary": "mouse_left",  "alt1": "", "alt2": ""},
        "quantum_drive": {"primary": "b",           "alt1": "", "alt2": ""},
        "landing_gear":  {"primary": "n",           "alt1": "", "alt2": ""},
        "engine_start":  {"primary": "u",           "alt1": "", "alt2": ""},
    },
    "source_settings": {
        # Un bloc par périphérique d'entrée (voir l'onglet « Touches & Périph. »)
        # enabled : le périphérique est écouté · icue : lumières RGB · intensity : % de vibration
        "keyboard": {"enabled": True,  "icue": True, "intensity": 100},
        "mouse":    {"enabled": True,  "icue": True, "intensity": 100},
        "joystick": {"enabled": False, "icue": True, "intensity": 100},
        "gamepad":  {"enabled": False, "icue": True, "intensity": 100},
    },
    "events_enabled": {
        "engine_idle":    True,
        "afterburner":    True,
        "fire":           True,
        "quantum_drive":  True,
        "landing_gear":   True,
        "engine_start":   True,
        "kill":           True,
        "death":          True,
        "ship_destroyed": True,
        "explosion":      True,
        "engine_stop": True,
        "quantum_exit": True,
        "hit": True,
        "shield_down": True,
        "missile_lock": True,
        "missile_incoming": True,
        "g_force": True,
        "countermeasure": True,
        "touchdown": True,
    },
    "usb_detection": True,
    "audio_mode": "usb",          # type de sortie : usb | aux | all
    "icue": {
        "enabled": True,
        "events": {
            "engine_idle":    {"r":  30, "g":  80, "b": 200, "anim": "pulse",  "duration": 0.8},
            "engine_start":   {"r":  60, "g": 160, "b": 255, "anim": "fade",   "duration": 1.2},
            "afterburner":    {"r": 255, "g": 120, "b":   0, "anim": "pulse",  "duration": 1.2},
            "quantum_drive":  {"r": 100, "g":   0, "b": 255, "anim": "fade",   "duration": 2.0},
            "landing_gear":   {"r": 255, "g": 200, "b":   0, "anim": "flash",  "duration": 0.6},
            "fire":           {"r": 255, "g":  30, "b":   0, "anim": "flash",  "duration": 0.1},
            "kill":           {"r":   0, "g": 255, "b":  80, "anim": "flash",  "duration": 0.9},
            "death":          {"r": 200, "g":   0, "b":   0, "anim": "fade",   "duration": 1.8},
            "ship_destroyed": {"r": 255, "g":  40, "b":   0, "anim": "fade",   "duration": 2.5},
            "explosion":      {"r": 255, "g":  80, "b":   0, "anim": "flash",  "duration": 1.5},
            "engine_stop": {"r": 30, "g": 80, "b": 200, "anim": "fade", "duration": 1.0},
            "quantum_exit": {"r": 180, "g": 120, "b": 255, "anim": "fade", "duration": 1.5},
            "hit": {"r": 255, "g": 0, "b": 0, "anim": "flash", "duration": 0.25},
            "shield_down": {"r": 0, "g": 160, "b": 255, "anim": "flash", "duration": 0.5},
            "missile_lock": {"r": 255, "g": 200, "b": 0, "anim": "pulse", "duration": 0.8},
            "missile_incoming": {"r": 255, "g": 0, "b": 0, "anim": "pulse", "duration": 1.2},
            "g_force": {"r": 160, "g": 0, "b": 200, "anim": "fade", "duration": 1.0},
            "countermeasure": {"r": 255, "g": 255, "b": 255, "anim": "flash", "duration": 0.3},
            "touchdown": {"r": 255, "g": 160, "b": 0, "anim": "flash", "duration": 0.5},
        },
    },
}

# ── Mises à jour (GitHub Releases) ──────────────────────────────────────────────
APP_VERSION = "0.5c"
REPO_URL = "https://github.com/pogonzo/SC4DX"
RELEASES_URL = REPO_URL + "/releases"
RELEASES_API = "https://api.github.com/repos/pogonzo/SC4DX/releases/latest"
UPDATE_INTERVAL_S = 24 * 3600


def parse_version(tag) -> Optional[tuple]:
    """« v0.4k » / « V0.4k » / « 0.4k » → (0, 4, 11). Sans lettre : (0, 4, 0). Illisible : None."""
    m_ = re.match(r"^\s*[vV]?(\d+)\.(\d+)([a-zA-Z]?)\s*$", str(tag or ""))
    if not m_:
        return None
    letter = m_.group(3).lower()
    return (int(m_.group(1)), int(m_.group(2)), (ord(letter) - 96) if letter else 0)


def check_for_update(current: str = APP_VERSION, timeout: float = 6.0) -> dict:
    """Interroge la dernière release publique sur GitHub. Ne lève jamais d'exception.
    Retour : {"status": "update"|"uptodate"|"none"|"error", "latest": "<tag>", "detail": "..."}
    Seule requête réseau de l'application hors jeu : GET https://api.github.com/.../releases/latest
    (aucune donnée envoyée, hormis ce que HTTPS transmet : adresse IP, nom du programme + version)."""
    try:
        req = urllib.request.Request(RELEASES_API, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"SC4DX/{current}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name", ""))
        latest, cur = parse_version(tag), parse_version(current)
        if latest is None or cur is None:
            return {"status": "error", "latest": tag, "detail": "numéro de version illisible"}
        return {"status": "update" if latest > cur else "uptodate", "latest": tag, "detail": ""}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"status": "none", "latest": "", "detail": "aucune release publiée"}
        return {"status": "error", "latest": "", "detail": f"HTTP {e.code}"}
    except Exception as e:
        return {"status": "error", "latest": "", "detail": str(e)[:120]}


def open_releases_page():
    """Ouvre la page des releases (adresse fixe, jamais une adresse reçue du réseau)."""
    try:
        webbrowser.open(RELEASES_URL)
    except Exception as e:
        log.warning(f"Ouverture du navigateur impossible : {e}")


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            # deep merge avec defaults
            merged = json.loads(json.dumps(DEFAULT_CONFIG))
            for k, v in saved.items():
                if isinstance(v, dict) and k in merged:
                    merged[k].update(v)
                else:
                    merged[k] = v
            # iCUE : un event ajouté dans une nouvelle version garde sa couleur par défaut
            icue_events = json.loads(json.dumps(DEFAULT_CONFIG["icue"]["events"]))
            for ev_id, ev_val in ((saved.get("icue") or {}).get("events") or {}).items():
                icue_events[ev_id] = ({**icue_events.get(ev_id, {}), **ev_val}
                                      if isinstance(ev_val, dict) else ev_val)
            merged["icue"]["events"] = icue_events
            return migrate_source_settings(_migrate_keybinds(merged))
        except Exception as e:
            log.warning(f"Config load error: {e}, using defaults")
    return migrate_source_settings(_migrate_keybinds(json.loads(json.dumps(DEFAULT_CONFIG))))


def _migrate_keybinds(cfg: dict) -> dict:
    """Migre les anciens keybinds vers {primary, alt1, alt2}."""
    kb = cfg.get("keybinds", {})
    for action, val in list(kb.items()):
        if isinstance(val, str):
            kb[action] = {"primary": val, "alt1": "", "alt2": ""}
            log.info(f"Keybind migrated str: {action}")
        elif isinstance(val, dict):
            # Migration {primary, alt} → {primary, alt1, alt2}
            if "alt" in val and "alt1" not in val:
                val["alt1"] = val.pop("alt", "")
                val.setdefault("alt2", "")
                log.info(f"Keybind migrated alt→alt1: {action}")
            val.setdefault("alt1", "")
            val.setdefault("alt2", "")
    return cfg


def save_config(cfg: dict):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log.error(f"Config save error: {e}")


# ── Haptic profiles ────────────────────────────────────────────────────────────
# Chaque event = liste de layers {freq, duration, wave, gain, env{a,d,s,r}}
# freq : Hz  (BST-1 optimaux 20-80 Hz, jusqu'à 200 Hz)
# wave : "sine" | "sawtooth" | "square" | "triangle"
# env  : ADSR en secondes

HAPTIC_EVENTS = {
    # ── PROPULSION ──
    "engine_idle": {
        "label": "Moteur inactif",
        "loop": True,
        "loop_interval": 0.85,
        "layers": [
            {"freq": 22, "duration": 0.8, "wave": "sine",     "gain": 0.35, "env": {"a": 0.3,  "d": 0.1, "s": 0.9, "r": 0.3}},
            {"freq": 44, "duration": 0.8, "wave": "sawtooth", "gain": 0.12, "env": {"a": 0.3,  "d": 0.1, "s": 0.8, "r": 0.3}},
        ]
    },
    "engine_start": {
        "label": "Allumage moteur",
        "loop": False,
        "layers": [
            {"freq": 18, "duration": 1.2, "wave": "sine",     "gain": 0.5,  "env": {"a": 0.05, "d": 0.3, "s": 0.7, "r": 0.6}},
            {"freq": 36, "duration": 0.9, "wave": "sawtooth", "gain": 0.3,  "env": {"a": 0.05, "d": 0.2, "s": 0.6, "r": 0.5}},
            {"freq": 72, "duration": 0.5, "wave": "sine",     "gain": 0.2,  "env": {"a": 0.1,  "d": 0.1, "s": 0.4, "r": 0.3}},
        ]
    },
    "afterburner": {
        "label": "Post-combustion",
        "loop": True,
        "loop_interval": 1.25,
        "layers": [
            {"freq": 38, "duration": 1.2, "wave": "sawtooth", "gain": 0.65, "env": {"a": 0.04, "d": 0.2, "s": 0.8, "r": 0.4}},
            {"freq": 72, "duration": 1.2, "wave": "square",   "gain": 0.25, "env": {"a": 0.04, "d": 0.1, "s": 0.6, "r": 0.4}},
            {"freq": 19, "duration": 1.2, "wave": "sine",     "gain": 0.55, "env": {"a": 0.04, "d": 0.2, "s": 0.9, "r": 0.4}},
        ]
    },
    "quantum_drive": {
        "label": "Quantum Drive",
        "loop": False,
        "layers": [
            {"freq": 15, "duration": 2.0, "wave": "sine",     "gain": 0.7,  "env": {"a": 0.5,  "d": 0.3, "s": 0.9, "r": 0.8}},
            {"freq": 30, "duration": 1.5, "wave": "sawtooth", "gain": 0.35, "env": {"a": 0.4,  "d": 0.2, "s": 0.7, "r": 0.6}},
        ]
    },
    "landing_gear": {
        "label": "Train d'atterrissage",
        "loop": False,
        "layers": [
            {"freq": 38, "duration": 0.6, "wave": "sawtooth", "gain": 0.55, "env": {"a": 0.08, "d": 0.2, "s": 0.5, "r": 0.3}},
            {"freq": 42, "duration": 0.4, "wave": "square",   "gain": 0.35, "env": {"a": 0.05, "d": 0.1, "s": 0.4, "r": 0.25}},
            {"freq": 22, "duration": 0.7, "wave": "sine",     "gain": 0.4,  "env": {"a": 0.1,  "d": 0.15,"s": 0.5, "r": 0.35}},
        ]
    },
    # ── COMBAT ──
    "fire": {
        "label": "Tir armes",
        "loop": False,
        "layers": [
            {"freq": 75, "duration": 0.11, "wave": "square",   "gain": 0.75, "env": {"a": 0.003,"d": 0.04,"s": 0.3, "r": 0.07}},
            {"freq": 110,"duration": 0.08, "wave": "sawtooth", "gain": 0.45, "env": {"a": 0.002,"d": 0.025,"s": 0.2,"r": 0.05}},
        ]
    },
    "kill": {
        "label": "Kill ennemi",
        "loop": False,
        "layers": [
            {"freq": 28, "duration": 0.9, "wave": "sawtooth", "gain": 0.85, "env": {"a": 0.01, "d": 0.2, "s": 0.7, "r": 0.5}},
            {"freq": 55, "duration": 0.6, "wave": "square",   "gain": 0.5,  "env": {"a": 0.01, "d": 0.1, "s": 0.5, "r": 0.4}},
            {"freq": 14, "duration": 1.1, "wave": "sine",     "gain": 0.7,  "env": {"a": 0.01, "d": 0.3, "s": 0.8, "r": 0.6}},
        ]
    },
    "death": {
        "label": "Mort joueur",
        "loop": False,
        "layers": [
            {"freq": 20, "duration": 1.8, "wave": "sawtooth", "gain": 1.0,  "env": {"a": 0.01, "d": 0.4, "s": 0.8, "r": 0.8}},
            {"freq": 40, "duration": 1.2, "wave": "square",   "gain": 0.55, "env": {"a": 0.01, "d": 0.2, "s": 0.5, "r": 0.7}},
            {"freq": 60, "duration": 0.7, "wave": "sine",     "gain": 0.35, "env": {"a": 0.01, "d": 0.1, "s": 0.3, "r": 0.4}},
        ]
    },
    "ship_destroyed": {
        "label": "Vaisseau détruit",
        "loop": False,
        "layers": [
            {"freq": 16, "duration": 2.5, "wave": "sawtooth", "gain": 1.0,  "env": {"a": 0.01, "d": 0.5, "s": 0.9, "r": 1.0}},
            {"freq": 32, "duration": 1.8, "wave": "square",   "gain": 0.65, "env": {"a": 0.01, "d": 0.3, "s": 0.6, "r": 0.8}},
            {"freq": 64, "duration": 1.0, "wave": "sawtooth", "gain": 0.4,  "env": {"a": 0.01, "d": 0.2, "s": 0.4, "r": 0.5}},
        ]
    },
    "quantum_exit": {
        "label": "Sortie de Quantum",
        "loop": False,
        "layers": [
            {"freq": 22, "duration": 0.9, "wave": "sine",     "gain": 0.7,  "env": {"a": 0.01, "d": 0.25,"s": 0.5, "r": 0.5}},
            {"freq": 38, "duration": 0.4, "wave": "sawtooth", "gain": 0.45, "env": {"a": 0.005,"d": 0.1, "s": 0.4, "r": 0.2}},
        ]
    },
    "engine_stop": {
        "label": "Arrêt moteur",
        "loop": False,
        "layers": [
            {"freq": 30, "duration": 0.7, "wave": "sawtooth", "gain": 0.55, "env": {"a": 0.01, "d": 0.2, "s": 0.4, "r": 0.4}},
            {"freq": 18, "duration": 0.9, "wave": "sine",     "gain": 0.5,  "env": {"a": 0.02, "d": 0.3, "s": 0.4, "r": 0.5}},
        ]
    },
    "explosion": {
        "label": "Explosion",
        "loop": False,
        "layers": [
            {"freq": 18, "duration": 1.5, "wave": "sawtooth", "gain": 0.95, "env": {"a": 0.008,"d": 0.3, "s": 0.8, "r": 0.7}},
            {"freq": 42, "duration": 1.0, "wave": "square",   "gain": 0.55, "env": {"a": 0.008,"d": 0.2, "s": 0.5, "r": 0.6}},
            {"freq": 70, "duration": 0.5, "wave": "sine",     "gain": 0.35, "env": {"a": 0.008,"d": 0.1, "s": 0.3, "r": 0.3}},
        ]
    },
    # ── VÉHICULE (télémétrie, uniquement assis) ──
    "hit": {
        "label": "Touché (dégâts)",
        "loop": False,
        "layers": [
            {"freq": 45, "duration": 0.14, "wave": "square",   "gain": 0.8,  "env": {"a": 0.003,"d": 0.05,"s": 0.3, "r": 0.07}},
            {"freq": 26, "duration": 0.22, "wave": "sawtooth", "gain": 0.6,  "env": {"a": 0.004,"d": 0.08,"s": 0.4, "r": 0.1}},
        ]
    },
    "shield_down": {
        "label": "Bouclier critique",
        "loop": False,
        "layers": [
            {"freq": 62, "duration": 0.4, "wave": "sawtooth", "gain": 0.6,  "env": {"a": 0.005,"d": 0.1, "s": 0.5, "r": 0.25}},
            {"freq": 92, "duration": 0.25,"wave": "sine",     "gain": 0.45, "env": {"a": 0.005,"d": 0.06,"s": 0.4, "r": 0.15}},
        ]
    },
    "missile_lock": {
        "label": "Verrouillage missile",
        "loop": False,
        "layers": [
            {"freq": 48, "duration": 0.25, "wave": "square",   "gain": 0.5,  "env": {"a": 0.005,"d": 0.05,"s": 0.6, "r": 0.1}},
        ]
    },
    "missile_incoming": {
        "label": "Missile en approche",
        "loop": False,
        "layers": [
            {"freq": 30, "duration": 0.8, "wave": "sawtooth", "gain": 0.9,  "env": {"a": 0.01, "d": 0.15,"s": 0.8, "r": 0.3}},
            {"freq": 62, "duration": 0.5, "wave": "square",   "gain": 0.6,  "env": {"a": 0.01, "d": 0.1, "s": 0.7, "r": 0.25}},
        ]
    },
    "g_force": {
        "label": "Forte accélération (G)",
        "loop": False,
        "layers": [
            {"freq": 18, "duration": 1.0, "wave": "sine",     "gain": 0.7,  "env": {"a": 0.15, "d": 0.2, "s": 0.8, "r": 0.4}},
            {"freq": 27, "duration": 0.8, "wave": "sawtooth", "gain": 0.35, "env": {"a": 0.15, "d": 0.2, "s": 0.7, "r": 0.3}},
        ]
    },
    "countermeasure": {
        "label": "Leurre / contre-mesure",
        "loop": False,
        "layers": [
            {"freq": 85, "duration": 0.12, "wave": "square",   "gain": 0.6,  "env": {"a": 0.002,"d": 0.03,"s": 0.3, "r": 0.06}},
            {"freq": 55, "duration": 0.18, "wave": "sawtooth", "gain": 0.45, "env": {"a": 0.003,"d": 0.05,"s": 0.4, "r": 0.09}},
        ]
    },
    "touchdown": {
        "label": "Posé au sol",
        "loop": False,
        "layers": [
            {"freq": 24, "duration": 0.5, "wave": "sawtooth", "gain": 0.9,  "env": {"a": 0.005,"d": 0.12,"s": 0.5, "r": 0.3}},
            {"freq": 40, "duration": 0.25,"wave": "square",   "gain": 0.5,  "env": {"a": 0.004,"d": 0.06,"s": 0.4, "r": 0.14}},
        ]
    },
}


# ── Audio synthesis ────────────────────────────────────────────────────────────
SAMPLE_RATE = 44100


def _wave_func(wave_type: str, t: "np.ndarray", freq: float) -> "np.ndarray":
    import numpy as np
    phase = 2 * math.pi * freq * t
    if wave_type == "sine":
        return np.sin(phase)
    elif wave_type == "sawtooth":
        return 2 * (t * freq - np.floor(t * freq + 0.5))
    elif wave_type == "square":
        return np.sign(np.sin(phase))
    elif wave_type == "triangle":
        return 2 * np.abs(2 * (t * freq - np.floor(t * freq + 0.5))) - 1
    return np.sin(phase)


def synthesize_layer(layer: dict, master_vol: float = 1.0) -> "np.ndarray":
    """Synthétise un layer haptique en tableau numpy float32."""
    import numpy as np
    freq     = layer["freq"]
    duration = layer["duration"]
    wave     = layer.get("wave", "sine")
    gain     = layer.get("gain", 0.5) * master_vol
    env      = layer.get("env", {"a": 0.01, "d": 0.1, "s": 0.7, "r": 0.2})

    n_samples = int(SAMPLE_RATE * duration)
    t = np.linspace(0, duration, n_samples, endpoint=False, dtype=np.float32)
    signal = _wave_func(wave, t, freq).astype(np.float32)

    # ADSR envelope
    a_s = int(env["a"] * SAMPLE_RATE)
    d_s = int(env["d"] * SAMPLE_RATE)
    r_s = int(env["r"] * SAMPLE_RATE)
    s_level = float(env["s"])

    envelope = np.ones(n_samples, dtype=np.float32)
    # Attack
    if a_s > 0:
        envelope[:a_s] = np.linspace(0, 1, min(a_s, n_samples), dtype=np.float32)
    # Decay
    d_end = min(a_s + d_s, n_samples)
    if d_s > 0 and a_s < n_samples:
        envelope[a_s:d_end] = np.linspace(1, s_level, d_end - a_s, dtype=np.float32)
    # Sustain
    r_start = max(n_samples - r_s, d_end)
    envelope[d_end:r_start] = s_level
    # Release
    if r_s > 0 and r_start < n_samples:
        envelope[r_start:] = np.linspace(s_level, 0, n_samples - r_start, dtype=np.float32)

    return signal * envelope * gain


def _lowpass(signal: "np.ndarray", cutoff_hz: float, order: int = 2) -> "np.ndarray":
    """
    Filtre passe-bas vectorise (FFT) avec pente de type Butterworth.
    Coupe les harmoniques aigues des ondes carre/scie qui sortent en
    "son audible" sur le transducteur au lieu d'une vraie vibration basse,
    en gardant la composante fondamentale basse frequence (ressentie).
    """
    import numpy as np
    n = len(signal)
    if n < 4:
        return signal
    spectrum = np.fft.rfft(signal.astype(np.float64))
    freqs = np.fft.rfftfreq(n, d=1.0 / SAMPLE_RATE)
    # Reponse Butterworth : 1 / sqrt(1 + (f/fc)^(2*order))
    with np.errstate(divide="ignore", over="ignore"):
        resp = 1.0 / np.sqrt(1.0 + (freqs / cutoff_hz) ** (2 * order))
    spectrum *= resp
    out = np.fft.irfft(spectrum, n=n)
    return out.astype(np.float32)


def synthesize_event(event_def: dict, master_vol: float = 1.0) -> "np.ndarray":
    """Mixe tous les layers d'un event et applique un passe-bas
    pour privilegier la vibration ressentie plutot que le son audible
    (similaire au rendu SimHub sur transducteurs basse frequence)."""
    import numpy as np
    layers = event_def.get("layers", [])
    if not layers:
        return np.zeros(1, dtype=np.float32)

    max_len = max(int(l["duration"] * SAMPLE_RATE) for l in layers)
    mixed = np.zeros(max_len, dtype=np.float32)
    for layer in layers:
        synth = synthesize_layer(layer, master_vol)
        mixed[:len(synth)] += synth

    # Passe-bas : coupe les harmoniques audibles (carre/scie) au-dessus
    # de ~120 Hz, garde la composante basse qui produit la vibration
    mixed = _lowpass(mixed, cutoff_hz=120.0, order=2)

    # Normalise pour éviter clipping
    peak = np.max(np.abs(mixed))
    if peak > 1.0:
        mixed /= peak
    return mixed


# Mots-clés de détection automatique — amplis USB haptiques
USB_KEYWORDS = [
    "usb", "nobsound", "ns-10g", "ns-10", "ns-20", "ns10g", "ns20g", "douk",
    "fosi", "smsl", "topping", "fiio", "lepy", "lepai", "kinter",
    "sure", "jab", "wondom", "arylic", "dayton", "aiyima", "sabaj", "khadas",
    "usb2.0", "usb audio", "usb-audio",
]

# Mots-clés pour sorties auxiliaires (jack, AUX, analogique)
AUX_KEYWORDS = [
    "line out", "aux", "jack", "analog", "analogue",
    "realtek", "hd audio", "high definition audio",
    "speakers", "haut-parleurs", "headphone", "casque",
    "output", "sortie",
]

# ── Audio Device Manager ───────────────────────────────────────────────────────
class AudioDeviceManager:
    """
    Gère la sortie audio vers le NS-10G.

    Règles de sécurité :
      - Si NS-10G non détecté au démarrage → mode silencieux (aucun fallback)
      - Si device sélectionné manuellement → utilise ce device uniquement
      - set_device() et set_volume() appliquent les changements à chaud
    """

    def __init__(self):
        self._device_idx: Optional[int] = None
        self._device_locked: bool = False   # True = choix manuel, pas d'auto-détect
        self._master_vol: float = 0.8
        self._silent: bool = False          # True = NS-10G absent, sortie coupée
        self._play_queue: queue.Queue = queue.Queue(maxsize=16)
        self._worker_thread: Optional[threading.Thread] = None
        self._hotplug_thread: Optional[threading.Thread] = None
        self._running = False
        self._hotplug_interval = 3.0   # secondes entre chaque scan USB
        self._audio_mode: str = "usb"  # type de sortie recherché : usb | aux | all
        # Flux de sortie persistant (réutilisé entre les events) — DOIT exister
        # avant le premier son, sinon la 1re lecture échoue (AttributeError)
        self._stream = None
        self._stream_device = None

    # ── Introspection ──────────────────────────────────────────────────────────

    @staticmethod
    def default_output_index() -> Optional[int]:
        """Index PortAudio de la sortie par défaut de Windows (None si indéterminable)."""
        try:
            import sounddevice as sd
            try:
                idx = sd.default.device[1]
            except Exception:
                idx = -1
            if isinstance(idx, int) and idx >= 0:
                return idx
            return int(sd.query_devices(kind="output")["index"])
        except Exception:
            return None

    @staticmethod
    def name_matches_mode(name: str, mode: str) -> bool:
        """Le nom correspond-il au type de sortie ? (« all » accepte tout)"""
        n = (name or "").lower()
        if mode == "all":
            return True
        if mode == "aux":     # jack / analogique : un nom d'ampli USB (« Haut-parleurs (USB2.0 Device) ») n'en fait pas partie
            return any(k in n for k in AUX_KEYWORDS) and not any(k in n for k in USB_KEYWORDS)
        return any(k in n for k in USB_KEYWORDS)

    def set_audio_mode(self, mode: str):
        self._audio_mode = mode if mode in ("usb", "aux", "all") else "usb"

    def list_devices(self, usb_only: bool = False, refresh: bool = False,
                     mode: Optional[str] = None) -> list[dict]:
        """
        Retourne les devices de sortie disponibles.
        usb_only=True  : filtre pour n'afficher que USB/NS-10G dans la config.
        usb_only=False : retourne tous les devices (pour test bouton).
        refresh=True   : force sounddevice à re-interroger Windows (hot-plug).
        mode           : "usb" | "aux" | "all" → ne garde que les devices de ce type.
        """
        try:
            import sounddevice as sd
            if refresh:
                # Forcer PortAudio à re-scanner les devices — indispensable
                # pour détecter un device branché après le démarrage du programme
                try:
                    sd._terminate()
                    sd._initialize()
                except Exception:
                    pass
            devices = []
            USB_KEYWORDS = ["usb", "nobsound", "ns-10g", "ns10g", "douk"]
            for i, d in enumerate(sd.query_devices()):
                if d["max_output_channels"] > 0:
                    entry = {
                        "index": i,
                        "name": d["name"],
                        "channels": d["max_output_channels"],
                        "samplerate": int(d["default_samplerate"]),
                        "is_usb": any(k in d["name"].lower() for k in USB_KEYWORDS),
                    }
                    if usb_only and not entry["is_usb"]:
                        continue
                    if mode and not self.name_matches_mode(d["name"], mode):
                        continue
                    devices.append(entry)
            return devices
        except Exception as e:
            log.error(f"list_devices: {e}")
            return []

    def find_nobsound(self, refresh: bool = True) -> Optional[int]:
        """
        Cherche NS-10G/USB Audio parmi les devices de sortie.
        refresh=True (défaut) : force un re-scan PortAudio avant de chercher.
        Retourne None si absent — PAS de fallback sur le device par défaut.
        """
        devices = self.list_devices(refresh=refresh)
        log.info(f"Devices audio disponibles ({len(devices)}) :")
        for d in devices:
            log.info(f"  [{d['index']}] {d['name']} (ch={d['channels']})")

        # Priorité 1 : nom contient nobsound / douk (identifiant fabricant)
        for d in devices:
            n = d["name"].lower()
            if any(k in n for k in ["nobsound", "ns-10g", "ns10g", "douk"]):
                log.info(f"NS-10G détecté par nom fabricant : {d['name']} [{d['index']}]")
                return d["index"]

        # Priorité 2 : contient "usb" n'importe où dans le nom
        # Couvre : "USB Audio Device", "Haut-parleurs (USB Audio Device)",
        #          "Speakers (USB2.0 Audio)", "USB Sound Card", etc.
        _mode = self._audio_mode
        for d in devices:
            n = d["name"].lower()
            match = self.name_matches_mode(d["name"], "aux" if _mode == "aux" else "usb")   # « all » : détection auto = USB
            if match:
                log.info(f"{_mode.upper()} audio détecté : {d['name']} [{d['index']}]")
                return d["index"]

        log.warning(f"Aucun device {_mode.upper()} trouvé → mode silencieux")
        return None
        log.warning("Vérifie que le NS-10G est branché en USB et allumé.")
        log.warning(f"Log : %APPDATA%\\SC4DX\\sc_4dx.log")
        return None

    # ── Contrôle à chaud ───────────────────────────────────────────────────────

    def set_device(self, device_index: Optional[int], lock: bool = True):
        """Change le device de sortie à chaud sans redémarrage.
        lock=True  : choix manuel (plus d'auto-détection) ; lock=False : résultat de détection auto."""
        # Fermer le stream existant pour forcer sa réouverture sur le nouveau device
        if self._stream is not None:
            try:
                self._stream.stop(); self._stream.close()
            except Exception:
                pass
            self._stream = None
            self._stream_device = None
        self._device_idx    = device_index
        self._device_locked = (device_index is not None) and lock
        # Silencieux seulement si aucun device n'a pu être résolu
        self._silent        = (device_index is None)
        name = next((d["name"] for d in self.list_devices() if d["index"] == device_index), "Non trouvé")
        log.info(f"Device set : [{device_index}] {name}  silent={self._silent}")

    def set_volume(self, vol: float):
        """Change le volume master à chaud (0.0–1.0)."""
        self._master_vol = max(0.0, min(1.0, vol))
        log.info(f"Volume à chaud : {int(self._master_vol * 100)}%")

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def start(self, device_name: str = "", master_vol: float = 0.8, usb_detection: bool = True,
              audio_mode: str = "usb"):
        self.set_audio_mode(audio_mode)
        self._master_vol   = master_vol
        self._usb_detection = usb_detection

        # Résolution device au démarrage
        if not self._device_locked:
            if device_name:
                # Device forcé manuellement
                all_devs = self.list_devices()
                idx = _parse_device_index(device_name, all_devs)
                if idx is not None:
                    self._device_idx = idx
                    self._silent = False
                    log.info(f"Device forcé : [{idx}] {device_name}")
                else:
                    self._silent = True
                    log.warning(f"Device forcé non trouvé : '{device_name}'")
            elif usb_detection:
                idx = self.find_nobsound()
                if idx is None:
                    self._silent = True
                    log.warning("Démarrage en mode silencieux — NS-10G non détecté")
                else:
                    self._device_idx = idx
                    self._silent = False
            else:
                # Détection USB désactivée → utiliser le device par défaut système
                self._silent = True
                log.info("Détection USB désactivée — sélectionne un device manuellement")

        self._running = True
        self._worker_thread = threading.Thread(target=self._worker, daemon=True, name="AudioWorker")
        self._worker_thread.start()
        # Thread de surveillance hot-plug USB
        self._hotplug_thread = threading.Thread(target=self._hotplug_watch, daemon=True, name="HotPlug")
        self._hotplug_thread.start()
        log.info(f"AudioDeviceManager started (device={self._device_idx}, silent={self._silent})")

    def _hotplug_watch(self):
        """
        Surveille l'apparition/disparition du NS-10G toutes les N secondes.
        - Si _silent=True et _device_locked=False → re-scanne, bascule dès détection
        - Si device actif → vérifie qu'il est toujours présent, sinon repasse silencieux
        """
        while self._running:
            time.sleep(self._hotplug_interval)
            if not self._running:
                break

            try:
                if self._usb_detection and not self._device_locked:
                    current_devices = {d["index"]: d["name"] for d in self.list_devices()}

                    if self._silent:
                        # Chercher le NS-10G — refresh PortAudio avant chaque scan
                        idx = self.find_nobsound(refresh=True)
                        if idx is not None:
                            self._device_idx = idx
                            self._silent = False
                            log.info(f"Hot-plug: NS-10G détecté → [{idx}] {current_devices.get(idx, '?')}")
                    else:
                        # Vérifier que le device actif est toujours là
                        if self._device_idx not in current_devices:
                            log.warning(f"Hot-plug: device [{self._device_idx}] disparu → mode silencieux")
                            self._device_idx = None
                            self._silent = True
                            # Tenter immédiatement une re-détection
                            idx = self.find_nobsound()
                            if idx is not None:
                                self._device_idx = idx
                                self._silent = False
                                log.info(f"Hot-plug: NS-10G re-détecté → [{idx}]")
            except Exception as e:
                log.debug(f"Hotplug watch error: {e}")

    def stop(self):
        self._running = False
        self._play_queue.put(None)  # sentinel
        if self._worker_thread:
            self._worker_thread.join(timeout=2)
        if self._stream is not None:
            try:
                self._stream.stop(); self._stream.close()
            except Exception:
                pass
            self._stream = None

    def play_event(self, event_id: str, ev_def: Optional[dict] = None,
                   force: bool = False, vol_mult: float = 1.0):
        """Enfile un event haptique (non-bloquant, drop si queue pleine).
        force=True : bypasse _silent (mode test).
        """
        if self._silent and not force:
            return
        try:
            mtype = "force" if force else "haptic"
            self._play_queue.put_nowait((mtype, event_id, None, ev_def, vol_mult))
        except queue.Full:
            pass

    def play_test_tone(self, device_index: int):
        """Joue un bip de test sur n'importe quel device Windows (contourne silent mode)."""
        try:
            self._play_queue.put_nowait(("test", "explosion", device_index, None))
        except queue.Full:
            pass

    # ── Worker ─────────────────────────────────────────────────────────────────

    def _worker(self):
        import sounddevice as sd
        import numpy as np

        while self._running:
            try:
                msg = self._play_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if msg is None:
                break

            msg_type, event_id, override_device, ev_def_override = msg[:4]
            vol_mult = msg[4] if len(msg) > 4 else 1.0

            # Utiliser l'override de définition si fourni, sinon défaut HAPTIC_EVENTS
            ev_def = ev_def_override or HAPTIC_EVENTS.get(event_id)
            if not ev_def:
                log.warning(f"Unknown event: {event_id}")
                continue

            if msg_type in ("test", "force"):
                # Test/force bypasse _silent — fonctionne hors jeu
                target_device = override_device if override_device is not None else self._device_idx
                if target_device is None:
                    continue
            else:
                if self._silent or self._device_idx is None:
                    continue
                target_device = self._device_idx

            try:
                audio = synthesize_event(ev_def, self._master_vol * vol_mult)
                stereo = np.column_stack([audio, audio]).astype(np.float32)

                # Flux persistant : ouvrir/fermer un stream a chaque event
                # change le device par defaut Windows et fait basculer SC.
                if self._stream is None or self._stream_device != target_device:
                    if self._stream is not None:
                        try:
                            self._stream.stop(); self._stream.close()
                        except Exception:
                            pass
                    self._stream = sd.OutputStream(
                        samplerate=SAMPLE_RATE, device=target_device,
                        channels=2, dtype="float32")
                    self._stream.start()
                    self._stream_device = target_device

                self._stream.write(stereo)
                log.debug(f"▶ {msg_type}:{event_id} dev={target_device} vol={self._master_vol:.2f}")
            except Exception as e:
                log.error(f"Playback error [{event_id}] dev={target_device}: {e}")
                try:
                    if self._stream is not None:
                        self._stream.stop(); self._stream.close()
                except Exception:
                    pass
                self._stream = None
                self._stream_device = None
                # Si erreur sur le device haptique (non test) → passer silencieux
                # le thread hotplug re-détectera dès que le device revient
                if msg_type == "haptic" and not self._device_locked:
                    log.warning("Playback error → mode silencieux, hot-plug surveille")
                    self._silent = True
                    self._device_idx = None


# ── Game.log Watcher ───────────────────────────────────────────────────────────
SC_LOG_PATHS = [
    Path(r"C:\Program Files\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"C:\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"C:\StarCitizen\LIVE\Game.log"),
    Path(r"C:\Program Files\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"C:\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"C:\StarCitizen\PTU\Game.log"),
    Path(r"C:\Program Files\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"C:\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"C:\StarCitizen\EPTU\Game.log"),
    Path(r"D:\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"D:\StarCitizen\LIVE\Game.log"),
    Path(r"D:\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"D:\StarCitizen\PTU\Game.log"),
    Path(r"D:\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"D:\StarCitizen\EPTU\Game.log"),
    Path(r"E:\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"E:\StarCitizen\LIVE\Game.log"),
    Path(r"E:\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"E:\StarCitizen\PTU\Game.log"),
    Path(r"E:\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"E:\StarCitizen\EPTU\Game.log"),
    Path(r"F:\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"F:\StarCitizen\LIVE\Game.log"),
    Path(r"F:\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"F:\StarCitizen\PTU\Game.log"),
    Path(r"F:\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"F:\StarCitizen\EPTU\Game.log"),
    Path(r"G:\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"G:\StarCitizen\LIVE\Game.log"),
    Path(r"G:\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"G:\StarCitizen\PTU\Game.log"),
    Path(r"G:\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"G:\StarCitizen\EPTU\Game.log"),
    Path(r"H:\Roberts Space Industries\StarCitizen\LIVE\Game.log"),
    Path(r"H:\StarCitizen\LIVE\Game.log"),
    Path(r"H:\Roberts Space Industries\StarCitizen\PTU\Game.log"),
    Path(r"H:\StarCitizen\PTU\Game.log"),
    Path(r"H:\Roberts Space Industries\StarCitizen\EPTU\Game.log"),
    Path(r"H:\StarCitizen\EPTU\Game.log"),
]

# Patterns SC Game.log (valides 3.x – 4.1.x)
# Depuis SC 4.0.2 : seuls les events impliquant le joueur local sont loggués.
# Format kill  : <Actor Death> <victim> ... killed by <PlayerName> ...
# Format death : <Actor Death> <PlayerName> ... killed by <killer> ...
# On identifie la mort du joueur si son nom apparaît en premier sujet.
# Approche simple et robuste : toute ligne <Actor Death> avec "killed by" est loggée
# (SC ne logue QUE les events du joueur local depuis 4.0.2, donc c'est toujours pertinent)
LOG_PATTERNS = {
    # Mort du joueur local (sujet avant "killed by")
    "death":          re.compile(r"<Actor Death>[^<]*killed by", re.IGNORECASE),
    # Vehicle destruction / soft death
    "ship_destroyed": re.compile(
        r"(?:Vehicle_Destruction|VehicleDestroyed|DestroyVehicle|"
        r"vehicle_destruction|soft_death=false|"
        r"<Vehicle Destruction>)",
        re.IGNORECASE
    ),
    # Kill (mort d'un ennemi — implicite dans les logs post-4.0.2)
    "kill":           re.compile(
        r"<Actor Death>.*(?:NPC|Vanduul|Pirate|Outlaw|Crusader|Hurston|"
        r"Security|Guard|Mercenary|Enemy).*killed by",
        re.IGNORECASE
    ),
    # Explosion environnement
    "explosion":      re.compile(
        r"(?:ExplosionTriggered|createExplosion|entity_explosion|"
        r"Explosion.*radius|detonation)",
        re.IGNORECASE
    ),
    # SC 4.8 — Détectés dans Game.log réel
    # Connexion au shard (début de session)
    "engine_start":   re.compile(
        r"GameRulesActionEvent_GameModeCreated",
        re.IGNORECASE
    ),
    # Déconnexion du shard (fin de session)
    "engine_idle":    re.compile(
        r"GameRulesActionEvent_GameModeDestroyed",
        re.IGNORECASE
    ),
    # Approche zone atterrissage
    "landing_gear":   re.compile(
        r"CLandingArea::(Register|Unregister|OnEnter|OnLeave)",
        re.IGNORECASE
    ),
}

# Patterns SC 4.8 supplémentaires (non haptiques — pour état interne)
LOG_PATTERNS_STATE = {
    # Joueur en mode FPS (arme équipée)
    "fps_mode":  re.compile(
        r"AttachmentReceived.*Player\[.*\].*(?:rifle|pistol|smg|sniper|shotgun|knife|multitool)",
        re.IGNORECASE
    ),
    # Joueur déconnecté volontairement
    "disconnect": re.compile(
        r"Channel Disconnected.*Player requested disconnect",
        re.IGNORECASE
    ),
}


class LogWatcher:
    def __init__(self, callback: Callable[[str], None]):
        self._callback = callback
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._log_path: Optional[Path] = None

    def find_log(self, custom_path: str = "") -> Optional[Path]:
        if custom_path:
            p = Path(custom_path)
            if p.exists():
                return p
        for p in SC_LOG_PATHS:
            if p.exists():
                log.info(f"Found SC log: {_priv(p)}")
                return p
        log.warning("SC Game.log not found. Log events disabled.")
        return None

    def start(self, log_path: str = ""):
        self._running = True
        if log_path:
            # Chemin explicite : un seul log
            self._log_path = self.find_log(log_path)
            t = threading.Thread(target=self._watch, daemon=True, name="LogWatcher0")
            t.start()
            self._threads = [t]
        else:
            # Auto-détection : surveiller TOUS les Game.log présents
            found = [p for p in SC_LOG_PATHS if p.exists()]
            if not found:
                log.warning("SC Game.log not found. Log events disabled.")
                self._log_path = None
                self._thread = threading.Thread(target=self._watch, daemon=True, name="LogWatcher")
                self._thread.start()
                return
            self._threads = []
            self._log_path = found[0]
            for i, p in enumerate(found):
                t = threading.Thread(
                    target=self._watch_path, args=(p,),
                    daemon=True, name=f"LogWatcher{i}")
                t.start()
                self._threads.append(t)
                log.info(f"LogWatcher: surveillance {_priv(p)}")

    def stop(self):
        self._running = False

    def _watch_path(self, watch_path):
        """Surveille un Game.log spécifique (multi-instance)."""
        log.info(f"LogWatcher: tailing {_priv(watch_path)}")
        lines_read = 0
        events_found = 0
        last_stat_log = time.time()
        try:
            with open(watch_path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(0, 2)  # Aller à la fin — ignorer historique
                while self._running:
                    line = f.readline()
                    if not line:
                        # Stats toutes les 60s pour confirmer que la lecture est active
                        if time.time() - last_stat_log > 60:
                            log.info(f"[LOG] {watch_path.name}: {lines_read} lignes lues, "
                                     f"{events_found} events déclenchés")
                            last_stat_log = time.time()
                        time.sleep(0.05)
                        continue
                    lines_read += 1
                    for event_id, pattern in LOG_PATTERNS.items():
                        if pattern and pattern.search(line):
                            events_found += 1
                            log.info(f"[LOG:{watch_path.parent.parent.name}] "
                                     f"{event_id} | {line.strip()[:80]}")
                            self._callback(event_id)
                            break
        except Exception as e:
            log.error(f"LogWatcher error {_priv(watch_path)}: {e}")

    def _watch(self):
        if not self._log_path:
            log.info("LogWatcher: no log path, thread idle")
            return

        log.info(f"LogWatcher: tailing {_priv(self._log_path)}")
        try:
            with open(self._log_path, "r", encoding="utf-8", errors="replace") as f:
                # Seek à la fin pour ignorer l'historique au démarrage
                f.seek(0, 2)
                while self._running:
                    line = f.readline()
                    if not line:
                        time.sleep(0.05)
                        continue
                    self._parse_line(line)
        except PermissionError:
            log.error("Cannot read Game.log — permission denied")
        except Exception as e:
            log.error(f"LogWatcher error: {e}")

    def _parse_line(self, line: str):
        # Ordre de priorité : kill > death (kill est plus spécifique)
        check_order = ["kill", "ship_destroyed", "explosion", "death"]
        for event_id in check_order:
            pattern = LOG_PATTERNS.get(event_id)
            if pattern and pattern.search(line):
                log.info(f"[LOG] Event: {event_id} | {line.strip()[:80]}")
                self._callback(event_id)
                break


# ── Télémétrie gRPC locale (SC 4.10.2+ / PTU 5.0) ──────────────────────────────
# Le jeu embarque un serveur gRPC local (127.0.0.1:2942, sans TLS) qui diffuse l'état du
# personnage et du vaisseau. Le schéma protobuf est intégré à StarCitizen.exe : on l'en
# extrait (aucune écriture dans le jeu), on le met en cache, puis on décode le flux.
# Le jeu n'est PAS documenté par CIG : les noms de champs sont découverts à l'exécution
# (fichiers telemetry_schema.txt / telemetry_dump.jsonl dans %APPDATA%\SC4DX).
import socket
import mmap

APP_DATA_DIR = LOG_PATH.parent
TELEMETRY_PORTS = (2942, 50051)
TELEMETRY_NAME_PREFIX = b"sc/game/telemetry/"
TELEMETRY_SERVICE = "GameTelemetryService"
TELEMETRY_METHOD = "TelemetryStream"

# Champs d'un FileDescriptorProto : numéro → types de fil acceptés (0 = varint, 2 = LEN)
_FDP_FIELDS = {1: (2,), 2: (2,), 3: (2,), 4: (2,), 5: (2,), 6: (2,), 7: (2,), 8: (2,),
               9: (2,), 10: (0, 2), 11: (0, 2), 12: (2,)}


def _read_varint(buf, pos: int):
    result = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise ValueError("varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def _scan_file_descriptor(buf, start: int) -> int:
    """Fin (exclue) du FileDescriptorProto sérialisé qui commence à `start`.
    S'arrête au premier octet qui n'est plus un champ valide, ou si `name`/`package`
    réapparaissent (= début d'un autre fichier collé juste derrière)."""
    pos, seen = start, set()
    n = len(buf)
    while pos < n:
        try:
            tag, p = _read_varint(buf, pos)
            field, wt = tag >> 3, tag & 7
            if wt not in _FDP_FIELDS.get(field, ()):
                break
            if field in (1, 2, 12):
                if field in seen:
                    break
                seen.add(field)
            if wt == 2:
                ln, p = _read_varint(buf, p)
                if p + ln > n:
                    break
                pos = p + ln
            else:
                _, pos = _read_varint(buf, p)
        except ValueError:
            break
    return pos


def extract_telemetry_descriptors(exe_path) -> dict:
    """Retourne {nom_de_fichier_proto: octets du FileDescriptorProto} trouvés dans l'exe."""
    from google.protobuf import descriptor_pb2
    found: dict = {}
    with open(exe_path, "rb") as f:
        try:
            buf = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except (ValueError, OSError):
            buf = f.read()
        try:
            idx = buf.find(TELEMETRY_NAME_PREFIX)
            while idx != -1:
                # Le nom est précédé de son en-tête de champ : 0x0A <longueur>
                if idx >= 2 and buf[idx - 2] == 0x0A:
                    ln = buf[idx - 1]
                    name = bytes(buf[idx: idx + ln])
                    if 0 < ln <= 120 and name.endswith(b".proto"):
                        start = idx - 2
                        end = _scan_file_descriptor(buf, start)
                        raw = bytes(buf[start:end])
                        try:
                            fdp = descriptor_pb2.FileDescriptorProto.FromString(raw)
                            if fdp.name == name.decode("ascii", "replace") and (
                                    fdp.message_type or fdp.service or fdp.enum_type):
                                if fdp.name not in found or len(raw) > len(found[fdp.name]):
                                    found[fdp.name] = raw
                        except Exception:
                            pass
                idx = buf.find(TELEMETRY_NAME_PREFIX, idx + 1)
        finally:
            if hasattr(buf, "close"):
                buf.close()
    return found


class TelemetrySchema:
    """Schéma décodable construit à partir de FileDescriptorProto bruts."""

    def __init__(self, raw_files: dict, source: str = ""):
        from google.protobuf import descriptor_pb2, descriptor_pool
        for mod in ("timestamp_pb2", "duration_pb2", "any_pb2", "empty_pb2",
                    "wrappers_pb2", "struct_pb2"):
            try:
                __import__(f"google.protobuf.{mod}")
            except Exception:
                pass
        self.source = source
        self.protos = {n: descriptor_pb2.FileDescriptorProto.FromString(r)
                       for n, r in raw_files.items()}
        self.pool = descriptor_pool.DescriptorPool()
        added: set = set()

        def add(name: str):
            if name in added:
                return
            fdp = self.protos.get(name)
            if fdp is None:
                try:
                    ser = descriptor_pool.Default().FindFileByName(name).serialized_pb
                except KeyError:
                    raise RuntimeError(f"dépendance protobuf introuvable : {name}")
                fdp = descriptor_pb2.FileDescriptorProto.FromString(ser)
            added.add(name)
            for dep in fdp.dependency:
                add(dep)
            self.pool.AddSerializedFile(fdp.SerializeToString())

        for name in list(self.protos):
            add(name)

        # Service / méthode de flux
        self.service_full = f"sc.game.telemetry.v1.{TELEMETRY_SERVICE}"
        in_name = out_name = None
        for fdp in self.protos.values():
            for svc in fdp.service:
                if svc.name == TELEMETRY_SERVICE or in_name is None:
                    for m in svc.method:
                        if m.name == TELEMETRY_METHOD:
                            self.service_full = f"{fdp.package}.{svc.name}" if fdp.package else svc.name
                            in_name, out_name = m.input_type.lstrip("."), m.output_type.lstrip(".")
        if not in_name:
            raise RuntimeError(f"méthode {TELEMETRY_METHOD} absente du schéma extrait")
        self.method_path = f"/{self.service_full}/{TELEMETRY_METHOD}"
        self.in_cls = self._cls(in_name)
        self.out_cls = self._cls(out_name)

    def _cls(self, full_name: str):
        from google.protobuf import message_factory
        desc = self.pool.FindMessageTypeByName(full_name)
        try:
            return message_factory.GetMessageClass(desc)
        except AttributeError:      # protobuf < 4.24
            return message_factory.MessageFactory(self.pool).GetPrototype(desc)

    def describe(self) -> str:
        """Schéma lisible (pseudo-.proto), pour repérer les noms de champs."""
        from google.protobuf import descriptor_pb2 as dp
        FT = dp.FieldDescriptorProto
        out = [f"// Schéma télémétrie SC — source : {self.source}"]

        def ftype(f):
            if f.type_name:
                return f.type_name.lstrip(".")
            return FT.Type.Name(f.type).replace("TYPE_", "").lower()

        def msg(m, ind):
            pad = "  " * ind
            out.append(f"{pad}message {m.name} {{")
            for e in m.enum_type:
                out.append(f"{pad}  enum {e.name} {{ " +
                           " ".join(f"{v.name}={v.number};" for v in e.value) + " }")
            for n in m.nested_type:
                if not n.options.map_entry:
                    msg(n, ind + 1)
            for f in m.field:
                rep = "repeated " if f.label == FT.LABEL_REPEATED else ""
                opt = "optional " if f.proto3_optional else ""
                out.append(f"{pad}  {opt}{rep}{ftype(f)} {f.name} = {f.number};")
            out.append(f"{pad}}}")

        for fdp in self.protos.values():
            out.append(f"\n// ── {fdp.name} (package {fdp.package}, "
                       f"{fdp.syntax or 'proto2'})")
            for s in fdp.service:
                out.append(f"service {s.name} {{")
                for m in s.method:
                    out.append(f"  rpc {m.name}({'stream ' if m.client_streaming else ''}"
                               f"{m.input_type.lstrip('.')}) returns "
                               f"({'stream ' if m.server_streaming else ''}"
                               f"{m.output_type.lstrip('.')});")
                out.append("}")
            for e in fdp.enum_type:
                out.append(f"enum {e.name} {{ " +
                           " ".join(f"{v.name}={v.number};" for v in e.value) + " }")
            for m in fdp.message_type:
                msg(m, 0)
        return "\n".join(out) + "\n"


def find_game_exe(custom: str = "", custom_log: str = "") -> Optional[Path]:
    """StarCitizen.exe du canal le plus récemment utilisé (d'après la date du Game.log)."""
    if custom and Path(custom).exists():
        return Path(custom)
    cands = []
    logs = [Path(custom_log)] if custom_log else []
    logs += SC_LOG_PATHS
    for lp in logs:
        exe = lp.parent / "Bin64" / "StarCitizen.exe"
        try:
            if exe.exists():
                cands.append((lp.stat().st_mtime if lp.exists() else 0.0,
                              exe.stat().st_mtime, exe))
        except OSError:
            pass
    cands.sort(reverse=True)
    return cands[0][2] if cands else None


# ── Mot de passe de télémétrie (obligatoire depuis Star Citizen 5.0) ────────────
# Chaque appel gRPC doit porter l'en-tête « authorization: Bearer <mot de passe> ».
# Le jeu l'enregistre dans le profil : USER\Client\<n>\Profiles\default\attributes.xml
# (clé GameTelemetryPassphrase) ; il se copie aussi depuis Options > Comms, FOIP, VR & Head Tracking.
# Le mot de passe n'est JAMAIS écrit dans le journal, le dump ni les messages d'erreur.
PASSPHRASE_KEY = "GameTelemetryPassphrase"
_PASSPHRASE_PATTERNS = (
    re.compile(PASSPHRASE_KEY + r'\s*=\s*"([^"]*)"'),                                  # attribut direct
    re.compile(r'name\s*=\s*"' + PASSPHRASE_KEY + r'"[^>]*?value\s*=\s*"([^"]*)"', re.S),   # <Attr name=.. value=..>
    re.compile(r'value\s*=\s*"([^"]*)"[^>]*?name\s*=\s*"' + PASSPHRASE_KEY + r'"', re.S),   # ordre inverse
    re.compile(r'<' + PASSPHRASE_KEY + r'>([^<]*)</' + PASSPHRASE_KEY + r'>'),          # élément
)


def valid_passphrase(p) -> bool:
    """128 caractères ASCII imprimables au plus, sans espace en début ni en fin (règle du jeu)."""
    return (isinstance(p, str) and 0 < len(p) <= 128 and p == p.strip()
            and all(32 <= ord(c) < 127 for c in p))


def parse_passphrase_xml(text: str) -> str:
    import html
    for rx in _PASSPHRASE_PATTERNS:
        m_ = rx.search(text or "")
        if m_:
            val = html.unescape(m_.group(1)).strip()
            if valid_passphrase(val):
                return val
    return ""


def _game_roots(tcfg: dict, custom_log: str = "") -> list:
    """Dossiers de canal (LIVE, PTU…) du jeu : exe configuré, Game.log, emplacements connus."""
    roots = []
    exe = (tcfg or {}).get("exe_path", "")
    if exe:
        roots.append(Path(exe).parent.parent)
    try:
        found = find_game_exe(exe, custom_log)
        if found:
            roots.append(found.parent.parent)
    except Exception:
        pass
    if custom_log:
        roots.append(Path(custom_log).parent)
    roots += [lp.parent for lp in SC_LOG_PATHS]
    return list(dict.fromkeys(roots))


def find_passphrase(tcfg: dict, custom_log: str = "") -> tuple:
    """(mot de passe, source). Priorité : saisie manuelle, puis attributes.xml le plus récent.
    source : "manuel" | "profil" | "aucun". Le texte de la source ne contient jamais le mot de passe."""
    manual = str((tcfg or {}).get("passphrase", "") or "").strip()
    if manual:
        return (manual, "manuel") if valid_passphrase(manual) else ("", "manuel invalide")
    best = None
    for root in _game_roots(tcfg, custom_log):
        try:
            for f in root.glob("USER/Client/*/Profiles/default/attributes.xml"):
                mt = f.stat().st_mtime
                if best is None or mt > best[0]:
                    best = (mt, f)
        except OSError:
            continue
    if best is not None:
        try:
            val = parse_passphrase_xml(best[1].read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            val = ""
        if val:
            return val, "profil"
    return "", "aucun"


def load_telemetry_schema(tcfg: dict, custom_log: str = "") -> TelemetrySchema:
    """Schéma depuis un .desc fourni, sinon depuis l'exe (avec cache par taille+date)."""
    from google.protobuf import descriptor_pb2
    desc_path = tcfg.get("desc_path", "")
    if desc_path:
        fds = descriptor_pb2.FileDescriptorSet.FromString(Path(desc_path).read_bytes())
        return TelemetrySchema({f.name: f.SerializeToString() for f in fds.file},
                               source=f"desc_path {desc_path}")
    exe = find_game_exe(tcfg.get("exe_path", ""), custom_log)
    if not exe:
        raise FileNotFoundError("StarCitizen.exe introuvable (renseigner telemetry.exe_path)")
    st = exe.stat()
    cache = APP_DATA_DIR / f"telemetry_schema_{st.st_size}_{int(st.st_mtime)}.desc"
    raw = None
    if cache.exists():
        try:
            fds = descriptor_pb2.FileDescriptorSet.FromString(cache.read_bytes())
            raw = {f.name: f.SerializeToString() for f in fds.file}
        except Exception:
            raw = None
    if not raw:
        t0 = time.time()
        raw = extract_telemetry_descriptors(exe)
        if not raw:
            raise LookupError(f"aucun schéma télémétrie trouvé dans {exe.name}")
        fds = descriptor_pb2.FileDescriptorSet()
        for r in raw.values():
            fds.file.add().ParseFromString(r)
        cache.write_bytes(fds.SerializeToString())
        log.info(f"TELEM schéma extrait de {exe} en {time.time() - t0:.1f}s "
                 f"({len(raw)} fichiers) → {cache.name}")
    return TelemetrySchema(raw, source=str(exe))


# ── Fusion d'état + règles d'événements ────────────────────────────────────────
def _is_repeated(f) -> bool:
    v = getattr(f, "is_repeated", None)
    return bool(v) if v is not None else f.label == f.LABEL_REPEATED


def _py_value(f, v):
    if f.message_type is not None:
        from google.protobuf import json_format
        return json_format.MessageToDict(v, preserving_proto_field_name=True)
    if f.enum_type is not None:
        ev = f.enum_type.values_by_number.get(v)
        return ev.name if ev else v
    return v


def merge_frame_state(msg, state: dict, lists: dict, path: str = "") -> None:
    """Fusionne une trame dans l'état courant.
    - section (message) absente de la trame → conservée telle quelle ;
    - section présente → ses valeurs scalaires sont remplacées (absent = 0, car proto3
      n'envoie pas les zéros) ; un scalaire à présence explicite absent est conservé ;
    - champs répétés (événements) → `lists[chemin]`, valables pour cette trame seulement."""
    for f in msg.DESCRIPTOR.fields:
        p = f"{path}.{f.name}" if path else f.name
        if _is_repeated(f):
            vals = list(getattr(msg, f.name))
            if vals:
                lists[p] = [_py_value(f, v) for v in vals]
            continue
        if f.message_type is not None:
            if msg.HasField(f.name):
                sub = state.get(f.name)
                if not isinstance(sub, dict):
                    sub = state[f.name] = {}
                merge_frame_state(getattr(msg, f.name), sub, lists, p)
            continue
        try:
            present = msg.HasField(f.name)
        except ValueError:          # pas de présence explicite (proto3 implicite)
            present = True
        if present:
            state[f.name] = _py_value(f, getattr(msg, f.name))


def flatten_state(node, path: str = "", out: Optional[dict] = None) -> dict:
    """{chemin.pointé: valeur} ; un Gauge {current,max} devient un ratio 0‥1."""
    out = {} if out is None else out
    if isinstance(node, dict):
        cur, mx = node.get("current"), node.get("max")
        if (set(node) <= {"current", "max"} and isinstance(cur, (int, float))
                and isinstance(mx, (int, float)) and not isinstance(cur, bool)):
            out[path] = (cur / mx) if mx > 0 else float(cur)
            return out
        for k, v in node.items():
            flatten_state(v, f"{path}.{k}" if path else k, out)
    elif isinstance(node, (bool, int, float, str)):
        out[path] = node
    return out


_FALSY_NAME = re.compile(r"(?i)(^|_)(unspecified|none|off|idle|inactive|disabled|"
                         r"stowed|retracted|closed|unknown)$")


def _truthy(v) -> bool:
    if isinstance(v, str):
        return bool(v) and not _FALSY_NAME.search(v)
    return bool(v)


# (event_id, genre, motif inclus, motif exclu) — genres : to_zero | rising | change
# Noms de champs confirmés sur LIVE 4.10.3 (dumps Arena Commander / PU). Remplaçables via
# config["telemetry"]["rules"]. « ship_destroyed » est déduit d'une mort en vol (voir feed()).
TELEMETRY_RULES = [
    ("death",        "to_zero", r"(^|\.)actor\..*health",              r"max|regen"),
    ("landing_gear", "change",  r"(^|\.)flight\.state\.gear$",          r""),
    ("engine_start", "rising",  r"(^|\.)vehicle\..*power\.engines$",    r""),
    ("engine_stop",  "falling", r"(^|\.)vehicle\..*power\.engines$",    r""),
    ("landing_gear", "change",  r"(^|\.)flight\.state\.(vtol|transformation)$", r""),
    ("touchdown",    "rising",  r"(^|\.)flight\.state\.is_landed$",      r""),
]
# Voyants du cockpit : (événement, chemin, état d'arrivée, état de départ exigé ou "")
# hit : MAJOR_FLASHING = dégâts ; misl : MINOR_ON = verrouillé, MAJOR = missile en approche
TELEMETRY_STATE_RULES = [
    ("hit",              r"(^|\.)annunciators\.hit$",  r"MAJOR",              r""),
    ("missile_lock",     r"(^|\.)annunciators\.misl$", r"MINOR_(ON|FLASHING)", r"NOMINAL|OFF"),
    ("missile_incoming", r"(^|\.)annunciators\.misl$", r"MAJOR",              r""),
    ("shield_down",      r"(^|\.)annunciators\.shld$", r"MAJOR|MINOR_FLASHING", r"NOMINAL"),
]
G_SETTLE_S = 3.0      # après la prise de siège le g-mètre affiche des valeurs de mise en place : ignorées
G_SETTLE_S = 3.0                                              # g-mètre instable juste après la prise de siège
G_FORCE_ON, G_FORCE_OFF = 0.70, 0.50                         # seuil de déclenchement / réarmement
COUNTERMEASURES_LIST = "weapons.countermeasures"
# Quantum Drive : annunciator « thr » en alerte majeure (propulseurs coupés) alors que « qdrv » est NOMINAL
# = voyage quantique en cours ; il redevient NOMINAL (ou qdrv retombe) à la sortie. Mesuré sur 3 voyages.
QT_THR_PATH  = r"(^|\.)annunciators\.thr$"
QT_QDRV_PATH = r"(^|\.)annunciators\.qdrv$"
# Tir autorisé : SCM (pas de mode NAV/QT), armes alimentées, train rentré, poste pilote ou tourelle
FIRE_WPN_POWER_PATH = r"(^|\.)vehicle\..*power\.weapons$"
FIRE_GEAR_PATH = r"(^|\.)flight\.state\.gear$"
FIRE_ROLE_PATH = r"(^|\.)actor\.state\.crew_role$"
# Événements ponctuels (champs répétés) : texte de l'entrée → événement
TELEMETRY_LIST_RULES = [
    ("death", r"ACTOR_DEAD"),
]
# États maintenus (utilisés pour les fonctions « tenues » : post-combustion, moteur, véhicule)
TELEMETRY_FLAG_PATHS = {
    "boost":   r"(^|\.)flight\.instruments\.boost\.engaged$",
    "engines": r"(^|\.)vehicle\..*power\.engines$",
}
TELEMETRY_LOCOMOTION_PATH = r"(^|\.)actor\.state\.locomotion$"
# Sections qui n'existent que pendant qu'on est assis : vidées dès qu'on se lève
TELEMETRY_VEHICLE_SECTIONS = ("vehicle", "weapons", "turret", "force_feedback")
SHIP_DEATH_WINDOW_S = 3.0      # mort dans les 3 s qui suivent la station assise → vaisseau détruit


class TelemetryEvents:
    """Transforme le flux de trames en événements SC 4DX et en états tenus."""

    QUIET_S = 1.5      # après (re)connexion : on mémorise l'état sans rien déclencher

    def __init__(self, rules=None, list_rules=None):
        rules = rules or TELEMETRY_RULES
        list_rules = list_rules or TELEMETRY_LIST_RULES
        self._rules = [(e, k, re.compile(i, re.I), re.compile(x, re.I) if x else None)
                       for e, k, i, x in rules]
        self._list_rules = [(e, re.compile(r, re.I)) for e, r in list_rules]
        self._flag_rx = {k: re.compile(v, re.I) for k, v in TELEMETRY_FLAG_PATHS.items()}
        self._loco_rx = re.compile(TELEMETRY_LOCOMOTION_PATH, re.I)
        self._state_rules = [(e, re.compile(p, re.I), re.compile(t, re.I),
                              re.compile(f, re.I) if f else None)
                             for e, p, t, f in TELEMETRY_STATE_RULES]
        self.reset()

    def reset(self):
        self.state: dict = {}
        self._prev: dict = {}
        self._zero: dict = {}
        self._quiet_until = 0.0
        self._started = False
        self._seated_at = float("-inf")
        self._sit_since = float("-inf")
        self._was_seated = False
        self._ship_destroyed_at = float("-inf")
        self._g_armed = True
        self._qt_active = False
        self._cm: dict = {}
        self.in_game = False
        self.flags = {"seated": False, "boost": False, "engines": False, "quantum": False, "fire_ok": False, "fire_why": ""}

    @staticmethod
    def _fire_allowed(flat: dict, seated: bool, qdrv) -> tuple:
        """(autorisé, raison du refus). Tir utile seulement en SCM, armes alimentées, train
        rentré, au poste de pilotage ou en tourelle."""
        if not seated:
            return False, "pas assis"
        if isinstance(qdrv, str) and "NOMINAL" in qdrv:
            return False, "mode NAV/QT"
        if not any(v is True for p, v in flat.items() if re.search(FIRE_WPN_POWER_PATH, p, re.I)):
            return False, "armes éteintes"
        gear = next((v for p, v in flat.items() if re.search(FIRE_GEAR_PATH, p, re.I)), None)
        if isinstance(gear, str) and not gear.upper().endswith("RETRACTED"):
            return False, "train sorti"
        role = next((v for p, v in flat.items() if re.search(FIRE_ROLE_PATH, p, re.I)), None)
        if isinstance(role, str) and role.upper().endswith("CREW"):
            return False, "poste équipage"
        return True, ""

    def feed(self, msg, now: Optional[float] = None) -> list:
        now = time.monotonic() if now is None else now
        lists: dict = {}
        merge_frame_state(msg, self.state, lists)
        # Assis ? (locomotion de la section actor, présente à chaque trame)
        loco = None
        for path, val in flatten_state(self.state.get("actor", {}), "actor").items():
            if self._loco_rx.search(path):
                loco = val
        seated = isinstance(loco, str) and loco.upper().endswith("SEATED")
        if isinstance(loco, str) and not seated:
            for sec in TELEMETRY_VEHICLE_SECTIONS:      # plus de valeur périmée (ex. boost resté vrai)
                self.state.pop(sec, None)
        if seated:
            if not self._was_seated:
                self._sit_since = now
            self._seated_at = now
        self._was_seated = seated
        flat = flatten_state(self.state)
        self.in_game = bool(self.state.get("actor"))
        self.flags = {"seated": seated, "quantum": False, "fire_ok": False, "fire_why": "démarrage"}
        for name, rx in self._flag_rx.items():
            self.flags[name] = seated and any(bool(v) for p, v in flat.items()
                                              if rx.search(p) and isinstance(v, bool))
        events: list = []
        if not self._started:
            self._started = True
            self._quiet_until = now + self.QUIET_S
        if now >= self._quiet_until:
            for ev, kind, inc, exc in self._rules:
                for path, val in flat.items():
                    if not inc.search(path) or (exc and exc.search(path)):
                        continue
                    prev = self._prev.get(path)
                    if kind == "to_zero":
                        if isinstance(val, bool) or not isinstance(val, (int, float)):
                            continue
                        z = self._zero.get(path)
                        if val > 0:
                            self._zero.pop(path, None)
                        elif z is None and isinstance(prev, (int, float)) and prev > 0:
                            self._zero[path] = [1, False]
                        elif z is not None:
                            z[0] += 1
                            if z[0] >= 2 and not z[1]:       # 2 trames de suite à 0
                                z[1] = True
                                events.append((ev, path))
                    elif prev is None:
                        continue
                    elif kind == "rising" and not _truthy(prev) and _truthy(val):
                        events.append((ev, path))
                    elif kind == "falling" and _truthy(prev) and not _truthy(val):
                        events.append((ev, path))
                    elif kind == "change" and prev != val and not (
                            isinstance(val, float) and isinstance(prev, float)
                            and abs(val - prev) < 1e-3):
                        events.append((ev, path))
            # Voyants (touché, missile, bouclier) : changement d'état, jamais au premier relevé
            for ev, rx, to_rx, from_rx in self._state_rules:
                for path, val in flat.items():
                    prev = self._prev.get(path)
                    if (rx.search(path) and isinstance(val, str) and isinstance(prev, str)
                            and to_rx.search(val) and not to_rx.search(prev)
                            and (from_rx is None or from_rx.search(prev))):
                        events.append((ev, path))
            # Voyage quantique : entrée (propulseurs coupés + mode QT) puis sortie
            thr = next((v for p, v in flat.items() if re.search(QT_THR_PATH, p, re.I)), None)
            thr_prev = next((v for p, v in self._prev.items() if re.search(QT_THR_PATH, p, re.I)), None)
            qdrv = next((v for p, v in flat.items() if re.search(QT_QDRV_PATH, p, re.I)), None)
            if seated and isinstance(thr, str):
                thr_major = "MAJOR" in thr
                qdrv_ok = isinstance(qdrv, str) and "NOMINAL" in qdrv
                if not self._qt_active:
                    if (thr_major and qdrv_ok and isinstance(thr_prev, str) and "NOMINAL" in thr_prev):
                        self._qt_active = True
                        events.append(("quantum_drive", "voyage quantique"))
                elif not (thr_major and qdrv_ok):
                    self._qt_active = False
                    events.append(("quantum_exit", "sortie de quantum"))
            elif not seated:
                self._qt_active = False
            self.flags["quantum"] = self._qt_active
            self.flags["fire_ok"], self.flags["fire_why"] = self._fire_allowed(flat, seated, qdrv)
            # Forte G : une fois au-dessus du seuil, réarmée seulement après être redescendue
            gvals = []
            gm = (((self.state.get("vehicle") or {}).get("state") or {}).get("flight") or {}) \
                .get("instruments", {}).get("g_meter")
            vtype = ((self.state.get("vehicle") or {}).get("state") or {}).get("type")
            # Le g-mètre n'a de sens qu'en vaisseau : les véhicules gravlev (Dragonfly, Pulse…) ont un
            # maximum bas (2–4 g) et encaissent les bosses du terrain → faux positifs en continu
            is_ship = not (isinstance(vtype, str) and not vtype.upper().endswith(("SPACESHIP", "UNSPECIFIED")))
            if (is_ship and now - self._sit_since >= G_SETTLE_S
                    and isinstance(gm, dict) and (gm.get("max") or 0) > 0):   # sans max (trame partielle) : pas de ratio
                gvals.append((gm.get("current") or 0) / gm["max"])
            if seated and gvals:
                g = max(gvals)
                if g >= G_FORCE_ON and self._g_armed:
                    self._g_armed = False
                    events.append(("g_force", f"g={g:.2f}"))
                elif g < G_FORCE_OFF:
                    self._g_armed = True
            else:
                self._g_armed = True
            # Leurres / contre-mesures : le stock diminue
            cm_now = {}
            for it in lists.get(COUNTERMEASURES_LIST, []):
                if isinstance(it, dict):
                    cm_now[str(it.get("type", ""))] = int(it.get("amount", 0) or 0)
            # section absente (vaisseau qui explose) ou tous les stocks à 0 (remise à zéro à la mort)
            # ≠ lancer de leurre : seule une baisse parmi des stocks encore présents compte
            if (seated and cm_now and any(cm_now.values())
                    and any(cm_now.get(k, 0) < v for k, v in self._cm.items())):
                events.append(("countermeasure", "stock en baisse"))
            if cm_now or not seated:
                self._cm = cm_now if seated else {}
            for lpath, items in lists.items():
                for item in items:
                    text = json.dumps(item, default=str) if isinstance(item, dict) else str(item)
                    for ev, rx in self._list_rules:
                        if rx.search(text):
                            events.append((ev, f"{lpath}:{text[:60]}"))
                            break
            # Le vaisseau qui explose coupe aussi ses moteurs : ce n'est pas un arrêt volontaire
            if any(e == "death" for e, _ in events):
                events = [x for x in events if x[0] != "engine_stop"]
            # Mort peu après avoir quitté le siège = vaisseau détruit (aucun champ coque/bouclier)
            if any(e == "death" for e, _ in events):
                if (now - self._seated_at <= SHIP_DEATH_WINDOW_S
                        and now - self._ship_destroyed_at > SHIP_DEATH_WINDOW_S):
                    self._ship_destroyed_at = now
                    events.insert(0, ("ship_destroyed", "mort en vol"))
        self._prev = flat
        return events


class _FrameDumper:
    """Écrit les trames reçues (JSONL) pour découvrir les champs réels."""
    MAX_BYTES = 8 * 1024 * 1024

    def __init__(self, path: Path):
        self._path = path
        self._n = 0
        self._last = 0.0
        self._full = False
        try:
            if path.exists() and path.stat().st_size > self.MAX_BYTES:
                path.write_text("", encoding="utf-8")
        except OSError:
            pass

    def write(self, msg, force: bool = False):
        if self._full:
            return
        now = time.time()
        self._n += 1
        if not (force or self._n <= 40 or now - self._last >= 1.0):
            return
        self._last = now
        try:
            from google.protobuf import json_format
            rec = {"t": round(now, 3), "n": self._n,
                   "frame": json_format.MessageToDict(msg, preserving_proto_field_name=True)}
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            if self._path.stat().st_size > self.MAX_BYTES:
                self._full = True
                log.info("TELEM dump plein (8 Mo) — arrêt de l'écriture des trames")
        except Exception as e:
            self._full = True
            log.warning(f"TELEM dump désactivé : {e}")


def _game_running() -> bool:
    try:
        import subprocess
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq StarCitizen.exe", "/NH"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return "StarCitizen.exe" in out
    except Exception:
        return False


class TelemetryService:
    """Lit TelemetryStream en tâche de fond et émet des événements SC 4DX.

    Statuts : unavailable · waiting · no_telemetry · incompatible · auth_failed · connected · live
    """

    def __init__(self, config: dict, on_event: Callable[[str], None],
                 on_ingame: Optional[Callable[[bool], None]] = None,
                 on_flags: Optional[Callable[[dict], None]] = None):
        self._config = config
        self._on_event = on_event
        self._on_ingame = on_ingame
        self._on_flags = on_flags
        self._last_flags: dict = {}
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._call = None
        self._channel = None
        self.status = "off"
        self._schema: Optional[TelemetrySchema] = None
        self._events = TelemetryEvents(self._cfg().get("rules") or None,
                                       self._cfg().get("list_rules") or None)
        self._ingame = False
        self._game_check = 0.0
        self._auth_failed = False
        self._retry_s = 2.0
        self.passphrase_source = "aucun"      # « manuel » | « profil » | « aucun » (jamais la valeur)

    def _cfg(self) -> dict:
        return self._config.get("telemetry", {}) or {}

    def _set_status(self, status: str, msg: str = ""):
        if status != self.status:
            self.status = status
            log.info(f"TELEM statut : {status}" + (f" — {msg}" if msg else ""))

    @staticmethod
    def available() -> bool:
        try:
            import grpc                                  # noqa: F401
            from google.protobuf import descriptor_pb2   # noqa: F401
            return True
        except Exception:
            return False

    def start(self) -> bool:
        if not self.available():
            self._set_status("unavailable", "grpcio/protobuf absents : pip install grpcio protobuf")
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name="Telemetry")
        self._thread.start()
        return True

    def stop(self):
        self._running = False
        try:
            if self._call is not None:
                self._call.cancel()
        except Exception:
            pass
        try:
            if self._channel is not None:
                self._channel.close()
        except Exception:
            pass

    # ── boucle principale ──────────────────────────────────────────────────────
    def _sleep(self, secs: float):
        end = time.time() + secs
        while self._running and time.time() < end:
            time.sleep(0.1)

    def _open_port(self) -> Optional[int]:
        cfg = self._cfg()
        host = cfg.get("host", "127.0.0.1")
        first = int(cfg.get("port", TELEMETRY_PORTS[0]) or TELEMETRY_PORTS[0])
        for port in dict.fromkeys((first,) + TELEMETRY_PORTS):
            try:
                with socket.create_connection((host, port), timeout=0.4):
                    return port
            except OSError:
                continue
        return None

    def _ensure_schema(self) -> bool:
        if self._schema:
            return True
        try:
            self._schema = load_telemetry_schema(self._cfg(), self._config.get("log_path", ""))
            (APP_DATA_DIR / "telemetry_schema.txt").write_text(
                self._schema.describe(), encoding="utf-8")
            log.info(f"TELEM schéma prêt ({self._schema.source}) — "
                     f"détail : {_priv(APP_DATA_DIR / 'telemetry_schema.txt')}")
            return True
        except Exception as e:
            self._set_status("incompatible", f"schéma indisponible : {e}")
            return False

    def _run(self):
        backoff = 3.0
        while self._running:
            try:
                if not self._ensure_schema():
                    self._sleep(15)
                    continue
                port = self._open_port()
                if port is None:
                    now = time.time()
                    if now - self._game_check > 10:
                        self._game_check = now
                        if _game_running():
                            self._set_status(
                                "no_telemetry",
                                "StarCitizen.exe tourne mais aucun port de télémétrie n'écoute "
                                "(2942/50051) : télémétrie non activée ou personnage pas encore apparu")
                        else:
                            self._set_status("waiting", "jeu non lancé")
                    self._sleep(3)
                    continue
                self._stream(port)
                backoff = 3.0
            except Exception as e:
                log.warning(f"TELEM erreur : {e}", exc_info=True)
                self._sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                self._set_ingame(False)
                self._push_flags({"seated": False, "boost": False, "engines": False, "quantum": False, "fire_ok": False, "fire_why": ""})

    def _push_flags(self, flags: dict):
        """Transmet les états tenus (assis, post-combustion, moteurs) quand ils changent."""
        if flags != self._last_flags:
            self._last_flags = dict(flags)
            if self._on_flags:
                try:
                    self._on_flags(dict(flags))
                except Exception as e:
                    log.warning(f"TELEM flags : {e}")

    def _set_ingame(self, flag: bool):
        if flag != self._ingame:
            self._ingame = flag
            log.info(f"TELEM joueur en jeu : {flag}")
            if self._on_ingame:
                try:
                    self._on_ingame(flag)
                except Exception:
                    pass

    def _stream(self, port: int):
        import grpc
        cfg = self._cfg()
        target = f"{cfg.get('host', '127.0.0.1')}:{port}"
        sch = self._schema
        self._auth_failed = False
        self._retry_s = 2.0
        passphrase, self.passphrase_source = find_passphrase(cfg, self._config.get("log_path", ""))
        metadata = (("authorization", f"Bearer {passphrase}"),) if passphrase else None
        log.info(f"TELEM mot de passe : {self.passphrase_source}")
        self._channel = grpc.insecure_channel(target, options=[
            ("grpc.enable_http_proxy", 0),
            ("grpc.max_receive_message_length", 16 * 1024 * 1024)])
        if self.status != "auth_failed":      # évite de clignoter à chaque nouvel essai
            self._set_status("connected", f"port {port}")
        rpc = self._channel.unary_stream(
            sch.method_path,
            request_serializer=lambda m: m.SerializeToString(),
            response_deserializer=sch.out_cls.FromString)
        self._events.reset()
        dumper = _FrameDumper(APP_DATA_DIR / "telemetry_dump.jsonl") if cfg.get("dump", False) else None
        frames = 0
        try:
            self._call = rpc(sch.in_cls(), metadata=metadata)
            for resp in self._call:
                if not self._running:
                    break
                frames += 1
                if frames == 1:
                    self._set_status("live", f"premier flux reçu sur {target}")
                found = self._events.feed(resp)
                self._set_ingame(self._events.in_game)
                self._push_flags(self._events.flags)
                if dumper:
                    try:
                        has_ev = resp.HasField("events")     # message d'événements du jeu
                    except ValueError:
                        has_ev = False
                    dumper.write(resp, force=bool(found) or has_ev)
                for ev, why in found:
                    log.info(f"TELEM règle → {ev} ({why})")
                    self._on_event(ev)
        except grpc.RpcError as e:
            code = e.code() if hasattr(e, "code") else None
            cname = getattr(code, "name", str(code))
            if cname == "UNAUTHENTICATED":
                self._auth_failed = True
                self._retry_s = 5.0
                why = {"aucun": "aucun mot de passe trouvé dans ton profil Star Citizen",
                       "manuel invalide": "le mot de passe saisi est invalide (128 caractères ASCII max, sans espace aux extrémités)"
                       }.get(self.passphrase_source, "mot de passe refusé (régénéré dans le jeu ?)")
                self._set_status("auth_failed", why + " — copie-le depuis Options > Comms, FOIP, VR & Head Tracking "
                                 "dans Configurer > Touches & Périph. > Télémétrie")
            elif cname == "RESOURCE_EXHAUSTED":
                self._retry_s = 1.5          # blocage ≈ 1 s après une rafale de mots de passe erronés
                log.info("TELEM limite de tentatives atteinte, nouvel essai dans 1,5 s")
            elif self._running and "CANCELLED" not in str(code):
                log.info(f"TELEM flux interrompu ({cname})")
        finally:
            self._call = None
            try:
                self._channel.close()
            except Exception:
                pass
            self._channel = None
            log.info(f"TELEM flux terminé ({frames} trames)")
            if not self._auth_failed:
                self._set_status("waiting", "flux terminé")
            self._sleep(self._retry_s)


# ── ActionMaps XML Parser ─────────────────────────────────────────────────────
SC_ACTION_MAP = {
    "v_afterburner":                "afterburner",
    "v_ifcs_afterburner":           "afterburner",
    "v_weapon_gun_fire":            "fire",
    "v_weapon_launch_missile":      "fire",
    "v_ifcs_toggle_quantum_drive":  "quantum_drive",
    "v_quantum_drive":              "quantum_drive",
    "v_ifcs_toggle_landing_system": "landing_gear",
    "v_toggle_landing_system":      "landing_gear",
    "v_flightready":                "engine_start",
    "v_toggle_engine":              "engine_start",
}

SC_ACTIONMAPS_SEARCH = [
    r"C:\Program Files\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\Program Files\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\Program Files\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"C:\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"D:\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"D:\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"D:\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"D:\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"D:\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"D:\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"E:\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"E:\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"E:\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"E:\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"E:\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"E:\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"F:\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"F:\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"F:\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"F:\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"F:\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"F:\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"G:\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"G:\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"G:\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"G:\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"G:\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"G:\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"H:\Roberts Space Industries\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"H:\StarCitizen\LIVE\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"H:\Roberts Space Industries\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"H:\StarCitizen\PTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"H:\Roberts Space Industries\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
    r"H:\StarCitizen\EPTU\USER\Client\0\Controls\Mappings\actionmaps.xml",
]


def parse_actionmaps(custom_path: str = "") -> dict:
    """
    Parse actionmaps.xml SC. Retourne {event_id: {"primary":..., "alt":...}}.
    """
    import xml.etree.ElementTree as ET

    xml_path = None
    # Lire aussi le chemin sauvegarde dans la config
    config_am = ""
    try:
        if CONFIG_PATH.exists():
            import json as _json
            _cfg = _json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            config_am = _cfg.get("actionmaps_path", "")
    except Exception:
        pass
    candidates = []
    for _p in [custom_path, config_am]:
        if _p:
            candidates.append(Path(_p))
    candidates += [Path(p) for p in SC_ACTIONMAPS_SEARCH]
    for p in candidates:
        if p.exists():
            xml_path = p
            log.info(f"actionmaps.xml: {_priv(p)}")
            break

    if not xml_path:
        log.info("actionmaps.xml non trouve")
        return {}

    detected: dict[str, list[str]] = {}
    try:
        tree = ET.parse(xml_path)
        for action in tree.getroot().iter("action"):
            name = action.get("name", "").lower()
            event_id = SC_ACTION_MAP.get(name)
            if not event_id:
                continue
            for rebind in action.iter("rebind"):
                inp = rebind.get("input", "").strip()
                if not inp:
                    continue
                normalized = _normalize_sc_binding(inp.lower())
                if normalized:
                    detected.setdefault(event_id, [])
                    if normalized not in detected[event_id]:
                        detected[event_id].append(normalized)
    except Exception as e:
        log.error(f"actionmaps parse error: {e}")
        return {}

    result = {}
    for event_id, bindings in detected.items():
        result[event_id] = {
            "primary": bindings[0] if bindings else "",
            "alt":     bindings[1] if len(bindings) > 1 else "",
        }
        log.info(f"  Detected [{event_id}]: {result[event_id]}")
    return result


def _normalize_sc_binding(inp: str) -> Optional[str]:
    """Normalise un binding SC vers le format interne (kb/mouse/js/xi)."""
    # Clavier
    m = re.match(r"kb\d+_(.+)", inp)
    if m:
        k = m.group(1)
        KB = {"lshift":"shift","rshift":"shift_r","lcontrol":"ctrl_l","rcontrol":"ctrl_r",
              "lalt":"alt_l","ralt":"alt_r","space":"space","return":"return",
              "f1":"f1","f2":"f2","f3":"f3","f4":"f4","f5":"f5","f6":"f6",
              "f7":"f7","f8":"f8","f9":"f9","f10":"f10","f11":"f11","f12":"f12",
              "np0":"num_0","np1":"num_1","np2":"num_2","np3":"num_3","np4":"num_4",
              "np5":"num_5","np6":"num_6","np7":"num_7","np8":"num_8","np9":"num_9"}
        return KB.get(k, k)
    # Souris
    m = re.match(r"mo\d+_mouse(\d+)", inp)
    if m:
        return {1:"mouse_left",2:"mouse_right",3:"mouse_middle"}.get(int(m.group(1)), f"mouse_{m.group(1)}")
    # Joystick bouton
    m = re.match(r"js(\d+)_button(\d+)", inp)
    if m:
        return f"js{int(m.group(1))-1}_btn{m.group(2)}"
    # Joystick axe nommé
    AXIS = {"x":0,"y":1,"z":2,"rx":3,"ry":4,"rz":5,"throttle":2,"slider":6}
    m = re.match(r"js(\d+)_([a-z]+)", inp)
    if m and m.group(2) in AXIS:
        return f"js{int(m.group(1))-1}_ax{AXIS[m.group(2)]}"
    # XInput bouton
    m = re.match(r"xi(\d+)_button(\d+)", inp)
    if m:
        return f"xi{int(m.group(1))-1}_btn{m.group(2)}"
    # XInput axe
    XI = {"thumblx":0,"thumbly":1,"thumbrx":2,"thumbry":3,"lefttrigger":4,"righttrigger":5}
    m = re.match(r"xi(\d+)_([a-z]+)", inp)
    if m and m.group(2) in XI:
        return f"xi{int(m.group(1))-1}_ax{XI[m.group(2)]}"
    return None


# ── Sources d'entrée (réglage par périphérique) ───────────────────────────────
SOURCE_LABELS = {
    "keyboard": "Clavier",
    "mouse":    "Souris",
    "joystick": "Joystick / HOSAS  (js…)",
    "gamepad":  "Manette  (xi…)",
}
SOURCE_ORDER = ("keyboard", "mouse", "joystick", "gamepad")
SOURCE_SHORT = {"keyboard": "Clavier", "mouse": "Souris",
                "joystick": "Joystick/HOSAS", "gamepad": "Manette"}
SOURCE_DEFAULTS = {"enabled": True, "icue": True, "intensity": 100}
# Périphériques écoutés par défaut (joystick/manette : à activer dans l'onglet)
SOURCE_ENABLED_DEFAULT = {"keyboard": True, "mouse": True, "joystick": False, "gamepad": False}
_MODIFIERS = ("shift", "shift_l", "shift_r", "ctrl_l", "ctrl_r",
              "alt_l", "alt_r", "ctrl", "alt", "cmd", "super")


def binding_source(b: str) -> str:
    """Périphérique d'un binding : mouse_… → souris · js3_… → joystick · xi0_… → manette · sinon clavier."""
    base = (b or "").strip().lower().split(":")[0]
    if base.startswith("mouse_"):
        return "mouse"
    if re.match(r"^js\d+_", base):
        return "joystick"
    if re.match(r"^xi\d+_", base):
        return "gamepad"
    return "keyboard"


def entry_bindings(entry) -> list:
    """Tous les bindings non vides d'une action (primary, alt1, alt2, alt3…, ancien « alt »)."""
    if isinstance(entry, str):
        vals = [entry]
    elif isinstance(entry, dict):
        vals = [v for v in entry.values() if isinstance(v, str)]
    else:
        vals = []
    out = []
    for v in vals:
        v = v.strip()
        if v and v not in out:
            out.append(v)
    return out


def split_cells(entry) -> dict:
    """Bindings d'une action répartis par périphérique : {source: "b1, b2"}."""
    cells = {s: [] for s in SOURCE_ORDER}
    for b in entry_bindings(entry):
        cells[binding_source(b)].append(b)
    return {s: ", ".join(v) for s, v in cells.items()}


def join_cells(cells: dict) -> dict:
    """Inverse de split_cells : {source: "b1, b2"} → {"primary", "alt1", "alt2", "alt3"…}."""
    values = []
    for s in SOURCE_ORDER:
        for b in re.split(r"[,;]", cells.get(s) or ""):
            b = b.strip()
            if b and b not in values:
                values.append(b)
    n = max(3, len(values))
    names = ["primary", "alt1", "alt2"] + [f"alt{i}" for i in range(3, n)]
    return {name: (values[i] if i < len(values) else "") for i, name in enumerate(names)}


def migrate_source_settings(cfg: dict) -> dict:
    """Complète/convertit source_settings. v0.2a {haptic,icue,intensity} → {enabled,icue,intensity}.
    Un périphérique qui possède déjà des bindings est activé d'office."""
    ss = cfg.get("source_settings")
    if not isinstance(ss, dict):
        ss = {}
        cfg["source_settings"] = ss
    used = {binding_source(b) for entry in (cfg.get("keybinds") or {}).values()
            for b in entry_bindings(entry)}
    for s in SOURCE_ORDER:
        d = ss.get(s)
        if not isinstance(d, dict):
            d = {}
            ss[s] = d
        if "haptic" in d:                       # ancienne case « Vibration » → intensité 0
            if not d.pop("haptic"):
                d["intensity"] = 0
        if "enabled" not in d:
            d["enabled"] = bool(SOURCE_ENABLED_DEFAULT[s] or s in used)
        d.setdefault("icue", True)
        d.setdefault("intensity", 100)
    return cfg


def effective_keybinds(keybinds: dict, source_settings: dict) -> dict:
    """Bindings réellement écoutés : ceux des périphériques désactivés sont retirés
    (ils restent dans la config et reviennent si on réactive le périphérique)."""
    ss = source_settings or {}

    def _on(s):
        d = ss.get(s)
        return bool(d.get("enabled", SOURCE_ENABLED_DEFAULT[s])) if isinstance(d, dict) \
            else SOURCE_ENABLED_DEFAULT[s]

    out = {}
    for action, entry in (keybinds or {}).items():
        if isinstance(entry, str):
            entry = {"primary": entry}
        if not isinstance(entry, dict):
            continue
        out[action] = {k: (v if (not v.strip() or _on(binding_source(v))) else "")
                       for k, v in entry.items() if isinstance(v, str)}
    return out


# ── Capture d'un bouton / axe de manette ou joystick (bouton "Rec") ──────────
# Indépendant du thread de polling de KeyHook : fonctionne même si aucun
# binding joystick n'existe encore. Windows uniquement (retourne None ailleurs).
_XI_BTN_MASK = [
    0x1000, 0x2000, 0x4000, 0x8000,  # A B X Y  (btns 0-3)
    0x0100, 0x0200,                   # LB RB    (4-5)
    0x0020, 0x0010,                   # Back Start (6-7)
    0x0040, 0x0080,                   # LS RS    (8-9)
    0x0001, 0x0002, 0x0004, 0x0008,  # DPAD     (10-13)
]


class _XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons",      ctypes.c_ushort),
        ("bLeftTrigger",  ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte),
        ("sThumbLX",      ctypes.c_short),
        ("sThumbLY",      ctypes.c_short),
        ("sThumbRX",      ctypes.c_short),
        ("sThumbRY",      ctypes.c_short),
    ]


class _XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", _XINPUT_GAMEPAD)]


class _JOYINFOEX(ctypes.Structure):
    _fields_ = [
        ("dwSize",         ctypes.c_uint),
        ("dwFlags",        ctypes.c_uint),
        ("dwXpos",         ctypes.c_uint),
        ("dwYpos",         ctypes.c_uint),
        ("dwZpos",         ctypes.c_uint),
        ("dwRpos",         ctypes.c_uint),
        ("dwUpos",         ctypes.c_uint),
        ("dwVpos",         ctypes.c_uint),
        ("dwButtons",      ctypes.c_uint),
        ("dwButtonNumber", ctypes.c_uint),
        ("dwPOV",          ctypes.c_uint),
        ("dwReserved1",    ctypes.c_uint),
        ("dwReserved2",    ctypes.c_uint),
    ]


_JOY_API: dict = {}


def _joy_load_api() -> dict:
    """Charge (une seule fois) XInput et WinMM. {} si indisponible."""
    if _JOY_API or os.name != "nt":
        return _JOY_API
    xinput = winmm = None
    for dll in ("xinput1_4", "xinput9_1_0"):
        try:
            xinput = getattr(ctypes.windll, dll)
            break
        except Exception:
            xinput = None
    try:
        winmm = ctypes.windll.winmm
    except Exception:
        winmm = None
    _JOY_API.update({"xinput": xinput, "winmm": winmm})
    return _JOY_API


def _joy_read_states() -> dict:
    """
    État de toutes les manettes XInput (xi0-3) et joysticks WinMM (js0-15) connectés.
    Retourne {(prefixe, index): (bitmask_boutons, [axes -1..1])}.
    L'ordre place les xi avant les js : une manette Xbox vue des deux côtés
    est donc enregistrée en xi (le binding le plus précis).
    """
    states: dict = {}
    api = _joy_load_api()
    xi, mm = api.get("xinput"), api.get("winmm")
    if xi:
        for i in range(4):
            st = _XINPUT_STATE()
            try:
                if xi.XInputGetState(i, ctypes.byref(st)) != 0:
                    continue
            except Exception:
                continue
            gp = st.Gamepad
            mask = 0
            for bit, m in enumerate(_XI_BTN_MASK):
                if gp.wButtons & m:
                    mask |= (1 << bit)
            axes = [max(-1.0, gp.sThumbLX / 32767.0), max(-1.0, gp.sThumbLY / 32767.0),
                    max(-1.0, gp.sThumbRX / 32767.0), max(-1.0, gp.sThumbRY / 32767.0),
                    gp.bLeftTrigger / 255.0, gp.bRightTrigger / 255.0]
            states[("xi", i)] = (mask, axes)
    if mm:
        for i in range(16):
            ji = _JOYINFOEX()
            ji.dwSize = ctypes.sizeof(_JOYINFOEX)
            ji.dwFlags = 0xFF  # JOY_RETURNALL
            try:
                if mm.joyGetPosEx(i, ctypes.byref(ji)) != 0:
                    continue
            except Exception:
                continue
            axes = [(v / (65535 / 2.0)) - 1.0
                    for v in (ji.dwXpos, ji.dwYpos, ji.dwZpos,
                              ji.dwRpos, ji.dwUpos, ji.dwVpos)]
            states[("js", i)] = (ji.dwButtons & 0xFFFFFFFF, axes)
    return states


def _joy_detect(states: dict, base: dict, axis_delta: float = 0.6):
    """
    Compare l'état courant à la base et renvoie le premier binding détecté :
      bouton nouvellement pressé  → 'js1_btn7' / 'xi0_btn5'
      axe déplacé de >= axis_delta → 'js0_ax2>0.4' / 'xi0_ax4>0.6' / 'js0_ax1<-0.6'
    `base` est mis à jour (nouveaux devices, boutons relâchés → re-détectables).
    Les boutons déjà enfoncés au démarrage de la capture sont ignorés.
    """
    for key, (mask, axes) in states.items():
        pfx, idx = key
        if key not in base:
            base[key] = [mask, list(axes)]
            continue
        held, ax0 = base[key]
        held &= mask
        base[key][0] = held
        new = mask & ~held
        if new:
            bit = (new & -new).bit_length() - 1
            return f"{pfx}{idx}_btn{bit}"
        for ai, v in enumerate(axes):
            if ai < len(ax0) and abs(v - ax0[ai]) >= axis_delta:
                sign = ">" if v > ax0[ai] else "<"
                thr = round(ax0[ai] + (axis_delta if sign == ">" else -axis_delta), 2)
                return f"{pfx}{idx}_ax{ai}{sign}{thr}"
    return None


def capture_joystick_binding(stop, timeout: float = 10.0, reader=None, poll: float = 0.02,
                             prefixes=None):
    """
    Bloque jusqu'au premier bouton/axe actionné sur une manette ou un joystick,
    ou jusqu'à `stop` (threading.Event) / `timeout`. Retourne le binding ou None.
    `reader` permet d'injecter une source d'états (tests).
    """
    reader = reader or _joy_read_states

    def _only(states):                         # ne garde que le type demandé (js / xi)
        return {k: v for k, v in states.items() if prefixes is None or k[0] in prefixes}

    try:
        first = _only(reader())
    except Exception as e:
        log.warning(f"Rec manette/joystick indisponible : {e}")
        return None
    if not first:
        log.info("Rec : aucune manette/joystick détecté (clavier uniquement)")
        return None
    base = {k: [m, list(a)] for k, (m, a) in first.items()}
    log.info("Rec : écoute de " + ", ".join(f"{p}{i}" for p, i in first) + " …")
    t0 = time.monotonic()
    while not stop.is_set() and (time.monotonic() - t0) < timeout:
        try:
            res = _joy_detect(_only(reader()), base)
        except Exception as e:
            log.warning(f"Rec manette/joystick : {e}")
            return None
        if res:
            return res
        time.sleep(poll)
    return None


def capture_keyboard_binding(stop, timeout: float = 10.0, normalize=None):
    """Rec clavier : renvoie la combinaison (modificateurs d'abord) une fois toutes les touches relâchées."""
    try:
        from pynput import keyboard as _kb
    except Exception as e:
        log.warning(f"Rec clavier indisponible : {e}")
        return None
    norm = normalize or KeyHook._normalize_key
    captured, held, result = [], set(), []

    def _on_press(k):
        nk = norm(k)
        if nk:
            held.add(nk)
            if nk not in captured:
                captured.append(nk)

    def _on_release(k):
        nk = norm(k)
        held.discard(nk)
        if captured and not held:
            mods = [c for c in captured if c in _MODIFIERS]
            rest = [c for c in captured if c not in _MODIFIERS]
            result.append("+".join(mods + rest))
            stop.set()

    lst = _kb.Listener(on_press=_on_press, on_release=_on_release)
    lst.start()
    try:
        stop.wait(timeout)
    finally:
        lst.stop()
    return result[0] if result else None


def capture_mouse_binding(stop, timeout: float = 10.0):
    """Rec souris : premier bouton enfoncé → mouse_left / mouse_right / mouse_middle / mouse_x1…"""
    try:
        from pynput import mouse as _ms
    except Exception as e:
        log.warning(f"Rec souris indisponible : {e}")
        return None
    result = []

    def _on_click(x, y, button, pressed):
        if pressed:
            result.append(f"mouse_{getattr(button, 'name', str(button))}")
            stop.set()
            return False

    lst = _ms.Listener(on_click=_on_click)
    lst.start()
    try:
        stop.wait(timeout)
    finally:
        lst.stop()
    return result[0] if result else None


class _JOYCAPSW(ctypes.Structure):
    """Capacités d'un joystick WinMM (joyGetDevCapsW) : nom du produit, nb de boutons/axes."""
    _fields_ = [
        ("wMid", ctypes.c_ushort), ("wPid", ctypes.c_ushort),
        ("szPname", ctypes.c_wchar * 32),
        ("wXmin", ctypes.c_uint), ("wXmax", ctypes.c_uint),
        ("wYmin", ctypes.c_uint), ("wYmax", ctypes.c_uint),
        ("wZmin", ctypes.c_uint), ("wZmax", ctypes.c_uint),
        ("wNumButtons", ctypes.c_uint),
        ("wPeriodMin", ctypes.c_uint), ("wPeriodMax", ctypes.c_uint),
        ("wRmin", ctypes.c_uint), ("wRmax", ctypes.c_uint),
        ("wUmin", ctypes.c_uint), ("wUmax", ctypes.c_uint),
        ("wVmin", ctypes.c_uint), ("wVmax", ctypes.c_uint),
        ("wCaps", ctypes.c_uint), ("wMaxAxes", ctypes.c_uint),
        ("wNumAxes", ctypes.c_uint), ("wMaxButtons", ctypes.c_uint),
        ("szRegKey", ctypes.c_wchar * 32),
        ("szOEMVxD", ctypes.c_wchar * 260),
    ]


def describe_joysticks() -> list:
    """Manettes XInput (xi0-3) et joysticks WinMM (js0-15) branchés, avec leur nom si disponible.
    [{"id": "js1", "kind": "joystick"|"gamepad", "name": str, "buttons": int|None, "axes": int|None}]"""
    out = []
    for (pfx, idx) in list(_joy_read_states().keys()):
        d = {"id": f"{pfx}{idx}", "kind": "gamepad" if pfx == "xi" else "joystick",
             "name": "", "buttons": None, "axes": None}
        if pfx == "xi":
            d["name"] = "Manette XInput"
        else:
            try:
                mm = _joy_load_api().get("winmm")
                caps = _JOYCAPSW()
                if mm and mm.joyGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                    d["name"] = (caps.szPname or "").strip()
                    d["buttons"] = int(caps.wNumButtons)
                    d["axes"] = int(caps.wNumAxes)
            except Exception:
                pass
            d["name"] = d["name"] or "Joystick"
        out.append(d)
    return out


def format_joysticks(devs: list) -> str:
    if not devs:
        return "Aucun joystick ni manette détecté."
    parts = []
    for d in devs:
        extra = ""
        if d.get("buttons") is not None:
            extra = f" ({d['buttons']} boutons, {d['axes']} axes)"
        parts.append(f"{d['id']} : {d['name']}{extra}")
    return "Détectés : " + "  ·  ".join(parts)


# ── Keyboard / Mouse Hook ──────────────────────────────────────────────────────
class KeyHook:
    """
    Écoute clavier, souris, joystick et manette.
    Keybinds : {event_id: {"primary": "<binding>", "alt": "<binding>"}}
    Joystick via pygame polling, kb/mouse via pynput.
    """
    HOLD_EVENTS  = {"afterburner", "fire"}
    PRESS_EVENTS = {"quantum_drive", "landing_gear", "engine_start"}
    JS_POLL_HZ   = 60

    def __init__(self, callback: Callable[[str, bool], None], keybinds: dict):
        self._callback = callback
        self._keybinds = keybinds
        self._key_listener  = None
        self._mouse_listener = None
        self._js_thread: Optional[threading.Thread] = None
        self._running = False

        self._key_map:    dict[str, str] = {}
        self._mouse_map:  dict[str, str] = {}
        self._last_mouse_fire: dict[str, float] = {}
        self._js_btn_map: dict[tuple, str] = {}
        self._js_ax_map:  list = []
        self._ax_held:    dict[tuple, bool] = {}
        self._js_btn_prev: dict[tuple, bool] = {}
        self._combo_map:  dict[frozenset, str] = {}   # frozenset(keys) → event_id
        self._long_map:   dict[str, tuple] = {}        # key → (event_id, thresh_s)
        self._pressed_keys: set = set()                # touches actuellement enfoncées
        self._long_timers: dict[str, float] = {}       # key → press_time
        self._ignored_at: dict[str, float] = {}        # source → dernier log « entrée ignorée »
        self._build_maps()

    def _build_maps(self):
        """
        Construit les maps de dispatch depuis les keybinds config.
        Formats supportés :
          Simple     : "shift", "b", "mouse_left", "js0_btn4"
          Combo      : "ctrl+shift", "alt+b", "ctrl+alt+f"
          Long press : "r:long" (défaut 0.4s), "b:long:0.6" (seuil custom)
        """
        self._key_map.clear(); self._mouse_map.clear()
        self._js_btn_map.clear(); self._js_ax_map.clear()
        self._combo_map.clear(); self._long_map.clear()

        for event_id, binding in self._keybinds.items():
            if isinstance(binding, str):
                binding = {"primary": binding, "alt1": "", "alt2": ""}
            # tous les slots (primary, alt1, alt2, alt3…, ancien « alt »)
            slots = [v for v in binding.values() if isinstance(v, str)]
            for b in slots:
                b = b.strip()
                if not b:
                    continue
                self._register_binding(b, event_id)

    def _register_binding(self, b: str, event_id: str):
        """Route un binding vers la bonne map."""
        # Long press : "key:long" ou "key:long:0.6"
        long_thresh = None
        if ":long" in b:
            parts = b.split(":")
            b = parts[0].strip()
            try:
                long_thresh = float(parts[2]) if len(parts) > 2 else 0.4
            except (ValueError, IndexError):
                long_thresh = 0.4
            self._long_map[b.lower()] = (event_id, long_thresh)
            return

        # Combo clavier : "ctrl+shift", "alt+b"
        if "+" in b and not b.startswith("js") and not b.startswith("xi") and not b.startswith("mouse"):
            keys = [k.strip().lower() for k in b.split("+")]
            # Stocker sous la forme (frozenset_modifiers, main_key) → event_id
            *mods, main = keys
            self._combo_map[frozenset(mods + [main])] = event_id
            return

        # Souris
        if b.startswith("mouse_"):
            self._mouse_map[b] = event_id
            return
        # Joystick bouton
        m = re.match(r"js(\d+)_btn(\d+)", b)
        if m:
            self._js_btn_map[(int(m.group(1)), int(m.group(2)))] = event_id
            return
        # XInput bouton
        m = re.match(r"xi(\d+)_btn(\d+)", b)
        if m:
            self._js_btn_map[(int(m.group(1))+100, int(m.group(2)))] = event_id
            return
        # Axe joystick/xi
        m = re.match(r"([jx][si])(\d+)_ax(\d+)([><])([\-\d.]+)", b)
        if m:
            pfx,dev,ax,sign,thresh = m.groups()
            di = int(dev)+(100 if pfx=="xi" else 0)
            self._js_ax_map.append((di,int(ax),sign,float(thresh),event_id))
            self._ax_held[(di,int(ax),sign)] = False
            return
        # Clavier simple
        self._key_map[b.lower()] = event_id

    @staticmethod
    def _sc_is_foreground() -> bool:
        """
        Retourne True si StarCitizen.exe est la fenêtre au premier plan.
        Utilise l'API Win32 via ctypes — pas de dépendance supplémentaire.
        """
        try:
            import ctypes
            import ctypes.wintypes
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                return False
            pid = ctypes.wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            # Ouvrir le process pour lire son nom
            PROCESS_QUERY_LIMITED = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid.value)
            if not h:
                return False
            buf = ctypes.create_unicode_buffer(260)
            size = ctypes.wintypes.DWORD(260)
            ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            ctypes.windll.kernel32.CloseHandle(h)
            exe = buf.value.lower()
            return "starcitizen" in exe
        except Exception:
            return True  # En cas d'erreur → ne pas bloquer

    def start(self):
        self._running = True
        try:
            from pynput import keyboard, mouse

            def on_press(key):
                k = self._normalize_key(key)
                if not k:
                    return
                sc_fg = self._sc_is_foreground()

                # Toujours tracked (pour les combos + long + release hors focus)
                self._pressed_keys.add(k)

                if not sc_fg:
                    return

                # ── Long press : démarrer le timer ────────────────────────
                if k in self._long_map:
                    self._long_timers[k] = time.monotonic()

                # ── Combo : vérifier si un combo est complet ──────────────
                for combo_keys, event_id in self._combo_map.items():
                    if combo_keys <= self._pressed_keys:  # sous-ensemble pressé
                        self._callback(event_id, True, "keyboard")
                        return

                # ── Simple ────────────────────────────────────────────────
                if k in self._key_map:
                    event_id = self._key_map[k]
                    self._callback(event_id, True, "keyboard")

            def on_release(key):
                k = self._normalize_key(key)
                if not k:
                    return
                sc_fg = self._sc_is_foreground()

                # ── Long press : vérifier durée au relâchement ─────────────
                if k in self._long_map:
                    press_time = self._long_timers.pop(k, None)
                    if press_time is not None:
                        held = time.monotonic() - press_time
                        event_id, thresh = self._long_map[k]
                        if held >= thresh and sc_fg:
                            self._callback(event_id, True, "keyboard")
                            # Pour les hold events, on envoie aussi le release
                            if event_id in self.HOLD_EVENTS:
                                self._callback(event_id, False, "keyboard")

                self._pressed_keys.discard(k)

                # ── Release hold events (même hors focus) ─────────────────
                if k in self._key_map:
                    event_id = self._key_map[k]
                    if event_id in self.HOLD_EVENTS:
                        self._callback(event_id, False, "keyboard")
                for combo_keys, event_id in self._combo_map.items():
                    if event_id in self.HOLD_EVENTS and k in combo_keys:
                        self._callback(event_id, False, "keyboard")

            def on_click(x, y, button, pressed):
                if not self._sc_is_foreground():
                    return
                btn_name = f"mouse_{button.name}"
                if btn_name in self._mouse_map:
                    event_id = self._mouse_map[btn_name]
                    # Fire held tracking pour le reloop
                    if event_id == "fire":
                        self._fire_held = pressed
                    self._callback(event_id, pressed, "mouse")

            self._key_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            self._mouse_listener = mouse.Listener(on_click=on_click)
            self._key_listener.start()
            self._mouse_listener.start()
            log.info("KeyHook started (SC foreground guard active)")

        except ImportError:
            log.error("pynput not available — keyboard/mouse hooks disabled")
        except Exception as e:
            log.error(f"KeyHook start error: {e}")

        # Thread polling joystick (indépendant de pynput). Redémarré à chaud par
        # HapticController._apply_keybinds() dès qu'un binding joystick/manette devient actif.
        if not self.ensure_polling():
            if not (self._js_btn_map or self._js_ax_map):
                log.info("No joystick bindings — polling skipped")

    def ensure_polling(self) -> bool:
        """Démarre le thread de lecture joystick/manette si des bindings sont à écouter.
        Renvoie True si un thread vient d'être démarré."""
        if not (self._js_btn_map or self._js_ax_map):
            return False
        if not self._running:
            return False                       # KeyHook.start() s'en chargera
        if self._js_thread is not None and self._js_thread.is_alive():
            return False
        self._js_thread = threading.Thread(target=self._joystick_poll, daemon=True, name="JSPoll")
        self._js_thread.start()
        log.info(f"Joystick polling: {len(self._js_btn_map)} btn, {len(self._js_ax_map)} axes")
        return True

    def _note_ignored(self, source: str, event_id: str):
        """Trace (au plus 1 fois / 5 s / périphérique) une entrée reçue mais ignorée hors du jeu."""
        now = time.monotonic()
        if now - self._ignored_at.get(source, 0.0) < 5.0:
            return
        self._ignored_at[source] = now
        log.info(f"Entrée {source} « {event_id} » reçue mais ignorée : "
                 f"Star Citizen n'est pas la fenêtre au premier plan")

    def _joystick_poll(self):
        """
        Poll joystick/manette via ctypes Windows (XInput + WinMM joyGetPosEx).
        Aucune dépendance externe — fonctionne sur Python 3.8 à 3.13+.
        XInput  : manettes Xbox, tout périphérique XInput (idx 0-3, préfixe xi)
        WinMM   : joysticks DirectInput legacy (idx 0-15, préfixe js)
        """
        import ctypes
        import ctypes.wintypes

        # ── XInput structs ────────────────────────────────────────────────
        class XINPUT_GAMEPAD(ctypes.Structure):
            _fields_ = [
                ("wButtons",      ctypes.c_ushort),
                ("bLeftTrigger",  ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX",      ctypes.c_short),
                ("sThumbLY",      ctypes.c_short),
                ("sThumbRX",      ctypes.c_short),
                ("sThumbRY",      ctypes.c_short),
            ]
        class XINPUT_STATE(ctypes.Structure):
            _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", XINPUT_GAMEPAD)]

        # ── WinMM struct (joyGetPosEx) ─────────────────────────────────────
        class JOYINFOEX(ctypes.Structure):
            _fields_ = [
                ("dwSize",      ctypes.c_uint),
                ("dwFlags",     ctypes.c_uint),
                ("dwXpos",      ctypes.c_uint),
                ("dwYpos",      ctypes.c_uint),
                ("dwZpos",      ctypes.c_uint),
                ("dwRpos",      ctypes.c_uint),
                ("dwUpos",      ctypes.c_uint),
                ("dwVpos",      ctypes.c_uint),
                ("dwButtons",   ctypes.c_uint),
                ("dwButtonNumber", ctypes.c_uint),
                ("dwPOV",       ctypes.c_uint),
                ("dwReserved1", ctypes.c_uint),
                ("dwReserved2", ctypes.c_uint),
            ]
        JOY_RETURNALL = 0xFF
        JOY_AXIS_MAX  = 65535

        # ── Charger les DLLs ───────────────────────────────────────────────
        try:
            xinput = ctypes.windll.xinput1_4
        except OSError:
            try:
                xinput = ctypes.windll.xinput9_1_0
            except OSError:
                xinput = None
                log.warning("XInput DLL non trouvée — manettes Xbox désactivées")
        try:
            winmm = ctypes.windll.winmm
        except OSError:
            winmm = None
            log.warning("WinMM non trouvée — joysticks DirectInput désactivés")

        # ── XInput : bouton bitmask ────────────────────────────────────────
        XI_BTN_MASK = [
            0x1000, 0x2000, 0x4000, 0x8000,  # A B X Y  (btns 0-3)
            0x0100, 0x0200,                   # LB RB    (4-5)
            0x0020, 0x0010,                   # Back Start (6-7)
            0x0040, 0x0080,                   # LS RS    (8-9)
            0x0001, 0x0002, 0x0004, 0x0008,  # DPAD     (10-13)
        ]

        def xi_axis(gp: XINPUT_GAMEPAD, ax: int) -> float:
            """Retourne valeur normalisée -1.0..1.0 pour un axe XInput."""
            raw = [gp.sThumbLX, gp.sThumbLY, gp.sThumbRX, gp.sThumbRY,
                   gp.bLeftTrigger, gp.bRightTrigger]
            if ax < 4:
                return max(-1.0, raw[ax] / 32767.0)
            else:
                return raw[ax] / 255.0  # triggers 0..1

        def winmm_axis(ji: JOYINFOEX, ax: int) -> float:
            """Retourne valeur normalisée -1.0..1.0 pour un axe WinMM."""
            raw = [ji.dwXpos, ji.dwYpos, ji.dwZpos,
                   ji.dwRpos, ji.dwUpos, ji.dwVpos]
            if ax >= len(raw):
                return 0.0
            return (raw[ax] / (JOY_AXIS_MAX / 2.0)) - 1.0

        log.info("Joystick polling started (ctypes XInput + WinMM, no pygame)")
        try:
            log.info("Périphériques détectés : " + format_joysticks(describe_joysticks()))
        except Exception as _e:
            log.debug(f"describe_joysticks : {_e}")
        interval = 1.0 / self.JS_POLL_HZ

        while self._running:
            if not (self._js_btn_map or self._js_ax_map):
                time.sleep(0.25)               # aucun binding actif : on attend sans interroger les périphériques
                continue
            sc_fg = self._sc_is_foreground()

            # ── XInput (préfixe xi, dev_idx >= 100) ──────────────────────
            if xinput:
                for xi_dev in range(4):
                    state = XINPUT_STATE()
                    if xinput.XInputGetState(xi_dev, ctypes.byref(state)) != 0:
                        continue  # contrôleur non connecté
                    gp = state.Gamepad
                    map_dev = xi_dev + 100

                    # Boutons XInput
                    for (dev_idx, btn_idx), event_id in self._js_btn_map.items():
                        if dev_idx != map_dev or btn_idx >= len(XI_BTN_MASK):
                            continue
                        pressed = bool(gp.wButtons & XI_BTN_MASK[btn_idx])
                        key = (dev_idx, btn_idx)
                        was = self._js_btn_prev.get(key, False)
                        if pressed != was:
                            self._js_btn_prev[key] = pressed
                            if pressed and not sc_fg:
                                self._note_ignored("gamepad", event_id)
                            if sc_fg:
                                self._callback(event_id, pressed, "gamepad")
                            elif not pressed and event_id in self.HOLD_EVENTS:
                                self._callback(event_id, False, "gamepad")

                    # Axes XInput
                    for (dev_idx, ax_idx, sign, thresh, event_id) in self._js_ax_map:
                        if dev_idx != map_dev:
                            continue
                        val = xi_axis(gp, ax_idx)
                        hk = (dev_idx, ax_idx, sign)
                        was = self._ax_held.get(hk, False)
                        active = (sign == ">" and val > thresh) or (sign == "<" and val < thresh)
                        if active != was:
                            self._ax_held[hk] = active
                            if active and not sc_fg:
                                self._note_ignored("gamepad", event_id)
                            if sc_fg or (not active and event_id in self.HOLD_EVENTS):
                                self._callback(event_id, active, "gamepad")

            # ── WinMM / DirectInput (préfixe js, dev_idx 0-15) ───────────
            if winmm:
                for js_dev in range(16):
                    ji = JOYINFOEX()
                    ji.dwSize  = ctypes.sizeof(JOYINFOEX)
                    ji.dwFlags = JOY_RETURNALL
                    if winmm.joyGetPosEx(js_dev, ctypes.byref(ji)) != 0:
                        continue  # joystick non connecté

                    # Boutons WinMM (bitmask 32 bits)
                    for (dev_idx, btn_idx), event_id in self._js_btn_map.items():
                        if dev_idx != js_dev or dev_idx >= 100:
                            continue
                        pressed = bool(ji.dwButtons & (1 << btn_idx))
                        key = (dev_idx, btn_idx)
                        was = self._js_btn_prev.get(key, False)
                        if pressed != was:
                            self._js_btn_prev[key] = pressed
                            if pressed and not sc_fg:
                                self._note_ignored("joystick", event_id)
                            if sc_fg:
                                self._callback(event_id, pressed, "joystick")
                            elif not pressed and event_id in self.HOLD_EVENTS:
                                self._callback(event_id, False, "joystick")

                    # Axes WinMM
                    for (dev_idx, ax_idx, sign, thresh, event_id) in self._js_ax_map:
                        if dev_idx != js_dev or dev_idx >= 100:
                            continue
                        val = winmm_axis(ji, ax_idx)
                        hk = (dev_idx, ax_idx, sign)
                        was = self._ax_held.get(hk, False)
                        active = (sign == ">" and val > thresh) or (sign == "<" and val < thresh)
                        if active != was:
                            self._ax_held[hk] = active
                            if active and not sc_fg:
                                self._note_ignored("joystick", event_id)
                            if sc_fg or (not active and event_id in self.HOLD_EVENTS):
                                self._callback(event_id, active, "joystick")

            time.sleep(interval)

    def stop(self):
        self._running = False
        try:
            if self._key_listener:
                self._key_listener.stop()
            if self._mouse_listener:
                self._mouse_listener.stop()
        except Exception:
            pass

    @staticmethod
    def _normalize_key(key) -> Optional[str]:
        """
        Normalise une touche pynput en string.
        Compatible toutes langues : utilise vk (virtual key code) pour
        les touches sans char (F1-F12, flèches, pavé num, etc.)
        """
        try:
            from pynput.keyboard import Key, KeyCode
            if isinstance(key, Key):
                return key.name.lower()  # ex: f1, space, shift, ctrl_l
            elif isinstance(key, KeyCode):
                if key.char and ord(key.char) >= 32:
                    return key.char.lower()  # lettre/chiffre
                elif key.vk and key.vk >= 32:
                    # Touche sans char : utiliser le vk code
                    # Filtrer VK < 32 (codes de contrôle retournés sous Ctrl)
                    VK_MAP = {
                        112: "f1",  113: "f2",  114: "f3",  115: "f4",
                        116: "f5",  117: "f6",  118: "f7",  119: "f8",
                        120: "f9",  121: "f10", 122: "f11", 123: "f12",
                        37: "left", 38: "up",   39: "right", 40: "down",
                        33: "page_up", 34: "page_down",
                        35: "end",  36: "home",
                        45: "insert", 46: "delete",
                        96: "num_0", 97: "num_1", 98: "num_2",
                        99: "num_3", 100: "num_4", 101: "num_5",
                        102: "num_6", 103: "num_7", 104: "num_8",
                        105: "num_9",
                        106: "num_*", 107: "num_+", 109: "num_-",
                        110: "num_.", 111: "num_/",
                        186: ";", 187: "=", 188: ",", 189: "-",
                        190: ".", 191: "/", 192: "`",
                        219: "[", 220: "\\", 221: "]", 222: "'",
                    }
                    # Ajouter A-Z (VK 65-90) et 0-9 (VK 48-57) dynamiquement
                    for _vk in range(65, 91):  # A-Z
                        VK_MAP[_vk] = chr(_vk + 32)  # minuscule
                    for _vk in range(48, 58):  # 0-9
                        VK_MAP[_vk] = chr(_vk)
                    if key.vk in VK_MAP:
                        return VK_MAP[key.vk]
                    return f"vk_{key.vk}"  # fallback pour touches inconnues
        except Exception:
            pass
        return None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _parse_device_index(dev_string: str, devices: list[dict]) -> Optional[int]:
    """
    Retrouve un périphérique depuis "[3] USB Audio Device", un nom partiel ou un index nu.
    Les index PortAudio CHANGENT quand des périphériques apparaissent/disparaissent
    (casque VR, Voicemeeter…) : "[24]" a désigné l'ampli USB un jour et le casque Oculus le
    lendemain. Quand un nom est fourni, l'index n'est donc accepté que si le nom y correspond ;
    sinon on cherche le nom parmi les périphériques. None si rien ne correspond.
    """
    import re as _re
    text = (dev_string or "").strip()
    m = _re.match(r"^\[(\d+)\]\s*(.*)$", text)
    idx = int(m.group(1)) if m else None
    name = (m.group(2) if m else text).strip("[] ").lower()

    def same(dev_name: str) -> bool:
        d = dev_name.lower()
        return bool(name) and (name == d or name in d or d in name)

    if idx is not None and not name:                       # index nu : « [3] »
        return idx if any(d["index"] == idx for d in devices) else None
    if idx is not None and any(d["index"] == idx and same(d["name"]) for d in devices):
        return idx                                         # index ET nom concordent
    return next((d["index"] for d in devices if same(d["name"])), None)


# ── iCUE Controller ─────────────────────────────────────────────────────────
class iCUEController:
    """
    Contrôle les LEDs Corsair via le SDK iCUE officiel.
    Optionnel : si cuesdk n'est pas installé ou iCUE absent, désactivé silencieusement.
    Les effets sont synchronisés avec les events haptiques.

    Animations disponibles :
      flash  : allume à pleine intensité puis s'éteint brusquement
      fade   : allume puis s'éteint progressivement (fade-out)
      pulse  : allume → éteint → allume → éteint (1 cycle)
      solid  : couleur fixe pendant la durée puis retour au noir
    """

    ANIM_TYPES = ["flash", "fade", "pulse", "solid"]

    def __init__(self, config: dict):
        self._config   = config
        self._sdk      = None
        self._devices  = []
        self._running  = False
        self._anim_queue: queue.Queue = queue.Queue(maxsize=32)
        self._worker_thread: Optional[threading.Thread] = None
        self._cancel_lock = threading.Lock()
        self._current_event: Optional[str] = None   # animation en cours
        self._abort_event: Optional[str] = None     # animation à interrompre
        self._available = False   # True si cuesdk chargé et iCUE connecté

    @property
    def enabled(self) -> bool:
        return self._config.get("icue", {}).get("enabled", True)

    @property
    def available(self) -> bool:
        return self._available

    def start(self):
        """Lance iCUE dans un thread daemon — ne bloque JAMAIS le démarrage."""
        self._running = True
        self._worker_thread = threading.Thread(
            target=self._init_and_run, daemon=True, name="iCUEWorker")
        self._worker_thread.start()

    def _init_and_run(self):
        """
        Thread iCUE.
        CueSdk() bloque sur ce système car la DLL cherche iCUE via le registre.
        On charge la DLL directement avec ctypes pour contourner ce blocage,
        puis on utilise cuesdk normalement une fois que la DLL est prête.
        """
        log.info("iCUE: thread demarre")
        try:
            from cuesdk import (CueSdk, CorsairDeviceFilter,
                                CorsairDeviceType, CorsairError)
            log.info("iCUE: cuesdk importe OK")
        except ImportError:
            log.info("iCUE: cuesdk absent : version sans éclairage iCUE (compile avec BUILD.bat pour l'activer)")
            self._running = False
            return

        # La DLL iCUESDK est embarquée dans le package cuesdk Python.
        # On la localise et on la pré-charge pour débloquer CueSdk().
        import ctypes, os as _os
        dll_loaded = False
        # Recherche dynamique dans le package cuesdk (aucun chemin personnel)
        _dll_candidates = []
        # Recherche dynamique : parcourir sys.path et le dossier cuesdk
        try:
            import cuesdk as _cm
            _mod_dir = _os.path.dirname(_cm.__file__)
            for _root, _dirs, _files in _os.walk(_mod_dir):
                for _f in _files:
                    if _f.lower().endswith('.dll') and 'icue' in _f.lower():
                        _dll_candidates.insert(0, _os.path.join(_root, _f))
        except Exception:
            pass
        # Aussi chercher dans tous les site-packages Python connus
        import sys as _sys2
        for _sp in _sys2.path:
            _candidate = _os.path.join(_sp, "cuesdk", "bin", "iCUESDK.x64_2019.dll")
            if _os.path.exists(_candidate):
                _dll_candidates.insert(0, _candidate)
            _candidate2 = _os.path.join(_sp, "cuesdk", "bin", "iCUESDK.x64.dll")
            if _os.path.exists(_candidate2):
                _dll_candidates.insert(0, _candidate2)

        for _dll in _dll_candidates:
            if not _os.path.exists(_dll):
                continue
            log.info(f"iCUE: DLL candidate: {_dll}")
            try:
                ctypes.CDLL(_dll)
                log.info(f"iCUE: DLL chargee: {_dll}")
                dll_loaded = True
                break
            except Exception as _de:
                log.debug(f"iCUE: DLL load error: {_de}")

        if not dll_loaded:
            log.warning("iCUE: aucune DLL trouvee — tentative CueSdk() sans pre-chargement")

        # CueSdk() dans un thread avec timeout maintenant que la DLL est chargée
        _result = [None]
        _done   = threading.Event()

        def _make():
            try:
                _result[0] = CueSdk()
            except Exception as _e:
                log.warning(f"iCUE: CueSdk() error: {_e}")
            finally:
                _done.set()

        log.info("iCUE: creation CueSdk()...")
        threading.Thread(target=_make, daemon=True, name="CueSdkCreate").start()
        _done.wait(timeout=5.0)

        if _result[0] is None:
            log.warning("iCUE: CueSdk() bloque ou None apres 5s")
            self._running = False
            return

        self._sdk = _result[0]
        log.info(f"iCUE: CueSdk() OK")

        # Connexion — attendre CSS_Connected jusqu'à 30s
        connected = threading.Event()

        def _on_state(evt):
                try:
                    state_str = str(evt.state)
                    state_val = getattr(evt.state, "value", -1)
                    log.info(f"iCUE state: {state_str} val={state_val}")
                    # CSS_Connected = 6, CSS_ConnectionRefused = 4
                    is_connected = (
                        state_val == 6
                        or "CSS_Connected" in state_str
                        or (state_str.strip().isdigit() and int(state_str.strip()) == 6)
                        or ("Connected" in state_str
                            and "Timeout" not in state_str
                            and "Refused" not in state_str
                            and "Dis" not in state_str)
                    )
                    if state_val == 4 or "Refused" in state_str:
                        log.warning("iCUE: REFUSE — autoriser SC 4DX dans iCUE -> Reglages -> SDK")
                        connected.set()
                    elif is_connected:
                        log.info("iCUE: CONNECTE !")
                        connected.set()
                    # Sinon etat intermediaire (Connecting, Timeout) — on attend
                except Exception as _e:
                    log.warning(f"_on_state error: {_e}")
                    connected.set()

        log.info("iCUE: sdk.connect()...")
        try:
            # Passer les détails de session pour apparaître dans iCUE SDK
            try:
                from cuesdk import CorsairSessionDetails
                details = CorsairSessionDetails(
                    client_name="SC 4DX",
                    client_version=CorsairVersion(major=1, minor=0, patch=0),
                    server_version=CorsairVersion(major=0, minor=0, patch=0)
                )
                err = self._sdk.connect(_on_state, details)
                log.info(f"iCUE: connect() avec details = {err}")
            except Exception as _ce:
                log.info(f"iCUE: connect() avec details failed ({_ce}), essai sans details")
                err = self._sdk.connect(_on_state)
                log.info(f"iCUE: connect() = {err}")
        except Exception as _ce:
            log.warning(f"iCUE: connect error: {_ce}")
            self._running = False
            return

        log.info("iCUE: attente CSS_Connected (30s max)...")
        connected.wait(timeout=30.0)

        if not connected.is_set():
            log.warning("iCUE: pas de connexion apres 30s")
            self._running = False
            return

        # Devices
        try:
            time.sleep(0.5)
            devs, err2 = self._sdk.get_devices(
                CorsairDeviceFilter(device_type_mask=CorsairDeviceType.CDT_All)
            )
            log.info(f"iCUE: {len(devs) if devs else 0} device(s)")
            if devs:
                null_id = "{00000000-0000-0000-0000-000000000000}"
                self._devices = [d.device_id for d in devs if str(d.device_id) != null_id]
                self._device_indices = [i for i,d in enumerate(devs) if str(d.device_id) != null_id]
                self._available = bool(self._devices)
                log.info(f"iCUE: devices={self._devices} indices={self._device_indices}")
            else:
                self._available = True  # connecte = on essaie quand meme
        except Exception as _ge:
            log.warning(f"iCUE get_devices: {_ge}")
            self._available = True

        # Ne PAS prendre le contrôle au démarrage — laisser iCUE son profil
        for _did in self._devices:
            try: self._sdk.release_control(_did)
            except Exception: pass
        log.info("iCUE: controle libere au demarrage")


        # Libérer le contrôle au démarrage — laisser iCUE son profil
        for _did in self._devices:
            try: self._sdk.release_control(_did)
            except Exception: pass
        log.info(f"iCUE OK — available={self._available} devices={self._devices}")

        self._worker()

    def stop(self):
        self._running = False
        try:
            self._anim_queue.put_nowait(None)
        except Exception:
            pass
        try:
            if self._sdk:
                self._sdk.disconnect()
        except Exception:
            pass

    def test_trigger(self, event_id: str):
        """Test mode — ignore available/enabled."""
        ev_cfg = self._config.get("icue", {}).get("events", {}).get(event_id)
        log.info(f"iCUE test_trigger: {event_id} ev_cfg={bool(ev_cfg)} running={self._running} available={self._available}")
        if not ev_cfg:
            log.warning(f"iCUE test_trigger: pas de config pour event '{event_id}'")
            return
        if not self._running:
            self._running = True
            if not self._worker_thread or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker, daemon=True, name="iCUEWorker")
                self._worker_thread.start()
        self._enqueue(event_id, ev_cfg)

    # Events répétés (tir en rafale) : un seul en attente à la fois, sinon la
    # file s'accumule et continue de défiler après le relâchement.
    REPEAT_EVENTS = ("fire",)

    def _enqueue(self, event_id: str, ev_cfg: dict):
        with self._cancel_lock:
            if event_id in self.REPEAT_EVENTS and any(
                    m and m[0] == event_id for m in list(self._anim_queue.queue)):
                return                   # déjà un flash de ce type en attente
            if self._abort_event == event_id and self._current_event != event_id:
                self._abort_event = None
        try:
            self._anim_queue.put_nowait((event_id, dict(ev_cfg)))
        except queue.Full:
            pass

    def cancel(self, event_id: str):
        """Arrête immédiatement l'event : vide la file et interrompt l'animation en cours."""
        with self._cancel_lock:
            q = self._anim_queue
            with q.mutex:
                kept = [m for m in q.queue if m is None or m[0] != event_id]
                dropped = len(q.queue) - len(kept)
                q.queue.clear()
                q.queue.extend(kept)
                q.unfinished_tasks = max(0, q.unfinished_tasks - dropped)
                q.not_full.notify_all()
            if self._current_event == event_id:
                self._abort_event = event_id
        log.info(f"iCUE cancel: {event_id}")

    def _wait(self, event_id: str, t: float) -> bool:
        """Attend t secondes. Retourne False si l'animation doit être interrompue."""
        if self._abort_event == event_id:
            return False
        if t > 0:
            time.sleep(t)
        return self._abort_event != event_id

    def trigger(self, event_id: str, force: bool = False):
        """
        Déclenche l'effet lumineux pour un event.
        force=True : contourne le check _available (pour les tests UI).
        """
        if not self.enabled:
            return
        if not self._available and not force:
            return
        ev_cfg = self._config.get("icue", {}).get("events", {}).get(event_id)
        if not ev_cfg:
            return
        if not self._running:
            # Démarrer le worker si pas encore actif (cas test avant connexion)
            self._running = True
            if not self._worker_thread or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker, daemon=True, name="iCUEWorker")
                self._worker_thread.start()
        self._enqueue(event_id, ev_cfg)

    def _release_leds(self):
        """Rend le contrôle LED à iCUE après une animation."""
        if not self._sdk:
            return
        for dev_id in self._devices:
            try:
                self._sdk.release_control(dev_id)
            except Exception:
                pass
        # Invalider le cache pour request_control à la prochaine animation
        if hasattr(self, "_sdk_methods_logged"):
            del self._sdk_methods_logged

    def set_all_leds(self, r: int, g: int, b: int):
        """
        API cuesdk v4 réelle sur ce système :
          get_led_positions(device_id) -> positions avec led_id
          set_led_colors(led_colors=[CorsairLedColor])  — synchrone, stable
        """
        if not self._sdk or not self._available:
            return
        try:
            import cuesdk as _cs
            CorsairLedColor = _cs.CorsairLedColor

            # Cache des positions LED par device
            if not hasattr(self, '_led_pos_cache'):
                self._led_pos_cache = {}
                for dev_id in self._devices:
                    try:
                        res = self._sdk.get_led_positions(device_id=dev_id)
                        positions = res[0] if isinstance(res, tuple) else res
                        if positions:
                            ids = [getattr(p, 'id', getattr(p, 'led_id', None))
                                   for p in positions]
                            self._led_pos_cache[dev_id] = [i for i in ids if i is not None]
                            log.info(f"iCUE: {len(ids)} LED positions pour {dev_id}")

                        else:
                            self._led_pos_cache[dev_id] = []
                            log.info(f"iCUE: get_led_positions {dev_id} vide")
                    except Exception as _pe:
                        log.info(f"iCUE get_led_positions {dev_id}: {_pe}")
                        self._led_pos_cache[dev_id] = []

            # Écrire via set_led_colors par device
            for dev_id in self._devices:
                led_ids = self._led_pos_cache.get(dev_id, [])
                if not led_ids:
                    continue
                colors = []
                for lid in led_ids:
                    try:
                        colors.append(CorsairLedColor(id=lid, r=r, g=g, b=b, a=255))
                    except TypeError:
                        colors.append(CorsairLedColor(id=lid, r=r, g=g, b=b))
                try:
                    self._sdk.set_led_colors(device_id=dev_id, led_colors=colors)
                    log.debug(f"iCUE: {len(colors)} LEDs {dev_id} rgb=({r},{g},{b})")
                except Exception as _se:
                    log.warning(f"iCUE set_led_colors {dev_id}: {_se}")

        except Exception as e:
            log.warning(f"iCUE set_all_leds: {e}")


    def _worker(self):
        """Thread d'animation — gère la queue et joue les effets."""
        STEPS = 30   # frames par animation
        while self._running:
            try:
                msg = self._anim_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                break

            event_id, ev_cfg = msg
            with self._cancel_lock:
                self._current_event = event_id
            r  = int(ev_cfg.get("r", 255))
            g  = int(ev_cfg.get("g", 255))
            b  = int(ev_cfg.get("b", 255))
            anim     = ev_cfg.get("anim", "flash")
            duration = float(ev_cfg.get("duration", 0.3))
            step_t   = duration / STEPS
            log.info(f"iCUE anim: {event_id} {anim} rgb=({r},{g},{b}) dur={duration}s")

            log.info(f"iCUE: debut anim {event_id} ({anim}) rgb=({r},{g},{b})")
            # Prendre le contrôle avant l'animation
            try:
                from cuesdk import CorsairAccessLevel
                _al = getattr(CorsairAccessLevel, "ExclusiveLightingControl",
                              getattr(CorsairAccessLevel, "CAL_ExclusiveLightingControl", 1))
            except Exception:
                _al = 1
            for _did in self._devices:
                try: self._sdk.request_control(_did, _al)
                except Exception: pass
            try:
                self._sdk.set_layer_priority(priority=255)
            except Exception: pass
            try:
                if anim == "flash":
                    # Allume à pleine intensité, éteint d'un coup à mi-durée
                    for i in range(STEPS):
                        factor = 1.0 if i < STEPS // 2 else 0.0
                        self.set_all_leds(
                            int(r * factor), int(g * factor), int(b * factor))
                        if not self._wait(event_id, step_t):
                            break

                elif anim == "fade":
                    # Allume immédiatement, fade-out progressif
                    for i in range(STEPS):
                        factor = 1.0 - (i / STEPS)
                        self.set_all_leds(
                            int(r * factor), int(g * factor), int(b * factor))
                        if not self._wait(event_id, step_t):
                            break

                elif anim == "pulse":
                    # Monté rapide + descente
                    half = STEPS // 2
                    for i in range(STEPS):
                        factor = (i / half) if i < half else (2.0 - i / half)
                        factor = max(0.0, min(1.0, factor))
                        self.set_all_leds(
                            int(r * factor), int(g * factor), int(b * factor))
                        if not self._wait(event_id, step_t):
                            break

                elif anim == "solid":
                    # Couleur fixe pendant toute la durée
                    self.set_all_leds(r, g, b)
                    self._wait(event_id, duration)

                # Éteindre à la fin
                self.set_all_leds(0, 0, 0)
                # Rendre le contrôle à iCUE
                self._release_leds()

            except Exception as e:
                log.warning(f"iCUE anim error [{event_id}]: {e}", exc_info=True)
                self._release_leds()
            finally:
                with self._cancel_lock:
                    if self._abort_event == event_id:
                        self._abort_event = None
                    self._current_event = None

    def update_config(self, new_config: dict):
        self._config = new_config
        save_config(new_config)


# ── Haptic Controller ──────────────────────────────────────────────────────────
class HapticController:
    """
    Orchestre LogWatcher, KeyHook et AudioDeviceManager.
    Gère les états (engine_idle loop, afterburner hold, etc.).
    """
    def __init__(self, config: dict):
        self._config = config
        self._sc_in_game = False
        self._running = False      # True entre start() et stop() (lu par la boucle du tir)
        self._audio  = AudioDeviceManager()
        self._icue   = iCUEController(config)
        self._log_watcher = LogWatcher(self._on_log_event)
        self._telemetry = TelemetryService(config, self._on_telemetry_event,
                                           self._on_telemetry_ingame, self._on_telemetry_flags)
        self._in_vehicle = False       # assis dans un véhicule (télémétrie)
        self._tm_boost = False         # post-combustion engagée (télémétrie)
        self._tm_engines = False       # moteurs allumés (télémétrie)
        self._in_quantum = False       # voyage quantique en cours (télémétrie)
        self._fire_ok = True           # tir utile (SCM, armes, train rentré, pilote/tourelle) — télémétrie
        self._key_hook = KeyHook(self._on_key_event, effective_keybinds(
            config.get("keybinds", {}), config.get("source_settings")))

        # State
        self._engine_on = False
        self._ab_active = False
        self._qd_active = False
        self._idle_thread: Optional[threading.Thread] = None
        self._idle_running = False
        self._ab_thread: Optional[threading.Thread] = None
        self._ab_running = False

        # Cooldowns anti-spam (event_id → last_time)
        self._last_fire: dict[str, float] = {}
        self._fire_cooldowns = {
            "fire":           0.06,
            "kill":           0.5,
            "death":          1.0,
            "ship_destroyed": 1.0,
            "explosion":      0.3,
            "engine_start":   1.0,
            "landing_gear":   0.8,
            "quantum_drive":  1.5,
            "engine_stop":    1.0,
            "quantum_exit":   1.5,
            "hit": 0.35, "shield_down": 1.5, "missile_lock": 2.0, "missile_incoming": 1.5,
            "g_force": 2.0, "countermeasure": 0.25, "touchdown": 1.0,
        }

    @property
    def events_enabled(self) -> dict:
        return self._config.get("events_enabled", {})

    def start(self):
        self._running = True
        self._audio.start(
            device_name=self._config.get("audio_device", ""),
            master_vol=self._config.get("master_volume", 0.8),
            usb_detection=self._config.get("usb_detection", True),
            audio_mode=self._config.get("audio_mode", "usb"),
        )
        src = self._config.get("event_source", "telemetry")
        use_log = src in ("gamelog", "both")
        if src in ("telemetry", "both"):
            if not self._telemetry.start():
                log.warning("Télémétrie indisponible (grpcio/protobuf absents) → repli sur Game.log")
                use_log = True
        if use_log:
            self._log_watcher.start(self._config.get("log_path", ""))
        else:
            log.info("Source des events : télémétrie gRPC (Game.log non lu)")
        self._icue.start()

        # Auto-remplir les bindings depuis actionmaps.xml
        self._sync_actionmaps()

        self._key_hook.start()
        # Idle moteur démarré uniquement sur allumage (touche engine_start)
        # pas au lancement de l'app — évite vibration persistante indésirable
        log.info("HapticController started")

    def _apply_keybinds(self):
        """Pousse les bindings des périphériques ACTIVÉS vers le KeyHook et (re)démarre,
        si besoin, la lecture des joysticks/manettes — sans redémarrer l'application."""
        kh = getattr(self, "_key_hook", None)
        if kh is None:
            return
        kh._keybinds = effective_keybinds(self._config.get("keybinds", {}),
                                          self._config.get("source_settings"))
        kh._build_maps()
        kh.ensure_polling()

    def _sync_actionmaps(self):
        """Parse actionmaps.xml et complète les bindings vides sans écraser les manuels."""
        detected = parse_actionmaps(self._config.get("actionmaps_path", ""))
        if not detected:
            return
        kb = self._config.setdefault("keybinds", {})
        changed = False
        for event_id, new_b in detected.items():
            cur = kb.get(event_id, {"primary": "", "alt": ""})
            if isinstance(cur, str):
                cur = {"primary": cur, "alt": ""}
            if not cur.get("primary") and new_b.get("primary"):
                cur["primary"] = new_b["primary"]; changed = True
                log.info(f"AM auto primary [{event_id}]: {new_b['primary']}")
            if not cur.get("alt") and new_b.get("alt"):
                cur["alt"] = new_b["alt"]; changed = True
                log.info(f"AM auto alt [{event_id}]: {new_b['alt']}")
            kb[event_id] = cur
        if changed:
            self._apply_keybinds()
            save_config(self._config)
            log.info("ActionMaps synced")

    def stop(self):
        self._running = False
        self._fire_held = False
        try:
            self._icue.cancel("fire")
        except Exception:
            pass
        self._idle_running = False
        self._ab_running = False
        self._audio.stop()
        self._icue.stop()
        self._log_watcher.stop()
        self._telemetry.stop()
        self._key_hook.stop()
        log.info("HapticController stopped")

    def get_event_def(self, event_id: str) -> dict:
        """
        Retourne la définition haptique effective pour un event,
        en appliquant les overrides de config sur les defaults HAPTIC_EVENTS.
        """
        import copy
        base = copy.deepcopy(HAPTIC_EVENTS.get(event_id, {}))
        overrides = self._config.get("haptic_overrides", {}).get(event_id, {})
        for layer_idx_str, layer_ov in overrides.items():
            idx = int(layer_idx_str)
            if idx < len(base.get("layers", [])):
                base["layers"][idx].update(layer_ov)
        return base

    def set_haptic_override(self, event_id: str, layer_idx: int, key: str, value):
        """Modifie un paramètre d'un layer haptique et sauvegarde."""
        overrides = self._config.setdefault("haptic_overrides", {})
        ev_ov = overrides.setdefault(event_id, {})
        lyr_ov = ev_ov.setdefault(str(layer_idx), {})
        lyr_ov[key] = value
        save_config(self._config)

    def reset_haptic_override(self, event_id: str):
        """Réinitialise les overrides d'un event aux valeurs par défaut."""
        self._config.get("haptic_overrides", {}).pop(event_id, None)
        save_config(self._config)

    def trigger(self, event_id: str):
        """Déclenche manuellement un event (UI / test)."""
        self._fire_event(event_id)

    def _src_cfg(self, source: Optional[str]) -> dict:
        """Réglages iCUE / intensité de vibration du périphérique d'origine."""
        cfg = dict(SOURCE_DEFAULTS)
        if source in SOURCE_LABELS:
            saved = (self._config.get("source_settings") or {}).get(source) or {}
            for k in cfg:
                if k in saved:
                    cfg[k] = saved[k]
        try:
            cfg["intensity"] = max(0, min(200, int(cfg["intensity"])))
        except (TypeError, ValueError):
            cfg["intensity"] = 100
        return cfg

    def _emit(self, event_id: str, ev_def: Optional[dict] = None, force: bool = False,
              source: Optional[str] = None, with_icue: bool = True):
        """Vibration + iCUE d'un event, selon les réglages du périphérique d'origine
        (source=None : events Game.log, tests, boutons ▶ → aucun filtrage)."""
        cfg = self._src_cfg(source)
        if cfg["intensity"] > 0:
            self._audio.play_event(event_id, ev_def, force=force,
                                   vol_mult=cfg["intensity"] / 100.0)
        if with_icue and cfg["icue"]:
            self._icue.trigger(event_id)

    def _fire_event(self, event_id: str, source: Optional[str] = None):
        if not self.events_enabled.get(event_id, True):
            return

        # Cooldown check
        now = time.monotonic()
        cooldown = self._fire_cooldowns.get(event_id, 0.1)
        if now - self._last_fire.get(event_id, 0) < cooldown:
            return
        self._last_fire[event_id] = now

        self._emit(event_id, self.get_event_def(event_id), source=source)
        log.debug(f"Event fired: {event_id} (source={source})")

    # Fonctions que la télémétrie remplace dès que son flux est actif (touches et Game.log ignorés)
    TELEMETRY_REPLACED = ("afterburner", "landing_gear", "engine_start", "engine_stop", "engine_idle",
                          "death", "ship_destroyed", "quantum_drive", "quantum_exit")
    # Fonctions restées sur les touches : actives seulement si on est assis dans un véhicule
    TELEMETRY_NEEDS_VEHICLE = ("fire",)

    @property
    def telemetry_live(self) -> bool:
        return (self._config.get("event_source", "telemetry") in ("telemetry", "both")
                and self._telemetry.status == "live")

    def _on_log_event(self, event_id: str):
        if self.telemetry_live and event_id in self.TELEMETRY_REPLACED:
            return                      # la télémétrie s'en charge (en mode « both »)
        self._fire_event(event_id)

    def _on_telemetry_event(self, event_id: str):
        self._fire_event(event_id)

    def _on_telemetry_ingame(self, in_game: bool):
        """Le personnage est apparu (section `actor` reçue) / le flux s'est arrêté."""
        self._sc_in_game = in_game

    def _on_telemetry_flags(self, flags: dict):
        """États tenus issus de la télémétrie : assis, post-combustion, moteurs."""
        seated = bool(flags.get("seated"))
        self._in_vehicle = seated
        boost = seated and bool(flags.get("boost"))
        if boost != self._tm_boost:
            self._tm_boost = boost
            self._on_key_event("afterburner", boost, "telemetry")
        engines = seated and bool(flags.get("engines"))
        if engines != self._tm_engines:
            self._tm_engines = engines
            if engines:
                self._engine_on = True      # pas de ronronnement continu : allumage / arrêt = une impulsion
            else:
                self._engine_on = False
                self._idle_running = False
        quantum = seated and bool(flags.get("quantum"))
        self._in_quantum = quantum
        fire_ok = seated and bool(flags.get("fire_ok", not quantum))
        if fire_ok != self._fire_ok:
            self._fire_ok = fire_ok
            if seated:
                why = flags.get("fire_why") or ("mode NAV/QT" if quantum else "")
                log.info("Tir réactivé" if fire_ok else f"Tir désactivé ({why})")
        if (not seated or not fire_ok) and getattr(self, "_fire_held", False):
            self._fire_held = False                 # levé / mort / tir impossible : plus de tir en boucle
            try:
                self._icue.cancel("fire")
            except Exception:
                pass

    def _on_key_event(self, event_id: str, is_active: bool, source: Optional[str] = None):
        # source : "keyboard" | "mouse" | "joystick" | "gamepad" (None = hors périphérique)
        if is_active and source in ("joystick", "gamepad"):
            log.info(f"Input {source}: {event_id}")

        # Télémétrie active : elle remplace certaines touches, et les autres exigent un véhicule
        if source != "telemetry" and self.telemetry_live:
            if event_id in self.TELEMETRY_REPLACED:
                log.debug(f"Touche {event_id} ignorée (remplacée par la télémétrie)")
                return
            if event_id in self.TELEMETRY_NEEDS_VEHICLE and is_active and not self._in_vehicle:
                log.debug(f"Touche {event_id} ignorée (pas dans un véhicule)")
                return
            if event_id == "fire" and is_active and not self._fire_ok:
                log.debug("Tir ignoré (hors SCM, train sorti, armes éteintes ou poste sans arme)")
                return

        if event_id == "engine_start" and is_active:
            self._engine_on = not self._engine_on
            self._fire_event("engine_start", source=source)
            if self._engine_on:
                self._start_engine_idle(source)
            else:
                self._idle_running = False

        elif event_id == "afterburner":
            if is_active and not self._ab_active:
                self._ab_active = True
                self._start_afterburner(source)
            elif not is_active and self._ab_active:
                self._ab_active = False
                self._ab_running = False

        elif event_id == "quantum_drive" and is_active:
            self._fire_event("quantum_drive", source=source)

        elif event_id == "landing_gear" and is_active:
            self._fire_event("landing_gear", source=source)

        elif event_id == "fire":
            if is_active:
                # Déclencher immédiatement sans passer par _fire_event (bypass sc_in_game)
                self._fire_source = source
                ev_def = self.get_event_def("fire")
                self._emit("fire", ev_def, force=True, source=source)
                # Reloop sur appui prolongé
                self._fire_held = True
                if not getattr(self, "_fire_loop_active", False):
                    self._fire_loop_active = True
                    def _fire_loop():
                        try:
                            while getattr(self, "_fire_held", False) and self._running:
                                ev_d = self.get_event_def("fire")
                                dur = ev_d.get("duration", 0.1) if ev_d else 0.1
                                time.sleep(max(dur, 0.05))
                                if getattr(self, "_fire_held", False):
                                    self._emit("fire", ev_d, force=True,
                                               source=getattr(self, "_fire_source", None))
                        except Exception as _fe:
                            log.warning(f"Boucle de tir interrompue : {_fe}")
                        finally:
                            # Toujours libérer le drapeau, sinon la boucle ne redémarre jamais
                            self._fire_loop_active = False
                    threading.Thread(target=_fire_loop, daemon=True,
                                     name="FireLoop").start()
            else:
                self._fire_held = False
                # Arrêt immédiat des flashs iCUE de tir (file + animation en cours)
                try:
                    self._icue.cancel("fire")
                except Exception as _ce:
                    log.debug(f"iCUE cancel fire: {_ce}")

    def _start_engine_idle(self, source: Optional[str] = None):
        if self._idle_running:
            return
        if not getattr(self, "_sc_in_game", False):
            return  # pas de bruit de fond hors jeu
        self._idle_running = True

        def idle_loop():
            ev = HAPTIC_EVENTS["engine_idle"]
            interval = ev.get("loop_interval", 0.85)
            while self._idle_running:
                if self.events_enabled.get("engine_idle", True):
                    self._emit("engine_idle", None, source=source, with_icue=False)
                time.sleep(interval)

        self._idle_thread = threading.Thread(target=idle_loop, daemon=True, name="IdleLoop")
        self._idle_thread.start()

    def _start_afterburner(self, source: Optional[str] = None):
        self._ab_running = True

        def ab_loop():
            ev = HAPTIC_EVENTS["afterburner"]
            interval = ev.get("loop_interval", 1.25)
            while self._ab_running and self._ab_active:
                if self.events_enabled.get("afterburner", True):
                    self._emit("afterburner", None, source=source, with_icue=False)
                time.sleep(interval)

        self._ab_thread = threading.Thread(target=ab_loop, daemon=True, name="ABLoop")
        self._ab_thread.start()

    def test_fire(self, event_id: str):
        """Déclenche vibration + iCUE en mode test — bypasse _silent et _sc_in_game."""
        _was = self._sc_in_game
        self._sc_in_game = True
        try:
            ev_def = self.get_event_def(event_id)
            self._audio.play_event(event_id, ev_def, force=True)
            self._icue.test_trigger(event_id)
            log.info(f"test_fire called: {event_id}")
        finally:
            self._sc_in_game = _was

    def get_device_list(self) -> list[dict]:
        return self._audio.list_devices()

    def get_active_device(self) -> Optional[int]:
        return self._audio._device_idx

    def update_config(self, new_config: dict):
        """Applique la nouvelle config à chaud — aucun redémarrage nécessaire."""
        old_config = self._config
        self._config = new_config
        save_config(new_config)
        # Re-sync les keybinds dans le KeyHook. TOUJOURS : l'UI modifie le MÊME dict que le
        # contrôleur, donc old_config et new_config sont identiques et un test « a changé ? »
        # serait toujours faux (c'était la cause des joysticks muets après un rebind).
        self._apply_keybinds()
        log.info("Keybinds re-synchronisés")

        # Volume → immédiat
        new_vol = new_config.get("master_volume", 0.8)
        if new_vol != old_config.get("master_volume"):
            self._audio.set_volume(new_vol)
            log.info(f"Volume appliqué : {int(new_vol*100)}%")

        # Device audio → immédiat si changé
        new_dev_name = new_config.get("audio_device", "")
        old_dev_name = old_config.get("audio_device", "")
        if new_dev_name != old_dev_name:
            if new_dev_name:
                all_devs = self._audio.list_devices()
                idx = _parse_device_index(new_dev_name, all_devs)
                log.info(f"Device sélectionné manuellement : '{new_dev_name}' → idx={idx}")
                self._audio.set_device(idx)
            else:
                # Repasser en auto-détect NS-10G
                idx = self._audio.find_nobsound()
                self._audio.set_device(idx)
                self._audio._device_locked = False

        # Events enabled → lu directement via self.events_enabled (property)
        # usb_detection changé → re-détecter si on la réactive
        if new_config.get("usb_detection") and not old_config.get("usb_detection"):
            idx = self._audio.find_nobsound()
            if idx is not None:
                self._audio.set_device(idx)
        self._audio._usb_detection = new_config.get("usb_detection", True)
        self._audio.set_audio_mode(new_config.get("audio_mode", "usb"))
        self._icue.update_config(new_config)
        log.info("Config appliquée à chaud — aucun redémarrage nécessaire")


# ── System Tray + UI ───────────────────────────────────────────────────────────
_ICON_PNG_B64 = (
    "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"
    "RK5CYII="
)


def load_app_icon(size: int = 64) -> Optional["Image.Image"]:
    """
    Icône SC 4DX (RGBA, size×size). Cherche sc_4dx.ico à côté de l'exe / dans _MEIPASS /
    à côté du script ; à défaut, utilise l'icône PNG embarquée dans le code
    (jamais d'icône générée tant que PIL est disponible).
    """
    try:
        from PIL import Image as _Img
        import sys as _sys
        import io as _io, base64 as _b64
        dirs = []
        if getattr(_sys, "frozen", False):
            if getattr(_sys, "_MEIPASS", None):
                dirs.append(Path(_sys._MEIPASS))
            dirs.append(Path(_sys.executable).parent)
        else:
            dirs.append(Path(__file__).parent)
        for d in dirs:
            ico = d / "sc_4dx.ico"
            if ico.exists():
                try:
                    img = _Img.open(ico)
                    try:
                        img.size = max(img.ico.sizes())      # plus grande taille du .ico
                    except Exception:
                        pass
                    return img.convert("RGBA").resize((size, size), _Img.LANCZOS)
                except Exception as e:
                    log.debug(f"load_app_icon ({ico}): {e}")
        img = _Img.open(_io.BytesIO(_b64.b64decode(_ICON_PNG_B64)))
        return img.convert("RGBA").resize((size, size), _Img.LANCZOS)
    except Exception as e:
        log.debug(f"load_app_icon: {e}")
    return None


def pick_test_device(all_devices: list, default_idx: Optional[int], active_idx) -> str:
    """Entrée du sélecteur « test sonore » : sortie par défaut de Windows au lancement
    (à défaut le périphérique actif, puis le premier). Non mémorisée : l'utilisateur change à la main."""
    for wanted in (default_idx, active_idx):
        for d in all_devices:
            if wanted is not None and d["index"] == wanted:
                return f"[{d['index']}] {d['name']}"
    return f"[{all_devices[0]['index']}] {all_devices[0]['name']}" if all_devices else ""


def create_tray_icon_image():
    """Crée une icône systray 64x64 pour l'app."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Fond cercle
        draw.ellipse([4, 4, 60, 60], fill=(10, 20, 50, 220))
        # Onde sine stylisée
        pts = []
        for x in range(8, 57):
            y = 32 + int(12 * math.sin((x - 8) * math.pi * 2 / 48))
            pts.append((x, y))
        draw.line(pts, fill=(240, 130, 10, 255), width=3)
        # Contour
        draw.ellipse([4, 4, 60, 60], outline=(240, 130, 10, 180), width=2)
        return img
    except Exception:
        # Fallback minimal
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (64, 64), (10, 20, 50))
        ImageDraw.Draw(img).rectangle([20, 20, 44, 44], fill=(240, 130, 10))
        return img


class DeviceTab:
    """
    Zone « périphériques » de l'onglet Touches & Périph. — un bloc par périphérique d'entrée :

        ☑ Clavier      ☑ Souris       ☐ Joystick/HOSAS   ☐ Manette        ← activer / désactiver
        iCUE activée   iCUE activée   désactivé          désactivé        ┐ masqués quand
        vibration %    vibration %                                        │ le périphérique
        [binding][Rec] [binding][Rec]                                     ┘ est désactivé

    tk / ttk sont injectés (testable sans interface). collect() écrit l'état dans la config,
    reload() fait l'inverse. Un périphérique désactivé n'est plus écouté (voir effective_keybinds)
    mais ses bindings sont conservés pour le jour où on le réactive.
    """
    BG, DIM, TXT, ACCENT = "#0a1220", "#6b8196", "#cfe0ea", "#19e6c1"

    def __init__(self, tk, ttk, root, parent, config, actions, on_changed=None,
                 capture=None, detect=None):
        self.tk, self.ttk, self.root = tk, ttk, root
        self.config = config
        self.actions = dict(actions)               # {action_id: libellé}
        self.on_changed = on_changed
        self.detect = detect or describe_joysticks
        self.capture = {
            "keyboard": capture_keyboard_binding,
            "mouse":    capture_mouse_binding,
            "joystick": lambda stop: capture_joystick_binding(stop, prefixes=("js",)),
            "gamepad":  lambda stop: capture_joystick_binding(stop, prefixes=("xi",)),
        }
        if capture:
            self.capture.update(capture)
        migrate_source_settings(self.config)
        self.enabled, self.icue, self.intensity = {}, {}, {}
        self.cells = {s: {} for s in SOURCE_ORDER}
        self._widgets = {s: [] for s in SOURCE_ORDER}   # masqués si le périphérique est désactivé
        self._off_label = {}
        self._rec_buttons = {}
        self._rec_busy = False
        self._build(parent)
        self.reload()
        self.refresh_detection()

    # ── construction ────────────────────────────────────────────────────────
    def _build(self, parent):
        tk, ttk, BG = self.tk, self.ttk, self.BG
        wrap = tk.Frame(parent, bg=BG)
        wrap.pack(fill="x", padx=12, pady=(4, 0))
        tk.Label(wrap, text="Périphériques d'entrée — active ceux que tu utilises, puis associe leurs boutons :",
                 bg=BG, fg=self.TXT, font=uf(11)).pack(anchor="w", pady=(0, 4))
        grid = tk.Frame(wrap, bg=BG)
        grid.pack(anchor="w")
        tk.Label(grid, text="Lumière iCUE", bg=BG, fg=self.DIM, font=uf(10),
                 anchor="w").grid(row=1, column=0, sticky="w")
        tk.Label(grid, text="Vibration (%)", bg=BG, fg=self.DIM, font=uf(10),
                 anchor="w").grid(row=2, column=0, sticky="w")
        for i, label in enumerate(self.actions.values()):
            tk.Label(grid, text=label, bg=BG, fg=self.TXT, font=uf(11),
                     width=18, anchor="w").grid(row=3 + i, column=0, sticky="w", pady=1)

        for ci, s in enumerate(SOURCE_ORDER, start=1):
            self.enabled[s] = tk.BooleanVar(value=False)
            self.icue[s] = tk.BooleanVar(value=True)
            self.intensity[s] = tk.IntVar(value=100)
            tk.Checkbutton(grid, text=SOURCE_SHORT[s], variable=self.enabled[s],
                           command=lambda s=s: self._on_toggle(s),
                           bg=BG, fg="#ffffff", activebackground=BG, activeforeground="#ffffff",
                           selectcolor="#0f1a2c", highlightthickness=0,
                           font=uf(11), anchor="w"
                           ).grid(row=0, column=ci, sticky="w", padx=(6, 0))
            icue_cb = tk.Checkbutton(grid, text="activée", variable=self.icue[s],
                                     command=self._changed,
                                     bg=BG, fg="#ffffff", activebackground=BG,
                                     activeforeground="#ffffff", selectcolor="#0f1a2c",
                                     highlightthickness=0, font=uf(10), anchor="w")
            icue_cb.grid(row=1, column=ci, sticky="w", padx=(6, 0))
            off = tk.Label(grid, text="désactivé", bg=BG, fg=self.DIM,
                           font=uf(10, "italic"), anchor="w")
            off.grid(row=1, column=ci, sticky="w", padx=(6, 0))
            self._off_label[s] = off
            scale = tk.Scale(grid, from_=0, to=200, resolution=5, orient="horizontal",
                             variable=self.intensity[s], length=120, width=10, sliderlength=14,
                             bg=BG, fg=self.TXT, troughcolor="#0f1a2c",
                             highlightthickness=0, bd=0, font=uf(10))
            scale.grid(row=2, column=ci, sticky="w", padx=(6, 0))
            scale.bind("<ButtonRelease-1>", lambda e: self._changed())
            self._widgets[s] = [icue_cb, scale]
            for ri, act in enumerate(self.actions):
                var = tk.StringVar(value="")
                self.cells[s][act] = var
                cell = tk.Frame(grid, bg=BG)
                ttk.Entry(cell, textvariable=var, width=9).pack(side="left")
                btn = tk.Button(cell, text="Rec", bg="#0f1a2c", fg=self.ACCENT,
                                font=uf(10), relief="flat", width=4,
                                command=lambda s=s, a=act: self._rec(s, a))
                btn.pack(side="left", padx=(2, 0))
                cell.grid(row=3 + ri, column=ci, sticky="w", padx=(6, 0), pady=1)
                self._widgets[s].append(cell)
                self._rec_buttons[(s, act)] = btn

        self.info_var = tk.StringVar(value="")
        tk.Label(wrap, textvariable=self.info_var, bg=BG, fg=self.DIM, font=uf(10),
                 justify="left", anchor="w", wraplength=740).pack(anchor="w", pady=(6, 0))
        tk.Button(wrap, text="↻ Détecter manettes / joysticks", command=self.refresh_detection,
                  bg=BG, fg=self.ACCENT, font=uf(10), relief="flat"
                  ).pack(anchor="w", pady=(2, 0))
        self.status_var = tk.StringVar(value="Rec : clique sur « Rec » dans la colonne du périphérique, "
                                             "puis actionne le bouton (10 s).")
        self.status_label = tk.Label(wrap, textvariable=self.status_var, bg=BG, fg=self.DIM,
                                     font=uf(10), justify="left", anchor="w", wraplength=740)
        self.status_label.pack(anchor="w", pady=(2, 0))

    # ── affichage ───────────────────────────────────────────────────────────
    def _refresh(self, s):
        """Périphérique désactivé : on masque ses bindings, sa case iCUE et son intensité."""
        on = bool(self.enabled[s].get())
        for w in self._widgets[s]:
            if on:
                w.grid()
            else:
                w.grid_remove()
        if on:
            self._off_label[s].grid_remove()
        else:
            self._off_label[s].grid()

    def _on_toggle(self, s):
        self._refresh(s)
        log.info(f"Périphérique « {SOURCE_SHORT[s]} » {'activé' if self.enabled[s].get() else 'désactivé'}")
        self._changed()

    def _status(self, text, color=None):
        self.status_var.set(text)
        try:
            self.status_label.config(fg=color or self.DIM)
        except Exception:
            pass

    def _changed(self):
        if self.on_changed:
            try:
                self.on_changed()
            except Exception as e:
                log.warning(f"Application des réglages périphériques : {e}")

    # ── détection ───────────────────────────────────────────────────────────
    def _detect_safe(self) -> list:
        try:
            return list(self.detect())
        except Exception as e:
            log.warning(f"Détection joysticks : {e}")
            return []

    def refresh_detection(self):
        text = format_joysticks(self._detect_safe())
        self.info_var.set(text)
        log.info("Périphériques détectés : " + text)

    # ── Rec (capture limitée au périphérique de la colonne) ─────────────────
    def _rec(self, s, action):
        if self._rec_busy:
            return
        label = SOURCE_SHORT[s]
        if s in ("joystick", "gamepad") and not [d for d in self._detect_safe() if d["kind"] == s]:
            self._status(f"{label} : aucun périphérique détecté — branche-le puis clique sur "
                         f"« ↻ Détecter ».", "#ff6644")
            return
        self._rec_busy = True
        try:
            self.root.focus_set()           # évite que la saisie parte dans un champ texte
        except Exception:
            pass
        self._rec_buttons[(s, action)].config(bg="#442200", text="● REC")
        self._status(f"{label} : actionne maintenant le bouton pour « {self.actions[action]} » (10 s)…",
                     "#ffaa33")
        stop = threading.Event()

        def _run():
            value = None
            try:
                value = self.capture[s](stop)
            except Exception as e:
                log.warning(f"Rec {s} : {e}")
            stop.set()
            self.root.after(0, lambda v=value: self._rec_done(s, action, v))

        threading.Thread(target=_run, daemon=True, name=f"Rec-{s}").start()

    def _rec_done(self, s, action, value):
        self._rec_buttons[(s, action)].config(bg="#0f1a2c", text="Rec")
        label = SOURCE_SHORT[s]
        try:
            if value:
                self.cells[s][action].set(value)
                log.info(f"Rec : '{value}' capturé ({label}, {action})")
                self._status(f"{label} : « {self.actions[action]} » ← {value}", "#1de9b6")
                self._changed()
            else:
                self._status(f"{label} : aucune entrée détectée — réessaie.", "#ff9933")
        finally:
            self._rec_busy = False             # libéré en dernier : un nouveau Rec ne peut pas chevaucher

    # ── config ⇄ interface ──────────────────────────────────────────────────
    def reload(self, bindings: bool = True, settings: bool = True):
        """Config → interface."""
        ss = migrate_source_settings(self.config)["source_settings"]
        kb = self.config.get("keybinds", {}) or {}
        if bindings:
            for act in self.actions:
                cells = split_cells(kb.get(act))
                for s in SOURCE_ORDER:
                    self.cells[s][act].set(cells[s])
        for s in SOURCE_ORDER:
            if settings:
                d = ss[s]
                self.enabled[s].set(bool(d["enabled"]))
                self.icue[s].set(bool(d["icue"]))
                try:
                    self.intensity[s].set(max(0, min(200, int(d["intensity"]))))
                except (TypeError, ValueError):
                    self.intensity[s].set(100)
            self._refresh(s)

    def collect(self):
        """Interface → config (bindings de tous les périphériques, même désactivés)."""
        kb = self.config.setdefault("keybinds", {})
        for act in self.actions:
            kb[act] = join_cells({s: self.cells[s][act].get() for s in SOURCE_ORDER})
        ss = self.config.setdefault("source_settings", {})
        for s in SOURCE_ORDER:
            try:
                inten = max(0, min(200, int(self.intensity[s].get())))
            except (TypeError, ValueError):
                inten = 100
            ss[s] = {"enabled": bool(self.enabled[s].get()),
                     "icue": bool(self.icue[s].get()),
                     "intensity": inten}

    def reset_defaults(self):
        """Bindings d'origine (les activations / iCUE / intensités ne changent pas)."""
        import copy
        kb = self.config.setdefault("keybinds", {})
        for act in self.actions:
            kb[act] = copy.deepcopy(DEFAULT_CONFIG["keybinds"].get(
                act, {"primary": "", "alt1": "", "alt2": ""}))
        self.reload(settings=False)


# ── Thème de l'interface (palette et police StarDeck) ───────────────────────
UI_FONT = "Consolas"                    # remplacée par Saira Condensed si elle se charge
UI_FONT_TK = "Consolas 11"
UI_COLORS = {"bg": "#0a1220", "panel": "#0f1a2c", "line": "#1d3a52", "text": "#cfe0ea", "muted": "#6b8196",
             "amber": "#f0a020", "teal": "#19e6c1", "ok": "#1de9b6", "bad": "#ff4d4d"}


def uf(size: int = 11, *style) -> tuple:
    """Police de l'interface : (famille, taille, styles…)."""
    return (UI_FONT, size) + tuple(style)


def load_ui_fonts(root=None) -> str:
    """Charge Saira Condensed (licence OFL, dossier fonts/) pour la durée du processus (Windows).
    Repli : Bahnschrift SemiCondensed, puis Consolas. Ne lève jamais d'exception."""
    global UI_FONT, UI_FONT_TK
    try:
        import sys as _s
        if os.name == "nt":
            import ctypes
            base = [Path(getattr(_s, "_MEIPASS", ""))] if getattr(_s, "frozen", False) else []
            base.append(Path(__file__).resolve().parent)
            for d in base:
                for f in sorted((d / "fonts").glob("SairaCondensed-*.ttf")):
                    ctypes.windll.gdi32.AddFontResourceExW(str(f), 0x10, 0)     # FR_PRIVATE
        if root is not None:
            import tkinter.font as tkfont
            fams = set(tkfont.families(root))
            for cand in ("Saira Condensed SemiBold", "Saira Condensed", "Bahnschrift SemiCondensed", "Bahnschrift"):
                if cand in fams:
                    UI_FONT = cand
                    break
        UI_FONT_TK = f"{{{UI_FONT}}} 11"
    except Exception as e:
        log.info(f"Police d'interface : repli ({e})")
    return UI_FONT


class ConfigWindow:
    """
    Fenêtre de configuration.
    Utilise tk.Toplevel (pas tk.Tk) pour ne pas perturber le mainloop principal.
    La croix Windows propose : Réduire dans le tray  |  Fermer.
    """

    def __init__(self, controller: HapticController, config: dict,
                 tk_root: "tk.Tk" = None):
        self._ctrl    = controller
        self._config  = config
        self._root    = None          # Toplevel ou None
        self._tk_root = tk_root       # fenêtre principale cachée

    def save_now(self):
        """Enregistre tout, sans bouton : réglages de la fenêtre (si elle existe) puis config.json.
        Appelé à la fermeture de la fenêtre, au « Quitter » du tray et en fin de programme."""
        fn = getattr(self, "_save_fn", None)
        try:
            if fn and self._root is not None and self._root.winfo_exists():
                fn()
        except Exception as e:
            log.warning(f"Sauvegarde de la fenêtre impossible : {e}")
        try:
            save_config(self._config)
            log.info("Config enregistrée")
        except Exception as e:
            log.warning(f"Sauvegarde config.json impossible : {e}")

    def show(self):
        """Ouvre ou ramène au premier plan la fenêtre de config."""
        import tkinter as tk
        # Si déjà ouverte, juste lever
        if self._root and self._root.winfo_exists():
            self._root.deiconify()
            self._root.lift()
            self._root.focus_force()
            return

        # Créer en Toplevel pour partager le mainloop de _tk_root
        parent = self._tk_root
        self._root = tk.Toplevel(parent)
        self._root.title("SC 4DX — Configuration")
        # Icone heritee de tk_root
        self._root.configure(bg="#0a1220")
        self._root.geometry("1040x860")
        self._root.minsize(900, 700)
        self._root.resizable(True, True)

        from tkinter import ttk, messagebox
        load_ui_fonts(self._root)

        # ── WM_DELETE_WINDOW : croix Windows native ──────────────────────────
        # Dialogue de confirmation avant fermeture définitive
        def _on_close():
            self.save_now()          # toujours enregistrer avant de fermer ou de réduire
            confirmed = messagebox.askyesno(
                "SC 4DX",
                "Vous vous apprêtez à fermer l'application définitivement.\n\n"
                "Voulez-vous continuer ?\n\n"
                "Si non, l'application sera minimisée dans la barre système.",
                icon="warning",
                parent=self._root
            )
            if confirmed:
                # Fermeture définitive → quitter l'app entière
                try:
                    self._tk_root.quit()
                except Exception:
                    pass
            else:
                # Minimiser dans le tray
                self._root.withdraw()

        self._root.protocol("WM_DELETE_WINDOW", _on_close)

        # Bouton minimize Windows (—) → masquer dans le tray plutôt que taskbar
        # IMPORTANT : <Unmap> se propage depuis les widgets enfants (ex : frames
        # des onglets cachés par le Notebook). On filtre strictement sur le widget
        # racine (self._root) pour ne réagir QU'au minimize de la fenêtre entière.
        def _on_minimize(event):
            if event.widget is self._root:
                # Defer légèrement pour laisser tk terminer son état interne
                self._root.after(50, self._root.withdraw)
        self._root.bind("<Unmap>", _on_minimize)

        # Style (palette StarDeck : fond bleu nuit, accents ambre et turquoise)
        C = UI_COLORS
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", background=C["bg"], foreground=C["text"], fieldbackground=C["panel"],
                        selectbackground=C["line"], selectforeground=C["text"], bordercolor=C["line"],
                        lightcolor=C["line"], darkcolor=C["line"], focuscolor=C["bg"], font=uf(11))
        style.configure("TLabel", background=C["bg"], foreground=C["text"], font=uf(11))
        style.configure("TFrame", background=C["bg"])
        style.configure("TButton", background=C["panel"], foreground=C["amber"], font=uf(11),
                        borderwidth=1, relief="flat", padding=(12, 5))
        style.map("TButton", background=[("active", C["line"]), ("pressed", C["line"])],
                  foreground=[("active", C["teal"]), ("disabled", C["muted"])],
                  bordercolor=[("active", C["teal"])])
        style.configure("TCheckbutton", background=C["bg"], foreground=C["text"], font=uf(11),
                        indicatorbackground=C["panel"], indicatorforeground=C["teal"])
        style.map("TCheckbutton", foreground=[("active", C["teal"])],
                  indicatorbackground=[("selected", C["line"]), ("active", C["line"])],
                  background=[("active", C["bg"])])
        style.configure("TEntry", fieldbackground=C["panel"], foreground=C["text"], insertcolor=C["teal"],
                        bordercolor=C["line"], padding=4)
        style.map("TEntry", bordercolor=[("focus", C["teal"])])
        style.configure("TScale", background=C["bg"], troughcolor=C["panel"], bordercolor=C["line"])
        style.configure("Horizontal.TScale", background=C["bg"], troughcolor=C["panel"])
        style.configure("TScrollbar", background=C["line"], troughcolor=C["panel"], bordercolor=C["bg"],
                        arrowcolor=C["amber"])
        # Onglets : plats, texte atténué ; l'actif passe en ambre sur fond de panneau
        style.configure("TNotebook", background=C["bg"], borderwidth=0, tabmargins=[0, 0, 0, 0])
        style.configure("TNotebook.Tab", background=C["panel"], foreground=C["muted"],
                        font=uf(12), padding=[18, 8], borderwidth=0)
        style.map("TNotebook.Tab",
                  background=[("selected", C["line"]), ("active", "#14263a")],
                  foreground=[("selected", C["amber"]), ("active", C["teal"])])
        # Menus déroulants
        style.configure("TCombobox", fieldbackground=C["panel"], background=C["line"],
                        foreground=C["text"], arrowcolor=C["amber"], bordercolor=C["line"],
                        selectbackground=C["panel"], selectforeground=C["teal"], padding=4)
        style.map("TCombobox",
                  fieldbackground=[("readonly", C["panel"])],
                  foreground=[("readonly", C["text"])],
                  background=[("active", "#14263a"), ("!active", C["line"])],
                  bordercolor=[("focus", C["teal"])])
        self._root.option_add("*TCombobox*Listbox.background",  C["panel"])
        self._root.option_add("*TCombobox*Listbox.foreground",  C["text"])
        self._root.option_add("*TCombobox*Listbox.selectBackground", C["line"])
        self._root.option_add("*TCombobox*Listbox.selectForeground", C["amber"])
        self._root.option_add("*TCombobox*Listbox.font",        uf(11))

        # Widgets Tk classiques : zones de clic plus grandes, survol visible, curseur main
        for pat, val in (("*Button.padX", 12), ("*Button.padY", 4), ("*Button.cursor", "hand2"),
                         ("*Button.activeBackground", C["line"]), ("*Button.activeForeground", C["teal"]),
                         ("*Button.highlightThickness", 0), ("*Checkbutton.activeForeground", C["teal"]),
                         ("*Checkbutton.activeBackground", C["bg"]), ("*Checkbutton.selectColor", C["panel"]),
                         ("*Checkbutton.cursor", "hand2"), ("*Radiobutton.activeForeground", C["teal"]),
                         ("*Radiobutton.activeBackground", C["bg"]), ("*Radiobutton.selectColor", C["panel"]),
                         ("*Scale.troughColor", C["panel"]), ("*Scale.activeBackground", C["amber"]),
                         ("*Scale.highlightThickness", 0), ("*Listbox.selectBackground", C["line"]),
                         ("*Listbox.selectForeground", C["amber"])):
            self._root.option_add(pat, val)

        # ── En-tête : titre à gauche, pastille d'état de la télémétrie à droite ──
        head = tk.Frame(self._root, bg=C["bg"])
        head.pack(fill="x", padx=14, pady=(10, 6))
        tk.Label(head, text="SC 4DX", bg=C["bg"], fg=C["amber"], font=uf(24)).pack(side="left")
        tk.Label(head, text=f"V{APP_VERSION.upper()}", bg=C["bg"], fg=C["muted"], font=uf(12)
                 ).pack(side="left", padx=(8, 0), pady=(10, 0))
        tk.Label(head, text="Transducteurs haptiques · Ampli USB/AUX · iCUE · Star Citizen",
                 bg=C["bg"], fg=C["muted"], font=uf(11)).pack(side="left", padx=(18, 0), pady=(10, 0))
        chip = tk.Label(head, text="● TÉLÉMÉTRIE …", bg=C["panel"], fg=C["muted"], font=uf(11),
                        padx=12, pady=4, bd=0, highlightthickness=1, highlightbackground=C["line"])
        chip.pack(side="right")
        _CHIP = {"live": ("● TÉLÉMÉTRIE EN DIRECT", C["ok"]), "connected": ("● CONNECTÉ…", C["teal"]),
                 "waiting": ("● JEU NON LANCÉ", C["muted"]), "no_telemetry": ("● TÉLÉMÉTRIE DÉSACTIVÉE", C["amber"]),
                 "auth_failed": ("● MOT DE PASSE REFUSÉ", C["bad"]), "incompatible": ("● SCHÉMA INCOMPATIBLE", C["bad"]),
                 "unavailable": ("● GRPC ABSENT", C["bad"]), "off": ("● TÉLÉMÉTRIE INACTIVE", C["muted"])}

        def _tick_chip():
            try:
                if not chip.winfo_exists():
                    return
                svc = getattr(self._ctrl, "_telemetry", None)
                txt, col = _CHIP.get(getattr(svc, "status", "off"), ("● …", C["muted"]))
                chip.config(text=txt, fg=col)
                chip.after(1000, _tick_chip)
            except Exception:
                pass
        _tick_chip()
        tk.Frame(self._root, bg=C["amber"], height=1).pack(fill="x", padx=14)

        # ── Pied de fenêtre : mises à jour + page du projet ──
        foot = tk.Frame(self._root, bg="#0a1220")
        foot.pack(side="bottom", fill="x", padx=10, pady=(0, 6))
        tk.Frame(self._root, bg="#1d3a52", height=1).pack(side="bottom", fill="x", padx=10)
        upd_var = tk.BooleanVar(value=bool(self._config.get("update_check", False)))
        tk.Checkbutton(foot, text="Vérifier automatiquement les mises à jour (contacte github.com, 1×/jour)",
                       variable=upd_var, bg="#0a1220", fg="#cfe0ea", selectcolor="#0f1a2c",
                       activebackground="#0a1220", font=uf(10)).pack(side="left")
        upd_lbl = tk.Label(foot, text=f"v{APP_VERSION}", bg="#0a1220", fg="#6b8196", font=uf(10))
        upd_lbl.pack(side="right", padx=(8, 0))
        tk.Button(foot, text="Page GitHub", bg="#0a1220", fg="#f0a020", relief="flat",
                  font=uf(10), command=open_releases_page).pack(side="right", padx=4)

        def _check_now():
            upd_lbl.config(text="Vérification…", fg="#cfe0ea")

            def _work():
                res = check_for_update()
                try:
                    self._root.after(0, lambda: _show_result(res))
                except Exception:
                    pass

            def _show_result(res):
                st = res.get("status")
                if st == "update":
                    upd_lbl.config(text=f"Nouvelle version {res['latest']} disponible → Page GitHub", fg="#1de9b6")
                elif st == "uptodate":
                    upd_lbl.config(text=f"À jour (v{APP_VERSION})", fg="#1de9b6")
                elif st == "none":
                    upd_lbl.config(text="Aucune release publiée pour l'instant", fg="#cfe0ea")
                else:
                    upd_lbl.config(text=f"Vérification impossible ({res.get('detail', '')})", fg="#ff4d4d")
            threading.Thread(target=_work, daemon=True, name="UpdateCheck").start()

        tk.Button(foot, text="Rechercher une mise à jour", bg="#0a1220", fg="#f0a020", relief="flat",
                  font=uf(10), command=_check_now).pack(side="right", padx=4)

        nb = ttk.Notebook(self._root)
        nb.pack(fill="both", expand=True, padx=10, pady=5)

        # ── Tab : Audio ──
        f_audio = tk.Frame(nb, bg="#0a1220")
        log.info("Building tab: Audio")
        nb.add(f_audio, text=" Audio ")

        tk.Label(f_audio, text="Périphérique de sortie :", bg="#0a1220", fg="#cfe0ea",
                 font=uf(11)).pack(anchor="w", padx=12, pady=(14, 2))

        # Sélecteur mode USB / AUX
        mode_row = tk.Frame(f_audio, bg="#0a1220")
        mode_row.pack(fill="x", padx=12, pady=(0, 4))
        tk.Label(mode_row, text="Type de sortie :", bg="#0a1220", fg="#cfe0ea",
                 font=uf(10)).pack(side="left")
        audio_mode_var = tk.StringVar(value=self._config.get("audio_mode", "usb"))
        for _mv, _ml in [("usb", "USB"), ("aux", "AUX / Jack"), ("all", "Tous")]:
            tk.Radiobutton(mode_row, text=_ml, variable=audio_mode_var,
                           value=_mv, bg="#0a1220", fg="#cfe0ea",
                           selectcolor="#0f1a2c", activebackground="#0a1220",
                           font=uf(10)).pack(side="left", padx=(8, 0))

        # Charger tous les devices AVANT de créer les widgets qui les référencent
        active_idx = self._ctrl.get_active_device()
        all_devices = self._ctrl._audio.list_devices(usb_only=False)

        def _get_filtered_devices():
            m = audio_mode_var.get()
            filtered = [d for d in all_devices if self._ctrl._audio.name_matches_mode(d["name"], m)]
            return filtered, [f"[{d['index']}] {d['name']}" for d in filtered]

        _init_devs, _init_names = _get_filtered_devices()
        dev_var = tk.StringVar()
        current = next((f"[{d['index']}] {d['name']}" for d in _init_devs if d["index"] == active_idx), "")
        dev_var.set(current)

        dev_row = tk.Frame(f_audio, bg="#0a1220")
        dev_row.pack(fill="x", padx=12, pady=2)
        dev_combo = ttk.Combobox(dev_row, textvariable=dev_var, values=_init_names,
                                  state="readonly", width=33)
        dev_combo.pack(side="left")

        def _redetect(*_):
            """⟳ et changement de type de sortie : re-scanne Windows, applique le type, choisit le device."""
            m = audio_mode_var.get()
            self._ctrl._audio.set_audio_mode(m)
            self._config["audio_mode"] = m
            fresh = self._ctrl._audio.list_devices(usb_only=False, refresh=True)
            all_devices[:] = fresh                       # les closures voient la liste à jour
            new_devs, new_names = _get_filtered_devices()
            dev_combo["values"] = new_names
            auto_idx = self._ctrl._audio.find_nobsound(refresh=False)
            if auto_idx is not None:
                self._ctrl._audio.set_device(auto_idx, lock=False)   # détection auto : le hot-plug reste actif
                auto_name = next((f"[{d['index']}] {d['name']}" for d in new_devs
                                   if d["index"] == auto_idx), "")
                dev_var.set(auto_name)
                status_label.config(text=f"Device actif : {auto_name}", fg="#1de9b6")
                redet_btn.config(fg="#1de9b6", text="✔")
                redet_btn.after(1500, lambda: redet_btn.config(fg="#19e6c1", text="⟳"))
            else:
                self._ctrl._audio.set_device(None, lock=False)       # rien trouvé pour ce type : silencieux
                dev_var.set("")
                status_label.config(text="⚠ MODE SILENCIEUX — aucun device détecté", fg="#ff4d4d")
                redet_btn.config(fg="#ff4d4d", text="✗")
                redet_btn.after(1500, lambda: redet_btn.config(fg="#19e6c1", text="⟳"))

        def _apply_device():
            sel = dev_var.get().strip()
            if not sel:
                _redetect()
                return
            idx = _parse_device_index(sel, all_devices)
            if idx is not None:
                self._ctrl._audio.set_device(idx)
                status_label.config(text=f"Device actif : {sel.split('] ', 1)[-1]}", fg="#1de9b6")
                apply_btn.config(bg="#004d20", fg="#1de9b6", text="✔ Appliqué")
                apply_btn.after(1500, lambda: apply_btn.config(bg="#0f1a2c", fg="#19e6c1", text="✔ Appliquer"))
            else:
                status_label.config(text="⚠ Device introuvable", fg="#ff4d4d")

        audio_mode_var.trace_add("write", _redetect)       # changer de type = ré-actualiser

        redet_btn = tk.Button(dev_row, text="⟳", bg="#0a1220", fg="#19e6c1",
                              font=uf(11), relief="flat", width=3,
                              command=_redetect)
        redet_btn.pack(side="left", padx=(4, 0))

        apply_btn = tk.Button(dev_row, text="✔ Appliquer", bg="#0f1a2c", fg="#19e6c1",
                              font=uf(10), relief="flat", bd=1,
                              command=_apply_device)
        apply_btn.pack(side="left", padx=(4, 0))

        # Status — défini APRÈS dev_combo et dev_var pour que les closures le trouvent
        _is_silent = self._ctrl._audio._silent
        _adn = next((d["name"] for d in all_devices if d["index"] == active_idx), "Non détecté")
        status_label = tk.Label(f_audio,
            text="⚠ MODE SILENCIEUX" if _is_silent else f"Device actif : {_adn}",
            bg="#0a1220", fg="#ff4d4d" if _is_silent else "#1de9b6", font=uf(10))
        status_label.pack(anchor="w", padx=12, pady=(2, 0))

        tk.Label(f_audio, text="Volume master :", bg="#0a1220", fg="#cfe0ea",
                 font=uf(11)).pack(anchor="w", padx=12, pady=(14, 2))

        vol_var = tk.DoubleVar(value=self._config.get("master_volume", 0.8))
        vol_label = tk.Label(f_audio, text=f"{int(vol_var.get()*100)}%", bg="#0a1220", fg="#f0a020",
                             font=uf(12))
        vol_label.pack(anchor="w", padx=12)

        def on_vol(v):
            vol_label.config(text=f"{int(float(v)*100)}%")

        ttk.Scale(f_audio, from_=0.0, to=1.0, variable=vol_var, command=on_vol,
                  orient="horizontal", length=350).pack(padx=12, pady=2)
        tk.Label(f_audio, text="Chemin Game.log (laisser vide = auto) :",
                 bg="#0a1220", fg="#cfe0ea", font=uf(11)).pack(anchor="w", padx=12, pady=(14, 2))

        log_var = tk.StringVar(value=self._config.get("log_path", ""))

        log_row = tk.Frame(f_audio, bg="#0a1220")
        log_row.pack(fill="x", padx=12, pady=(0, 2))
        ttk.Entry(log_row, textvariable=log_var, width=36).pack(side="left")

        def _browse_log():
            from tkinter import filedialog
            path = filedialog.askopenfilename(
                parent=self._root,
                title="Selectionner Game.log",
                filetypes=[("Log files", "*.log"), ("All files", "*.*")],
                initialdir=r"C:\Program Files\Roberts Space Industries",
            )
            if path:
                log_var.set(path)
                _refresh_log_status()

        tk.Button(log_row, text="Parcourir", bg="#0f1a2c", fg="#19e6c1",
                  font=uf(10), relief="flat", bd=1,
                  command=_browse_log).pack(side="left", padx=(4, 0))

        log_status_var = tk.StringVar()
        log_status_lbl = tk.Label(f_audio, textvariable=log_status_var,
                                   bg="#0a1220", font=uf(10))
        log_status_lbl.pack(anchor="w", padx=12, pady=(0, 4))

        def _refresh_log_status():
            from pathlib import Path as _P
            custom = log_var.get().strip()
            # Chercher le fichier : chemin custom ou chemins auto SC
            found = None
            if custom:
                p = _P(custom)
                if p.exists():
                    found = p
            if not found:
                for p in SC_LOG_PATHS:
                    if p.exists():
                        found = p
                        break
            if found:
                size_kb = found.stat().st_size // 1024
                log_status_var.set(f"OK : {found.name}  ({size_kb} Ko)")
                log_status_lbl.config(fg="#1de9b6")
            else:
                log_status_var.set("Non trouve — Star Citizen est-il installe ?")
                log_status_lbl.config(fg="#f0a020")

        _refresh_log_status()
        # Rafraichir le statut quand le champ est modifie manuellement
        log_var.trace_add("write", lambda *_: _refresh_log_status())

        # ── Section test son ──
        tk.Label(f_audio, text="Test sonore :", bg="#0a1220", fg="#cfe0ea",
                 font=uf(11)).pack(anchor="w", padx=12, pady=(14, 2))
        tk.Label(f_audio, text="Selectionne n'importe quelle sortie Windows pour verifier\nque le son provient bien du bon peripherique.",
                 bg="#0a1220", fg="#6b8196", font=uf(10), justify="left").pack(anchor="w", padx=12)

        # Sélecteur device test (tous les devices output, pas uniquement USB)
        all_names_test = [f"[{d['index']}] {d['name']}" for d in all_devices]
        test_dev_var = tk.StringVar()
        # Au lancement : sortie par défaut de Windows (modifiable à la main, non mémorisée)
        test_dev_var.set(pick_test_device(
            all_devices, self._ctrl._audio.default_output_index(), active_idx))
        ttk.Combobox(f_audio, textvariable=test_dev_var, values=all_names_test,
                     state="readonly", width=45).pack(padx=12, pady=(4, 2))

        def test_on_selected_device():
            sel = test_dev_var.get()
            idx = _parse_device_index(sel, all_devices)
            if idx is None:
                messagebox.showwarning("SC Haptic", "Aucun device sélectionné.", parent=self._root)
                return
            self._ctrl._audio.play_test_tone(idx)

        def test_haptic_device():
            self._ctrl.test_fire("explosion")

        btn_row = tk.Frame(f_audio, bg="#0a1220")
        btn_row.pack(padx=12, pady=6, fill="x")
        tk.Button(btn_row, text="🔊 TEST SORTIE AUDIO",
                  bg="#0f1a2c", fg="#19e6c1", font=uf(11), relief="flat", bd=1,
                  command=test_on_selected_device).pack(side="left", padx=(0, 6))
        tk.Button(btn_row, text="📳 TEST HAPTIQUE (NS-10G)",
                  bg="#1a1610", fg="#f0a020", font=uf(11), relief="flat", bd=1,
                  command=test_haptic_device).pack(side="left")

        # ── Tab : Keybinds ──
        f_keys = tk.Frame(nb, bg="#0a1220")
        log.info("Building tab: Touches")
        nb.add(f_keys, text=" Touches & Périph. ")

        # Status actionmaps.xml
        # Chemin actionmaps.xml avec bouton Parcourir
        tk.Label(f_keys, text="Fichier actionmaps.xml :",
                 bg="#0a1220", fg="#cfe0ea", font=uf(11)
                 ).pack(anchor="w", padx=12, pady=(10, 2))

        am_path_var = tk.StringVar(value=self._config.get("actionmaps_path", ""))

        am_row = tk.Frame(f_keys, bg="#0a1220")
        am_row.pack(fill="x", padx=12, pady=(0, 2))

        am_entry = ttk.Entry(am_row, textvariable=am_path_var, width=36)
        am_entry.pack(side="left")

        def _browse_am():
            from tkinter import filedialog
            path = filedialog.askopenfilename(
                parent=self._root,
                title="Selectionner actionmaps.xml",
                filetypes=[("XML files", "*.xml"), ("All files", "*.*")],
                initialdir=r"C:\Program Files\Roberts Space Industries",
            )
            if path:
                am_path_var.set(path)
                self._config["actionmaps_path"] = path
                _refresh_am_status()

        tk.Button(am_row, text="Parcourir", bg="#0f1a2c", fg="#19e6c1",
                  font=uf(10), relief="flat", bd=1,
                  command=_browse_am).pack(side="left", padx=(4, 0))

        am_status_var = tk.StringVar()
        am_status_lbl = tk.Label(f_keys, textvariable=am_status_var,
                                  bg="#0a1220", font=uf(10))
        am_status_lbl.pack(anchor="w", padx=12, pady=(0, 4))

        def _refresh_am_status():
            custom = am_path_var.get().strip()
            detected = parse_actionmaps(custom)
            if detected:
                am_status_var.set(
                    f"OK : {len(detected)} action(s) detectee(s) : "
                    + ", ".join(detected.keys()))
                am_status_lbl.config(fg="#1de9b6")
            else:
                am_status_var.set("Fichier non trouve ou aucune action reconnue")
                am_status_lbl.config(fg="#f0a020")

        _refresh_am_status()

        # ── Télémétrie : mot de passe du jeu (obligatoire depuis Star Citizen 5.0) ──
        tk.Label(f_keys, text="Mot de passe de télémétrie (laisser vide = lecture automatique dans ton profil) :",
                 bg="#0a1220", fg="#cfe0ea", font=uf(11)
                 ).pack(anchor="w", padx=12, pady=(8, 2))
        pp_var = tk.StringVar(value=(self._config.get("telemetry", {}) or {}).get("passphrase", ""))
        pp_row = tk.Frame(f_keys, bg="#0a1220")
        pp_row.pack(fill="x", padx=12, pady=(0, 2))
        pp_entry = ttk.Entry(pp_row, textvariable=pp_var, width=36, show="•")
        pp_entry.pack(side="left")
        pp_status_var = tk.StringVar()
        pp_status_lbl = tk.Label(f_keys, textvariable=pp_status_var, bg="#0a1220", font=uf(10))

        def _refresh_pp_status(*_):
            tcfg = dict(self._config.get("telemetry", {}) or {})
            tcfg["passphrase"] = pp_var.get().strip()
            _pp, src = find_passphrase(tcfg, self._config.get("log_path", ""))
            msg = {"manuel": ("Mot de passe saisi à la main.", "#1de9b6"),
                   "profil": ("Mot de passe lu automatiquement dans ton profil Star Citizen.", "#1de9b6"),
                   "manuel invalide": ("Mot de passe invalide (128 caractères ASCII max, sans espace aux extrémités).", "#ff4d4d"),
                   }.get(src, ("Introuvable dans le profil : copie-le depuis Options > Comms, FOIP, VR & Head Tracking "
                               "(« Game Telemetry Passphrase »).", "#f0a020"))
            pp_status_var.set(msg[0])
            pp_status_lbl.config(fg=msg[1])

        def _toggle_pp():
            shown = pp_entry.cget("show") == ""
            pp_entry.config(show="•" if shown else "")

        tk.Button(pp_row, text="Afficher", bg="#0f1a2c", fg="#19e6c1", font=uf(10),
                  relief="flat", bd=1, command=_toggle_pp).pack(side="left", padx=(4, 0))
        tk.Button(pp_row, text="Détecter", bg="#0f1a2c", fg="#19e6c1", font=uf(10),
                  relief="flat", bd=1, command=_refresh_pp_status).pack(side="left", padx=(4, 0))
        pp_status_lbl.pack(anchor="w", padx=12, pady=(0, 4))
        _refresh_pp_status()

        # Post-combustion, train, allumage/arrêt moteur et Quantum viennent de la télémétrie : plus de touche à régler
        # (les anciennes touches restent en config et ne servent que si la télémétrie est indisponible)
        ACTION_LABELS = {
            "fire":          "Tir armes",
        }

        def _apply_devices():
            """Applique tout de suite activation / iCUE / intensité / bindings
            (sans attendre SAUVEGARDER) : un rebind est actif immédiatement."""
            device_tab.collect()
            self._ctrl.update_config(self._config)

        device_tab = DeviceTab(tk, ttk, self._root, f_keys, self._config, ACTION_LABELS,
                               on_changed=_apply_devices)

        tk.Label(f_keys,
                 text="Combo : ctrl+b  alt+shift   ·   Long : r:long  b:long:0.6 (seuil en s)\n"
                      "Plusieurs boutons pour une action : sépare-les par une virgule.  "
                      "Ces réglages s'appliquent immédiatement.\n"
                      "Les effets ne se déclenchent que lorsque Star Citizen est au premier plan "
                      "(comme pour le clavier).",
                 bg="#0a1220", fg="#6b8196", font=uf(10), justify="left"
                 ).pack(anchor="w", padx=12, pady=(6, 2))

        keys_btn_row = tk.Frame(f_keys, bg="#0a1220")
        keys_btn_row.pack(fill="x", padx=12, pady=(0, 2))
        am_btn = tk.Button(keys_btn_row, text="⟳ Re-lire actionmaps.xml",
                           bg="#0a1220", fg="#19e6c1", font=uf(10), relief="flat")

        def _resync_am():
            self._config["actionmaps_path"] = am_path_var.get().strip()
            self._ctrl._sync_actionmaps()
            device_tab.reload(settings=False)
            _refresh_am_status()
            am_btn.config(fg="#1de9b6", text="✔ ActionMaps relus")
            am_btn.after(1500, lambda: am_btn.config(fg="#19e6c1", text="⟳ Re-lire actionmaps.xml"))

        am_btn.config(command=_resync_am)
        am_btn.pack(side="left")

        # Bouton Reset bindings
        def _reset_bindings():
            """Remet les bindings par défaut (activations / iCUE / intensités inchangées)."""
            device_tab.reset_defaults()
            self._ctrl.update_config(self._config)
            reset_btn.config(fg="#1de9b6", text="✔ Remis par défaut")
            reset_btn.after(1500, lambda: reset_btn.config(
                fg="#ff6644", text="↺ Remettre les bindings par défaut"))

        reset_btn = tk.Button(keys_btn_row, text="↺ Remettre les bindings par défaut",
                              bg="#0a1220", fg="#ff6644", font=uf(10),
                              relief="flat", command=_reset_bindings)
        reset_btn.pack(side="left", padx=(14, 0))

        # ── Tab : Effets (vibration + lumière iCUE, par event) ──
        log.info("Building tab: Effets")
        f_fx = tk.Frame(nb, bg="#0a1220")
        nb.add(f_fx, text=" Effets ")
        tk.Label(f_fx, text="Effets par event — vibration et éclairage iCUE réglés au même endroit",
                 bg="#0a1220", fg="#cfe0ea", font=uf(11)).pack(anchor="w", padx=12, pady=(10, 4))

        fx_event_var = tk.StringVar(value=list(HAPTIC_EVENTS.keys())[0])
        vib_event_var = icue_event_var = fx_event_var          # un seul sélecteur pour les deux réglages
        fx_actions = {}                                         # remplis par _build_vib_ui / _build_icue_ui
        fx_sel_frame = tk.Frame(f_fx, bg="#0a1220")
        fx_sel_frame.pack(fill="x", padx=12, pady=(0, 6))
        fx_combo = ttk.Combobox(fx_sel_frame, textvariable=fx_event_var,
                                values=[f"{k}  ({HAPTIC_EVENTS[k]['label']})" for k in HAPTIC_EVENTS],
                                state="readonly", width=40)
        fx_combo.pack(side="left")

        fx_btn_row = tk.Frame(f_fx, bg="#0a1220")
        fx_btn_row.pack(side="bottom", fill="x", padx=12, pady=(4, 8))
        fx_body = tk.Frame(f_fx, bg="#0a1220")
        fx_body.pack(fill="both", expand=True, padx=8)
        f_vib = tk.LabelFrame(fx_body, text=" Vibration ", bg="#0a1220", fg="#f0a020",
                              font=uf(11), bd=1, relief="groove")
        f_vib.pack(side="left", fill="both", expand=True, padx=(0, 4))
        f_icue = tk.LabelFrame(fx_body, text=" Éclairage iCUE ", bg="#0a1220", fg="#f0a020",
                               font=uf(11), bd=1, relief="groove")
        f_icue.pack(side="left", fill="both", expand=True, padx=(4, 0))

        vib_layers_frame = tk.Frame(f_vib, bg="#0a1220")
        vib_layers_frame.pack(fill="both", expand=True, padx=8, pady=4)

        vib_layer_vars = {}   # layer_idx → {freq, duration, gain, wave}

        def _build_vib_ui(event_id=None):
            if event_id is None:
                raw = vib_event_var.get().split("  ")[0].strip()
                event_id = raw
            for w in vib_layers_frame.winfo_children():
                w.destroy()
            vib_layer_vars.clear()
            ev_def = self._ctrl.get_event_def(event_id)
            layers = ev_def.get("layers", [])
            WAVES = ["sine", "sawtooth", "square", "triangle"]

            for li, layer in enumerate(layers):
                grp = tk.LabelFrame(vib_layers_frame, text=f" Layer {li+1} ",
                                    bg="#0a1220", fg="#f0a020",
                                    font=uf(10), bd=1, relief="flat",
                                    highlightbackground="#1d3a52", highlightthickness=1)
                grp.pack(fill="x", pady=3)
                vars_d = {}
                vib_layer_vars[li] = vars_d

                # Fréquence
                r1 = tk.Frame(grp, bg="#0a1220"); r1.pack(fill="x", padx=8, pady=2)
                tk.Label(r1, text="Fréq (Hz)", bg="#0a1220", fg="#6b8196",
                         font=uf(10), width=12, anchor="w").pack(side="left")
                fq_v = tk.DoubleVar(value=layer["freq"])
                vars_d["freq"] = fq_v
                fq_lbl = tk.Label(r1, text=f"{fq_v.get():.0f}", bg="#0a1220", fg="#f0a020",
                                  font=uf(11), width=5)
                fq_lbl.pack(side="right")
                tk.Scale(r1, variable=fq_v, from_=10, to=200, orient="horizontal",
                         bg="#0a1220", fg="#cfe0ea", highlightthickness=0, bd=0,
                         troughcolor="#0f1a2c", length=200, showvalue=False,
                         command=lambda v, l=fq_lbl: l.config(text=f"{float(v):.0f}")
                         ).pack(side="left", fill="x", expand=True, padx=(4,4))

                # Durée
                r2 = tk.Frame(grp, bg="#0a1220"); r2.pack(fill="x", padx=8, pady=2)
                tk.Label(r2, text="Durée (s)", bg="#0a1220", fg="#6b8196",
                         font=uf(10), width=12, anchor="w").pack(side="left")
                dur_v = tk.DoubleVar(value=layer["duration"])
                vars_d["duration"] = dur_v
                dur_lbl = tk.Label(r2, text=f"{dur_v.get():.2f}", bg="#0a1220", fg="#f0a020",
                                   font=uf(11), width=5)
                dur_lbl.pack(side="right")
                tk.Scale(r2, variable=dur_v, from_=0.05, to=3.0, resolution=0.05,
                         orient="horizontal", bg="#0a1220", fg="#cfe0ea",
                         highlightthickness=0, bd=0, troughcolor="#0f1a2c",
                         length=200, showvalue=False,
                         command=lambda v, l=dur_lbl: l.config(text=f"{float(v):.2f}")
                         ).pack(side="left", fill="x", expand=True, padx=(4,4))

                # Gain
                r3 = tk.Frame(grp, bg="#0a1220"); r3.pack(fill="x", padx=8, pady=2)
                tk.Label(r3, text="Gain", bg="#0a1220", fg="#6b8196",
                         font=uf(10), width=12, anchor="w").pack(side="left")
                gain_v = tk.DoubleVar(value=layer["gain"])
                vars_d["gain"] = gain_v
                gain_lbl = tk.Label(r3, text=f"{gain_v.get():.2f}", bg="#0a1220", fg="#f0a020",
                                    font=uf(11), width=5)
                gain_lbl.pack(side="right")
                tk.Scale(r3, variable=gain_v, from_=0.0, to=1.0, resolution=0.01,
                         orient="horizontal", bg="#0a1220", fg="#cfe0ea",
                         highlightthickness=0, bd=0, troughcolor="#0f1a2c",
                         length=200, showvalue=False,
                         command=lambda v, l=gain_lbl: l.config(text=f"{float(v):.2f}")
                         ).pack(side="left", fill="x", expand=True, padx=(4,4))

                # Waveform
                r4 = tk.Frame(grp, bg="#0a1220"); r4.pack(fill="x", padx=8, pady=(2,6))
                tk.Label(r4, text="Forme onde", bg="#0a1220", fg="#6b8196",
                         font=uf(10), width=12, anchor="w").pack(side="left")
                wave_v = tk.StringVar(value=layer.get("wave","sine"))
                vars_d["wave"] = wave_v
                for wname in WAVES:
                    tk.Radiobutton(r4, text=wname, variable=wave_v, value=wname,
                                   bg="#0a1220", fg="#cfe0ea", selectcolor="#0f1a2c",
                                   activebackground="#0a1220",
                                   font=uf(10)).pack(side="left", padx=2)

            def _apply_vib():
                raw = vib_event_var.get().split("  ")[0].strip()
                for li, vars_d in vib_layer_vars.items():
                    self._ctrl.set_haptic_override(raw, li, "freq",     round(vars_d["freq"].get(), 1))
                    self._ctrl.set_haptic_override(raw, li, "duration", round(vars_d["duration"].get(), 3))
                    self._ctrl.set_haptic_override(raw, li, "gain",     round(vars_d["gain"].get(), 3))
                    self._ctrl.set_haptic_override(raw, li, "wave",     vars_d["wave"].get())

            def _reset_vib():
                raw = vib_event_var.get().split("  ")[0].strip()
                self._ctrl.reset_haptic_override(raw)
                _build_vib_ui(raw)

            fx_actions["vib_apply"] = _apply_vib
            fx_actions["vib_reset"] = _reset_vib

        _build_vib_ui()

        # ── Éclairage iCUE (colonne de droite de l'onglet Effets) ──
        log.info("Building tab: iCUE")

        # Status connexion
        icue_avail = self._ctrl._icue.available
        icue_status_text = "✔ iCUE connecté — devices RGB actifs" if icue_avail \
                           else "⚠ iCUE non disponible (cuesdk non installé ou iCUE absent)"
        icue_status_color = "#1de9b6" if icue_avail else "#f0a020"
        tk.Label(f_icue, text=icue_status_text, bg="#0a1220", fg=icue_status_color,
                 font=uf(10)).pack(anchor="w", padx=12, pady=(10, 2))

        if not icue_avail:
            tk.Label(f_icue,
                     text="Pour activer :\n"
                          "  1. python -m pip install cuesdk\n"
                          "  2. iCUE -> Parametres -> Activer le controle tiers\n"
                          "  3. Relancer SC 4DX",
                     bg="#0a1220", fg="#f0a020", font=uf(10), justify="left"
                     ).pack(anchor="w", padx=12, pady=(0, 8))

        # Activation globale
        icue_enabled_var = tk.BooleanVar(
            value=self._config.get("icue", {}).get("enabled", True))
        tk.Checkbutton(f_icue, text="Activer les effets iCUE RGB",
                        variable=icue_enabled_var,
                        bg="#0a1220", fg="#cfe0ea", selectcolor="#0f1a2c",
                        activebackground="#0a1220", font=uf(11)
                        ).pack(anchor="w", padx=12, pady=(6, 8))

        tk.Frame(f_icue, bg="#1d3a52", height=1).pack(fill="x", padx=10)

        # Éditeur par event
        tk.Label(f_icue, text="Couleur et animation par event :",
                 bg="#0a1220", fg="#cfe0ea", font=uf(11)
                 ).pack(anchor="w", padx=12, pady=(8, 4))

        icue_edit_frame = tk.Frame(f_icue, bg="#0a1220")
        icue_edit_frame.pack(fill="x", padx=12, pady=4)
        icue_ev_vars = {}  # event_id → {r, g, b, anim, duration}

        def _build_icue_ui(event_id=None):
            if event_id is None:
                event_id = icue_event_var.get().split("  ")[0].strip()
            for w in icue_edit_frame.winfo_children():
                w.destroy()
            ev_cfg = self._config.get("icue", {}).get("events", {}).get(event_id, {})

            rv = tk.IntVar(value=ev_cfg.get("r", 255))
            gv = tk.IntVar(value=ev_cfg.get("g", 255))
            bv = tk.IntVar(value=ev_cfg.get("b", 255))
            anv = tk.StringVar(value=ev_cfg.get("anim", "flash"))
            durv = tk.DoubleVar(value=ev_cfg.get("duration", 0.3))
            icue_ev_vars[event_id] = {"r": rv, "g": gv, "b": bv,
                                       "anim": anv, "duration": durv}

            # Prévisualisation couleur
            preview_frame = tk.Frame(icue_edit_frame, bg="#0a1220")
            preview_frame.pack(fill="x", pady=4)
            preview_canvas = tk.Canvas(preview_frame, width=48, height=24,
                                       bg="#0a1220", highlightthickness=1,
                                       highlightbackground="#1d3a52")
            preview_canvas.pack(side="left", padx=(0, 8))

            def _update_preview(*_):
                r_val = rv.get(); g_val = gv.get(); b_val = bv.get()
                hex_col = f"#{r_val:02x}{g_val:02x}{b_val:02x}"
                preview_canvas.config(bg=hex_col)

            # Sliders RGB
            for label, var, color in [
                ("R", rv, "#ff4444"), ("G", gv, "#44ff44"), ("B", bv, "#4488ff")
            ]:
                row = tk.Frame(icue_edit_frame, bg="#0a1220")
                row.pack(fill="x", pady=1)
                tk.Label(row, text=label, bg="#0a1220", fg=color,
                         font=uf(11), width=3).pack(side="left")
                val_lbl = tk.Label(row, text=f"{var.get():3d}", bg="#0a1220",
                                   fg=color, font=uf(11), width=4)
                val_lbl.pack(side="right")
                tk.Scale(row, variable=var, from_=0, to=255, orient="horizontal",
                         bg="#0a1220", fg="#cfe0ea", highlightthickness=0, bd=0,
                         troughcolor="#0f1a2c", length=260, showvalue=False,
                         command=lambda v, l=val_lbl, vv=var: (
                             l.config(text=f"{int(float(v)):3d}"),
                             _update_preview())
                         ).pack(side="left", fill="x", expand=True, padx=4)

            _update_preview()

            # Champ HEX
            hex_row = tk.Frame(icue_edit_frame, bg="#0a1220")
            hex_row.pack(fill="x", pady=(4, 2))
            tk.Label(hex_row, text="HEX :", bg="#0a1220", fg="#cfe0ea",
                     font=uf(11), width=12, anchor="w").pack(side="left")
            hex_var = tk.StringVar()

            def _rgb_to_hex():
                hex_var.set(f"#{rv.get():02X}{gv.get():02X}{bv.get():02X}")

            def _hex_to_rgb(*_):
                val = hex_var.get().strip().lstrip("#")
                if len(val) == 6:
                    try:
                        rv.set(int(val[0:2], 16))
                        gv.set(int(val[2:4], 16))
                        bv.set(int(val[4:6], 16))
                        _update_preview()
                    except ValueError:
                        pass

            _rgb_to_hex()

            hex_entry = ttk.Entry(hex_row, textvariable=hex_var, width=10,
                                   font=uf(11))
            hex_entry.pack(side="left", padx=(4, 4))
            hex_entry.bind("<Return>",   _hex_to_rgb)
            hex_entry.bind("<FocusOut>", _hex_to_rgb)

            # Mettre à jour le hex quand les sliders bougent
            for _var in (rv, gv, bv):
                _var.trace_add("write", lambda *_: _rgb_to_hex())

            tk.Button(hex_row, text="Copier", bg="#0f1a2c", fg="#19e6c1",
                      font=uf(10), relief="flat",
                      command=lambda: (
                          self._root.clipboard_clear(),
                          self._root.clipboard_append(hex_var.get())
                      )).pack(side="left")

            # Animation
            anim_row = tk.Frame(icue_edit_frame, bg="#0a1220")
            anim_row.pack(fill="x", pady=(6, 2))
            tk.Label(anim_row, text="Animation :", bg="#0a1220", fg="#cfe0ea",
                     font=uf(11), width=12, anchor="w").pack(side="left")
            for anim_name in iCUEController.ANIM_TYPES:
                tk.Radiobutton(anim_row, text=anim_name, variable=anv,
                               value=anim_name, bg="#0a1220", fg="#cfe0ea",
                               selectcolor="#0f1a2c", activebackground="#0a1220",
                               font=uf(10)).pack(side="left", padx=4)

            # Durée
            dur_row = tk.Frame(icue_edit_frame, bg="#0a1220")
            dur_row.pack(fill="x", pady=2)
            tk.Label(dur_row, text="Durée (s) :", bg="#0a1220", fg="#cfe0ea",
                     font=uf(11), width=12, anchor="w").pack(side="left")
            dur_lbl = tk.Label(dur_row, text=f"{durv.get():.2f}", bg="#0a1220",
                               fg="#f0a020", font=uf(11), width=5)
            dur_lbl.pack(side="right")
            tk.Scale(dur_row, variable=durv, from_=0.05, to=3.0, resolution=0.05,
                     orient="horizontal", bg="#0a1220", fg="#cfe0ea",
                     highlightthickness=0, bd=0, troughcolor="#0f1a2c",
                     length=260, showvalue=False,
                     command=lambda v, l=dur_lbl: l.config(text=f"{float(v):.2f}")
                     ).pack(side="left", fill="x", expand=True, padx=4)

            def _apply_icue():
                eid = icue_event_var.get().split("  ")[0].strip()
                evs = self._config.setdefault("icue", {}).setdefault("events", {})
                evs[eid] = {
                    "r": rv.get(), "g": gv.get(), "b": bv.get(),
                    "anim": anv.get(),
                    "duration": round(durv.get(), 2),
                }
                self._ctrl.update_config(self._config)

            fx_actions["icue_apply"] = _apply_icue

        _build_icue_ui()

        # Boutons communs : une seule action pour la vibration ET la lumière de l'event choisi
        def _fx_current():
            return fx_event_var.get().split("  ")[0].strip()

        def _fx_apply():
            for k in ("vib_apply", "icue_apply"):
                try:
                    fx_actions[k]()
                except Exception as _e:
                    log.warning(f"Effets : {k} impossible : {_e}")
            fx_apply_btn.config(bg="#004d20", text="✔ APPLIQUÉ")
            fx_apply_btn.after(1200, lambda: fx_apply_btn.config(bg="#1a1610", text="✔ APPLIQUER"))

        def _fx_test():
            _fx_apply()
            self._ctrl.test_fire(_fx_current())

        def _fx_reset():
            eid = _fx_current()
            fx_actions["vib_reset"]()
            default = (DEFAULT_CONFIG.get("icue", {}).get("events", {}) or {}).get(eid)
            if default is not None:
                self._config.setdefault("icue", {}).setdefault("events", {})[eid] = dict(default)
                self._ctrl.update_config(self._config)
            _build_icue_ui(eid)

        def _fx_select(evt=None):
            _build_vib_ui()
            _build_icue_ui()

        fx_apply_btn = tk.Button(fx_btn_row, text="✔ APPLIQUER", bg="#1a1610", fg="#1de9b6",
                                 font=uf(11), relief="flat", command=_fx_apply)
        fx_apply_btn.pack(side="left", padx=(0, 6))
        tk.Button(fx_btn_row, text="▶ TESTER (vibration + lumière)", bg="#0f1a2c", fg="#19e6c1",
                  font=uf(11), relief="flat", command=_fx_test).pack(side="left", padx=6)
        tk.Button(fx_btn_row, text="↺ DÉFAUTS", bg="#1a1610", fg="#f0a020",
                  font=uf(11), relief="flat", command=_fx_reset).pack(side="left", padx=6)
        fx_combo.bind("<<ComboboxSelected>>", _fx_select)

        # ── Tab : Events ──
        f_events = tk.Frame(nb, bg="#0a1220")
        log.info("Building tab: Events")
        nb.add(f_events, text=" Events ")

        tk.Label(f_events, text="Activer / désactiver les feedbacks :",
                 bg="#0a1220", fg="#cfe0ea", font=uf(11)).pack(anchor="w", padx=12, pady=(14, 6))

        ev_vars = {}
        ev_labels = {ev: HAPTIC_EVENTS[ev]["label"] for ev in HAPTIC_EVENTS}
        enabled = self._config.get("events_enabled", {})
        for ev_id, label in ev_labels.items():
            row = tk.Frame(f_events, bg="#0a1220")
            row.pack(fill="x", padx=12, pady=2)
            var = tk.BooleanVar(value=enabled.get(ev_id, True))
            ev_vars[ev_id] = var
            tk.Checkbutton(row, text=label, variable=var, bg="#0a1220", fg="#cfe0ea",
                           selectcolor="#0f1a2c", activebackground="#0a1220",
                           font=uf(11)).pack(side="left")
            tk.Button(row, text="▶", bg="#0a1220", fg="#f0a020", relief="flat",
                      font=uf(10),
                      command=lambda e=ev_id: self._ctrl.trigger(e)).pack(side="right")

        # Plus de bouton « Sauvegarder » : enregistrement automatique (voir fin de show())
        def save():
            sel = dev_var.get().strip()
            self._config["audio_device"]  = sel
            self._config["master_volume"] = round(vol_var.get(), 2)
            self._config["log_path"]      = log_var.get().strip()
            self._config["usb_detection"]   = usb_det_var.get()
            self._config["update_check"]    = bool(upd_var.get())
            self._config.setdefault("telemetry", {})["passphrase"] = pp_var.get().strip()
            self._config["audio_mode"]      = audio_mode_var.get()
            self._config["actionmaps_path"] = am_path_var.get().strip()
            self._config.setdefault("icue", {})["enabled"] = icue_enabled_var.get()
            device_tab.collect()
            for ev_id, var in ev_vars.items():
                self._config["events_enabled"][ev_id] = var.get()
            self._ctrl.update_config(self._config)
            # Rafraîchir la status bar
            new_active = self._ctrl.get_active_device()
            new_name = next((d["name"] for d in all_devices if d["index"] == new_active), "Non détecté")
            is_sil = self._ctrl._audio._silent
            status_label.config(
                text="⚠ MODE SILENCIEUX — NS-10G non détecté" if is_sil else f"Device actif : {new_name}",
                fg="#ff4d4d" if is_sil else "#1de9b6"
            )
            log.info("Config saved and applied")

        self._save_fn = save

        # Pas de bouton Fermer/Réduire — la croix Windows gère tout via WM_DELETE_WINDOW

        # Checkbox "désactiver détection USB"
        usb_det_var = tk.BooleanVar(value=self._config.get("usb_detection", True))
        usb_chk_frame = tk.Frame(self._root, bg="#0a1220")
        usb_chk_frame.pack(fill="x", padx=10, pady=(0,2))
        tk.Checkbutton(usb_chk_frame,
                       text="Détection USB automatique (décocher = sélection manuelle uniquement)",
                       variable=usb_det_var, bg="#0a1220", fg="#6b8196",
                       selectcolor="#0f1a2c", activebackground="#0a1220",
                       font=uf(10)
                       ).pack(side="left")

        # ── Cases à cocher : coche toujours bien visible (blanc) ──
        # Sous Windows la coche prend la couleur fg (et activeforeground au survol).
        def _fix_check_colors(w):
            try:
                if isinstance(w, tk.Checkbutton):
                    _r, _g, _b = [v / 65535.0 for v in w.winfo_rgb(str(w.cget("fg")))]
                    if (0.2126 * _r + 0.7152 * _g + 0.0722 * _b) < 0.5:
                        w.config(fg="#ffffff")          # fg trop sombre → coche invisible
                    w.config(activeforeground="#ffffff", selectcolor="#0f1a2c")
            except Exception:
                pass
            for _c in w.winfo_children():
                _fix_check_colors(_c)
        _fix_check_colors(self._root)

        # ── Enregistrement automatique : 0,7 s après la dernière modification ──
        _auto = {"id": None}

        def _autosave_run():
            _auto["id"] = None
            try:
                save()
            except Exception as _e:
                log.debug(f"autosave: {_e}")

        def _autosave(*_a):
            try:
                if _auto["id"] is not None:
                    self._root.after_cancel(_auto["id"])
                _auto["id"] = self._root.after(700, _autosave_run)
            except Exception:
                pass

        for _v in (audio_mode_var, dev_var, vol_var, log_var, usb_det_var, am_path_var,
                   icue_enabled_var, upd_var, pp_var, *ev_vars.values()):
            try:
                _v.trace_add("write", _autosave)
            except Exception as _e:
                log.debug(f"autosave trace: {_e}")

        # Pas de mainloop() ici — le Toplevel partage celui du tk_root principal


def run_tray(controller: HapticController, config: dict):
    """
    Architecture :
      - tk.Tk() cachée → mainloop tkinter sur le thread principal
      - pystray dans un thread daemon séparé
      - ConfigWindow utilise Toplevel → partage le mainloop
      - Fermer la config ne tue pas l'app
      - Quitter (menu tray) → shutdown propre via threading.Event
    """
    import tkinter as tk

    # Fenêtre tkinter principale — CACHÉE, sert uniquement de root pour le mainloop
    tk_root = tk.Tk()
    tk_root.withdraw()
    tk_root.title("SC 4DX")
    # Icone application (fichier .ico si présent, sinon PNG embarqué)
    try:
        from PIL import ImageTk as _PILTk
        _img = load_app_icon(32)
        if _img is not None:
            _tk_img = _PILTk.PhotoImage(_img)
            tk_root.wm_iconphoto(True, _tk_img)
            tk_root._icon_ref = _tk_img
            log.info("Icone application chargee")
        else:
            log.warning("Icone SC 4DX indisponible (PIL absent ?)")
    except Exception as _e:
        log.debug(f"icon error: {_e}")

    config_win = ConfigWindow(controller, config, tk_root=tk_root)
    _quit_evt  = threading.Event()

    try:
        import pystray

        icon_img = load_app_icon() or create_tray_icon_image()

        def _schedule(fn):
            """Planifie fn dans le thread tkinter principal (thread-safe)."""
            try:
                tk_root.after(0, fn)
            except Exception:
                pass

        def on_configure(icon, item):
            _schedule(config_win.show)

        def on_test(icon, item):
            # Déclencher depuis le thread tkinter pour éviter conflit sounddevice
            _schedule(lambda: controller.trigger("afterburner"))

        def on_quit(icon, item):
            log.info("Quit requested via tray")
            _quit_evt.set()

            def _save_and_quit():
                config_win.save_now()
                tk_root.quit()
            # Enregistrer puis arrêter le mainloop tkinter depuis son propre thread
            _schedule(_save_and_quit)

        menu = pystray.Menu(
            pystray.MenuItem("⚙ Configurer", on_configure, default=True),
            pystray.MenuItem("▶ Test haptique", on_test),
            pystray.MenuItem("⬆ Page GitHub / mises à jour", lambda icon, item: open_releases_page()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("✕ Quitter", on_quit),
        )
        icon = pystray.Icon("SC Haptic", icon_img, "SC 4DX", menu)

        def _tray_thread():
            """pystray tourne dans un thread daemon."""
            try:
                icon.run()
            except Exception as e:
                log.error(f"Tray error: {e}")
                _quit_evt.set()
                _schedule(tk_root.quit)

        tray_t = threading.Thread(target=_tray_thread, daemon=True, name="TrayThread")
        tray_t.start()
        log.info("Tray thread started")

        # Vérification automatique (seulement si l'utilisateur l'a activée) : au plus 1×/24 h
        def _auto_update_check():
            def _work():
                res = check_for_update()
                config["update_last_check"] = time.time()
                if res["status"] == "update":
                    log.info(f"Mise à jour disponible : {res['latest']} (installée : v{APP_VERSION}) — {RELEASES_URL}")
                    try:
                        icon.notify(f"Nouvelle version {res['latest']} disponible.\nMenu de l'icône → Page GitHub.",
                                    "SC 4DX")
                    except Exception:
                        pass
                else:
                    log.info(f"Mise à jour : {res['status']} {res.get('detail', '')}".rstrip())
            threading.Thread(target=_work, daemon=True, name="UpdateAuto").start()

        if config.get("update_check") and time.time() - float(config.get("update_last_check") or 0) >= UPDATE_INTERVAL_S:
            tk_root.after(8000, _auto_update_check)

        # Ouvrir la fenêtre config au démarrage (après un court délai pour que
        # pystray soit initialisé et l'icône visible dans la barre)
        tk_root.after(300, config_win.show)

        # Mainloop tkinter sur le thread principal (bloquant jusqu'au quit)
        try:
            tk_root.mainloop()
        except Exception as e:
            log.error(f"Tkinter mainloop error: {e}")

        config_win.save_now()          # dernier filet : rien n'est perdu à la fermeture

        # Après mainloop → cleanup
        _quit_evt.set()
        try:
            icon.stop()
        except Exception:
            pass

    except ImportError:
        log.warning("pystray non disponible — mode console")
        config_win.show()   # ouvre en Toplevel, mais sans tray on affiche quand même
        try:
            tk_root.mainloop()
        except Exception:
            pass
        _run_console(controller, config_win)


def _run_console(controller: HapticController, config_win=None):
    """Mode fallback console si pystray absent."""
    print("\n" + "="*50)
    print("  SC HAPTIC MANAGER — Mode Console")
    print("  BST-1 + NS-10G actif")
    print("="*50)
    print("  [ENTER] Ouvrir config | [q] Quitter")
    print()
    try:
        while True:
            line = input()
            if line.strip().lower() == "q":
                controller.stop()
                break
            elif config_win:
                config_win.show()
    except (EOFError, KeyboardInterrupt):
        controller.stop()


# ── Entry point ────────────────────────────────────────────────────────────────
def main():
    # Vérifier qu'aucune instance n'est déjà en cours
    if not _acquire_singleton():
        # Afficher une petite fenêtre d'alerte si tkinter dispo
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk(); r.withdraw()
            messagebox.showwarning(
                "SC 4DX",
                "SC 4DX est déjà en cours d'exécution.\n"
                "Vérifiez l'icône dans la barre système."
            )
            r.destroy()
        except Exception:
            pass
        sys.exit(0)

    log.info("=" * 50)
    log.info("SC 4DX starting")
    log.info(f"Config: {_priv(CONFIG_PATH)}")
    log.info(f"Log:    {_priv(LOG_PATH)}")

    try:
        config = load_config()
        controller = HapticController(config)
        controller.start()
    except Exception as e:
        log.error(f"Erreur au démarrage : {e}", exc_info=True)
        # Afficher l'erreur à l'utilisateur avant de quitter
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk(); r.withdraw()
            messagebox.showerror(
                "SC 4DX — Erreur",
                f"Erreur au démarrage :\n{e}\n\n"
                f"Consultez le log :\n{LOG_PATH}"
            )
            r.destroy()
        except Exception:
            pass
        _release_singleton()
        sys.exit(1)

    try:
        run_tray(controller, config)
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log.error(f"Erreur run_tray : {e}", exc_info=True)
    finally:
        try:
            save_config(config)            # filet de sécurité : config.json à jour à la sortie
        except Exception as e:
            log.warning(f"Sauvegarde finale impossible : {e}")
        controller.stop()
        _release_singleton()
        log.info("SC 4DX stopped")
        sys.exit(0)


if __name__ == "__main__":
    main()
