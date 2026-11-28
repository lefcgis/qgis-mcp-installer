"""
Pruebas del soporte para Linux (Ubuntu / Debian).

No tocan la red, ni apt, ni sudo: todo lo externo se simula, así que corren
igual en Windows que en Linux. La plataforma se fija a «Linux» para el módulo
entero. La instalación real se prueba en el CI (job `test-linux` y, a pedido,
`full-linux`, que sí instala Claude Desktop y QGIS con apt).

Ejecutar:  python -m unittest discover -s tests
"""

from __future__ import annotations

import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import etl_installer as etl  # noqa: E402
import manifest  # noqa: E402

_PLATAFORMA = mock.patch.multiple(etl, IS_LINUX=True, IS_WIN=False)


def setUpModule():
    _PLATAFORMA.start()


def tearDownModule():
    _PLATAFORMA.stop()


def _cfg(base: Path, **kw) -> etl.Config:
    return etl.Config(base_dir=base, qgis_profile="auto", steps=set(etl.ALL_STEPS),
                      dry_run=kw.pop("dry_run", False), non_interactive=True,
                      skip_signature=False, plugin_url="", **kw)


def _log(tmp: str) -> etl.Logger:
    return etl.Logger(Path(tmp) / "log.txt", to_file=False)


# Salida real de `gpg --with-colons --show-keys` para una clave con subclave.
GPG_COLONS = (
    "pub:-:4096:1:D155B8E6A419C5BE:1659916800:1817683200::-:::scESCA::::::23::0:\n"
    "fpr:::::::::2D7E3441A707FDB3E7059441D155B8E6A419C5BE:\n"
    "uid:-::::1659916800::AAAA::QGIS Archive Automatic Signing Key (2022-2027)::::::::::0:\n"
    "sub:-:4096:1:1111111111111111:1659916800:1817683200:::::e::::::23:\n"
    "fpr:::::::::0000000000000000000000000000000000000000:\n"
)

POLICY_LTR = """qgis:
  Installed: (none)
  Candidate: 1:3.44.15+40noble
  Version table:
     1:3.44.15+40noble 500
        500 https://qgis.org/ubuntu-ltr noble/main amd64 Packages
     3.34.4+dfsg-4build2 500
        500 http://archive.ubuntu.com/ubuntu noble/universe amd64 Packages
"""


class Rutas(unittest.TestCase):
    def test_perfiles_de_qgis_y_config_de_claude_siguen_xdg(self):
        with tempfile.TemporaryDirectory() as tmp:
            datos, conf = Path(tmp) / "datos", Path(tmp) / "conf"
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(datos),
                                              "XDG_CONFIG_HOME": str(conf),
                                              "APPDATA": str(Path(tmp) / "no")}):
                cfg = _cfg(Path(tmp) / "raiz")
                self.assertEqual(
                    cfg.qgis_targets(),
                    [("3", datos / "QGIS" / "QGIS3" / "profiles" / "default")])
                self.assertEqual(cfg.claude_config_paths(),
                                 [conf / "Claude" / "claude_desktop_config.json"])

    def test_sin_variables_xdg_usa_las_carpetas_por_defecto_del_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
            env["XDG_DATA_HOME"] = "relativa/no/vale"  # XDG exige rutas absolutas
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(Path, "home", return_value=Path(tmp)):
                self.assertEqual(etl.qgis_data_root(),
                                 Path(tmp) / ".local/share" / "QGIS")
                self.assertEqual(etl.claude_config_dir(), Path(tmp) / ".config" / "Claude")

    def test_python_gestionado_con_la_estructura_de_linux(self):
        # Antes fallaba con IndexError: la versión se leía de la carpeta «bin».
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp) / "raiz")
            for ver in ("3.12.9", "3.12.16"):
                py = cfg.python_dir / f"cpython-{ver}-linux-x86_64-gnu" / "bin" / "python3"
                py.parent.mkdir(parents=True)
                py.write_bytes(b"")
            entry = etl.server_entry(cfg)
            self.assertIn("3.12.16", entry["command"])
            self.assertTrue(entry["command"].endswith("python3"))


class Distribucion(unittest.TestCase):
    def test_familia_y_nombre_en_clave(self):
        casos = {
            'ID=ubuntu\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n': ("ubuntu", "noble"),
            'ID=ubuntu\nVERSION_CODENAME="jammy"\n': ("ubuntu", "jammy"),
            # Linux Mint 21: su propio nombre es «vanessa», pero apt entiende «jammy»
            'ID=linuxmint\nID_LIKE="ubuntu debian"\nVERSION_CODENAME=vanessa\n'
            'UBUNTU_CODENAME=jammy\n': ("ubuntu", "jammy"),
            'ID=debian\nVERSION_CODENAME=bookworm\n': ("debian", "bookworm"),
            'ID=lmde\nID_LIKE=debian\nVERSION_CODENAME=faye\nDEBIAN_CODENAME=bookworm\n':
                ("debian", "bookworm"),
            'ID=fedora\nVERSION_ID=43\n': (None, None),
            '': (None, None),
        }
        for texto, esperado in casos.items():
            self.assertEqual(etl.distro_family(etl.parse_os_release(texto)), esperado, texto)

    def test_version_de_paquete_deb(self):
        self.assertEqual(etl.deb_upstream_version("1:3.44.15+40noble"), "3.44.15")
        self.assertEqual(etl.deb_upstream_version("3.34.4+dfsg-4build2"), "3.34.4")
        self.assertEqual(etl.deb_upstream_version("1.2.3-1"), "1.2.3")
        for vacio in ("", None, "sin-numeros"):
            self.assertIsNone(etl.deb_upstream_version(vacio))

    def test_candidato_de_apt(self):
        self.assertEqual(etl.parse_apt_candidate(POLICY_LTR), "3.44.15")
        self.assertIsNone(etl.parse_apt_candidate("qgis:\n  Candidate: (none)\n"))
        self.assertIsNone(etl.parse_apt_candidate(""))

    def test_paquete_a_medio_instalar_no_cuenta(self):
        for salida, esperado in (("ii |1:3.44.15+40noble", "1:3.44.15+40noble"),
                                 ("rc |1:3.44.15+40noble", None),   # desinstalado, queda config
                                 ("iU |1:3.44.15+40noble", None),   # desempaquetado sin configurar
                                 ("", None)):
            with mock.patch.object(etl, "_capture", return_value=(0, salida)):
                self.assertEqual(etl.dpkg_version("qgis"), esperado, salida)
        with mock.patch.object(etl, "_capture", return_value=(1, "")):
            self.assertIsNone(etl.dpkg_version("qgis"))


class ClavesGpg(unittest.TestCase):
    def test_solo_cuentan_las_claves_primarias(self):
        self.assertEqual(etl.parse_gpg_fingerprints(GPG_COLONS),
                         [manifest.QGIS_APT_KEY.gpg_fingerprint])
        self.assertEqual(etl.parse_gpg_fingerprints(""), [])

    def test_la_huella_tiene_que_ser_exactamente_la_declarada(self):
        with tempfile.TemporaryDirectory() as tmp:
            log, clave = _log(tmp), Path(tmp) / "k.gpg"
            esperada = manifest.QGIS_APT_KEY.gpg_fingerprint
            with mock.patch.object(etl.shutil, "which", return_value="/usr/bin/gpg"):
                with mock.patch.object(etl, "_capture", return_value=(0, GPG_COLONS)):
                    self.assertTrue(etl.verify_gpg_key(clave, esperada, log))
                    self.assertTrue(etl.verify_gpg_key(clave, esperada.lower(), log))
                    self.assertFalse(etl.verify_gpg_key(clave, "A" * 40, log))
                # un archivo con la clave buena Y otra más tampoco se acepta
                dos = GPG_COLONS + "pub:-:255:22:X:1:::-:::scESC:\nfpr:::::::::" + "B" * 40 + ":\n"
                with mock.patch.object(etl, "_capture", return_value=(0, dos)):
                    self.assertFalse(etl.verify_gpg_key(clave, esperada, log))
                with mock.patch.object(etl, "_capture", return_value=(2, "")):
                    self.assertFalse(etl.verify_gpg_key(clave, esperada, log))
            with mock.patch.object(etl.shutil, "which", return_value=None):
                self.assertFalse(etl.verify_gpg_key(clave, esperada, log))  # sin gpg no se confía
            self.assertTrue(etl.verify_gpg_key(clave, None, log))  # no es una clave


class Uv(unittest.TestCase):
    def test_elige_el_uv_de_la_arquitectura(self):
        for maquina, arch in (("x86_64", "x86_64"), ("AMD64", "x86_64"),
                              ("aarch64", "aarch64"), ("arm64", "aarch64")):
            with mock.patch.object(etl.platform, "machine", return_value=maquina):
                self.assertIs(etl.uv_download(), manifest.UV_LINUX[arch])
        with mock.patch.object(etl.platform, "machine", return_value="riscv64"):
            self.assertIsNone(etl.uv_download())

    def test_del_tar_solo_salen_uv_y_uvx_y_nunca_fuera_de_la_carpeta(self):
        with tempfile.TemporaryDirectory() as tmp:
            archivo = Path(tmp) / "uv-x86_64-unknown-linux-gnu.tar.gz"
            with tarfile.open(archivo, "w:gz") as tf:
                for nombre in ("uv-x86_64-unknown-linux-gnu/uv",
                               "uv-x86_64-unknown-linux-gnu/uvx",
                               "uv-x86_64-unknown-linux-gnu/README.md",
                               "../../fuera/uv"):
                    info = tarfile.TarInfo(nombre)
                    info.size = 3
                    tf.addfile(info, io.BytesIO(b"bin"))
            destino = Path(tmp) / "raiz" / "tools" / "uv"
            etl._extract_uv(archivo, destino)
            self.assertEqual(sorted(p.name for p in destino.iterdir()), ["uv", "uvx"])
            self.assertFalse((Path(tmp) / "fuera").exists())
            if os.name == "posix":
                self.assertTrue(os.access(destino / "uv", os.X_OK))


class RepositorioDeQgis(unittest.TestCase):
    def test_archivo_sources_como_en_la_guia_oficial(self):
        texto = etl.qgis_sources_text("https://qgis.org/ubuntu-ltr", "noble")
        self.assertEqual(texto.splitlines(), [
            "Types: deb", "URIs: https://qgis.org/ubuntu-ltr", "Suites: noble",
            "Architectures: amd64", "Components: main",
            "Signed-By: /etc/apt/keyrings/qgis-archive-keyring.gpg"])

    def test_detecta_repositorios_de_qgis_ya_configurados(self):
        textos = {
            "/etc/apt/sources.list": "deb http://archive.ubuntu.com/ubuntu noble main\n",
            "/etc/apt/sources.list.d/qgis.sources":
                "Types: deb\nURIs: https://qgis.org/ubuntu\nSuites: noble\n",
            "/etc/apt/sources.list.d/viejo.list":
                "# deb https://qgis.org/ubuntu-nightly noble main\n"
                "deb [signed-by=/k.gpg] https://www.qgis.org/ubuntu-ltr/ noble main\n",
        }
        self.assertEqual(etl.qgis_repos_in_sources(textos), [
            ("/etc/apt/sources.list.d/qgis.sources", "https://qgis.org/ubuntu"),
            ("/etc/apt/sources.list.d/viejo.list", "https://qgis.org/ubuntu-ltr")])
        self.assertEqual(etl.qgis_repos_in_sources({}), [])


class Paso2Apt(unittest.TestCase):
    """El paso 2 en Ubuntu, con apt, sudo y la red simulados."""

    def _correr(self, tmp, *, cfg_kw=None, instalado=None, fuentes=None,
                candidato="3.44.15", root=True, tras_instalar="3.44.15"):
        cfg, log = _cfg(Path(tmp) / "raiz", **(cfg_kw or {})), _log(tmp)
        cfg.downloads_dir.mkdir(parents=True, exist_ok=True)
        estado = {"qgis": instalado}
        ordenes: list[list[str]] = []

        def run(cmd, log_, env=None, cwd=None, quiet=False):
            cmd = [str(c) for c in cmd]
            ordenes.append(cmd)
            if cmd[-len(manifest.QGIS_APT_PACKAGES) - 2:-len(manifest.QGIS_APT_PACKAGES)] \
                    == ["install", "-y"]:
                estado["qgis"] = tras_instalar
            return 0

        def detectar(extra_roots=()):
            v = estado["qgis"]
            return [(etl._version_tuple(v), v, Path("/usr/bin/qgis"))] if v else []

        with mock.patch.object(etl, "linux_distro", return_value=("ubuntu", "noble", "ubuntu")), \
             mock.patch.object(etl, "_dpkg_arch", return_value="amd64"), \
             mock.patch.object(etl, "_apt_source_texts", return_value=fuentes or {}), \
             mock.patch.object(etl, "find_qgis_installs", side_effect=detectar), \
             mock.patch.object(etl, "_is_admin", return_value=root), \
             mock.patch.object(etl.shutil, "which", return_value=None), \
             mock.patch.object(etl.shutil, "disk_usage",
                               return_value=mock.Mock(free=50 * 1024**3)), \
             mock.patch.object(etl, "fetch_verified",
                               return_value=Path(tmp) / "qgis-archive-keyring.gpg") as bajar, \
             mock.patch.object(etl, "apt_candidate", return_value=candidato), \
             mock.patch.object(etl, "run", side_effect=run):
            ok = etl.step2_qgis(cfg, log)
        return ok, cfg, ordenes, bajar

    def test_equipo_limpio_registra_el_repositorio_ltr_e_instala(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, cfg, ordenes, bajar = self._correr(tmp)
            self.assertTrue(ok)
            self.assertIs(bajar.call_args[0][0], manifest.QGIS_APT_KEY)
            self.assertEqual([o[:4] for o in ordenes[:2]], [["install", "-D", "-m", "644"]] * 2)
            self.assertEqual([o[-1] for o in ordenes[:2]],
                             [manifest.QGIS_APT_KEYRING, manifest.QGIS_APT_SOURCES])
            self.assertEqual(ordenes[2][-2:], ["apt-get", "update"])
            self.assertEqual(ordenes[3][-4:], ["install", "-y", "qgis", "qgis-plugin-grass"])
            self.assertEqual(len(ordenes), 4)
            escrito = (cfg.downloads_dir / "qgis.sources").read_text(encoding="utf-8")
            self.assertIn("URIs: https://qgis.org/ubuntu-ltr\nSuites: noble\n", escrito)
            self.assertEqual(cfg.qgis_version, "3.44.15")
            self.assertIn("apt", cfg.status[2])

    def test_si_ya_hay_3_44_no_ejecuta_nada(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, cfg, ordenes, bajar = self._correr(tmp, instalado="3.44.12")
            self.assertTrue(ok)
            self.assertEqual(ordenes, [])
            bajar.assert_not_called()
            self.assertEqual(cfg.qgis_version, "3.44.12")

    def test_no_reemplaza_el_qgis_del_usuario_sin_permiso(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Ubuntu 24.04 trae QGIS 3.34 en «universe»: apt lo sustituiría.
            ok, _, ordenes, _ = self._correr(tmp, instalado="3.34.4")
            self.assertFalse(ok)
            self.assertEqual(ordenes, [])
            ok, cfg, ordenes, _ = self._correr(
                tmp, instalado="3.34.4", cfg_kw={"force_install": {"qgis"}})
            self.assertTrue(ok)
            self.assertEqual(len(ordenes), 4)
            self.assertEqual(cfg.qgis_version, "3.44.15")

    def test_no_toca_un_repositorio_de_qgis_de_otra_pista(self):
        with tempfile.TemporaryDirectory() as tmp:
            fuentes = {"/etc/apt/sources.list.d/qgis.sources":
                       "Types: deb\nURIs: https://qgis.org/ubuntu\nSuites: noble\n"}
            ok, _, ordenes, bajar = self._correr(tmp, fuentes=fuentes)
            self.assertFalse(ok)
            self.assertEqual(ordenes, [])
            bajar.assert_not_called()

    def test_con_el_repositorio_ltr_ya_puesto_no_lo_reescribe(self):
        with tempfile.TemporaryDirectory() as tmp:
            fuentes = {"/etc/apt/sources.list.d/qgis.sources":
                       "Types: deb\nURIs: https://qgis.org/ubuntu-ltr\nSuites: noble\n"}
            ok, _, ordenes, bajar = self._correr(tmp, fuentes=fuentes)
            self.assertTrue(ok)
            bajar.assert_not_called()
            self.assertEqual([o[-1] for o in ordenes], ["update", "qgis-plugin-grass"])

    def test_si_apt_ofrece_otra_serie_no_instala(self):
        with tempfile.TemporaryDirectory() as tmp:
            for candidato in ("3.48.0", "4.2.3", None):
                ok, _, ordenes, _ = self._correr(tmp, candidato=candidato)
                self.assertFalse(ok, candidato)
                self.assertEqual(ordenes[-1][-2:], ["apt-get", "update"], candidato)

    def test_tras_instalar_manda_la_version_que_quedo(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, cfg, _, _ = self._correr(tmp, tras_instalar="4.2.3")
            self.assertFalse(ok)
            self.assertIsNone(cfg.qgis_version)

    def test_sin_root_ni_sudo_no_intenta_nada_y_lo_dice(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, _, ordenes, bajar = self._correr(tmp, root=False)
            self.assertFalse(ok)
            self.assertEqual(ordenes, [])
            bajar.assert_not_called()

    def test_distribucion_no_debian_o_arquitectura_sin_paquetes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, log = _cfg(Path(tmp) / "raiz"), _log(tmp)
            with mock.patch.object(etl, "find_qgis_installs", return_value=[]), \
                 mock.patch.object(etl, "run") as ejec:
                with mock.patch.object(etl, "linux_distro",
                                       return_value=(None, None, "fedora")):
                    self.assertFalse(etl.step2_qgis(cfg, log))
                with mock.patch.object(etl, "linux_distro",
                                       return_value=("ubuntu", "noble", "ubuntu")), \
                     mock.patch.object(etl, "_dpkg_arch", return_value="arm64"):
                    self.assertFalse(etl.step2_qgis(cfg, log))
            ejec.assert_not_called()

    def test_plan_en_seco_no_consulta_ni_ejecuta_nada(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, _, ordenes, bajar = self._correr(tmp, cfg_kw={"dry_run": True}, root=False)
            self.assertTrue(ok)
            self.assertEqual(ordenes, [])
            bajar.assert_not_called()


class Paso1Apt(unittest.TestCase):
    def _correr(self, tmp, *, root=True, arch="amd64", queda="1.4.2"):
        cfg, log = _cfg(Path(tmp) / "raiz"), _log(tmp)
        cfg.downloads_dir.mkdir(parents=True, exist_ok=True)
        estado = {"claude": None}
        ordenes: list[list[str]] = []

        def run(cmd, log_, env=None, cwd=None, quiet=False):
            cmd = [str(c) for c in cmd]
            ordenes.append(cmd)
            if cmd[-3:] == ["install", "-y", manifest.CLAUDE_APT_PACKAGE]:
                estado["claude"] = queda
            return 0

        def detectar():
            v = estado["claude"]
            return (True, v, Path("/usr/bin/claude-desktop")) if v else (False, None, None)

        with mock.patch.object(etl, "detect_claude", side_effect=detectar), \
             mock.patch.object(etl, "_dpkg_arch", return_value=arch), \
             mock.patch.object(etl, "_is_admin", return_value=root), \
             mock.patch.object(etl.shutil, "which", return_value=None), \
             mock.patch.object(etl, "fetch_verified",
                               return_value=Path(tmp) / "key.asc") as bajar, \
             mock.patch.object(etl, "run", side_effect=run):
            ok = etl.step1_claude_desktop(cfg, log)
        return ok, cfg, ordenes, bajar

    def test_registra_el_repositorio_de_anthropic_e_instala(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, cfg, ordenes, bajar = self._correr(tmp)
            self.assertTrue(ok)
            self.assertIs(bajar.call_args[0][0], manifest.CLAUDE_APT_KEY)
            self.assertEqual([o[-1] for o in ordenes],
                             [manifest.CLAUDE_APT_KEYRING, manifest.CLAUDE_APT_LIST,
                              "update", manifest.CLAUDE_APT_PACKAGE])
            linea = (cfg.downloads_dir / "claude-desktop.list").read_text(encoding="utf-8")
            self.assertEqual(linea, manifest.CLAUDE_APT_LINE + "\n")
            self.assertNotIn(1, cfg.pending)
            self.assertIn("1.4.2", cfg.status[1])

    def test_sin_root_queda_pendiente_con_la_guia_oficial_y_la_cadena_sigue(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, cfg, ordenes, bajar = self._correr(tmp, root=False)
            self.assertTrue(ok)  # los pasos 2 a 7 no dependen de Claude
            self.assertEqual(ordenes, [])
            bajar.assert_not_called()
            self.assertIn(1, cfg.pending)
            self.assertIn(manifest.CLAUDE_LINUX_DOCS, cfg.warnings[0])

    def test_arquitectura_sin_paquete_oficial(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, cfg, ordenes, _ = self._correr(tmp, arch="riscv64")
            self.assertTrue(ok)
            self.assertEqual(ordenes, [])
            self.assertIn(1, cfg.pending)

    def test_claude_ya_instalado_no_usa_el_canal_de_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, log = _cfg(Path(tmp) / "raiz"), _log(tmp)
            with mock.patch.object(etl, "detect_claude",
                                   return_value=(True, "1.4.2", Path("/usr/bin/claude-desktop"))), \
                 mock.patch.object(etl, "claude_latest_version") as canal, \
                 mock.patch.object(etl, "run") as ejec:
                self.assertTrue(etl.step1_claude_desktop(cfg, log))
                self.assertTrue(etl._verify_claude(cfg, log))
            canal.assert_not_called()
            ejec.assert_not_called()

    def test_deteccion_por_paquete_o_por_ejecutable(self):
        with mock.patch.object(etl, "dpkg_version", return_value="1.4.2-1"), \
             mock.patch.object(etl.shutil, "which", return_value="/usr/bin/claude-desktop"):
            self.assertEqual(etl.detect_claude(),
                             (True, "1.4.2", Path("/usr/bin/claude-desktop")))
        with mock.patch.object(etl, "dpkg_version", return_value=None), \
             mock.patch.object(etl.shutil, "which", return_value="/opt/x/claude-desktop"):
            self.assertEqual(etl.detect_claude(), (True, None, Path("/opt/x/claude-desktop")))
        with mock.patch.object(etl, "dpkg_version", return_value=None), \
             mock.patch.object(etl.shutil, "which", return_value=None):
            self.assertEqual(etl.detect_claude(), (False, None, None))


class Sudo(unittest.TestCase):
    def test_prefijo_segun_permisos(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, log = _cfg(Path(tmp) / "raiz"), _log(tmp)
            with mock.patch.object(etl, "_is_admin", return_value=True):
                self.assertEqual(etl._root_prefix(cfg, log), [])
            with mock.patch.object(etl, "_is_admin", return_value=False):
                with mock.patch.object(etl.shutil, "which", return_value=None):
                    self.assertIsNone(etl._root_prefix(cfg, log))
                with mock.patch.object(etl.shutil, "which", return_value="/usr/bin/sudo"):
                    # no interactivo: solo vale un sudo que no pida contraseña
                    with mock.patch.object(etl, "_capture", return_value=(1, "")):
                        self.assertIsNone(etl._root_prefix(cfg, log))
                    with mock.patch.object(etl, "_capture", return_value=(0, "")):
                        self.assertEqual(etl._root_prefix(cfg, log), ["/usr/bin/sudo", "-n"])
                    cfg.non_interactive = False
                    self.assertEqual(etl._root_prefix(cfg, log), ["/usr/bin/sudo"])


class OtrosSistemas(unittest.TestCase):
    def test_fuera_de_windows_y_linux_solo_admite_plan_en_seco(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.multiple(etl, IS_LINUX=False, IS_WIN=False):
            base = ["--non-interactive", "--base-dir", str(Path(tmp) / "r"), "--steps", "3"]
            self.assertEqual(etl.main(base), 1)
            self.assertFalse((Path(tmp) / "r" / "tools").exists())
            self.assertEqual(etl.main(base + ["--dry-run"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
