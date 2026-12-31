import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from buddy.config import Config, ConfigError, config_values, load_config, save_api_key, write_config

KEY = "not-a-real-key-42"


class ConfigCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.path = self.dir / "config.toml"
        clean = mock.patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        os.environ.pop("BUDDY_API_KEY", None)
        os.environ.pop("BUDDY_CONFIG", None)

    def load(self, text, encoding="utf-8"):
        self.path.write_text(text, encoding=encoding)
        return load_config(self.path)

    def refused(self, text):
        with self.assertRaises(ConfigError) as caught:
            self.load(text)
        return str(caught.exception)


class LoadTests(ConfigCase):
    def test_missing_file_gives_defaults_that_are_not_ready(self):
        config = load_config(self.path)
        self.assertFalse(config.ready)
        self.assertEqual((config.path, config.data_dir), (self.path, self.dir))
        self.assertEqual(config.api.reasoning_effort, "high")
        self.assertIsNone(config.api_key())

    def test_path_from_environment(self):
        os.environ["BUDDY_CONFIG"] = str(self.path)
        self.assertEqual(load_config().path, self.path)
        del os.environ["BUDDY_CONFIG"]
        os.environ["LOCALAPPDATA"] = str(self.dir)
        self.assertEqual(load_config().path, self.dir / "Buddy" / "config.toml")
        self.assertEqual(load_config().data_dir, self.dir / "Buddy")

    def test_full_file_with_notepad_mark(self):
        os.environ["WORKROOT"] = str(self.dir)
        config = self.load(
            "workers = 3\n[api]\nbase_url = 'https://model.example/v1/chat/completions/'\nmodel = 'm'\n"
            "reasoning_effort = 40\n[files]\nallowed = ['%WORKROOT%\\work']\n", "utf-8-sig")
        self.assertTrue(config.ready)
        self.assertEqual(config.workers, 3)
        self.assertEqual(config.api.base_url, "https://model.example/v1")
        self.assertEqual(config.api.reasoning_effort, 40)
        self.assertEqual(config.files.allowed, [self.dir / "work"])

    def test_unknown_keys_are_named(self):
        self.assertIn("api.modle", self.refused("[api]\nmodle = 'x'"))
        self.assertIn("colour", self.refused("colour = 1"))

    def test_key_in_file_is_refused_without_repeating_it(self):
        message = self.refused(f"[api]\napi_key = '{KEY}'")
        self.assertIn("does not belong", message)
        self.assertNotIn(KEY, message)
        self.assertNotIn(KEY, self.refused(f"[api]\nkey_env = '{KEY}'"))
        self.assertNotIn(KEY, self.refused(f"[api]\nbase_url = 'https://model.example/v1?key={KEY}'"))

    def test_effort(self):
        for good in ("'low'", "'high'", "'xhigh'", "'max'", "1", "100", "'55'"):
            self.load(f"[api]\nreasoning_effort = {good}")
        for bad in ("'medium'", "0", "101", "true", "'High'", "2.5", "''"):
            message = self.refused(f"[api]\nreasoning_effort = {bad}")
            self.assertIn("low, high, xhigh, max", message, bad)

    def test_wrong_values(self):
        for text in ("workers = 'two'", "workers = true", "workers = 0", "api = 3", "[web]\nport = 70000",
                     "[api]\nstream = 1", "[api]\ntool_mode = 'x'", "[api]\neffort_location = 'both'",
                     "[api]\nbase_url = 'model.example'", "[api]\nbase_url = 'ftp://model.example'",
                     "[api]\nbase_url = 'https://a:b@model.example'", "[files]\nallowed = ['relative']",
                     "[files]\nallowed = 'C:\\x'", "[browser]\nallowed_hosts = ['http://a.example']",
                     "[browser]\nchannel = 'firefox'", "[api]\ncontext_tokens = 100",
                     "[limits]\ncommand_timeout = 5000", "[web]\ntls_cert = 'C:\\c.pem'"):
            with self.subTest(text):
                self.refused(text)

    def test_retention(self):
        self.assertEqual(load_config(self.path).limits.retention_days, 0)
        config = self.load("[limits]\nretention_days = 90")
        self.assertEqual(config.limits.retention_days, 90)
        self.assertEqual(write_config(self.path, config_values(config)).limits.retention_days, 90)
        for bad in ("-1", "1.5", "true", "'90'"):
            self.assertIn("limits.retention_days", self.refused(f"[limits]\nretention_days = {bad}"))

    def test_backslash_hint(self):
        self.assertIn("single quotes", self.refused('data_dir = "C:\\work"'))

    def test_page_open_to_others_needs_tls(self):
        for host in ("0.0.0.0", "192.0.2.1", "pc.example", ""):
            self.assertIn("tls_cert", self.refused(f"[web]\nhost = '{host}'"))
        for host in ("127.0.0.1", "localhost", "::1"):
            self.load(f"[web]\nhost = '{host}'")
        self.load("[web]\nhost = '0.0.0.0'\ntls_cert = 'C:\\c.pem'\ntls_key = 'C:\\k.pem'")

    def test_allowed_hosts(self):
        hosts = ["*", "*.example", "a.example", "a.example:8080"]
        self.assertEqual(self.load(f"[browser]\nallowed_hosts = {hosts}").browser.allowed_hosts, hosts)


class SelfEditTests(ConfigCase):
    def test_is_on_unless_turned_off(self):
        self.assertTrue(load_config(self.path).self_edit.enabled)
        self.assertTrue(self.load("[self_edit]").self_edit.enabled)
        config = self.load("[self_edit]\nenabled = false")
        self.assertFalse(config.self_edit.enabled)
        self.assertEqual(config_values(config)["self_edit"], {"enabled": False})
        self.assertFalse(write_config(self.path, config_values(config)).self_edit.enabled)
        self.assertFalse(load_config(self.path).self_edit.enabled)

    def test_wrong_values(self):
        self.assertIn("self_edit.enabled must be true or false", self.refused("[self_edit]\nenabled = 'no'"))
        self.assertIn("self_edit.auto", self.refused("[self_edit]\nauto = true"))


class BundledBrowserTests(ConfigCase):
    def test_is_found_but_never_written(self):
        bundled = self.dir / "chrome.exe"
        with mock.patch("buddy.config.BUNDLED_BROWSER", bundled):
            self.assertIsNone(load_config(self.path).browser.executable)
            bundled.touch()
            config = load_config(self.path)
            self.assertEqual(config.browser.executable, bundled)
            self.assertNotIn("executable", config_values(config)["browser"])
            self.assertEqual(write_config(self.path, config_values(config)), config)
            self.assertNotIn("chrome.exe", self.path.read_text("utf-8"))
            self.assertIsNone(self.load("[browser]\nchannel = 'msedge'").browser.executable)
            own = self.dir / "own.exe"
            self.assertEqual(self.load(f"[browser]\nexecutable = '{own}'").browser.executable, own)


class WriteTests(ConfigCase):
    def test_round_trip_keeps_everything(self):
        odd = self.dir / "Türkçe \"q\" ' \x7f 😀"
        config = write_config(self.path, {"data_dir": self.dir, "api": {
            "base_url": "https://model.example/v1", "model": 'a"b\\c\n', "key_file": None},
            "files": {"allowed": [odd]}, "workers": 4})
        self.assertEqual(load_config(self.path), config)
        self.assertEqual(config.files.allowed, [odd])
        values = config_values(config)
        values["api"]["stream"] = True
        changed = write_config(self.path, values)
        self.assertTrue(changed.api.stream)
        self.assertEqual((changed.workers, changed.files), (4, config.files))
        self.assertEqual(load_config(self.path), changed)

    def test_bad_values_leave_the_old_file(self):
        write_config(self.path, {"workers": 2})
        before = self.path.read_bytes()
        for values in ({"workers": 0}, {"nope": 1}, {"api": {"reasoning_effort": "medium"}},
                       {"api": {"model": "\ud800"}}):
            with self.assertRaises(ConfigError):
                write_config(self.path, values)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([item.name for item in self.dir.iterdir()], ["config.toml"])

    def test_key_is_never_written(self):
        save_api_key(load_config(self.path), KEY)
        with self.assertRaises(ConfigError) as caught:
            write_config(self.path, {"api": {"model": f"m-{KEY}"}})
        self.assertNotIn(KEY, str(caught.exception))
        self.assertFalse(self.path.exists())

    def test_failed_replace_leaves_no_temp_file(self):
        with mock.patch("buddy.config.os.replace", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                write_config(self.path, {})
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_file_is_plain_toml(self):
        write_config(self.path, config_values(Config(data_dir=self.dir)))
        self.assertIn("limits", tomllib.loads(self.path.read_text("utf-8")))


class KeyTests(ConfigCase):
    def test_a_placeholder_key_does_not_block_ordinary_settings(self):
        # Servers that need no key are often given a word such as "none", which settings use too.
        save_api_key(load_config(self.path), "none")
        config = write_config(self.path, {"api": {"base_url": "https://model.example/v1", "effort_location": "none"}})
        self.assertEqual(config.api.effort_location, "none")

    def test_saved_key_is_encrypted(self):
        config = load_config(self.path)
        save_api_key(config, f"  {KEY}\n")
        self.assertEqual((config.api_key(), config.key_source()), (KEY, "saved"))
        self.assertNotIn(KEY.encode(), config.dpapi_path.read_bytes())
        self.assertNotIn(KEY, repr(config))

    def test_order(self):
        file = self.dir / "key.txt"
        config = self.load(f"[api]\nkey_file = '{file}'")
        save_api_key(config, "saved-key")
        self.assertEqual(config.api_key(), "saved-key")
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            file.write_text("file-key\n", encoding)
            self.assertEqual(config.api_key(), "file-key")
        os.environ["BUDDY_API_KEY"] = "env-key"
        self.assertEqual((config.api_key(), config.key_source()), ("env-key", "environment"))
        self.assertEqual(config.known_keys(), ["env-key", "file-key", "saved-key"])

    def test_damaged_saved_key(self):
        config = load_config(self.path)
        config.dpapi_path.write_bytes(b"damaged")
        with self.assertRaisesRegex(ConfigError, "cannot be decrypted"):
            config.api_key()
        self.assertEqual(config.known_keys(), [])

    def test_unusable_keys_are_refused(self):
        for key in ("", "  ", "two words", "ключ", "a\nb"):
            with self.assertRaises(ConfigError):
                save_api_key(load_config(self.path), key)


if __name__ == "__main__":
    unittest.main()
