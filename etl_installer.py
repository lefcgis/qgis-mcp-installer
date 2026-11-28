#!/usr/bin/env python3
"""
QGIS MCP — Instalador ETL (Extract · Transform · Load)
======================================================

Aprovisiona de cero un equipo Windows —o Linux (Ubuntu / Debian)— para usar
QGIS con Claude AI vía el Model Context Protocol, en 6 pasos + una verificación
final. Lo que sigue describe Windows; en Linux los pasos 1 y 2 instalan con apt
desde los repositorios oficiales de Anthropic y de qgis.org (clave verificada
por huella GPG) y los pasos 3 a 7 son los mismos:

    1. Claude Desktop         (detecta; si falta, instala el Setup.exe oficial
                               por usuario —sin admin— y lo deja en la última
                               versión estable del canal de Anthropic)
    2. QGIS 3.44 LTR          (detecta; si falta, instala el último parche de la
                               serie 3.44 y lee la versión del binario. SIN
                               admin usa OSGeo4W en la carpeta del usuario)
    3. Entorno de Python      (uv + CPython propio + carpeta de librerías
                               aislada; no depende del Python del sistema ni
                               del de QGIS, ni crea ejecutables sin firma)
    4. Plugin + servidor MCP  (descarga el fork e instala el servidor)
    5. Configura QGIS         (despliega el plugin y lo habilita en el perfil)
    6. Configura Claude       (escribe claude_desktop_config.json, con respaldo)
    7. Verificación           (arranca el servidor MCP como lo haría Claude y
                               comprueba que responde; nada de "listo" a ciegas)

FILOSOFÍA DE DISEÑO
-------------------
Este instalador es DELIBERADAMENTE transparente y auditable:

  • Todo lo que descarga está declarado en `manifest.py`, en claro.
  • Cada acción se imprime en pantalla y se registra en un log con fecha,
    incluida la salida de los programas que ejecuta.
  • Los binarios se verifican por firma Authenticode o por SHA-256 fijado
    antes de ejecutarse. Nada se ejecuta a ciegas.
  • El usuario elige la carpeta raíz de instalación.
  • No hay ofuscación, empaquetado anti-análisis ni evasión de detección.

Uso:
    python etl_installer.py                     # asistente interactivo
    python etl_installer.py --non-interactive --base-dir "D:/QGIS-Claude"
    python etl_installer.py --dry-run           # muestra el plan, no toca nada
    python etl_installer.py --steps 4-7         # solo plugin + configuración
    python etl_installer.py --steps 7           # solo verificar
    python etl_installer.py --uninstall         # quita plugin y configuración

Códigos de salida: 0 = todo correcto · 1 = un paso falló ·
2 = completado, pero queda algo por hacer a mano · 130 = cancelado.
"""

from __future__ import annotations

import argparse
import bz2
import dataclasses
import datetime as _dt
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import manifest
from messages import MSG

__version__ = "2.1.0"

IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
FROZEN = bool(getattr(sys, "frozen", False))
ALL_STEPS = (1, 2, 3, 4, 5, 6, 7)
YES = ("s", "si", "sí", "sim", "y", "yes")
NO = ("n", "no", "nao", "não")

# ─────────────────────────────────────────────────────────────────────────────
# Consola
# ─────────────────────────────────────────────────────────────────────────────

try:  # mejora acentos en consolas que soportan UTF-8; inofensivo si falla
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _enable_vt() -> bool:
    """Activa las secuencias ANSI en la consola clásica de Windows.

    Sin esto, en conhost los colores salen como basura («←[32m»).
    """
    if not IS_WIN:
        return True
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(k32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


_C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[32m", "yellow": "\033[33m", "red": "\033[31m",
    "cyan": "\033[36m",
}
if os.environ.get("NO_COLOR") or not sys.stdout.isatty() or not _enable_vt():
    _C = {k: "" for k in _C}

if FROZEN and IS_WIN:
    # PyInstaller (onefile) añade su carpeta temporal a la búsqueda de DLL y los
    # procesos hijos la heredan: un Python o un instalador lanzado desde aquí
    # podría cargar DLL equivocadas. Se restablece la búsqueda por defecto.
    try:
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Idioma (i18n): español (es) y portugués de Brasil (pt). Catálogo en messages.py
# ─────────────────────────────────────────────────────────────────────────────

LANG = "es"  # se fija en main() vía _detect_lang()


def _detect_lang(argv: list[str]) -> str:
    """Resuelve el idioma: --lang explícito > idioma de Windows > env > es."""
    for i, a in enumerate(argv):
        v = None
        if a == "--lang" and i + 1 < len(argv):
            v = argv[i + 1].lower()
        elif a.startswith("--lang="):
            v = a.split("=", 1)[1].lower()
        if v in ("es", "pt"):
            return v
        if v == "auto":
            break
    if IS_WIN:
        try:
            import ctypes
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            if langid & 0x3FF == 0x16:  # id primario 0x16 = portugués
                return "pt"
        except Exception:
            pass
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        if os.environ.get(var, "").lower().startswith("pt"):
            return "pt"
    return "es"


def T(key: str, **kw) -> str:
    """Devuelve el mensaje `key` en el idioma activo, formateado con `kw`."""
    entry = MSG[key]
    return (entry.get(LANG) or entry["es"]).format(**kw)


# ─────────────────────────────────────────────────────────────────────────────
# Logger
# ─────────────────────────────────────────────────────────────────────────────

class Logger:
    """Escribe a consola y, a la vez, a un archivo de log auditable.

    En modo consola-solo (dry-run) no crea ningún archivo ni carpeta.
    """

    def __init__(self, log_path: Path, to_file: bool = True):
        self.log_path = log_path
        self._fh = None
        if to_file:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = log_path.open("a", encoding="utf-8")
        self.file("===== " + T("log.session", ts=_dt.datetime.now().isoformat())
                  + " =====")

    def file(self, msg: str) -> None:
        """Solo al archivo de log (detalle para diagnóstico)."""
        if self._fh:
            self._fh.write(msg + "\n")
            self._fh.flush()

    def _both(self, console: str, plain: str) -> None:
        print(console, flush=True)
        self.file(plain)

    def line(self, msg: str = "") -> None:
        self._both(msg, msg)

    def step(self, n: int, title: str) -> None:
        text = T("ui.step_prefix", n=n, title=title)
        self._both(f"\n{_C['bold']}{_C['cyan']}{text}{_C['reset']}", "\n" + text)

    def info(self, msg: str) -> None:
        self._both(f"  {msg}", f"  {msg}")

    def sub(self, msg: str) -> None:
        """Salida de un programa externo (atenuada en pantalla)."""
        self._both(f"    {_C['dim']}{msg}{_C['reset']}", f"    | {msg}")

    def ok(self, msg: str) -> None:
        self._both(f"  {_C['green']}✓{_C['reset']} {msg}", f"  [OK] {msg}")

    def warn(self, msg: str) -> None:
        self._both(f"  {_C['yellow']}⚠{_C['reset']}  {msg}", f"  [AVISO] {msg}")

    def err(self, msg: str) -> None:
        self._both(f"  {_C['red']}✗{_C['reset']} {msg}", f"  [ERROR] {msg}")

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


# ─────────────────────────────────────────────────────────────────────────────
# Configuración de la ejecución
# ─────────────────────────────────────────────────────────────────────────────

def _appdata() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))


def _local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))


def _xdg(var: str, default: str) -> Path:
    """Carpeta XDG (Linux): la variable si es una ruta absoluta; si no, ~/default."""
    val = os.environ.get(var, "")
    return Path(val) if val and os.path.isabs(val) else Path.home() / default


def qgis_data_root() -> Path:
    """Carpeta donde QGIS guarda QGIS3/ y QGIS4/ (perfiles, plugins, INI)."""
    if IS_LINUX:
        return _xdg("XDG_DATA_HOME", ".local/share") / "QGIS"
    return _appdata() / "QGIS"


def claude_config_dir() -> Path:
    """Carpeta de configuración de Claude Desktop."""
    if IS_LINUX:
        return _xdg("XDG_CONFIG_HOME", ".config") / "Claude"
    return _appdata() / "Claude"


@dataclass
class Config:
    base_dir: Path            # raíz elegida por el usuario para todo
    qgis_profile: str         # perfil de QGIS a configurar ("auto" = el activo)
    steps: set[int]
    dry_run: bool
    non_interactive: bool
    skip_signature: bool
    plugin_url: str
    qgis_install: str = "auto"  # auto | msi (requiere admin) | user (sin admin)
    assume_installed: set[str] = field(default_factory=set)  # {'claude','qgis'}
    force_install: set[str] = field(default_factory=set)     # {'claude','qgis'}
    autostart: bool = False   # iniciar el servidor del plugin al abrir QGIS
    status: dict[int, str] = field(default_factory=dict)     # etiqueta por paso
    warnings: list[str] = field(default_factory=list)        # pendientes manuales
    pending: set[int] = field(default_factory=set)           # pasos con pendiente
    qgis_version: str | None = None     # versión detectada o instalada (paso 2)
    plugin_src: Path | None = None      # plugin extraído (paso 4 -> paso 5)
    uv_path: Path | None = None
    python_exe: Path | None = None      # CPython gestionado por uv (paso 3)

    # ── carpetas derivadas de la raíz ────────────────────────────────────
    @property
    def downloads_dir(self) -> Path:
        return self.base_dir / "downloads"

    @property
    def tools_dir(self) -> Path:
        return self.base_dir / "tools"

    @property
    def python_dir(self) -> Path:
        """CPython descargado por uv (no es el del sistema ni el de QGIS)."""
        return self.base_dir / "python"

    @property
    def env_dir(self) -> Path:
        """Entorno aislado del servidor: librerías + lanzador."""
        return self.base_dir / "env"

    @property
    def site_dir(self) -> Path:
        return self.env_dir / "site-packages"

    @property
    def launcher(self) -> Path:
        return self.env_dir / "run_server.py"

    @property
    def server_dir(self) -> Path:
        """Copia del código del servidor MCP (pyproject.toml + src/)."""
        return self.base_dir / "server"

    @property
    def logs_dir(self) -> Path:
        return self.base_dir / "logs"

    @property
    def user_qgis_root(self) -> Path:
        """Raíz de QGIS SIN administrador (OSGeo4W en carpeta del usuario)."""
        return self.base_dir / "qgis"

    # ── Claude Desktop ───────────────────────────────────────────────────
    def claude_config_paths(self) -> list[Path]:
        """Todos los claude_desktop_config.json que hay que escribir.

        La ruta clásica es %APPDATA%\\Claude. La versión MSIX de Claude Desktop
        puede, según el equipo, leer una copia virtualizada dentro de
        %LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Roaming\\Claude; si
        existe esa carpeta se escribe también ahí. Las otras ubicaciones
        reportadas (Claude-Data, Claude-3p) solo se tocan si YA contienen un
        archivo de configuración.
        """
        name = "claude_desktop_config.json"
        if IS_LINUX:  # una sola ubicación: ~/.config/Claude
            return [claude_config_dir() / name]
        paths = [claude_config_dir() / name]
        local = _local_appdata()
        packages = local / "Packages"
        if packages.is_dir():
            for pkg in sorted(packages.glob("Claude_*")):
                virt = pkg / "LocalCache" / "Roaming" / "Claude"
                if virt.is_dir():
                    paths.append(virt / name)
        for root in (local / "Claude-Data", local / "Claude-3p"):
            if root.is_dir():
                for cand in (root / name, *sorted(root.glob(f"*/{name}"))):
                    if cand.is_file():
                        paths.append(cand)
        seen: set[str] = set()
        unique = []
        for p in paths:
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                unique.append(p)
        return unique

    # ── QGIS: perfiles de destino ────────────────────────────────────────
    def qgis_targets(self) -> list[tuple[str, Path]]:
        """Perfiles de QGIS donde desplegar el plugin: [(mayor, carpeta_perfil)].

        Se cubre cada versión mayor que ya tenga carpeta de datos (QGIS3 y/o
        QGIS4) más la de la versión detectada o instalada en el paso 2. Así el
        plugin aparece sea cual sea el QGIS que la persona abra.
        """
        base = qgis_data_root()
        majors = [m for m in ("3", "4") if (base / f"QGIS{m}").is_dir()]
        vt = _version_tuple(self.qgis_version)
        if vt and str(vt[0]) in ("3", "4") and str(vt[0]) not in majors:
            majors.append(str(vt[0]))
        if not majors:
            majors = ["3"]
        targets = []
        for major in sorted(majors):
            profiles = base / f"QGIS{major}" / "profiles"
            names = [self.qgis_profile]
            if self.qgis_profile == "auto":
                names = active_qgis_profiles(profiles)
            targets += [(major, profiles / name) for name in names]
        return targets


def active_qgis_profiles(profiles_dir: Path) -> list[str]:
    """Perfil(es) que QGIS va a abrir, según su profiles.ini.

    QGIS decide el perfil de arranque con `selectionPolicy`:
      0 = el último usado (`lastProfile`)   ← valor por defecto desde QGIS 3.32
      1 = uno fijo (`defaultProfile`)
      2 = preguntar al abrir               → se cubren todos los perfiles
    Sin profiles.ini (QGIS nunca se abrió) el perfil es 'default'.
    """
    try:
        text = (profiles_dir / "profiles.ini").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return ["default"]

    def key(name: str) -> str:
        m = re.search(rf"(?mi)^\s*{name}\s*=\s*(.*?)\s*$", text)
        return m.group(1).strip().strip('"') if m else ""

    def exists(name: str) -> bool:
        return bool(name) and (profiles_dir / name).is_dir()

    policy, last, default = key("selectionPolicy"), key("lastProfile"), key("defaultProfile")
    if policy == "2":
        every = sorted(d.name for d in profiles_dir.iterdir() if d.is_dir())
        return every or ["default"]
    order = (default, last) if policy == "1" or (not policy and default) else (last, default)
    for name in order:
        if exists(name):
            return [name]
    return ["default"]


# ─────────────────────────────────────────────────────────────────────────────
# Utilidades de sistema
# ─────────────────────────────────────────────────────────────────────────────

def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "oem" if IS_WIN else "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1", errors="replace")


def _sysroot() -> Path:
    return Path(os.environ.get("SystemRoot", r"C:\Windows"))


def _powershell_exe() -> str:
    exe = _sysroot() / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(exe) if exe.exists() else "powershell"


def _ps(script: str, env_extra: dict[str, str] | None = None,
        timeout: int = 120) -> tuple[int, str, str]:
    """Ejecuta un script en Windows PowerShell. Devuelve (rc, stdout, stderr).

    Los valores variables (rutas) se pasan por variables de entorno, nunca
    interpolados en el texto del script: una ruta con apóstrofo no lo rompe.
    """
    env = dict(os.environ)
    # Si el instalador se lanzó desde PowerShell 7, PSModulePath apunta a sus
    # módulos y Windows PowerShell 5.1 no logra cargar los suyos.
    env.pop("PSModulePath", None)
    env.update(env_extra or {})
    try:
        out = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, timeout=timeout, env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)
    return out.returncode, _decode(out.stdout), _decode(out.stderr)


def run(cmd: list, log: Logger, env: dict[str, str] | None = None,
        cwd: Path | None = None, quiet: bool = False) -> int:
    """Ejecuta un programa mostrando y registrando su salida línea a línea.

    quiet=True: la salida completa va solo al log y en pantalla se muestra un
    avance cada 5000 líneas (para programas que escriben miles, como OSGeo4W).
    """
    cmd = [str(c) for c in cmd]
    log.file("  $ " + subprocess.list2cmdline(cmd))
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env, cwd=cwd)
    except OSError as exc:
        log.err(T("run.fail", exe=cmd[0], exc=exc))
        return -1
    assert proc.stdout is not None
    count = 0
    for raw in proc.stdout:
        text = _decode(raw).rstrip()
        if not text:
            continue
        if quiet:
            log.file(f"    | {text}")
            count += 1
            if count % 5000 == 0:
                print(f"    {_C['dim']}" + T("run.progress", n=count) + _C["reset"],
                      flush=True)
        else:
            log.sub(text)
    rc = proc.wait()
    log.file(f"  -> rc={rc}")
    return rc


def run_to_file(cmd: list, log: Logger, timeout: int,
                env: dict[str, str] | None = None) -> int:
    """Ejecuta un programa con tiempo máximo y su salida a un archivo temporal.

    Squirrel (Setup.exe / Update.exe de Claude Desktop) puede dejar procesos
    hijos vivos que heredan la salida: con una tubería, leer hasta el final
    nunca terminaría. Con un archivo se espera solo al proceso. Devuelve el
    código de salida, o -1 si no arrancó o se agotó el tiempo.
    """
    cmd = [str(c) for c in cmd]
    log.file("  $ " + subprocess.list2cmdline(cmd))
    import tempfile
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env)
        except OSError as exc:
            log.err(T("run.fail", exe=cmd[0], exc=exc))
            return -1
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            log.err(T("run.timeout", exe=Path(cmd[0]).name, n=timeout))
            rc = -1
        out.seek(0)
        text = _decode(out.read())
    # Update.exe imprime un porcentaje por línea: en el log basta un resumen.
    lines = [ln.rstrip() for ln in text.splitlines()
             if ln.strip() and not ln.strip().isdigit()]
    for ln in lines[-80:]:
        log.file(f"    | {ln}")
    log.file(f"  -> rc={rc}")
    return rc


def _is_admin() -> bool:
    """True si el proceso corre con permisos de administrador (Windows)."""
    if not IS_WIN:
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _capture(cmd: list, timeout: int = 60,
             env: dict[str, str] | None = None) -> tuple[int, str]:
    """Ejecuta un programa corto y devuelve (rc, stdout). rc=-1 si no arrancó."""
    try:
        out = subprocess.run([str(c) for c in cmd], capture_output=True,
                             timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return out.returncode, _decode(out.stdout)


def parse_os_release(text: str) -> dict[str, str]:
    """/etc/os-release como diccionario (sin comillas)."""
    info: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            info[key] = val.strip().strip('"').strip("'")
    return info


def distro_family(info: dict[str, str]) -> tuple[str | None, str | None]:
    """('ubuntu' | 'debian' | None, nombre en clave) a partir de os-release.

    Las derivadas (Linux Mint, Pop!_OS…) declaran la versión de Ubuntu o Debian
    sobre la que están hechas: es la que entienden los repositorios apt.
    """
    ident = info.get("ID", "").lower()
    like = info.get("ID_LIKE", "").lower().split()
    if info.get("UBUNTU_CODENAME") or ident == "ubuntu":
        return "ubuntu", info.get("UBUNTU_CODENAME") or info.get("VERSION_CODENAME")
    if ident == "debian" or "debian" in like:
        return "debian", info.get("DEBIAN_CODENAME") or info.get("VERSION_CODENAME")
    return None, None


def linux_distro() -> tuple[str | None, str | None, str]:
    """(familia, nombre en clave, ID) de esta máquina."""
    try:
        info = parse_os_release(Path("/etc/os-release").read_text(
            encoding="utf-8", errors="replace"))
    except OSError:
        info = {}
    family, codename = distro_family(info)
    return family, codename, info.get("ID", "?")


def _dpkg_arch() -> str | None:
    rc, out = _capture(["dpkg", "--print-architecture"])
    return out.strip() or None if rc == 0 else None


def deb_upstream_version(version: str | None) -> str | None:
    """«1:3.44.15+40noble» -> «3.44.15» (sin época ni sufijo del paquete)."""
    m = re.search(r"\d+(?:\.\d+)+", (version or "").split(":", 1)[-1])
    return m.group(0) if m else None


def dpkg_version(package: str) -> str | None:
    """Versión del paquete si está instalado del todo (estado «ii»), o None."""
    rc, out = _capture(["dpkg-query", "-W",
                        "-f=${db:Status-Abbrev}|${Version}", package])
    status, _, version = out.partition("|")
    if rc != 0 or not status.startswith("ii"):
        return None
    return version.strip() or None


def parse_apt_candidate(text: str) -> str | None:
    """Versión que apt instalaría, de la salida de `apt-cache policy` (LC_ALL=C)."""
    m = re.search(r"(?m)^\s*Candidate:\s*(\S+)", text)
    if not m or m.group(1) == "(none)":
        return None
    return deb_upstream_version(m.group(1))


def apt_candidate(package: str) -> str | None:
    env = dict(os.environ)
    env["LC_ALL"] = "C"  # sin esto «Candidate:» sale traducido
    rc, out = _capture(["apt-cache", "policy", package], env=env)
    return parse_apt_candidate(out) if rc == 0 else None


def _root_prefix(cfg: Config, log: Logger) -> list[str] | None:
    """Prefijo para ejecutar como root: [] si ya lo es, ['sudo'] si se puede.

    None si no hay forma: sin sudo, o en modo no interactivo con un sudo que
    pediría contraseña (no hay nadie para escribirla).
    """
    if _is_admin():
        return []
    sudo = shutil.which("sudo")
    if not sudo:
        return None
    if cfg.non_interactive:
        rc, _ = _capture([sudo, "-n", "true"], timeout=30)
        return [sudo, "-n"] if rc == 0 else None
    log.info(T("apt.sudo"))
    return [sudo]


def _apt_get(prefix: list[str], args: list[str], log: Logger,
             quiet: bool = False) -> int:
    """apt-get sin preguntas y en inglés (para que el log se pueda buscar)."""
    return run([*prefix, "env", "DEBIAN_FRONTEND=noninteractive", "LC_ALL=C",
                "apt-get", *args], log, quiet=quiet)


def _install_root_file(prefix: list[str], src: Path, dest: str, log: Logger) -> bool:
    """Copia `src` a una ruta del sistema (root, 644), creando la carpeta."""
    rc = run([*prefix, "install", "-D", "-m", "644", src, dest], log)
    if rc != 0:
        log.err(T("apt.cmdfail", cmd=f"install {dest}", rc=rc))
    return rc == 0


def parse_gpg_fingerprints(colons: str) -> list[str]:
    """Huellas de las claves PRIMARIAS en la salida de `gpg --with-colons`.

    Las subclaves no cuentan: la huella que publican Anthropic y QGIS es la de
    la clave primaria.
    """
    found: list[str] = []
    primary = False
    for line in colons.splitlines():
        fields = line.split(":")
        if fields[0] == "pub":
            primary = True
        elif fields[0] in ("sub", "sec", "ssb"):
            primary = False
        elif fields[0] == "fpr" and primary and len(fields) > 9:
            found.append(fields[9].upper())
            primary = False
    return found


def verify_gpg_key(path: Path, expected: str | None, log: Logger) -> bool:
    """La clave descargada contiene UNA clave primaria y es la esperada.

    No la omite --skip-signature: sin esta comprobación, quien controle la red
    podría hacer que apt confíe en un repositorio ajeno.
    """
    if not expected:
        return True
    gpg = shutil.which("gpg")
    if not gpg:
        log.err(T("gpg.missing"))
        return False
    with tempfile.TemporaryDirectory() as home:  # no toca ~/.gnupg
        rc, out = _capture([gpg, "--homedir", home, "--batch", "--no-tty",
                            "--with-colons", "--show-keys", path], timeout=120)
    found = parse_gpg_fingerprints(out)
    if rc == 0 and found == [expected.upper()]:
        log.ok(T("gpg.ok", fpr=expected.upper()))
        return True
    log.err(T("gpg.bad", e=expected.upper(), a=", ".join(found) or "—"))
    return False


def _version_tuple(v: str | None) -> tuple[int, ...]:
    if not v:
        return ()
    nums = []
    for part in v.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        nums.append(int(digits))
    return tuple(nums)


QGIS_IMAGE_RE = re.compile(r"^qgis(-[a-z0-9]+)*-bin\.exe$", re.IGNORECASE)
# Nombre de proceso de QGIS en Linux (/proc/<pid>/comm). `qgis_process` y este
# instalador no cuentan.
QGIS_LINUX_COMMS = ("qgis", "qgis.bin", "qgis-ltr")


def _linux_procs() -> list[tuple[str, str]]:
    """(nombre, argv[0]) de cada proceso, leído de /proc. Vacío si no hay /proc."""
    procs: list[tuple[str, str]] = []
    try:
        pids = [d for d in Path("/proc").iterdir() if d.name.isdigit()]
    except OSError:
        return procs
    for d in pids:
        try:
            comm = (d / "comm").read_text(encoding="utf-8", errors="replace").strip()
            argv0 = (d / "cmdline").read_bytes().split(b"\0", 1)[0].decode(
                "utf-8", errors="replace")
        except OSError:
            continue  # el proceso terminó o es de otro usuario
        procs.append((comm, argv0))
    return procs


def qgis_running() -> bool:
    """True si hay un QGIS abierto (qgis-bin.exe, qgis-ltr-bin.exe…).

    Se compara el nombre exacto del ejecutable: `qgis-mcp-installer.exe` (este
    mismo programa) también empieza por «qgis».
    """
    if IS_LINUX:
        return any(comm in QGIS_LINUX_COMMS for comm, _ in _linux_procs())
    if not IS_WIN:
        return False
    try:
        out = subprocess.run(
            [str(_sysroot() / "System32" / "tasklist.exe"),
             "/FI", "IMAGENAME eq qgis*", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    for line in _decode(out.stdout).splitlines():
        image = line.split(",", 1)[0].strip().strip('"')
        if QGIS_IMAGE_RE.match(image):
            return True
    return False


def claude_desktop_running() -> bool:
    """True si Claude Desktop está abierto.

    Se filtra por ruta: `claude.exe` también es el nombre de Claude Code (CLI),
    que no tiene nada que ver con este instalador.
    """
    if IS_LINUX:
        return any(Path(argv0).name == manifest.CLAUDE_APT_PACKAGE
                   or f"/{manifest.CLAUDE_APT_PACKAGE}/" in argv0
                   for _, argv0 in _linux_procs())
    if not IS_WIN:
        return False
    rc, out, _ = _ps(
        "Get-Process -Name claude -ErrorAction SilentlyContinue | "
        "Where-Object { $_.Path -match 'WindowsApps|AnthropicClaude|"
        "\\\\Programs\\\\claude' } | Select-Object -First 1 | "
        "ForEach-Object { 'RUNNING' }", timeout=60)
    return "RUNNING" in out


# ─────────────────────────────────────────────────────────────────────────────
# Descarga + verificación de integridad
# ─────────────────────────────────────────────────────────────────────────────

class DownloadError(Exception):
    """La descarga no pudo completarse (red, proxy, 404…)."""


def download(dl: "manifest.Download", dest_dir: Path, log: Logger,
             dry_run: bool) -> Path:
    """Descarga con reintentos y barra de progreso. Devuelve la ruta."""
    dest = dest_dir / dl.filename
    if dry_run:
        log.info(T("dl.dry", url=dl.url, dest=dest))
        return dest
    if dl.cache and dest.exists() and dest.stat().st_size > 0:
        log.ok(T("dl.cached", name=dest.name, size=_human(dest.stat().st_size)))
        return dest

    dest_dir.mkdir(parents=True, exist_ok=True)
    log.info(T("dl.downloading", name=dl.name))
    log.info(T("dl.from", url=dl.url))
    tmp = dest.with_name(dest.name + ".part")
    last: Exception | None = None
    for attempt in (1, 2, 3):
        try:
            _download_once(dl.url, tmp)
            tmp.replace(dest)
            log.ok(T("dl.done", name=dest.name, size=_human(dest.stat().st_size)))
            return dest
        except urllib.error.HTTPError as exc:
            last = exc
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                break  # 404/403: reintentar no lo arregla
        except (urllib.error.URLError, OSError, EOFError) as exc:
            last = exc
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        if attempt < 3:
            log.warn(T("dl.retry", n=attempt, exc=last))
            time.sleep(3 * attempt)
    raise DownloadError(T("dl.fail", name=dl.name, exc=last))


def _download_once(url: str, tmp: Path) -> None:
    req = urllib.request.Request(
        url, headers={"User-Agent": f"qgis-mcp-etl/{__version__}"})
    tty = sys.stdout.isatty()
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        read = 0
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            fh.write(chunk)
            read += len(chunk)
            if total and tty:
                sys.stdout.write(f"\r    {read / total * 100:5.1f}%  "
                                 f"{_human(read)}/{_human(total)}   ")
                sys.stdout.flush()
    if tty and total:
        sys.stdout.write("\n")
    if total and read != total:
        raise EOFError(f"descarga incompleta: {read} de {total} bytes")
    if read == 0:
        raise EOFError("descarga vacía")


def verify_sha256(path: Path, expected: str | None, log: Logger) -> bool:
    if not expected:
        return True
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    actual = h.hexdigest()
    if actual.lower() == expected.lower():
        log.ok(T("sha.ok", h=actual[:16]))
        return True
    log.err(T("sha.bad", e=expected[:16], a=actual[:16]))
    return False


def verify_signature(path: Path, publisher_contains: str | None,
                     log: Logger, skip: bool) -> bool:
    """Verifica la firma Authenticode del binario (solo Windows)."""
    if publisher_contains is None:
        return True
    if skip:
        log.warn(T("sig.skipped"))
        return True
    if not IS_WIN:
        log.warn(T("sig.notwin"))
        return True
    rc, out, err = _ps(
        "$s = Get-AuthenticodeSignature -LiteralPath $env:QMI_SIG_PATH; "
        "Write-Output ([string]$s.Status); "
        "Write-Output ([string]$s.SignerCertificate.Subject)",
        {"QMI_SIG_PATH": str(path)}, timeout=180)
    if rc == -1:
        log.err(T("sig.execfail", exc=err))
        return False
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    status = lines[0] if lines else "Unknown"
    subject = lines[1] if len(lines) > 1 else ""
    if status != "Valid":
        log.err(T("sig.invalid", status=status))
        log.file("    " + err.strip())
        return False
    if publisher_contains.lower() not in subject.lower():
        log.err(T("sig.publisher", exp=publisher_contains, subj=subject))
        return False
    log.ok(T("sig.ok", subj=subject))
    return True


def fetch_verified(dl: "manifest.Download", cfg: Config, log: Logger) -> Path | None:
    """Descarga y verifica integridad (hash + firma). None si no es confiable.

    Un archivo que no pasa la verificación se BORRA: si se quedara en la caché,
    cada reintento volvería a fallar con el mismo archivo dañado.
    """
    path = download(dl, cfg.downloads_dir, log, cfg.dry_run)
    if cfg.dry_run:
        return path
    ok = verify_sha256(path, dl.sha256, log) and verify_signature(
        path, dl.expected_publisher_contains, log, cfg.skip_signature
    ) and verify_gpg_key(path, dl.gpg_fingerprint, log)
    if not ok:
        try:
            path.unlink()
        except OSError:
            pass
        log.warn(T("fetch.discarded", name=path.name))
        return None
    if dl.expected_size and abs(path.stat().st_size - dl.expected_size) > dl.expected_size * 0.5:
        log.warn(T("fetch.size", size=_human(path.stat().st_size)))
    return path


# ─────────────────────────────────────────────────────────────────────────────
# Detección de software ya instalado + confirmación del usuario
# ─────────────────────────────────────────────────────────────────────────────

def _http_get(url: str, timeout: float = 30.0, tries: int = 3) -> bytes:
    """GET con reintentos y espera creciente. DownloadError si no se logra."""
    last: Exception | None = None
    for attempt in range(1, tries + 1):
        req = urllib.request.Request(
            url, headers={"User-Agent": f"qgis-mcp-etl/{__version__}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last = exc
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                break
        except (urllib.error.URLError, OSError) as exc:
            last = exc
        if attempt < tries:
            time.sleep(2 * attempt)
    raise DownloadError(f"{url}: {last}")


def _file_version(path: Path) -> str | None:
    """Versión que declara el propio ejecutable (recurso de versión de Windows)."""
    if not IS_WIN:
        return None
    rc, out, _ = _ps(
        "(Get-Item -LiteralPath $env:QMI_P).VersionInfo.ProductVersion",
        {"QMI_P": str(path)}, timeout=60)
    ver = out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""
    return ver or None


# ─────────────────────────────────────────────────────────────────────────────
# Claude Desktop: instalaciones existentes y canal oficial de versiones
# ─────────────────────────────────────────────────────────────────────────────

CLAUDE_FEED_RE = re.compile(
    r"^\s*[0-9A-Fa-f]{40}\s+AnthropicClaude-(\d+(?:\.\d+)+)-full\.nupkg\s+\d+\s*$")


def _claude_squirrel_base() -> Path:
    """Carpeta de la instalación por usuario (Setup.exe de Squirrel)."""
    return _local_appdata() / "AnthropicClaude"


def claude_squirrel_install() -> tuple[str | None, Path | None]:
    """(versión, carpeta app-X) de la instalación por usuario más reciente.

    Se exige `claude.exe` dentro: una carpeta vacía, residuo de una
    desinstalación, no cuenta como instalada.
    """
    best: tuple[str, Path] | None = None
    try:
        dirs = sorted(_claude_squirrel_base().glob("app-*"))
    except OSError:
        dirs = []
    for d in dirs:
        if not (d.is_dir() and (d / "claude.exe").is_file()):
            continue
        ver = d.name[len("app-"):]
        if best is None or _version_tuple(ver) > _version_tuple(best[0]):
            best = (ver, d)
    return best if best else (None, None)


def detect_claude() -> tuple[bool, str | None, Path | None]:
    """Busca Claude Desktop: paquete MSIX, instalación por usuario o clásica.

    Si hay varias devuelve la de versión más alta. En Linux: el paquete apt
    `claude-desktop` o, si no, un `claude-desktop` en el PATH.
    """
    if IS_LINUX:
        exe = shutil.which(manifest.CLAUDE_APT_PACKAGE)
        deb = dpkg_version(manifest.CLAUDE_APT_PACKAGE)
        if deb:
            return (True, deb_upstream_version(deb) or deb,
                    Path(exe or f"/usr/bin/{manifest.CLAUDE_APT_PACKAGE}"))
        return (True, None, Path(exe)) if exe else (False, None, None)
    cands: list[tuple[tuple[int, ...], str | None, Path | None]] = []
    if IS_WIN:
        rc, out, _ = _ps(
            "$p = Get-AppxPackage -Name '*Claude*' -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Publisher -match 'Anthropic' -or $_.Name -eq 'Claude' } | "
            "Sort-Object Version -Descending | Select-Object -First 1; "
            "if ($p) { Write-Output ('MSIX|' + $p.Version + '|' + $p.InstallLocation) }",
            timeout=90)
        for ln in out.splitlines():
            if ln.startswith("MSIX|"):
                _, ver, loc = (ln.strip().split("|", 2) + ["", ""])[:3]
                cands.append((_version_tuple(ver), ver or None,
                              Path(loc) if loc else None))
    sq_ver, _ = claude_squirrel_install()
    if sq_ver:
        cands.append((_version_tuple(sq_ver), sq_ver, _claude_squirrel_base()))
    local = _local_appdata()
    for base in (local / "Programs" / "claude", local / "Programs" / "Claude"):
        try:
            if base.is_dir() and (any(base.glob("Claude.exe"))
                                  or any(base.glob("*/Claude.exe"))):
                versions = sorted(
                    (p.name[len("app-"):] for p in base.glob("app-*") if p.is_dir()),
                    key=_version_tuple, reverse=True)
                ver = versions[0] if versions else None
                cands.append((_version_tuple(ver), ver, base))
        except OSError:
            continue
    if not cands:
        return False, None, None
    cands.sort(key=lambda c: c[0], reverse=True)
    return True, cands[0][1], cands[0][2]


def parse_claude_feed(text: str) -> str | None:
    """Versión más alta publicada en el archivo RELEASES del canal oficial."""
    best: str | None = None
    for ln in text.lstrip("\ufeff").splitlines():
        m = CLAUDE_FEED_RE.match(ln.lstrip("\ufeff"))
        if m and (best is None or _version_tuple(m.group(1)) > _version_tuple(best)):
            best = m.group(1)
    return best


def claude_latest_version() -> str | None:
    """Última versión estable de Claude Desktop según el canal oficial.

    Es el mismo archivo RELEASES que consulta la aplicación para actualizarse.
    None si no se pudo leer (sin red, proxy…).
    """
    try:
        raw = _http_get(manifest.CLAUDE_RELEASES_FEED, timeout=30, tries=3)
    except DownloadError:
        return None
    return parse_claude_feed(_decode(raw))


def claude_setup_url_from_redirect(location: str) -> str | None:
    """Del destino del redirect MSIX documentado al Setup.exe de esa versión.

    Anthropic publica ambos con el mismo nombre (hash incluido) y distinta
    extensión. Se acepta solo https en downloads.claude.ai.
    """
    from urllib.parse import urlparse
    u = urlparse(location or "")
    if u.scheme != "https" or u.hostname != manifest.CLAUDE_DOWNLOAD_HOST:
        return None
    if not u.path.lower().endswith(".msix"):
        return None
    return u._replace(path=u.path[:-len(".msix")] + ".exe").geturl()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def resolve_claude_setup_url() -> str | None:
    """URL oficial del Setup.exe vigente (sin seguir la redirección)."""
    opener = urllib.request.build_opener(_NoRedirect)
    for attempt in (1, 2, 3):
        req = urllib.request.Request(
            manifest.CLAUDE_MSIX_REDIRECT,
            headers={"User-Agent": f"qgis-mcp-etl/{__version__}"})
        try:
            with opener.open(req, timeout=30):
                return None  # respondió 200 en vez de redirigir: no es lo esperado
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                return claude_setup_url_from_redirect(exc.headers.get("Location", ""))
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                return None
        except (urllib.error.URLError, OSError):
            pass
        if attempt < 3:
            time.sleep(2 * attempt)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# QGIS: instalaciones, versión real y resolución del último parche 3.44
# ─────────────────────────────────────────────────────────────────────────────

QGIS_PROCESS_RE = re.compile(r"^QGIS\s+(\d+\.\d+\.\d+)", re.MULTILINE)
QGIS_DB_RE = re.compile(
    r"^qgis(?:-ltr)?\s+qgis(?:-ltr)?-(\d+\.\d+\.\d+)-\d+\.tar", re.MULTILINE)
_QGIS_VER_CACHE: dict[str, str | None] = {}


def qgis_in_series(version: str | None) -> bool:
    """True si la versión pertenece a la serie garantizada (3.44.x)."""
    return _version_tuple(version)[:2] == manifest.QGIS_SERIES


def _qgis_version_from_binary(root: Path) -> str | None:
    """Pregunta la versión al propio QGIS (`qgis_process --version`)."""
    if not IS_WIN:
        return None
    try:
        bats = sorted((root / "bin").glob("qgis_process*.bat"))
    except OSError:
        return None
    for bat in bats:
        try:
            out = subprocess.run([str(bat), "--version"], capture_output=True,
                                 timeout=180, stdin=subprocess.DEVNULL,
                                 cwd=str(root / "bin"))
        except (OSError, subprocess.SubprocessError):
            continue
        m = QGIS_PROCESS_RE.search(_decode(out.stdout))
        if m:
            return m.group(1)
    return None


def _qgis_version_from_db(root: Path) -> str | None:
    """Versión del paquete según la base de OSGeo4W (etc/setup/installed.db)."""
    try:
        text = (root / "etc" / "setup" / "installed.db").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = QGIS_DB_RE.search(text)
    return m.group(1) if m else None


def read_qgis_version(root: Path, fresh: bool = False) -> str | None:
    """Versión de QGIS instalada en `root`, leída del binario cuando se puede.

    Orden: el ejecutable (`qgis_process --version`) → la base de paquetes de
    OSGeo4W → el nombre de la carpeta («QGIS 3.44.15»).
    """
    key = str(root).lower()
    if not fresh and key in _QGIS_VER_CACHE:
        return _QGIS_VER_CACHE[key]
    ver = _qgis_version_from_binary(root) or _qgis_version_from_db(root)
    if not ver:
        m = re.search(r"QGIS\s+(\d+\.\d+\.\d+)", root.name)
        ver = m.group(1) if m else None
    _QGIS_VER_CACHE[key] = ver
    return ver


def parse_osgeo4w_ini(text: str, package: str) -> str | None:
    """Versión vigente de `package` en un setup.ini de OSGeo4W (ej. 3.44.15-1)."""
    for block in re.split(r"(?m)^@ ", text):
        head, _, body = block.partition("\n")
        if head.strip() != package:
            continue
        for line in body.splitlines():
            if line.startswith("["):  # [prev], [test]: versiones que no son la vigente
                break
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip()
    return None


def osgeo4w_ltr_version() -> str | None:
    """Versión que sirve hoy el paquete `qgis-ltr` del repositorio OSGeo4W."""
    try:
        raw = _http_get(manifest.OSGEO4W_SETUP_INI, timeout=60, tries=3)
        text = bz2.decompress(raw).decode("utf-8", errors="replace")
    except (DownloadError, OSError, ValueError):
        return None
    return parse_osgeo4w_ini(text, manifest.OSGEO4W_LTR_PACKAGE)


def latest_msi_in_index(html: str) -> tuple[str, str] | None:
    """(versión, build) del MSI más nuevo de la serie 3.44 en el índice de qgis.org."""
    found = {(v, b) for v, b in re.findall(manifest.QGIS_MSI_NAME_RE, html)
             if qgis_in_series(v)}
    if not found:
        return None
    return max(found, key=lambda vb: (_version_tuple(vb[0]), int(vb[1])))


def resolve_qgis_msi() -> tuple[str, str] | None:
    try:
        raw = _http_get(manifest.QGIS_DOWNLOADS_INDEX, timeout=60, tries=3)
    except DownloadError:
        return None
    return latest_msi_in_index(_decode(raw))


def _has_qgis_binary(root: Path) -> bool:
    """True si `root` contiene un QGIS ejecutable de verdad.

    Una desinstalación fallida deja la carpeta `QGIS x.y.z/bin` casi vacía; sin
    esta comprobación se daría QGIS por instalado y nunca se instalaría.
    """
    try:
        return any((root / "bin").glob("qgis*-bin.exe"))
    except OSError:
        return False


def _qgis_version_from_cli(exe: Path) -> str | None:
    """Pregunta la versión al propio QGIS de Linux (`qgis --version`)."""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"  # también funciona sin pantalla (SSH, CI)
    _, out = _capture([exe, "--version"], timeout=120, env=env)
    m = QGIS_PROCESS_RE.search(out)
    return m.group(1) if m else None


def _find_qgis_linux() -> list[tuple[tuple[int, ...], str | None, Path]]:
    exe = shutil.which("qgis")
    deb = dpkg_version("qgis")
    if not exe and not deb:
        return []
    path = Path(exe or "/usr/bin/qgis")
    if deb:
        ver = deb_upstream_version(deb)
    else:  # no viene de apt (compilado, conda…): se le pregunta al binario
        key = str(path)
        if key not in _QGIS_VER_CACHE:
            _QGIS_VER_CACHE[key] = _qgis_version_from_cli(path)
        ver = _QGIS_VER_CACHE[key]
    return [(_version_tuple(ver), ver, path)]


def find_qgis_installs(extra_roots: tuple[Path, ...] = ()
                       ) -> list[tuple[tuple[int, ...], str | None, Path]]:
    """Todas las instalaciones de QGIS con ejecutable, de mayor a menor versión.

    Cubre las de nivel máquina (Program Files, OSGeo4W en la raíz de un disco) y
    las de nivel usuario (OSGeo4W en el home o en la raíz elegida por el usuario,
    que es donde instala el paso 2 en modo sin-administrador). La versión se lee
    del binario, no del nombre de la carpeta.

    En Linux hay como mucho una: la del sistema (paquete apt `qgis`, o un
    `qgis` en el PATH al que se le pregunta la versión).
    """
    if IS_LINUX:
        return _find_qgis_linux()
    roots: list[Path] = []
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        val = os.environ.get(var)
        if val:
            roots.append(Path(val))
    roots += [Path(r"C:\Program Files"), Path(r"C:\Program Files (x86)")]
    found: list[tuple[tuple[int, ...], str | None, Path]] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    for root in roots:
        key = str(root).lower()
        if key in seen or not root.is_dir():
            continue
        seen.add(key)
        candidates += [d for d in root.glob("QGIS*")]
    o4w_roots = [*extra_roots, Path.home() / "OSGeo4W"]
    for drive in ("C", "D", "E"):
        o4w_roots += [Path(f"{drive}:\\OSGeo4W"), Path(f"{drive}:\\OSGeo4W64")]
    candidates += o4w_roots
    done: set[str] = set()
    for d in candidates:
        key = str(d).lower()
        if key in done or not _has_qgis_binary(d):
            continue
        done.add(key)
        ver = read_qgis_version(d)
        found.append((_version_tuple(ver), ver, d))
    found.sort(key=lambda t: t[0], reverse=True)
    return found


def detect_qgis(extra_roots: tuple[Path, ...] = ()) -> tuple[bool, str | None, Path | None]:
    """El QGIS más reciente que haya, de cualquier serie."""
    found = find_qgis_installs(extra_roots)
    if found:
        return True, found[0][1], found[0][2]
    return False, None, None


def detect_qgis_ltr(extra_roots: tuple[Path, ...] = ()) -> tuple[bool, str | None, Path | None]:
    """El QGIS 3.44.x más reciente (la serie LTR que garantiza este instalador).

    Un QGIS de otra serie (3.40, 4.x…) NO cuenta: este instalador existe para
    dejar la 3.44 LTR, y darla por buena con otra versión sería reportar éxito
    sobre algo que no es lo pedido.
    """
    for _, ver, path in find_qgis_installs(extra_roots):
        if qgis_in_series(ver):
            return True, ver, path
    return False, None, None


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def confirm_installed(name: str, key: str,
                      detected: tuple[bool, str | None, Path | None],
                      cfg: Config, log: Logger) -> tuple[bool, str | None]:
    """Muestra la detección y pregunta al usuario si ya tiene el software.

    Devuelve (ya_lo_tiene, version). En modo no interactivo usa la detección
    automática. En interactivo, el usuario confirma y puede corregir la versión.
    """
    found, ver, loc = detected
    if found:
        detail = f" v{ver}" if ver else T("det.ver_unknown")
        log.info(T("det.found", name=name, detail=detail,
                   loc=(f"  ·  {loc}" if loc else "")))
    else:
        log.info(T("det.notfound", name=name))

    if key in cfg.force_install:
        log.info(T("det.force", name=name))
        return False, None
    if key in cfg.assume_installed:
        log.info(T("det.assume", name=name))
        return True, ver
    if cfg.non_interactive:
        return found, ver

    prompt_default = "S/n" if found else "s/N"
    ans = _ask(T("det.ask_have", name=name, d=prompt_default)).lower()
    if not ans:
        ans = "s" if found else "n"
    if ans not in YES:
        return False, None
    if found and ver:
        return True, ver
    typed = _ask(T("det.ask_ver", name=name, d=ver or T("det.dontknow")))
    return True, (typed or ver)


# ─────────────────────────────────────────────────────────────────────────────
# Entorno de Python: uv + CPython propio + venv
# ─────────────────────────────────────────────────────────────────────────────

def _uv_env(cfg: Config) -> dict[str, str]:
    """Entorno para `uv`: todo queda dentro de la raíz elegida por el usuario."""
    env = dict(os.environ)
    for var in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "CONDA_PREFIX",
                "UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "UV_NO_MANAGED_PYTHON"):
        env.pop(var, None)
    env.update({
        "UV_PYTHON_INSTALL_DIR": str(cfg.python_dir),
        "UV_CACHE_DIR": str(cfg.base_dir / "cache" / "uv"),
        "UV_MANAGED_PYTHON": "1",   # nunca el Python del sistema ni el de QGIS
        "UV_LINK_MODE": "copy",     # el venv no depende de la caché
        "UV_NO_CONFIG": "1",        # ignora uv.toml/pyproject del usuario
        "UV_NO_PROJECT": "1",
        "UV_NO_PROGRESS": "1",
        "UV_SYSTEM_CERTS": "1",     # usa los certificados de Windows (proxys corporativos)
    })
    return env


def uv_download() -> "manifest.Download | None":
    """El `uv` que corresponde a este sistema, o None si no hay uno previsto."""
    if IS_WIN:
        return manifest.UV
    if IS_LINUX:
        arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(
            platform.machine().lower(), platform.machine().lower())
        return manifest.UV_LINUX.get(arch)
    return None


def _extract_uv(archive: Path, dest: Path) -> None:
    """Saca los ejecutables de uv del ZIP (Windows) o del tar.gz (Linux).

    Se escribe cada uno por su nombre, sin usar las rutas del archivo: nada
    puede acabar fuera de `dest`.
    """
    dest.mkdir(parents=True, exist_ok=True)
    if archive.name.lower().endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for member in zf.infolist():
                name = Path(member.filename).name
                if member.is_dir() or not name.lower().endswith(".exe"):
                    continue
                with zf.open(member) as src, (dest / name).open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        return
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            name = Path(member.name).name
            src = tf.extractfile(member) if member.isfile() else None
            if src is None or name not in ("uv", "uvx"):
                continue
            with src, (dest / name).open("wb") as dst:
                shutil.copyfileobj(src, dst)
            (dest / name).chmod(0o755)


def ensure_uv(cfg: Config, log: Logger) -> Path | None:
    """Deja `uv` en <raíz>/tools/uv y devuelve su ruta. None si falla."""
    uv = cfg.tools_dir / "uv" / ("uv.exe" if IS_WIN else "uv")
    if uv.exists():
        try:
            out = subprocess.run([str(uv), "--version"], capture_output=True,
                                 timeout=60, stdin=subprocess.DEVNULL)
            if manifest.UV_VERSION in _decode(out.stdout):
                cfg.uv_path = uv
                log.ok(T("uv.present", v=manifest.UV_VERSION))
                return uv
        except (OSError, subprocess.SubprocessError):
            pass
    dl = uv_download()
    if dl is None:
        log.err(T("uv.unsupported", sys=platform.system(), arch=platform.machine()))
        return None
    try:
        archive = fetch_verified(dl, cfg, log)
    except DownloadError as exc:
        log.err(str(exc))
        return None
    if archive is None:
        return None
    try:
        _extract_uv(archive, uv.parent)
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        log.file(f"  uv: {exc}")
    if not uv.exists():
        log.err(T("uv.fail"))
        return None
    cfg.uv_path = uv
    log.ok(T("uv.ready", path=uv))
    return uv


def _python_ok(py: Path) -> bool:
    """True si `py` arranca y es >= la versión mínima del servidor."""
    try:
        out = subprocess.run(
            [str(py), "-I", "-c",
             "import sys; print(sys.version_info[0], sys.version_info[1])"],
            capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        major, minor = (int(x) for x in _decode(out.stdout).split()[:2])
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return out.returncode == 0 and (major, minor) >= manifest.PYTHON_MIN


def find_managed_python(cfg: Config) -> Path | None:
    """El CPython que `uv` dejó en <raíz>/python (el más reciente), o None."""
    name = "python.exe" if IS_WIN else "bin/python3"
    # La versión sale de la carpeta «cpython-3.12.x-…», que en Windows es la que
    # contiene python.exe pero fuera de Windows está un nivel más arriba (bin/).
    cands = sorted(
        (p for p in cfg.python_dir.glob(f"cpython-{manifest.PYTHON_VERSION}*/{name}")
         if p.is_file()),
        key=lambda p: _version_tuple(
            p.relative_to(cfg.python_dir).parts[0].split("-")[1]), reverse=True)
    return cands[0] if cands else None


# Lanzador del servidor. Se escribe junto a site-packages y lo ubica por ruta
# relativa, así que no lleva ninguna ruta del equipo dentro.
LAUNCHER_SOURCE = """\
# Arranca el servidor MCP de QGIS. Generado por qgis-mcp-installer.
#
# Claude Desktop ejecuta:  <raiz>/python/cpython-.../python.exe -I run_server.py
#
# Se usa el python.exe real (no el lanzador de un entorno virtual) porque
# Windows con Smart App Control bloquea los ejecutables sin firma que crean los
# venv. Las librerias del servidor estan en la carpeta site-packages de al lado.
import site
import sys
from pathlib import Path

site.addsitedir(str(Path(__file__).resolve().parent / "site-packages"))

from qgis_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
"""


def ensure_python_env(cfg: Config, log: Logger) -> bool:
    """Deja listo el entorno aislado: uv, CPython propio y dependencias base.

    NO se crea un venv: el `python.exe` de un venv es un lanzador sin firma y
    Smart App Control (activo en muchas PC nuevas con Windows 11) lo bloquea.
    Se usa el `python.exe` real de la distribución y las librerías van a una
    carpeta propia (`env/site-packages`) que el lanzador añade al arrancar.
    """
    uv = ensure_uv(cfg, log)
    if uv is None:
        return False
    env = _uv_env(cfg)
    py = find_managed_python(cfg)
    if py is not None and _python_ok(py):
        log.ok(T("s3.reuse", py=py))
    else:
        log.info(T("s3.python", py=manifest.PYTHON_VERSION, dir=cfg.python_dir))
        rc = run([uv, "python", "install", "--no-bin", "--no-registry",
                  manifest.PYTHON_VERSION], log, env=env)
        py = find_managed_python(cfg)
        if rc != 0 or py is None:
            log.err(T("s3.pyerr"))
            return False
        if not _python_ok(py):
            log.err(T("s3.blocked", py=py))
            return False
    cfg.python_exe = py
    cfg.site_dir.mkdir(parents=True, exist_ok=True)
    log.info(T("s3.deps", deps=", ".join(manifest.RUNTIME_DEPENDENCIES)))
    rc = run([uv, "pip", "install", "--python", py, "--target", cfg.site_dir,
              *manifest.RUNTIME_DEPENDENCIES], log, env=env)
    if rc != 0:
        log.err(T("s3.depserr"))
        return False
    cfg.launcher.write_text(LAUNCHER_SOURCE, encoding="utf-8")
    return True


# ─────────────────────────────────────────────────────────────────────────────
# PASOS DEL ETL
# ─────────────────────────────────────────────────────────────────────────────

def step1_claude_desktop(cfg: Config, log: Logger) -> bool:
    log.step(1, T("s1.title"))
    has, ver = confirm_installed("Claude Desktop", "claude", detect_claude(), cfg, log)
    if has:
        ver = _claude_refresh(cfg, log, ver)
        cfg.status[1] = T("st.present", v=f" (v{ver})" if ver else "")
        log.ok(T("s1.existing_ok", v=f" (v{ver})" if ver else ""))
        return True

    if cfg.dry_run:
        if IS_LINUX:
            log.info(T("s1.dry_apt", keyurl=manifest.CLAUDE_APT_KEY.url,
                       fpr=manifest.CLAUDE_APT_KEY.gpg_fingerprint,
                       line=manifest.CLAUDE_APT_LINE, list=manifest.CLAUDE_APT_LIST,
                       pkg=manifest.CLAUDE_APT_PACKAGE))
            return True
        log.info(T("s1.dry", url=manifest.CLAUDE_MSIX_REDIRECT,
                   feed=manifest.CLAUDE_RELEASES_FEED))
        return True

    if IS_LINUX:
        return _install_claude_apt(cfg, log) or _claude_manual(cfg, log)

    # Instalación por usuario con el Setup.exe oficial: no pide administrador
    # (el MSIX sí lo pide: registra un servicio y sin él falla con 0x80073D28).
    if _install_claude_user(cfg, log):
        return True
    return _claude_manual(cfg, log)


def _install_claude_apt(cfg: Config, log: Logger) -> bool:
    """Linux: registra el repositorio apt de Anthropic e instala claude-desktop.

    Son los pasos de la guía oficial (manifest.CLAUDE_LINUX_DOCS), con una
    diferencia: la huella de la clave se comprueba aquí, no a ojo.
    """
    arch = _dpkg_arch()
    if arch not in manifest.CLAUDE_APT_ARCHS:
        log.warn(T("apt.arch", arch=arch or "?",
                   ok=", ".join(manifest.CLAUDE_APT_ARCHS)))
        return False
    prefix = _root_prefix(cfg, log)
    if prefix is None:
        log.warn(T("apt.noroot"))
        return False
    try:
        key = fetch_verified(manifest.CLAUDE_APT_KEY, cfg, log)
    except DownloadError as exc:
        log.warn(str(exc))
        return False
    if key is None:
        return False
    source = cfg.downloads_dir / Path(manifest.CLAUDE_APT_LIST).name
    source.write_text(manifest.CLAUDE_APT_LINE + "\n", encoding="utf-8")
    if not (_install_root_file(prefix, key, manifest.CLAUDE_APT_KEYRING, log)
            and _install_root_file(prefix, source, manifest.CLAUDE_APT_LIST, log)):
        return False
    rc = _apt_get(prefix, ["update"], log, quiet=True)
    if rc != 0:
        log.warn(T("apt.cmdfail", cmd="apt-get update", rc=rc))
        return False
    log.info(T("apt.installing", pkgs=manifest.CLAUDE_APT_PACKAGE))
    rc = _apt_get(prefix, ["install", "-y", manifest.CLAUDE_APT_PACKAGE], log,
                  quiet=True)
    found, ver, _ = detect_claude()
    if rc != 0 or not found:
        log.warn(T("s1.autofail", reason=f"apt-get rc={rc}"))
        return False
    cfg.status[1] = T("st.installed_apt", v=ver or "?")
    log.ok(T("s1.ok", v=ver or "?"))
    return True


def _verify_claude_binary(cfg: Config, log: Logger) -> bool:
    """El claude.exe instalado existe, declara su versión y está firmado por Anthropic."""
    ver, folder = claude_squirrel_install()
    if folder is None:
        return False
    exe = folder / "claude.exe"
    log.info(T("s1.binver", v=_file_version(exe) or ver, path=exe))
    return verify_signature(exe, manifest.CLAUDE_PUBLISHER, log, cfg.skip_signature)


def _claude_update(cfg: Config, log: Logger, latest: str) -> bool:
    """Lleva la instalación por usuario al canal oficial con su propio Update.exe."""
    upd = _claude_squirrel_base() / "Update.exe"
    if not upd.is_file():
        return False
    if not verify_signature(upd, manifest.CLAUDE_PUBLISHER, log, cfg.skip_signature):
        return False
    log.info(T("s1.updating", v=latest))
    run_to_file([upd, "--update", manifest.CLAUDE_RELEASES_BASE], log, timeout=1800)
    ver, _ = claude_squirrel_install()
    return ver is not None and _version_tuple(ver) >= _version_tuple(latest)


def _claude_refresh(cfg: Config, log: Logger, ver: str | None) -> str | None:
    """Con Claude ya instalado: compara con el canal oficial y actualiza si toca."""
    if cfg.dry_run or not detect_claude()[0]:
        return ver
    if IS_LINUX:
        # El canal RELEASES es el de Windows. En Linux las versiones nuevas
        # llegan con las actualizaciones del sistema; aquí no se fuerza nada.
        log.info(T("s1.apt_updates"))
        return ver
    latest = claude_latest_version()
    if latest is None:
        log.warn(T("s1.nofeed"))
        return ver
    cur = detect_claude()[1] or ver
    if _version_tuple(cur) >= _version_tuple(latest):
        log.ok(T("s1.is_latest", v=cur))
        return cur
    sq_ver, _ = claude_squirrel_install()
    if sq_ver and _claude_update(cfg, log, latest):
        new = claude_squirrel_install()[0]
        log.ok(T("s1.is_latest", v=new))
        return new
    # MSIX u otra instalación: sin administrador no se puede actualizar desde aquí.
    log.warn(T("s1.outdated", v=cur, latest=latest))
    return cur


def _install_claude_user(cfg: Config, log: Logger) -> bool:
    """Instala Claude Desktop por usuario y lo deja en la última versión del canal."""
    latest = claude_latest_version()
    if latest is None:
        log.warn(T("s1.nofeed"))
    url = resolve_claude_setup_url()
    if not url:
        log.warn(T("s1.nourl"))
        return False
    from urllib.parse import urlparse
    name = Path(urlparse(url).path).name
    dl = dataclasses.replace(manifest.CLAUDE_SETUP, url=url,
                             filename=name or manifest.CLAUDE_SETUP.filename)
    try:
        setup = fetch_verified(dl, cfg, log)
    except DownloadError as exc:
        log.warn(str(exc))
        return False
    if setup is None:
        return False
    log.info(T("s1.running"))
    rc = run_to_file([setup, "--silent"], log, timeout=900)
    ver, _ = claude_squirrel_install()
    if ver is None:
        log.warn(T("s1.autofail", reason=f"rc={rc}"))
        return False
    if latest and _version_tuple(ver) < _version_tuple(latest):
        if _claude_update(cfg, log, latest):
            ver = claude_squirrel_install()[0] or ver
        else:
            log.warn(T("s1.update_fail", v=ver, latest=latest))
            cfg.warnings.append(T("w.claude_update", v=ver, latest=latest))
    if not _verify_claude_binary(cfg, log):
        return False
    cfg.status[1] = T("st.claude_installed", v=ver)
    log.ok(T("s1.ok", v=ver))
    return True


def _claude_manual(cfg: Config, log: Logger) -> bool:
    """Guía la instalación manual. No detiene la cadena: los pasos 2 a 7 no
    dependen de que Claude Desktop ya esté instalado."""
    url = manifest.CLAUDE_LINUX_DOCS if IS_LINUX else manifest.CLAUDE_DOWNLOAD_PAGE
    log.warn(T("s1.manual_linux" if IS_LINUX else "s1.manual", url=url))
    if not cfg.non_interactive:
        if IS_LINUX:
            _ask(T("s1.manual_wait_linux"))
        else:
            try:
                os.startfile(url)  # type: ignore[attr-defined]
            except (OSError, AttributeError):
                pass
            _ask(T("s1.manual_wait"))
        if detect_claude()[0]:
            cfg.status[1] = T("st.installed_manual")
            log.ok(T("s1.ok", v=detect_claude()[1] or "?"))
            return True
    cfg.status[1] = T("st.manual_pending")
    cfg.pending.add(1)
    cfg.warnings.append(T("w.claude", url=url))
    return True


def step2_qgis(cfg: Config, log: Logger) -> bool:
    log.step(2, T("s2.title", v=manifest.QGIS_SERIES_TEXT))
    detected = detect_qgis_ltr((cfg.user_qgis_root,))
    if not detected[0]:
        other = detect_qgis((cfg.user_qgis_root,))
        if other[0]:
            # En Windows la 3.44 se instala al lado; en Linux apt no lo permite.
            log.info(T("s2.other_series_linux" if IS_LINUX else "s2.other_series",
                       v=other[1] or "?", series=manifest.QGIS_SERIES_TEXT))
    has, ver = confirm_installed("QGIS", "qgis", detected, cfg, log)
    if has and ver and not qgis_in_series(ver):
        log.warn(T("s2.not_series", v=ver, series=manifest.QGIS_SERIES_TEXT))
        has = False
    if has:
        if not ver:
            log.warn(T("s2.unverified"))
        ver = _maybe_upgrade_qgis(cfg, log, ver, detected[2])
        cfg.qgis_version = ver
        cfg.status[2] = T("st.present", v=f" (v{ver})" if ver else "")
        log.ok(T("s2.existing_ok", v=f" (v{ver})" if ver else ""))
        return True

    if IS_LINUX:
        log.info(T("s2.mode_apt"))
        return _install_qgis_apt(cfg, log)

    # El MSI oficial instala a nivel máquina y EXIGE administrador; sin admin
    # se usa el instalador de red OSGeo4W con --root en la carpeta del usuario.
    mode = cfg.qgis_install
    if mode == "auto":
        if _is_admin():
            mode = "msi"
            log.info(T("s2.mode_msi"))
        else:
            mode = "user"
            log.info(T("s2.mode_user"))

    if not cfg.dry_run:
        target = cfg.base_dir if mode == "user" else Path(
            os.environ.get("ProgramFiles", r"C:\Program Files"))
        try:
            probe = target if target.exists() else Path(target.anchor)
            free = shutil.disk_usage(probe).free
            if free < manifest.QGIS_MIN_FREE_BYTES:
                log.err(T("s2.nospace", free=_human(free),
                          need=_human(manifest.QGIS_MIN_FREE_BYTES), where=probe))
                return False
        except OSError:
            pass

    return _install_qgis_msi(cfg, log) if mode == "msi" else _install_qgis_user(cfg, log)


def _maybe_upgrade_qgis(cfg: Config, log: Logger, ver: str | None,
                        root: Path | None) -> str | None:
    """Con un 3.44.x ya instalado: avisa si hay un parche más nuevo y, si la
    instalación es la propia (OSGeo4W de usuario), la actualiza."""
    if cfg.dry_run or not ver or IS_LINUX:  # en Linux los parches llegan con apt
        return ver
    pkg = osgeo4w_ltr_version()
    if not pkg or not qgis_in_series(pkg):
        return ver
    latest = pkg.split("-")[0]  # «3.44.15-1» -> 3.44.15 (el -1 es el build del paquete)
    if _version_tuple(ver) >= _version_tuple(latest):
        log.ok(T("s2.latest_ok", v=ver))
        return ver
    own = False
    try:
        own = root is not None and root.resolve() == cfg.user_qgis_root.resolve()
    except OSError:
        pass
    if not own:
        log.warn(T("s2.patch_available", v=ver, latest=latest))
        return ver
    if qgis_running():
        log.warn(T("s2.running_skip", v=ver, latest=latest))
        return ver
    log.info(T("s2.upgrading", v=ver, latest=latest))
    if _install_qgis_user(cfg, log):
        return cfg.qgis_version
    log.warn(T("s2.patch_available", v=ver, latest=latest))
    return ver


def _qgis_version_for_profiles(cfg: Config) -> str | None:
    """Versión de QGIS que decide en qué carpeta de perfil (QGIS3/QGIS4) se
    despliega el plugin: la 3.44 si existe; si no, la más reciente que haya."""
    for finder in (detect_qgis_ltr, detect_qgis):
        found, ver, _ = finder((cfg.user_qgis_root,))
        if found:
            return ver
    return None


def _confirm_series(cfg: Config, log: Logger, ver: str | None, root: Path) -> bool:
    """Tras instalar: la versión leída del binario tiene que ser 3.44.x."""
    if ver is None:
        log.err(T("qv.unreadable", root=root))
        return False
    if not qgis_in_series(ver):
        log.err(T("qv.wrong", v=ver, series=manifest.QGIS_SERIES_TEXT))
        return False
    cfg.qgis_version = ver
    log.ok(T("qv.ok", v=ver, series=manifest.QGIS_SERIES_TEXT))
    return True


def _install_qgis_msi(cfg: Config, log: Logger) -> bool:
    """Vía clásica: MSI oficial de QGIS (requiere administrador/UAC)."""
    version, build = manifest.QGIS_VERSION, manifest.QGIS_BUILD
    if not cfg.dry_run:
        resolved = resolve_qgis_msi()
        if resolved:
            version, build = resolved
            log.info(T("msi.resolved", v=version, b=build))
        else:
            log.warn(T("msi.noindex", v=version, b=build))
    dl = dataclasses.replace(
        manifest.QGIS_LTR,
        name=f"QGIS {version} LTR (OSGeo4W MSI)",
        url=manifest.QGIS_MSI_URL_TEMPLATE.format(version=version, build=build),
        filename=f"QGIS-OSGeo4W-{version}-{build}.msi")
    try:
        installer = fetch_verified(dl, cfg, log)
    except DownloadError as exc:
        log.err(str(exc))
        return False
    if installer is None:
        return False
    if cfg.dry_run:
        log.info(T("msi.dry"))
        log.info(T("qv.dry", series=manifest.QGIS_SERIES_TEXT))
        return True
    log.info(T("msi.installing"))
    msi_log = cfg.logs_dir / "qgis-msi.log"
    rc = run([str(_sysroot() / "System32" / "msiexec.exe"), "/i", installer,
              "/qb", "/norestart", "/l*v", msi_log], log)
    if rc not in (0, 3010):  # 3010 = éxito, requiere reinicio
        log.err(T("msi.err", rc=rc, log=msi_log))
        if rc in (1602, 1603, 1625, 1730):
            log.warn(T("msi.perm_hint"))
        return False
    _QGIS_VER_CACHE.clear()
    found, ver, path = detect_qgis_ltr()
    if not found or path is None:
        log.err(T("qv.unreadable", root=os.environ.get("ProgramFiles", "")))
        return False
    if not _confirm_series(cfg, log, ver, path):
        return False
    cfg.status[2] = T("st.installed_msi", v=ver)
    log.ok(T("msi.ok"))
    return True


QGIS_ORG_REPO_RE = re.compile(r"https?://(?:www\.)?qgis\.org/([a-z-]+)")


def qgis_sources_text(repo: str, suite: str) -> str:
    """Contenido de qgis.sources (formato deb822), como en la guía de qgis.org."""
    return (f"Types: deb\nURIs: {repo}\nSuites: {suite}\n"
            f"Architectures: {manifest.QGIS_APT_ARCH}\nComponents: main\n"
            f"Signed-By: {manifest.QGIS_APT_KEYRING}\n")


def qgis_repos_in_sources(texts: dict[str, str]) -> list[tuple[str, str]]:
    """[(archivo, repositorio)] de qgis.org ya configurados en apt.

    Las líneas comentadas no cuentan. El repositorio se devuelve normalizado
    («https://qgis.org/ubuntu-ltr») para compararlo con el que se quiere.
    """
    found: list[tuple[str, str]] = []
    for name, text in sorted(texts.items()):
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            for track in QGIS_ORG_REPO_RE.findall(line):
                item = (name, f"https://qgis.org/{track}")
                if item not in found:
                    found.append(item)
    return found


def _apt_source_texts() -> dict[str, str]:
    base = Path("/etc/apt")
    files = [base / "sources.list"]
    try:
        files += [f for f in sorted((base / "sources.list.d").iterdir())
                  if f.suffix in (".list", ".sources")]
    except OSError:
        pass
    texts: dict[str, str] = {}
    for f in files:
        try:
            texts[str(f)] = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return texts


def _install_qgis_apt(cfg: Config, log: Logger) -> bool:
    """Linux: QGIS 3.44 LTR con apt desde el repositorio LTR de qgis.org.

    A diferencia de Windows, apt no permite tener dos QGIS a la vez: instalar la
    3.44 REEMPLAZA al QGIS que hubiera. Por eso no se hace sin permiso expreso,
    y no se toca un repositorio de QGIS de otra pista que ya esté configurado.
    """
    family, codename, ident = linux_distro()
    if family is None or not codename:
        log.err(T("apt.distro", id=ident, url=manifest.QGIS_LINUX_DOCS))
        return False
    repo = manifest.QGIS_APT_REPOS[family]
    pkgs = " ".join(manifest.QGIS_APT_PACKAGES)
    if cfg.dry_run:
        log.info(T("s2.dry_apt", keyurl=manifest.QGIS_APT_KEY.url,
                   fpr=manifest.QGIS_APT_KEY.gpg_fingerprint, repo=repo,
                   suite=codename, sources=manifest.QGIS_APT_SOURCES, pkgs=pkgs))
        log.info(T("qv.dry", series=manifest.QGIS_SERIES_TEXT))
        return True
    arch = _dpkg_arch()
    if arch != manifest.QGIS_APT_ARCH:
        log.err(T("apt.arch", arch=arch or "?", ok=manifest.QGIS_APT_ARCH))
        return False
    if codename not in manifest.QGIS_APT_SUITES[family]:
        log.warn(T("apt.suite_unknown", suite=codename))

    configured = qgis_repos_in_sources(_apt_source_texts())
    other = next(((f, r) for f, r in configured if r != repo), None)
    if other:
        log.err(T("apt.qgis_other_repo", file=other[0], repo=other[1], want=repo))
        return False

    found, current, _ = detect_qgis()
    if found and not qgis_in_series(current) and "qgis" not in cfg.force_install:
        if cfg.non_interactive:
            log.err(T("apt.qgis_replace_ni", v=current or "?",
                      series=manifest.QGIS_SERIES_TEXT))
            return False
        if _ask(T("apt.qgis_replace_ask", v=current or "?",
                  series=manifest.QGIS_SERIES_TEXT)).lower() not in YES:
            log.info(T("ui.cancelled"))
            return False

    try:
        free = shutil.disk_usage("/usr").free
        if free < manifest.QGIS_MIN_FREE_BYTES:
            log.err(T("s2.nospace", free=_human(free),
                      need=_human(manifest.QGIS_MIN_FREE_BYTES), where="/usr"))
            return False
    except OSError:
        pass

    prefix = _root_prefix(cfg, log)
    if prefix is None:
        log.err(T("apt.noroot"))
        log.warn(T("apt.manual_qgis", series=manifest.QGIS_SERIES_TEXT,
                   url=manifest.QGIS_LINUX_DOCS))
        return False
    if configured:
        log.ok(T("apt.qgis_repo_present", file=configured[0][0]))
    else:
        try:
            key = fetch_verified(manifest.QGIS_APT_KEY, cfg, log)
        except DownloadError as exc:
            log.err(str(exc))
            return False
        if key is None:
            return False
        source = cfg.downloads_dir / Path(manifest.QGIS_APT_SOURCES).name
        source.write_text(qgis_sources_text(repo, codename), encoding="utf-8")
        if not (_install_root_file(prefix, key, manifest.QGIS_APT_KEYRING, log)
                and _install_root_file(prefix, source, manifest.QGIS_APT_SOURCES, log)):
            return False
    rc = _apt_get(prefix, ["update"], log, quiet=True)
    if rc != 0:
        log.err(T("apt.cmdfail", cmd="apt-get update", rc=rc))
        return False

    # Lo mismo que se exige en Windows: si lo que apt va a instalar no es de la
    # serie 3.44 (el repositorio LTR pasó a otra, o gana otro origen), no se instala.
    candidate = apt_candidate(manifest.QGIS_APT_PACKAGES[0])
    if not qgis_in_series(candidate):
        log.err(T("apt.candidate_bad", v=candidate or "—",
                  series=manifest.QGIS_SERIES_TEXT))
        return False
    log.info(T("apt.candidate_ok", v=candidate, series=manifest.QGIS_SERIES_TEXT))
    log.info(T("apt.installing", pkgs=pkgs))
    rc = _apt_get(prefix, ["install", "-y", *manifest.QGIS_APT_PACKAGES], log,
                  quiet=True)
    if rc != 0:
        log.err(T("apt.cmdfail", cmd="apt-get install " + pkgs, rc=rc))
        return False
    _QGIS_VER_CACHE.clear()
    found, ver, path = detect_qgis()
    if not _confirm_series(cfg, log, ver if found else None, path or Path("/usr/bin/qgis")):
        return False
    cfg.status[2] = T("st.installed_apt", v=ver)
    return True


def _install_qgis_user(cfg: Config, log: Logger) -> bool:
    """Vía SIN administrador: instalador de red OSGeo4W con --root del usuario.

    Es el mismo QGIS LTR oficial (paquete qgis-ltr-full, con Python/GDAL/
    processing); vive en una carpeta del usuario en vez de Program Files, así
    que no hay UAC. El setup se verifica por firma Authenticode de la OSGeo
    Foundation antes de ejecutarse.
    """
    try:
        setup = fetch_verified(manifest.OSGEO4W_SETUP, cfg, log)
    except DownloadError as exc:
        log.err(str(exc))
        return False
    if setup is None:
        return False
    root = cfg.user_qgis_root
    # Windows limita las rutas a 260 caracteres y OSGeo4W no usa rutas largas:
    # con una raíz profunda falla a media descarga ("Can't open … for writing").
    if len(str(root)) > manifest.OSGEO4W_MAX_ROOT_LEN:
        log.err(T("o4w.longpath", root=root, n=len(str(root)),
                  max=manifest.OSGEO4W_MAX_ROOT_LEN))
        return False
    pkg_cache = cfg.base_dir / "o4w"
    if len(str(pkg_cache)) > manifest.OSGEO4W_MAX_ROOT_LEN:
        pkg_cache = _local_appdata() / "qgis-mcp-o4w"
    cmd = [
        str(setup),
        "--advanced", "--arch", "x86_64",
        "--quiet-mode", "--autoaccept",
        "--site", manifest.OSGEO4W_SITE, "--only-site",
        "--root", str(root),
        "--local-package-dir", str(pkg_cache),
        "--packages", manifest.OSGEO4W_PACKAGES,
        "--menu-name", "QGIS LTR (usuario)",
    ]
    if cfg.dry_run:
        log.info(T("o4w.dry", root=root))
        log.info(T("qv.dry", series=manifest.QGIS_SERIES_TEXT))
        log.info("  " + subprocess.list2cmdline(cmd))
        return True
    # El repositorio sirve «el último» qgis-ltr; si algún día ese paquete pasa a
    # otra serie (3.48, 4.x), instalarlo dejaría algo que no es lo pedido.
    pkg = osgeo4w_ltr_version()
    if pkg is None:
        log.warn(T("o4w.noindex"))
    elif not qgis_in_series(pkg):
        log.err(T("o4w.series_changed", v=pkg, series=manifest.QGIS_SERIES_TEXT))
        return False
    else:
        log.info(T("o4w.resolved", v=pkg))
    log.info(T("o4w.installing", root=root))
    log.info(T("o4w.big"))
    root.mkdir(parents=True, exist_ok=True)
    pkg_cache.mkdir(parents=True, exist_ok=True)
    # El setup no declara nivel de ejecución y Windows, por llamarse «setup»,
    # puede exigirle elevación (WinError 740, visto en campo el 2026-08-31).
    # RunAsInvoker le dice que corra con los permisos que ya tiene el usuario.
    env = dict(os.environ)
    env["__COMPAT_LAYER"] = "RunAsInvoker"
    rc = run(cmd, log, env=env, quiet=True)
    qgis_bin = next((root / "bin").glob("qgis*-bin.exe"), None) \
        if (root / "bin").exists() else None
    if rc == 0 and qgis_bin is not None:
        _QGIS_VER_CACHE.clear()
        ver = read_qgis_version(root, fresh=True)
        if not _confirm_series(cfg, log, ver, root):
            return False
        cfg.status[2] = T("st.installed_user", root=root, v=ver)
        log.ok(T("o4w.ok", root=root, bin=qgis_bin.name))
        log.info(T("o4w.open", bat=root / "bin" / "qgis-ltr.bat"))
        return True
    o4w_log = next((p for p in (root / "var" / "log" / "setup.log.full",
                                root / "setup.log.full") if p.is_file()),
                   root / "setup.log.full")
    log.err(T("o4w.err", rc=rc,
              nobin=("" if qgis_bin else T("o4w.nobin")), log=o4w_log))
    return False


def step3_python_env(cfg: Config, log: Logger) -> bool:
    log.step(3, T("s3.title"))
    if cfg.dry_run:
        log.info(T("s3.dry", uv=manifest.UV_VERSION, py=manifest.PYTHON_VERSION,
                   env=cfg.env_dir,
                   deps=", ".join(manifest.RUNTIME_DEPENDENCIES)))
        return True
    if not ensure_python_env(cfg, log):
        return False
    cfg.status[3] = T("st.venv", py=manifest.PYTHON_VERSION)
    log.ok(T("s3.ok"))
    return True


def _safe_extract(zip_path: Path, dest: Path) -> None:
    """Extrae un ZIP rechazando rutas que escapen de `dest`."""
    dest_res = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            target = (dest / member.filename).resolve()
            if dest_res != target and dest_res not in target.parents:
                raise ValueError(f"ruta insegura en el ZIP: {member.filename}")
        zf.extractall(dest)


def _find_repo_root(extract_dir: Path) -> Path | None:
    """Carpeta del repo dentro del ZIP: la que contiene qgis_mcp_plugin/."""
    marker = Path(manifest.PLUGIN_DIRNAME) / "metadata.txt"
    for cand in (extract_dir, *sorted(p for p in extract_dir.iterdir() if p.is_dir())):
        if (cand / marker).is_file():
            return cand
    return None


def _metadata_version(metadata: Path) -> str | None:
    try:
        text = metadata.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"(?m)^version\s*=\s*(\S+)", text)
    return m.group(1) if m else None


def _project_name(pyproject: Path) -> str:
    try:
        text = pyproject.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "qgis-mcp"
    m = re.search(r'(?ms)^\[project\].*?^name\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else "qgis-mcp"


def step4_plugin(cfg: Config, log: Logger) -> bool:
    log.step(4, T("s4.title"))
    dl = manifest.PLUGIN_FORK
    if cfg.plugin_url:
        dl = manifest.Download(key=dl.key, name=dl.name, url=cfg.plugin_url,
                               filename="qgis-mcp-custom.zip", cache=False)
        log.info(T("s4.url", url=cfg.plugin_url))

    zip_path = None
    try:
        zip_path = fetch_verified(dl, cfg, log)
    except DownloadError as exc:
        log.warn(T("s4.forkfail", exc=exc))
    if zip_path is None and not cfg.dry_run:
        log.warn(T("s4.fallback"))
        try:
            zip_path = fetch_verified(manifest.PLUGIN_UPSTREAM, cfg, log)
        except DownloadError as exc:
            log.err(str(exc))
            return False
    if cfg.dry_run:
        log.info(T("s4.dry", server=cfg.server_dir))
        return True
    if zip_path is None:
        return False

    extract_dir = cfg.downloads_dir / "plugin_extract"
    shutil.rmtree(extract_dir, ignore_errors=True)
    try:
        _safe_extract(zip_path, extract_dir)
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        log.err(T("s4.badzip", exc=exc))
        return False
    repo_root = _find_repo_root(extract_dir)
    if repo_root is None:
        log.err(T("s4.nometa"))
        return False
    plugin_src = repo_root / manifest.PLUGIN_DIRNAME
    version = _metadata_version(plugin_src / "metadata.txt") or "?"

    if not (repo_root / "src").is_dir() or not (repo_root / "pyproject.toml").is_file():
        log.err(T("s4.nosrc"))
        return False

    # Copia auditable del servidor: pyproject.toml + src/ (+ lo que el empaquetado
    # necesita). Es lo que se instala en el entorno aislado.
    shutil.rmtree(cfg.server_dir, ignore_errors=True)
    cfg.server_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_root / "src", cfg.server_dir / "src")
    for extra in ("pyproject.toml", "uv.lock", ".python-version", "README.md",
                  "LICENSE", "NOTICE"):
        if (repo_root / extra).is_file():
            shutil.copy2(repo_root / extra, cfg.server_dir / extra)
    log.ok(T("s4.servercopied", dir=cfg.server_dir))

    # Instalar el servidor en el entorno (lo prepara si el paso 3 no corrió).
    if not (cfg.python_exe and cfg.uv_path):
        if not ensure_python_env(cfg, log):
            return False
    assert cfg.uv_path is not None and cfg.python_exe is not None
    log.info(T("s4.installing"))
    rc = run([cfg.uv_path, "pip", "install", "--python", cfg.python_exe,
              "--target", cfg.site_dir,
              "--reinstall-package", _project_name(cfg.server_dir / "pyproject.toml"),
              cfg.server_dir, *manifest.RUNTIME_DEPENDENCIES],
             log, env=_uv_env(cfg))
    if rc != 0:
        log.err(T("s4.installerr"))
        return False

    cfg.plugin_src = plugin_src
    cfg.status[4] = f"v{version}"
    log.ok(T("s4.ok", v=version))
    return True


def set_ini_value(text: str, section: str, key: str, value: str) -> str:
    """Devuelve el INI con `key=value` dentro de `[section]`.

    Edición de texto mínima y deliberada: QGIS3.ini es un INI de Qt (claves con
    barras, dos puntos, porcentajes) y pasarlo por configparser lo reescribe
    entero y puede corromperlo. Aquí solo se toca UNA línea; el resto queda
    byte a byte (se corta solo por "\n", nunca con splitlines, que también
    parte en retornos de carro sueltos y otros separadores dentro de un valor).
    """
    cr = "\r" if "\r\n" in text else ""
    wanted = f"{key}={value}{cr}"
    lines = text.split("\n")  # el último elemento es "" si el texto acaba en \n

    def clean(line: str) -> str:
        return line[:-1] if line.endswith("\r") else line

    header = next((i for i, ln in enumerate(lines)
                   if clean(ln).strip() == f"[{section}]"), None)
    if header is None:
        if lines[-1] != "":           # el archivo no acababa en salto de línea
            lines[-1] += cr
            lines.append("")
        if len(lines) >= 2 and clean(lines[-2]).strip():
            lines.insert(len(lines) - 1, cr)   # línea en blanco de separación
        lines[len(lines) - 1:len(lines) - 1] = [f"[{section}]{cr}", wanted]
    else:
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
        i = header + 1
        while i < len(lines) and not clean(lines[i]).lstrip().startswith("["):
            if key_re.match(clean(lines[i])):
                lines[i] = wanted
                break
            i += 1
        else:
            if cr and not lines[header].endswith("\r"):
                lines[header] += cr
            lines.insert(header + 1, wanted)
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def enable_plugin_in_ini_text(text: str, plugin: str) -> str:
    """Devuelve el contenido de QGIS3.ini con `plugin=true` en [PythonPlugins]."""
    return set_ini_value(text, "PythonPlugins", plugin, "true")


def plugin_enabled_in_ini_text(text: str, plugin: str) -> bool:
    """True si [PythonPlugins] contiene `plugin=true`."""
    in_section = False
    key_re = re.compile(rf"^\s*{re.escape(plugin)}\s*=\s*true\s*$", re.IGNORECASE)
    for line in text.splitlines():
        if line.lstrip().startswith("["):
            in_section = line.strip() == "[PythonPlugins]"
        elif in_section and key_re.match(line):
            return True
    return False


def _enable_plugin_in_ini(ini: Path, plugin: str, log: Logger,
                          autostart: bool = False) -> None:
    """Habilita el plugin en el INI del perfil; lo crea si QGIS nunca se abrió.

    Con autostart=True deja además `qgis_mcp/autostart=true`, la preferencia del
    propio plugin «Auto-start on startup».
    """
    existed = ini.exists()
    text = ini.read_bytes().decode("utf-8", errors="surrogateescape") if existed else ""
    new = enable_plugin_in_ini_text(text, plugin)
    if autostart:
        new = set_ini_value(new, "qgis_mcp", "autostart", "true")
    if not existed:
        ini.parent.mkdir(parents=True, exist_ok=True)
        ini.write_bytes(new.encode("utf-8"))
        log.ok(T("ini.created", ini=ini))
    elif new == text:
        log.ok(T("ini.already", ini=ini.name))
    else:
        backup = ini.with_name(
            f"{ini.name}.bak-qgismcp-{_dt.datetime.now():%Y%m%d%H%M%S}")
        shutil.copy2(ini, backup)
        ini.write_bytes(new.encode("utf-8", errors="surrogateescape"))
        log.ok(T("ini.enabled", ini=ini.name, bak=backup.name))
    if autostart:
        log.ok(T("ini.autostart"))


def step5_configure_qgis(cfg: Config, log: Logger) -> bool:
    log.step(5, T("s5.title"))
    targets = cfg.qgis_targets() if cfg.qgis_version or cfg.dry_run else None
    if targets is None:
        # El paso 2 no corrió en esta ejecución: se detecta QGIS aquí.
        cfg.qgis_version = _qgis_version_for_profiles(cfg)
        targets = cfg.qgis_targets()

    if cfg.dry_run:
        for major, profile in targets:
            log.info(T("s5.dry_copy", dest=profile / "python" / "plugins"
                       / manifest.PLUGIN_DIRNAME))
            log.info(T("s5.dry_enable", ini=profile / "QGIS" / f"QGIS{major}.ini"))
        return True

    plugin_src = cfg.plugin_src
    if plugin_src is None:
        # Permite ejecutar el paso 5 aislado si el plugin ya se extrajo antes.
        extract_dir = cfg.downloads_dir / "plugin_extract"
        root = _find_repo_root(extract_dir) if extract_dir.is_dir() else None
        plugin_src = root / manifest.PLUGIN_DIRNAME if root else None
    if plugin_src is None or not (plugin_src / "metadata.txt").is_file():
        log.err(T("s5.notfound"))
        return False

    if qgis_running():
        log.warn(T("s5.qgis_open"))
        if not cfg.non_interactive:
            _ask(T("s5.qgis_wait"))

    for major, profile in targets:
        dest = profile / "python" / "plugins" / manifest.PLUGIN_DIRNAME
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() or dest.is_symlink():
                if dest.is_symlink():
                    dest.unlink()
                else:
                    shutil.rmtree(dest)
            shutil.copytree(plugin_src, dest,
                            ignore=shutil.ignore_patterns("__pycache__"))
        except OSError as exc:
            log.err(T("s5.copyerr", dest=dest, exc=exc))
            return False
        log.ok(T("s5.copied", dest=dest))
        try:
            _enable_plugin_in_ini(profile / "QGIS" / f"QGIS{major}.ini",
                                  manifest.PLUGIN_DIRNAME, log, cfg.autostart)
        except OSError as exc:
            log.warn(T("s5.iniwarn", exc=exc))
            cfg.warnings.append(T("w.enable"))
    cfg.status[5] = ", ".join(f"QGIS{m}/{p.name}" for m, p in targets)
    log.ok(T("s5.ok"))
    return True


def server_entry(cfg: Config) -> dict | None:
    """Entrada de mcpServers: el CPython propio + el lanzador, por ruta absoluta.

    No depende del PATH ni del directorio de trabajo (Claude Desktop lanza los
    servidores sin ver el PATH del usuario) ni de que `uv` siga instalado.
    `-I` aísla al intérprete de PYTHONPATH y del site del usuario. None si el
    paso 3 todavía no dejó un Python.
    """
    py = cfg.python_exe or find_managed_python(cfg)
    if py is None:
        return None
    return {"command": str(py), "args": ["-I", str(cfg.launcher)]}


def merge_claude_config(existing: str | None, entry: dict | None,
                        name: str = manifest.MCP_SERVER_NAME) -> tuple[str, bool]:
    """Fusiona `entry` en el JSON existente sin tocar lo demás.

    entry=None elimina la entrada. Devuelve (json_nuevo, era_invalido).
    """
    data: dict = {}
    invalid = False
    if existing is not None and existing.strip():
        try:
            loaded = json.loads(existing)
            if isinstance(loaded, dict):
                data = loaded
            else:
                invalid = True
        except json.JSONDecodeError:
            invalid = True
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if entry is None:
        servers.pop(name, None)
    else:
        servers[name] = entry
    data["mcpServers"] = servers
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", invalid


def _write_claude_config(path: Path, entry: dict | None, log: Logger) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = None
    if path.exists():
        # utf-8-sig: un config editado con el Bloc de notas o PowerShell trae BOM
        # y json lo rechazaría; no es motivo para perder los otros servidores.
        existing = path.read_text(encoding="utf-8-sig", errors="replace")
    new, invalid = merge_claude_config(existing, entry)
    if existing is not None:
        if new == existing and not path.read_bytes().startswith(b"\xef\xbb\xbf"):
            log.ok(T("s6.unchanged", path=path))
            return
        backup = path.with_name(f"{path.name}.bak-{_dt.datetime.now():%Y%m%d%H%M%S}")
        shutil.copy2(path, backup)
        log.ok(T("s6.backup", name=backup.name))
    if invalid:
        log.warn(T("s6.badjson"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(new, encoding="utf-8")
    tmp.replace(path)
    log.ok(T("s6.written", path=path))


def step6_configure_claude(cfg: Config, log: Logger) -> bool:
    log.step(6, T("s6.title"))
    entry = server_entry(cfg)
    paths = cfg.claude_config_paths()
    if cfg.dry_run:
        entry = entry or {
            "command": str(cfg.python_dir / "cpython-3.12.x"
                           / ("python.exe" if IS_WIN else "bin/python3")),
            "args": ["-I", str(cfg.launcher)]}
        for p in paths:
            log.info(T("s6.dry", path=p))
        log.info("  " + json.dumps(
            {"mcpServers": {manifest.MCP_SERVER_NAME: entry}}, indent=2
        ).replace("\n", "\n    "))
        return True
    if entry is None or not cfg.launcher.is_file() or not (
            cfg.site_dir / "qgis_mcp").is_dir():
        log.err(T("s6.noenv"))
        return False
    for p in paths:
        try:
            _write_claude_config(p, entry, log)
        except OSError as exc:
            log.err(T("s6.writeerr", path=p, exc=exc))
            return False
    if claude_desktop_running():
        log.warn(T("s6.restart"))
        cfg.warnings.append(T("w.restart"))
    cfg.status[6] = T("st.configs", n=len(paths))
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Verificación: el servidor MCP tiene que responder de verdad
# ─────────────────────────────────────────────────────────────────────────────

def mcp_handshake(command: str, args: list[str], timeout: float = 120.0,
                  extra_env: dict[str, str] | None = None
                  ) -> tuple[bool, str, int, str]:
    """Arranca el servidor como lo haría Claude Desktop y hace el saludo MCP.

    PATH mínimo y directorio de trabajo neutro: si el servidor solo funciona
    con el PATH del usuario, en Claude no va a arrancar. Devuelve
    (ok, nombre_servidor, n_herramientas, cola_de_stderr).
    """
    env = dict(os.environ)
    sysroot = str(_sysroot())
    env["PATH"] = os.pathsep.join([str(Path(sysroot) / "System32"), sysroot]) \
        if IS_WIN else env.get("PATH", "")
    for var in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(var, None)
    env.update(extra_env or {})
    try:
        proc = subprocess.Popen(
            [command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, cwd=sysroot if IS_WIN else None)
    except OSError as exc:
        return False, "", 0, str(exc)

    stderr_chunks: list[bytes] = []
    replies: list[bytes] = []
    have_reply = threading.Condition()

    def _drain_err() -> None:
        assert proc.stderr is not None
        for chunk in proc.stderr:
            stderr_chunks.append(chunk)

    def _read_out() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            with have_reply:
                replies.append(raw)
                have_reply.notify_all()
        with have_reply:
            replies.append(b"")  # EOF
            have_reply.notify_all()

    threading.Thread(target=_drain_err, daemon=True).start()
    threading.Thread(target=_read_out, daemon=True).start()
    deadline = time.monotonic() + timeout

    def _send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def _reply(req_id: int) -> dict | None:
        idx = 0
        while True:
            with have_reply:
                while idx >= len(replies):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not have_reply.wait(remaining):
                        return None
                raw = replies[idx]
                idx += 1
            if raw == b"":
                return None
            try:
                msg = json.loads(raw)
            except ValueError:
                continue  # línea que no es JSON-RPC
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg

    name, n_tools, ok = "", 0, False
    try:
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "qgis-mcp-installer",
                                         "version": __version__}}})
        first = _reply(1)
        if first and "result" in first:
            info = first["result"].get("serverInfo") or {}
            name = f"{info.get('name', '?')} {info.get('version', '')}".strip()
            _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            second = _reply(2)
            if second and "result" in second:
                n_tools = len(second["result"].get("tools") or [])
                ok = n_tools > 0
    except OSError:
        pass
    finally:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(15)
        except subprocess.SubprocessError:
            pass
    tail = _decode(b"".join(stderr_chunks))[-1500:]
    return ok, name, n_tools, tail


def _qgis_port_open(port: int = 9876) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _verify_qgis_series(cfg: Config, log: Logger) -> bool:
    found, ver, path = detect_qgis_ltr((cfg.user_qgis_root,))
    if found:
        cfg.qgis_version = ver
        log.ok(T("s7.qgis_ok", v=ver, series=manifest.QGIS_SERIES_TEXT, path=path))
        return True
    other = detect_qgis((cfg.user_qgis_root,))
    if other[0]:
        log.err(T("s7.qgis_wrong", v=other[1] or "?", series=manifest.QGIS_SERIES_TEXT))
        return False
    if "qgis" in cfg.assume_installed:
        log.warn(T("s7.qgis_assumed"))
        return True
    log.err(T("s7.qgis_missing", series=manifest.QGIS_SERIES_TEXT))
    return False


def _verify_claude(cfg: Config, log: Logger) -> bool:
    found, ver, loc = detect_claude()
    if not found:
        log.warn(T("s7.claude_missing"))  # el pendiente ya consta en el resumen
        return True
    if IS_LINUX:  # apt ya verificó el paquete con la clave de Anthropic
        log.ok(T("s7.claude_ok", v=ver or "?", loc=loc))
        return True
    ok = True
    sq_ver, folder = claude_squirrel_install()
    if folder is not None and sq_ver == ver:
        exe = folder / "claude.exe"
        if verify_signature(exe, manifest.CLAUDE_PUBLISHER, log, cfg.skip_signature):
            log.ok(T("s7.claude_ok", v=_file_version(exe) or ver, loc=loc))
        else:
            log.err(T("s7.claude_sig_bad", path=exe))
            ok = False
    else:
        log.ok(T("s7.claude_ok", v=ver or "?", loc=loc))
    latest = claude_latest_version()
    if latest and ver and _version_tuple(ver) < _version_tuple(latest):
        log.warn(T("s7.claude_old", v=ver, latest=latest))
    elif latest:
        log.ok(T("s7.claude_latest", v=latest))
    return ok


def step7_verify(cfg: Config, log: Logger) -> bool:
    log.step(7, T("s7.title"))
    if cfg.dry_run:
        log.info(T("s7.dry"))
        return True
    ok = True

    # 0) Lo instalado es lo pedido: QGIS 3.44.x (versión leída del binario) y
    #    Claude Desktop de Anthropic. Una serie distinta NO se da por buena.
    ok = _verify_qgis_series(cfg, log) and ok
    ok = _verify_claude(cfg, log) and ok

    # 1) Plugin desplegado y habilitado en cada perfil de destino.
    if not cfg.qgis_version:
        cfg.qgis_version = _qgis_version_for_profiles(cfg)
    for major, profile in cfg.qgis_targets():
        plugin = profile / "python" / "plugins" / manifest.PLUGIN_DIRNAME
        ini = profile / "QGIS" / f"QGIS{major}.ini"
        if (plugin / "metadata.txt").is_file() and (plugin / "__init__.py").is_file():
            ver = _metadata_version(plugin / "metadata.txt") or "?"
            log.ok(T("s7.plugin_ok", v=ver, dest=plugin))
        else:
            log.err(T("s7.plugin_bad", dest=plugin))
            ok = False
        enabled = ini.is_file() and plugin_enabled_in_ini_text(
            ini.read_text(encoding="utf-8", errors="replace"),
            manifest.PLUGIN_DIRNAME)
        if enabled:
            log.ok(T("s7.ini_ok", ini=ini))
        else:
            log.err(T("s7.ini_bad", ini=ini))
            ok = False

    # 2) Cada config de Claude contiene la entrada y el ejecutable existe.
    entry = None
    for path in cfg.claude_config_paths():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            found = data["mcpServers"][manifest.MCP_SERVER_NAME]
            command = found["command"]
        except (OSError, ValueError, KeyError, TypeError):
            log.err(T("s7.cfg_bad", path=path))
            ok = False
            continue
        if not Path(command).is_file():
            log.err(T("s7.cmd_missing", cmd=command, path=path))
            ok = False
            continue
        log.ok(T("s7.cfg_ok", path=path))
        entry = entry or found

    # 3) El servidor MCP arranca y responde, lanzado como lo lanza Claude.
    if entry is not None:
        log.info(T("s7.starting"))
        good, name, n_tools, tail = mcp_handshake(
            entry["command"], list(entry.get("args") or []),
            extra_env=entry.get("env"))
        if good:
            log.ok(T("s7.server_ok", name=name, n=n_tools))
        else:
            log.err(T("s7.server_bad"))
            for ln in tail.splitlines()[-12:]:
                log.sub(ln)
            ok = False

    # 4) Informativo: ¿QGIS ya está escuchando?
    if _qgis_port_open():
        log.ok(T("s7.port_open"))
    else:
        log.info(T("s7.port_closed"))

    cfg.status[7] = T("st.verified") if ok else T("st.verify_failed")
    return ok


STEPS = {
    1: step1_claude_desktop,
    2: step2_qgis,
    3: step3_python_env,
    4: step4_plugin,
    5: step5_configure_qgis,
    6: step6_configure_claude,
    7: step7_verify,
}


# ─────────────────────────────────────────────────────────────────────────────
# Desinstalación (solo lo que este instalador puso)
# ─────────────────────────────────────────────────────────────────────────────

def uninstall(cfg: Config, log: Logger) -> bool:
    """Quita el plugin de los perfiles y la entrada 'qgis' de Claude.

    No desinstala Claude Desktop ni QGIS, y no borra la carpeta raíz: eso lo
    decide la persona (se le indica la ruta).
    """
    log.line("\n" + T("un.title"))
    cfg.qgis_version = _qgis_version_for_profiles(cfg)
    for major, profile in cfg.qgis_targets():
        plugin = profile / "python" / "plugins" / manifest.PLUGIN_DIRNAME
        if cfg.dry_run:
            log.info(T("un.dry", path=plugin))
            continue
        if plugin.exists():
            try:
                shutil.rmtree(plugin)
                log.ok(T("un.removed", path=plugin))
            except OSError as exc:
                log.err(T("s5.copyerr", dest=plugin, exc=exc))
                return False
    for path in cfg.claude_config_paths():
        if not path.is_file():
            continue
        if cfg.dry_run:
            log.info(T("un.dry", path=f"{path} -> mcpServers.{manifest.MCP_SERVER_NAME}"))
            continue
        try:
            _write_claude_config(path, None, log)
        except OSError as exc:
            log.err(T("s6.writeerr", path=path, exc=exc))
            return False
    log.info(T("un.basedir", path=cfg.base_dir))
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Interfaz de usuario / arranque
# ─────────────────────────────────────────────────────────────────────────────

def banner() -> str:
    line = "+" + "=" * 62 + "+"
    rows = [T("ui.banner1", v=__version__), T("ui.banner2")]
    body = "\n".join("|" + ("   " + r).ljust(62)[:62] + "|" for r in rows)
    return f"\n{line}\n{body}\n{line}\n"


def parse_steps(spec: str) -> set[int]:
    """'4,5,6' o '3-7' o '' (todos) -> {…}. ValueError si hay un paso inválido."""
    if not spec.strip():
        return set(ALL_STEPS)
    steps: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            steps.update(range(int(lo), int(hi) + 1))
        else:
            steps.add(int(part))
    bad = sorted(s for s in steps if s not in ALL_STEPS)
    if bad or not steps:
        raise ValueError(", ".join(map(str, bad)) or spec)
    return steps


def _csv_set(value: str) -> set[str]:
    return {s.strip().lower() for s in value.split(",") if s.strip()}


def build_config(args: argparse.Namespace) -> Config:
    base = Path(args.base_dir).expanduser() if args.base_dir else \
        Path.home() / "qgis-mcp"
    if not args.non_interactive and not args.base_dir:
        print(banner())
        print(T("ui.choose"))
        raw = _ask(T("ui.rootdir") + f"\n  [{base}]: ")
        if raw:
            base = Path(raw.strip('"')).expanduser()
    return Config(
        base_dir=base.resolve() if base.is_absolute() else (Path.cwd() / base).resolve(),
        qgis_profile=args.profile,
        steps=parse_steps(args.steps),
        dry_run=args.dry_run,
        non_interactive=args.non_interactive,
        skip_signature=args.skip_signature,
        plugin_url=args.plugin_url or os.environ.get("QGIS_MCP_PLUGIN_URL", ""),
        qgis_install=args.qgis_install,
        assume_installed=_csv_set(args.assume_installed),
        force_install=_csv_set(args.force_install),
        autostart=args.autostart,
    )


def _pause_if_double_clicked(args: argparse.Namespace | None) -> None:
    """Si es el .exe abierto con doble clic, no cerrar la ventana de golpe."""
    if FROZEN and not (args and args.non_interactive) and sys.stdin and sys.stdin.isatty():
        _ask("\n" + T("ui.pressenter"))


def main(argv: list[str] | None = None) -> int:
    global LANG
    argv = sys.argv[1:] if argv is None else argv
    LANG = _detect_lang(argv)
    parser = argparse.ArgumentParser(description=T("h.desc"))
    parser.add_argument("--version", action="version",
                        version=f"qgis-mcp-installer {__version__}")
    parser.add_argument("--base-dir", help=T("h.basedir"))
    parser.add_argument("--profile", default="auto", help=T("h.profile"))
    parser.add_argument("--steps", default="", help=T("h.steps"))
    parser.add_argument("--plugin-url", default="", help=T("h.pluginurl"))
    parser.add_argument("--assume-installed", default="", help=T("h.assume"))
    parser.add_argument("--force-install", default="", help=T("h.force"))
    parser.add_argument("--qgis-install", default="auto",
                        choices=("auto", "msi", "user"), help=T("h.qgisinstall"))
    parser.add_argument("--lang", default="auto", choices=("auto", "es", "pt"),
                        help=T("h.lang"))
    parser.add_argument("--non-interactive", action="store_true",
                        help=T("h.noninteractive"))
    parser.add_argument("--dry-run", action="store_true", help=T("h.dryrun"))
    parser.add_argument("--skip-signature", action="store_true",
                        help=T("h.skipsig"))
    parser.add_argument("--autostart", action="store_true", help=T("h.autostart"))
    parser.add_argument("--uninstall", action="store_true", help=T("h.uninstall"))
    args = parser.parse_args(argv)

    try:
        cfg = build_config(args)
    except ValueError as exc:
        print(T("ui.badsteps", v=exc))
        _pause_if_double_clicked(args)
        return 1

    try:
        log = Logger(cfg.logs_dir / f"install-{_dt.datetime.now():%Y%m%d-%H%M%S}.log",
                     to_file=not cfg.dry_run)
    except OSError as exc:
        print(T("ui.badbase", path=cfg.base_dir, exc=exc))
        _pause_if_double_clicked(args)
        return 1

    try:
        code = _run(cfg, log, args)
    except KeyboardInterrupt:
        log.err(T("ui.interrupted"))
        code = 130
    finally:
        log.close()
    _pause_if_double_clicked(args)
    return code


def _run(cfg: Config, log: Logger, args: argparse.Namespace) -> int:
    print(banner())
    # Diagnóstico para soporte: queda en el log, no molesta en pantalla.
    log.file(f"  instalador={__version__} frozen={FROZEN} admin={_is_admin()} "
             f"lang={LANG}")
    log.file(f"  sistema={platform.platform()} python={sys.version.split()[0]} "
             f"exe={sys.executable}")
    log.file(f"  argv={sys.argv[1:]}")

    log.info(T("ui.root", v=cfg.base_dir))
    log.info(T("ui.profile", v=cfg.qgis_profile))
    log.info(T("ui.qgismode", v="apt" if IS_LINUX else cfg.qgis_install,
               extra=(T("ui.qgismode_user")
                      if cfg.qgis_install == "user" and not IS_LINUX else "")))
    log.info(T("ui.steps", v=sorted(cfg.steps)))
    log.info(T("ui.lang"))
    log.info(T("ui.mode", v=T("ui.mode_dry") if cfg.dry_run else T("ui.mode_real")))
    if cfg.skip_signature:
        log.warn(T("ui.sigoff"))
    if not (IS_WIN or IS_LINUX) and not cfg.dry_run:
        log.err(T("ui.notwin"))
        return 1

    if not cfg.non_interactive and not cfg.dry_run:
        if _ask(T("ui.continue")).lower() in NO:
            log.info(T("ui.cancelled"))
            return 130

    if args.uninstall:
        return 0 if uninstall(cfg, log) else 1

    results: dict[int, bool] = {}
    for n in sorted(cfg.steps):
        try:
            results[n] = STEPS[n](cfg, log)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - reportar y seguir con resumen
            import traceback
            log.err(T("ui.exception", n=n, exc=exc))
            log.file(traceback.format_exc())
            results[n] = False
        if not results[n]:
            log.err(T("ui.stepfail", n=n))
            break

    log.line("\n" + "=" * 62)
    log.line(T("ui.summary"))
    for n in sorted(cfg.steps):
        mark = "✓" if results.get(n) else ("·" if n not in results else "✗")
        if mark == "✓" and n in cfg.pending:
            mark = "!"
        extra = f" — {cfg.status[n]}" if n in cfg.status else ""
        log.line(T("ui.sumline", mark=mark, n=n, label=T(f"lbl.{n}"), extra=extra))
    ok = all(results.get(n) for n in cfg.steps)
    log.line("=" * 62)
    if not ok:
        log.err(T("ui.failed"))
        log.warn(T("ui.checklog", path=log.log_path))
        return 1
    if cfg.dry_run:
        log.ok(T("ui.dry_done"))
        return 0
    verified = bool(results.get(7))
    if cfg.warnings:
        log.warn(T("ui.done_warn") if verified else T("ui.partial_warn"))
        for w in cfg.warnings:
            log.warn(w)
    else:
        log.ok(T("ui.done") if verified else T("ui.partial"))
    if verified:
        log.info(T("ui.next1"))
        log.info(T("ui.next2_auto") if cfg.autostart else T("ui.next2"))
        log.info(T("ui.next3"))
        log.info(T("ui.next4"))
    log.info(T("ui.checklog", path=log.log_path))
    return 2 if cfg.warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
