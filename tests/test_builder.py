import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("builder", Path(__file__).parents[1] / "builder.py")
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest = dict(schemaVersion=1, architecture="x86_64", epoch=1789488000,
            profile=str(self.root / "profile"), work=str(self.root / "work"),
            output=str(self.root / "output"), shelly="/usr/bin/shelly",
            shellyConfig=str(self.root / "shelly.conf"), keyring=str(self.root / "keys"),
            name="devario", version="test", label="DEVARIO_TEST", publisher="Devario Project",
            application="Devario Live", kernelId="linux-cachyos-lts", permissions={}, signing=None)

    def load(self):
        path = self.root / "manifest.json"
        path.write_text(json.dumps(self.manifest))
        return b.load_manifest(path)

    def test_manifest(self):
        self.assertEqual(self.load(), self.manifest)
        self.manifest["unexpected"] = True
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.load()

    def test_path_escape(self):
        self.manifest["work"] = "/tmp/../etc"
        with self.assertRaisesRegex(ValueError, "canonical"):
            self.load()
        (self.root / "escape").symlink_to("/etc")
        with self.assertRaisesRegex(ValueError, "escapes"):
            b.in_root(self.root, "escape/passwd")

    def test_overlap(self):
        self.manifest["output"] = self.manifest["work"] + "/out"
        with self.assertRaisesRegex(ValueError, "separate"):
            self.load()

    def test_overlay_replaces_absolute_service_link(self):
        source = self.root / "overlay"
        target = self.root / "image"
        relative = Path("etc/systemd/system/multi-user.target.wants/devario-gpu-hotplug.service")
        unit = Path("usr/lib/systemd/system/devario-gpu-hotplug.service")
        b.write(target / unit, "[Service]\nExecStart=/usr/bin/true\n")
        (source / relative).parent.mkdir(parents=True)
        (target / relative).parent.mkdir(parents=True)
        (source / relative).symlink_to("../../../../" + str(unit))
        for old_target in ("/" + str(unit), str(self.root / "host-unit")):
            with self.subTest(old_target=old_target):
                b.write(self.root / "host-unit", "host sentinel\n")
                (target / relative).symlink_to(old_target)
                b.overlay(source, target)
                self.assertEqual((target / relative).readlink(), (source / relative).readlink())
                self.assertEqual((target / relative).resolve(), target / unit)
                self.assertEqual((self.root / "host-unit").read_text(), "host sentinel\n")
                self.assertEqual((target / unit).read_text(), "[Service]\nExecStart=/usr/bin/true\n")
                (target / relative).unlink()

    def test_overlay_rejects_escaping_parent_for_symlink(self):
        source = self.root / "overlay"
        target = self.root / "image"
        outside = self.root / "outside"
        (source / "etc").mkdir(parents=True)
        target.mkdir()
        outside.mkdir()
        (source / "etc/service").symlink_to("/usr/lib/systemd/system/example.service")
        (target / "etc").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes"):
            b.overlay(source, target)
        self.assertEqual(list(outside.iterdir()), [])

    def test_overlay_rejects_regular_file_through_escaping_link(self):
        source = self.root / "overlay"
        target = self.root / "image"
        outside = self.root / "host-file"
        b.write(source / "etc/config", "replacement\n")
        b.write(outside, "host sentinel\n")
        (target / "etc").mkdir(parents=True)
        (target / "etc/config").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes"):
            b.overlay(source, target)
        self.assertEqual(outside.read_text(), "host sentinel\n")

    def test_duplicate_keys(self):
        path = self.root / "bad.json"
        path.write_text('{"schemaVersion":1,"schemaVersion":1}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            b.load_manifest(path)

    def test_template(self):
        result = b.render("root=live:UUID=%DEVARIO_UUID% rd.live.dir=%INSTALL_DIR%/%ARCH%", self.manifest)
        self.assertIn("rd.live.dir=devario/x86_64", result)
        self.assertNotIn("%", result)
        with self.assertRaisesRegex(ValueError, "placeholder"):
            b.render("%UNKNOWN%", self.manifest)

    def test_missing_package(self):
        response = subprocess.CompletedProcess([], 0, '[{"Name":"bash","Version":"1"}]')
        with patch.object(b, "command", return_value=response):
            self.assertEqual(b.inventory("shelly", "config", ["bash"]), {"bash": "1"})
            with self.assertRaisesRegex(ValueError, "kernel"):
                b.inventory("shelly", "config", ["bash", "kernel"])

    def test_live_locale_preserves_catalog_and_enabled_locales(self):
        path = self.root / "etc/locale.gen"
        path.parent.mkdir()
        path.write_text("# Package locale catalog\n#en_US.UTF-8 UTF-8\n"
                        "#de_DE.UTF-8 UTF-8\nfr_FR.UTF-8 UTF-8\n")
        calls = []
        def invoke(*args, **kwargs):
            self.assertIn("\nen_US.UTF-8 UTF-8\n", path.read_text())
            calls.append(args)
        with patch.object(b, "command", side_effect=invoke):
            b.configure_live_locale(self.root)
            first = path.read_text()
            b.configure_live_locale(self.root)
        self.assertEqual(path.read_text(), first)
        self.assertIn("#de_DE.UTF-8 UTF-8\n", first)
        self.assertIn("\nfr_FR.UTF-8 UTF-8\n", first)
        self.assertEqual(calls[:2], [
            ("chroot", self.root, "/usr/bin/locale-gen"),
            ("chroot", self.root, "/usr/bin/python3", "-I", "/usr/lib/devario/check-target-locales")])

    def test_live_locale_rejects_missing_default_and_generation_failure(self):
        path = self.root / "etc/locale.gen"
        path.parent.mkdir()
        path.write_text("#de_DE.UTF-8 UTF-8\n")
        with patch.object(b, "command") as command:
            with self.assertRaisesRegex(ValueError, "missing en_US"):
                b.configure_live_locale(self.root)
            command.assert_not_called()
        path.write_text("#en_US.UTF-8 UTF-8\n")
        with patch.object(b, "command", side_effect=subprocess.CalledProcessError(1, "locale-gen")):
            with self.assertRaises(subprocess.CalledProcessError):
                b.configure_live_locale(self.root)

    def test_mount_cleanup_on_failure(self):
        calls = []
        def invoke(*args, **kwargs):
            calls.append(args)
        with patch.object(b, "command", side_effect=invoke):
            with self.assertRaisesRegex(RuntimeError, "transaction"):
                with b.mounted_root(self.root):
                    raise RuntimeError("transaction failed")
        mounted = [args[-1] for args in calls if args[0] == "mount"]
        unmounted = [args[-1] for args in calls if args[0] == "umount"]
        self.assertEqual(mounted[::-1], unmounted)

    def test_private_dev_has_static_nodes(self):
        calls = []
        with patch.object(b, "command", side_effect=lambda *args, **kwargs: calls.append(args)):
            with b.mounted_root(self.root):
                pass
        mounts = [args for args in calls if args[0] == "mount"]
        self.assertIn(
            ("mount", "-t", "tmpfs", "-o", "mode=0755,nosuid", "tmpfs", self.root / "dev"),
            mounts,
        )
        self.assertFalse(any("devtmpfs" in args for args in calls))
        nodes = {args[3] for args in calls if args[0] == "mknod"}
        self.assertEqual(nodes, {
            self.root / "dev" / name
            for name in ("null", "zero", "full", "random", "urandom", "tty", "console")
        })
        links = {args[-1]: args[-2] for args in calls if args[0] == "ln"}
        self.assertEqual(links[self.root / "dev/ptmx"], "pts/ptmx")

    def test_isolated_paths(self):
        source = self.root / "source.conf"
        source.write_text('[options]\nRootDir = /\nDBPath = /host-db\n[devario-core]\nServer = file:///repo\n')
        result = self.root / "result.conf"
        b.isolated_config(source, self.root / "target", self.root / "keys", result)
        text = result.read_text()
        self.assertNotIn("/host-db", text)
        self.assertIn(f"DBPath = {self.root}/target/var/lib/shelly", text)
        self.assertIn("Server = file:///repo", text)

    def test_inventory_uses_explicit_configuration(self):
        response = subprocess.CompletedProcess([], 0, '[{"Name":"bash","Version":"1"}]')
        with patch.object(b, "command", return_value=response) as invoke:
            b.inventory("shelly", "/build/transaction.conf", ["bash"])
        self.assertEqual(invoke.call_args.args[:4], ("shelly", "--config", "/build/transaction.conf", "list"))

    def test_isolated_hooks_replace_defaults_in_override_order(self):
        source = self.root / "source.conf"
        source.write_text("[options]\nHookDirMode = Append\nHookDir = /host/hooks\n")
        output = self.root / "transaction.conf"
        b.isolated_config(source, self.root / "target", self.root / "keys", output)
        text = output.read_text()
        self.assertNotIn("/host/hooks", text)
        self.assertNotIn("HookDirMode = Append", text)
        self.assertEqual(text.count("HookDirMode = Replace"), 1)
        self.assertLess(text.index("usr/share/rlpm/hooks"), text.index("etc/shelly.d/hooks"))

    def test_inventory_rejects_duplicate_records(self):
        response = subprocess.CompletedProcess([], 0,
            '[{"Name":"bash","Version":"1"},{"Name":"bash","Version":"2"}]')
        with patch.object(b, "command", return_value=response):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                b.inventory("shelly", "config", ["bash"])

    def test_overlay_backups_are_discarded_only_for_overlay_owned_paths(self):
        profile = self.root / "profile"
        (profile / "airootfs/etc").mkdir(parents=True)
        (profile / "late-airootfs/etc").mkdir(parents=True)
        (profile / "airootfs/etc/shelly.conf").write_text("live config\n")
        (profile / "airootfs/etc/passwd").write_text("root:x:0:0:root:/root:/usr/bin/bash\n")
        (profile / "late-airootfs/etc/motd").write_text("late overlay\n")
        root = self.root / "target"
        (root / "etc").mkdir(parents=True)
        for name in ("shelly.conf", "passwd", "motd", "locale.gen"):
            (root / "etc" / (name + ".pacnew")).write_text("package copy\n")
        b.discard_overlay_backups(root, profile)
        for name in ("shelly.conf", "passwd", "motd"):
            self.assertFalse((root / "etc" / (name + ".pacnew")).exists())
        # Paths the overlay does not own keep package backup rules.
        self.assertTrue((root / "etc/locale.gen.pacnew").is_file())

    def test_overlay_backup_removal_rejects_escaping_target_symlinks(self):
        profile = self.root / "profile"
        (profile / "airootfs/etc").mkdir(parents=True)
        (profile / "airootfs/etc/motd").write_text("live\n")
        root = self.root / "target"
        (root / "etc").mkdir(parents=True)
        outside = self.root / "outside.pacnew"
        outside.write_text("host file\n")
        (root / "etc/motd.pacnew").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes"):
            b.discard_overlay_backups(root, profile)
        self.assertTrue(outside.is_file())

    def test_boot_references(self):
        config = self.root / "boot/syslinux/devario.cfg"
        b.write(config, "INCLUDE missing.cfg\n")
        with self.assertRaisesRegex(ValueError, "missing boot reference"):
            b.validate_boot_tree(self.root)
        b.write(config.parent / "missing.cfg", "")
        b.validate_boot_tree(self.root)


if __name__ == "__main__":
    unittest.main()
