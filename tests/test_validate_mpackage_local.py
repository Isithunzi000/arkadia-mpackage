"""Testy recznego walidatora .mpackage — w 100% offline (stdlib unittest)."""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import make_variant, sync  # noqa: E402
from scripts import validate_mpackage_local as vml  # noqa: E402

LUA_BIN = os.environ.get("TEST_LUA_BINARY") or shutil.which("lua")
CREATED_OK = "2026-12-24T06:50:15+00:00"

BASE_CONFIG = (
    'mpackage = "test_pkg"\n'
    'title = "Test Package"\n'
    'version = "1.2.3"\n'
    'author = "Isithunzi000"\n'
    'description = "Opis testowego pakietu"\n'
)


def make_zip_bytes(files, *, extra_infos=None, modes=None, order=None):
    buf = io.BytesIO()
    modes = modes or {}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        names = list(order) if order is not None else list(files)
        for name in names:
            info = zipfile.ZipInfo(name, date_time=make_variant.FIXED_ZIP_DATE)
            if name.endswith("/"):
                info.external_attr = (modes.get(name, 0o40755) << 16) | 0x10
            else:
                info.external_attr = (modes.get(name, 0o100644) << 16)
            data = files.get(name, b"")
            zf.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)
        for info, data in (extra_infos or []):
            zf.writestr(info, data)
    return buf.getvalue()


def _minimal_zip_with_names(names):
    import struct
    import zlib
    local_out = bytearray()
    central = bytearray()
    for idx, name in enumerate(names):
        name_b = name.encode("utf-8")
        data = b"config" if idx == 0 else b"data"
        crc = zlib.crc32(data)
        offset = len(local_out)
        local_out += struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0, 0, 0, 0,
                                 crc, len(data), len(data), len(name_b), 0) + name_b + data
        central += struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0, 0, 0, 0,
                               crc, len(data), len(data), len(name_b), 0, 0, 0, 0,
                               (0o100644 << 16) | 0o600, offset) + name_b
    cd_offset = len(local_out)
    body = bytes(local_out) + bytes(central)
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(names), len(names),
                       len(central), cd_offset, 0)
    return body + eocd


def make_variant_pkg(config_text=BASE_CONFIG, extra_files=None):
    files = {"config.lua": config_text.encode("utf-8")}
    files.update(extra_files or {})
    raw = make_zip_bytes(files)
    return make_variant.build_variant(raw, CREATED_OK)


def codes(result):
    return [e["code"] for e in result["errors"]]


class TestZipSafety(unittest.TestCase):
    def test_regular_modes_and_dir_entries_accepted(self):
        pkg = make_zip_bytes(
            {"config.lua": b"", "dir/a.lua": b"print(1)"},
            order=["dir/", "config.lua", "dir/a.lua"],
        )
        members = vml.read_zip_members_safe(pkg)
        self.assertEqual(set(members), {"config.lua", "dir/a.lua"})
        zero_attr_pkg = make_zip_bytes(
            {"config.lua": BASE_CONFIG.encode("utf-8")}, modes={"config.lua": 0})
        res = vml.validate_package_bytes(zero_attr_pkg, require_created=False, lua_mode="python")
        self.assertTrue(res["ok"], res["errors"])

    def test_symlink_rejected(self):
        info = zipfile.ZipInfo("link.lua", date_time=make_variant.FIXED_ZIP_DATE)
        info.external_attr = (0o120777 << 16) | 0o777
        pkg = make_zip_bytes(
            {"config.lua": BASE_CONFIG.encode("utf-8")},
            extra_infos=[(info, b"config.lua")],
        )
        res = vml.validate_package_bytes(pkg, lua_mode="python")
        self.assertFalse(res["ok"])
        self.assertIn("NON_REGULAR_ENTRY", codes(res))

    def test_fifo_special_file_rejected(self):
        pkg = make_zip_bytes({"config.lua": BASE_CONFIG.encode(),
                              "pipe.lua": b"x"},
                             modes={"pipe.lua": 0o010644})
        with self.assertRaises(vml.PackageFormatError) as ctx:
            vml.read_zip_members_safe(pkg)
        self.assertEqual(ctx.exception.code, "NON_REGULAR_ENTRY")
        res = vml.validate_package_bytes(pkg, require_created=False,
                                         lua_mode="python")
        self.assertFalse(res["ok"])
        self.assertIn("NON_REGULAR_ENTRY", codes(res))

    def test_duplicate_entry_rejected(self):
        pkg = _minimal_zip_with_names(["config.lua", "config.lua"])
        with self.assertRaises(vml.PackageFormatError) as ctx:
            vml.read_zip_members_safe(pkg)
        self.assertEqual(ctx.exception.code, "DUPLICATE_ENTRY")
        res = vml.validate_package_bytes(pkg, require_created=False,
                                         lua_mode="python")
        self.assertIn("DUPLICATE_ENTRY", codes(res))

    def test_bad_zip_rejected(self):
        with self.assertRaises(ValueError):
            vml.read_zip_members_safe(b"to nie zip")
        res = vml.validate_package_bytes(b"to nie zip", lua_mode="python")
        self.assertFalse(res["ok"])
        self.assertIn("BAD_ZIP", codes(res))

    def test_unsafe_paths_rejected(self):
        for bad_name in ("../evil.lua", "/abs.lua", "a/../../b.lua", "..\\win.lua"):
            pkg = make_zip_bytes({"config.lua": BASE_CONFIG.encode("utf-8"),
                                  bad_name: b"x"})
            res = vml.validate_package_bytes(pkg, lua_mode="python")
            self.assertFalse(res["ok"], bad_name)
            self.assertIn("UNSAFE_PATH", codes(res), bad_name)

    def test_unreadable_dir_mode_does_not_blind_scan(self):
        files = {"config.lua": BASE_CONFIG, "sub/script.lua": 'os.execute("ls")\n'}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            d = zipfile.ZipInfo("sub/", date_time=make_variant.FIXED_ZIP_DATE)
            d.external_attr = (0o40111 << 16) | 0x10
            zf.writestr(d, b"")
            for name, text in files.items():
                info = zipfile.ZipInfo(name, date_time=make_variant.FIXED_ZIP_DATE)
                info.external_attr = 0o100644 << 16
                zf.writestr(info, text.encode("utf-8"))
        res = vml.validate_package_bytes(buf.getvalue(), lua_mode="python")
        self.assertFalse(res["ok"])
        self.assertIn("STRICT_PATTERN", codes(res))


class TestConfigFields(unittest.TestCase):
    def test_valid_variant_ok_python_and_lua(self):
        pkg = make_variant_pkg()
        res_py = vml.validate_package_bytes(pkg, lua_mode="python",
                                            catalog_index={"packages": []})
        self.assertTrue(res_py["ok"], res_py["errors"])
        self.assertEqual(res_py["info"]["mpackage"], "test_pkg")
        self.assertEqual(res_py["info"]["version"], "1.2.3")
        self.assertEqual(res_py["info"]["parser"], "python")
        if LUA_BIN:
            res_lua = vml.validate_package_bytes(
                pkg, lua_mode="lua", lua_binary=LUA_BIN,
                catalog_index={"packages": []})
            self.assertTrue(res_lua["ok"], res_lua["errors"])
            self.assertEqual(res_lua["info"]["parser"], "lua")

    def test_raw_without_created_fails_by_default(self):
        pkg = make_zip_bytes({"config.lua": BASE_CONFIG.encode("utf-8")})
        res_default = vml.validate_package_bytes(pkg, lua_mode="python")
        self.assertFalse(res_default["ok"])
        self.assertIn("CONFIG_MISSING_FIELD", codes(res_default))

        res_raw = vml.validate_package_bytes(pkg, require_created=False,
                                             lua_mode="python")
        self.assertTrue(res_raw["ok"], res_raw["errors"])
        self.assertIn("SOURCE_ASSET_CREATED_DEFERRED",
                      [w["code"] for w in res_raw["warnings"]])

    def test_grep_literal_space_trap(self):
        for bad_line in ('mpackage="test_pkg"', 'mpackage= "test_pkg"'):
            cfg = BASE_CONFIG.replace('mpackage = "test_pkg"', bad_line)
            cfg_full = cfg + f'created = "{CREATED_OK}"\n'
            self.assertNotIn("mpackage",
                             make_variant.missing_fields(cfg_full))
            pkg = make_zip_bytes({"config.lua": cfg_full.encode("utf-8")})
            res = vml.validate_package_bytes(pkg, lua_mode="python")
            self.assertFalse(res["ok"])
            self.assertIn("CATALOG_GREP_FORMAT", codes(res))

    def test_each_missing_field_reported(self):
        for field in ("title", "version", "author", "description"):
            lines = [l for l in BASE_CONFIG.splitlines()
                     if not l.startswith(field + " ")]
            pkg = make_zip_bytes({"config.lua": "\n".join(lines).encode()})
            res = vml.validate_package_bytes(pkg, require_created=False,
                                             lua_mode="python")
            self.assertIn("CONFIG_MISSING_FIELD", codes(res), field)

    def test_bad_created_format_rejected(self):
        pkg = make_zip_bytes({"config.lua": (
            BASE_CONFIG + 'created = "2026-12-24T06:50:15Z"\n').encode()})
        res = vml.validate_package_bytes(pkg, lua_mode="python")
        self.assertFalse(res["ok"])
        self.assertIn("CREATED_FORMAT", codes(res))

    def test_single_quotes_and_comments_match_lua(self):
        cfg = (
            '-- komentarz naglowka\n'
            '--[[ blok komentarza\n  mpackage = "zly"\n]]\n'
            'mpackage = \'test_pkg\'\n'
            'title = "Tytul\\nTest"\n'
            'version = "1.2.3" ; -- komentarz koncowy\n'
            'author = "Autor"\n'
            'description = "Cytat \\" i tab\\t i kod \\065"\n'
            f'created = "{CREATED_OK}"\n'
        )
        p_vals, p_mode = vml.parse_config_lua(cfg.encode("utf-8"),
                                              lua_mode="python")
        self.assertEqual(p_mode, "python")
        self.assertEqual(p_vals["mpackage"], "test_pkg")
        self.assertEqual(p_vals["title"], "Tytul\nTest")
        self.assertEqual(p_vals["description"], 'Cytat " i tab\t i kod A')
        if LUA_BIN:
            l_vals, l_mode = vml.parse_config_lua(
                cfg.encode("utf-8"), lua_mode="lua", lua_binary=LUA_BIN)
            self.assertEqual(l_mode, "lua")
            self.assertEqual(l_vals, p_vals)

    def test_expect_version(self):
        pkg = make_variant_pkg()
        ok_res = vml.validate_package_bytes(pkg, expect_version="1.2.3",
                                            lua_mode="python")
        self.assertTrue(ok_res["ok"], ok_res["errors"])
        bad = vml.validate_package_bytes(pkg, expect_version="9.9.9",
                                         lua_mode="python")
        self.assertFalse(bad["ok"])
        self.assertIn("VERSION_MISMATCH", codes(bad))


class TestConfigSyntax(unittest.TestCase):
    def test_syntax_errors_fail_closed_both_modes(self):
        bad_configs = [
            b'mpackage = foo()\n',
            b'mpackage = "unclosed\n',
            b'mpackage "x"\n',
            b'not valid lua at all\n',
            b'x = nil + 1\n',
        ]
        modes = [("python", None)]
        if LUA_BIN:
            modes.append(("lua", LUA_BIN))
        for cfg in bad_configs:
            for mode, bin_path in modes:
                kwargs = {"lua_mode": mode}
                if bin_path:
                    kwargs["lua_binary"] = bin_path
                with self.assertRaises(ValueError, msg=(cfg, mode)):
                    vml.parse_config_lua(cfg, **kwargs)

    def test_validate_reports_config_syntax_error(self):
        pkg = make_zip_bytes({
            "config.lua": b'mpackage = "x"\ntitle = "t"\nversion = "1"\n'
                          b'author = "a"\ndescription = "d"\nversion = bar()\n'
        })
        modes = [{"lua_mode": "python"}]
        if LUA_BIN:
            modes.append({"lua_mode": "lua", "lua_binary": LUA_BIN})
        for kw in modes:
            res = vml.validate_package_bytes(pkg, require_created=False, **kw)
            self.assertFalse(res["ok"])
            self.assertIn("CONFIG_SYNTAX", codes(res), kw)

    def test_missing_explicit_lua_binary_reported(self):
        pkg = make_variant_pkg()
        res = vml.validate_package_bytes(pkg, lua_mode="lua",
                                         lua_binary="/brak/takiego/lua-bin")
        self.assertFalse(res["ok"])
        self.assertIn("LUA_UNAVAILABLE", codes(res))


class TestMaliciousContent(unittest.TestCase):
    def test_strict_patterns_caught_with_file_and_line(self):
        files = {
            "config.lua": BASE_CONFIG.encode(),
            "a.lua": b"-- linia 1\nlocal x = os.execute('ls')\n",
            "b.xml": b"lfs.rmdir('/tmp/x')\n",
            "c.bin": b"\x00\xff\xfe binary os.exec prefix\x00",
            "d.lua": b"-- w komentarzu tez lapie: os.execute\n",
        }
        pkg = make_zip_bytes(files)
        res = vml.validate_package_bytes(pkg, require_created=False,
                                         lua_mode="python")
        strict = [e for e in res["errors"] if e["code"] == "STRICT_PATTERN"]
        self.assertEqual(len(strict), 4, strict)
        joined = "\n".join(e["text"] for e in strict)
        self.assertIn("a.lua:2", joined)
        self.assertIn("b.xml:1", joined)
        self.assertIn("c.bin:1", joined)
        self.assertIn("d.lua:1", joined)

    def test_sysdata_new_package_rejected(self):
        pkg = make_zip_bytes({"config.lua": BASE_CONFIG,
                              "net.lua": b"x = sysDataSendRequest"})
        res = vml.validate_package_bytes(pkg, require_created=False,
                                         lua_mode="python")
        self.assertIn("SYSDATA_NEW", codes(res))


def _big_lua(lines):
    return ("\n".join(lines) + "\n").encode()


class TestSysDataContextual(unittest.TestCase):
    def test_diff_modes_agree_with_catalog_semantics(self):
        base_cfg = BASE_CONFIG.encode()
        # Plik bazowy: 80 linii, sysDataSendRequest dokladnie w linii 5.
        base_lines = [f"-- linia {i}" for i in range(1, 81)]
        base_lines[4] = "y = sysDataSendRequest"
        big_base = _big_lua(base_lines)
        base_members = {"config.lua": base_cfg, "big.lua": big_base}
        base_pkg = make_zip_bytes(base_members)

        # 1. Brak zmian -> brak diffa -> brak bledu.
        cases = [("unchanged", dict(base_members), False)]

        # 2. Zmiana w linii 70 (>20 linii od linii 5) -> poza kontekstem U20.
        m_far = list(base_lines)
        m_far[69] = "-- zmiana daleko na linii 70"
        cases.append(("far_away", {"config.lua": base_cfg,
                                   "big.lua": _big_lua(m_far)}, False))

        # 3. Zmiana w linii 1 -> linia 5 w kontekscie hunka -> kontekst tez lapany.
        m_near = list(base_lines)
        m_near[0] = "-- zmiana na linii 1"
        cases.append(("near_context", {"config.lua": base_cfg,
                                       "big.lua": _big_lua(m_near)}, True))

        # 4. Dodana linia z wywolaniem -> linia z '+' -> lapana.
        m_added = list(base_lines) + ["z = sysDataSendRequest"]
        cases.append(("added_line", {"config.lua": base_cfg,
                                     "big.lua": _big_lua(m_added)}, True))

        # 5. Nowy plik nieobecny w bazie -> sprawdzany caly.
        m_newfile = dict(base_members)
        m_newfile["brand_new.lua"] = b"sysDataSendRequest('x')\n"
        cases.append(("new_file", m_newfile, True))

        # Baza do testu czystego usuniecia: token tylko na jednej linii.
        rm_lines = [f"-- czysta {i}" for i in range(1, 41)]
        rm_lines[19] = "x = sysDataSendRequest"
        base_rm = make_zip_bytes({"config.lua": base_cfg,
                                  "big.lua": _big_lua(rm_lines)})
        rm_after = [l for l in rm_lines if "sysDataSendRequest" not in l]

        for diff_mode in ("system", "python"):
            for label, members, expected_err in cases:
                with self.subTest(diff_mode=diff_mode, case=label):
                    pkg = make_zip_bytes(members)
                    res = vml.validate_package_bytes(
                        pkg, require_created=False, lua_mode="python",
                        base_pkg_bytes=base_pkg, diff_mode=diff_mode)
                    self.assertEqual("SYSDATA_DIFF" in codes(res), expected_err,
                                     (label, res))
            with self.subTest(diff_mode=diff_mode, case="removed_only"):
                pkg = make_zip_bytes({"config.lua": base_cfg,
                                      "big.lua": _big_lua(rm_after)})
                res = vml.validate_package_bytes(
                    pkg, require_created=False, lua_mode="python",
                    base_pkg_bytes=base_rm, diff_mode=diff_mode)
                self.assertNotIn("SYSDATA_DIFF", codes(res), res)


class TestConflictChecks(unittest.TestCase):
    def test_conflict_same_mpackage_other_author(self):
        pkg = make_variant_pkg()
        idx = {"packages": [
            {"mpackage": "Test_Pkg", "author": "KtosInny",
             "filename": "inna_nazwa.mpackage"},
        ]}
        res = vml.validate_package_bytes(pkg, lua_mode="python",
                                         catalog_index=idx)
        self.assertFalse(res["ok"])
        self.assertIn("PACKAGE_NAME_CONFLICT", codes(res))

    def test_same_author_and_current_file_skipped(self):
        pkg = make_variant_pkg()
        idx_same_author = {"packages": [
            {"mpackage": "test_pkg", "author": "isithunzi000",
             "filename": "test_pkg.mpackage"},
        ]}
        res = vml.validate_package_bytes(pkg, lua_mode="python",
                                         catalog_index=idx_same_author)
        self.assertTrue(res["ok"], res["errors"])

        idx_same_file = {"packages": [
            {"mpackage": "Test_Pkg", "author": "KtosInny",
             "filename": "wlasna.mpackage"},
        ]}
        res_skip = vml.validate_package_bytes(
            pkg, lua_mode="python", catalog_index=idx_same_file,
            current_filename="wlasna.mpackage")
        self.assertTrue(res_skip["ok"], res_skip["errors"])


class TestVariantBuilder(unittest.TestCase):
    def test_deterministic_and_payload_equal(self):
        raw = make_zip_bytes({"config.lua": BASE_CONFIG,
                              "bin.dat": bytes(range(256)) * 64})
        v1, info1 = vml.build_variant_checked(raw, CREATED_OK)
        v2, info2 = vml.build_variant_checked(raw, CREATED_OK)
        self.assertEqual(v1, v2)
        self.assertEqual(info1["variant_sha256"], info2["variant_sha256"])
        self.assertEqual(info1["variant_sha256"],
                         hashlib.sha256(v1).hexdigest())
        self.assertEqual(info1["variant_bytes"], len(v1))
        sync._gate_payload_equal(raw, v1)

    def test_rejects_existing_created_and_bad_format(self):
        raw = make_zip_bytes({"config.lua": BASE_CONFIG})
        with self.assertRaises(ValueError):
            vml.build_variant_checked(raw, "2026-12-24T06:50:15Z")
        with self.assertRaises(ValueError):
            vml.build_variant_checked(raw, "nie-data")
        v1, _ = vml.build_variant_checked(raw, CREATED_OK)
        with self.assertRaises(ValueError):
            vml.build_variant_checked(v1, CREATED_OK)

    def test_nondeterministic_build_detected(self):
        raw = make_zip_bytes({"config.lua": BASE_CONFIG})
        real = make_variant.build_variant(raw, CREATED_OK)
        altered = make_zip_bytes({"config.lua": BASE_CONFIG + "\n-- x\n"})
        with mock.patch.object(make_variant, "build_variant",
                               side_effect=[real, altered]):
            with self.assertRaises(ValueError):
                vml.build_variant_checked(raw, CREATED_OK)


class TestCliOffline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)

    def _write_pkg(self, data, name="pkg.mpackage"):
        p = self.tmp_path / name
        p.write_bytes(data)
        return str(p)

    def test_offline_main_exit_codes_and_no_state_writes(self):
        state_file = REPO_ROOT / "state.json"
        sources_file = REPO_ROOT / "sources.json"
        before = (hashlib.sha256(state_file.read_bytes()).digest(),
                  hashlib.sha256(sources_file.read_bytes()).digest())

        good = make_variant_pkg()
        good_path = self._write_pkg(good, "good.mpackage")
        bad = make_variant_pkg(extra_files={"bad.lua": b"os.execute('id')\n"})
        bad_path = self._write_pkg(bad, "bad.mpackage")

        out_buf = io.StringIO()
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("siec zabroniona offline")), \
                mock.patch("urllib.request.OpenerDirector.open",
                           side_effect=AssertionError("siec zabroniona offline")), \
                mock.patch("sys.stdout", new=out_buf):
            rc_good = vml.main(["--file", good_path, "--json", "--lua-mode", "python", "--no-catalog-check"])
        self.assertEqual(rc_good, 0, out_buf.getvalue())
        parsed = json.loads(out_buf.getvalue())
        self.assertTrue(parsed["ok"])

        out_bad = io.StringIO()
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("siec zabroniona offline")), \
                mock.patch("sys.stdout", new=out_bad):
            rc_bad = vml.main(["--file", bad_path, "--json", "--lua-mode", "python", "--no-catalog-check"])
        self.assertEqual(rc_bad, 1)
        self.assertFalse(json.loads(out_bad.getvalue())["ok"])

        self.assertEqual(vml.main(["--file", str(self.tmp_path / "brak.mpackage")]), 2)
        self.assertEqual(vml.main(["--package", "nieznany_pakiet_xyz_999"]), 2)
        self.assertEqual(vml.main(["--file", good_path, "--from-release"]), 2)
        self.assertEqual(vml.main([]), 2)

        after = (hashlib.sha256(state_file.read_bytes()).digest(),
                 hashlib.sha256(sources_file.read_bytes()).digest())
        self.assertEqual(before, after)

    def test_http_helper_only_get_no_auth_headers(self):
        captured = []

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=None):
            captured.append(req)
            return FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            data = vml._http_get_bytes("https://example.com/data.json")
        self.assertEqual(data, b'{"ok": true}')
        self.assertEqual(len(captured), 1)
        req = captured[0]
        self.assertEqual(req.get_method(), "GET")
        for key in req.headers:
            self.assertNotEqual(key.lower(), "authorization")

    def test_from_release_mocked_offline_index(self):
        raw = make_zip_bytes({"config.lua": BASE_CONFIG})
        release = {
            "tag_name": "v1.2.3",
            "assets": [{"name": "test_pkg.mpackage",
                        "browser_download_url": "https://example.invalid/a.mpackage"}],
        }
        with mock.patch.object(vml, "_http_get_json", return_value=release), \
                mock.patch.object(vml, "_http_get_bytes", return_value=raw), \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("nieoczekiwana siec")), \
                mock.patch("sys.stdout", new=io.StringIO()):
            rc_ok = vml.main(["--package", "test_pkg_xyz", "--from-release",
                              "--offline", "--json", "--no-catalog-check"], sources_data=[
                                  {"mpackage": "test_pkg_xyz",
                                   "source_repo": "Isithunzi000/test-repo",
                                   "asset": "test_pkg.mpackage",
                                   "created": CREATED_OK}])
        self.assertEqual(rc_ok, 0)

        bad_release = dict(release, tag_name="v9.9.9")
        with mock.patch.object(vml, "_http_get_json", return_value=bad_release), \
                mock.patch.object(vml, "_http_get_bytes", return_value=raw), \
                mock.patch("sys.stdout", new=io.StringIO()):
            rc_bad = vml.main(["--package", "test_pkg_xyz", "--from-release",
                               "--offline", "--json", "--no-catalog-check"], sources_data=[
                                   {"mpackage": "test_pkg_xyz",
                                    "source_repo": "Isithunzi000/test-repo",
                                    "asset": "test_pkg.mpackage",
                                    "created": CREATED_OK}])
        self.assertEqual(rc_bad, 1)

    def test_cli_source_asset_and_wrap_variant_flags(self):
        raw = make_zip_bytes({"config.lua": BASE_CONFIG})
        raw_path = self._write_pkg(raw, "raw.mpackage")

        rc_plain = vml.main(["--file", raw_path, "--lua-mode", "python",
                             "--no-catalog-check", "--json"])
        self.assertEqual(rc_plain, 1)

        out_asset = io.StringIO()
        with mock.patch("sys.stdout", new=out_asset), \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("siec offline")):
            rc_src = vml.main(["--file", raw_path, "--source-asset",
                               "--lua-mode", "python", "--no-catalog-check", "--json"])
        self.assertEqual(rc_src, 0)
        self.assertIn("SOURCE_ASSET_CREATED_DEFERRED",
                      [w["code"] for w in json.loads(out_asset.getvalue())["warnings"]])

        out_wrap = io.StringIO()
        with mock.patch("sys.stdout", new=out_wrap), \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("siec offline")):
            rc_wrap = vml.main(["--file", raw_path, "--wrap-variant",
                                "--created", CREATED_OK, "--lua-mode", "python",
                                "--no-catalog-check", "--json"])
        self.assertEqual(rc_wrap, 0)
        wdata = json.loads(out_wrap.getvalue())
        expected = make_variant.build_variant(raw, CREATED_OK)
        self.assertEqual(wdata["info"]["variant"]["variant_sha256"],
                         hashlib.sha256(expected).hexdigest())


class TestSourceHygiene(unittest.TestCase):
    def test_validator_source_clean_and_no_auth_or_local_paths(self):
        src = (REPO_ROOT / "scripts" / "validate_mpackage_local.py").read_text(
            encoding="utf-8")
        self.assertEqual(sync.scan_for_sensitive(src), [])
        self.assertNotIn("Authorization", src)
        self.assertNotIn("/mnt/" + "agents", src)
        self.assertNotIn("old" + "-sources", src)
        test_src = Path(__file__).read_text(encoding="utf-8")
        self.assertEqual(sync.scan_for_sensitive(test_src), [])

    def test_default_catalog_snapshot_loadable_if_present(self):
        snap = vml.DEFAULT_SNAPSHOT_PATH
        if snap.exists():
            idx = vml.load_catalog_index()
            pkgs = idx.get("packages") if isinstance(idx, dict) else idx
            self.assertIsInstance(pkgs, list)
            self.assertGreater(len(pkgs), 100)
            for item in pkgs[:5]:
                self.assertIn("mpackage", item)
                self.assertIn("author", item)


if __name__ == "__main__":
    unittest.main()
