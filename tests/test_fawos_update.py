import os
from pathlib import Path
import pty
import select
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "files/system/usr/bin/fawos-update"


class UpdateSafetyTests(unittest.TestCase):
    @unittest.skipUnless(os.geteuid() == 0, "requires root to exercise sudo invocation")
    def test_root_is_rejected_even_with_sudo_user(self):
        result = subprocess.run(
            [str(SCRIPT)],
            env={"PATH": "/nonexistent", "SUDO_USER": "desktop"},
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2)

    def test_unknown_arguments_are_rejected(self):
        for arg in ("--unsupported", "--force"):
            result = subprocess.run(
                [str(SCRIPT), arg],
                env={"PATH": "/nonexistent"},
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 2, arg)

    def test_missing_update_commands_fail(self):
        identity = (
            {"user": 65534, "group": 65534, "extra_groups": []}
            if os.geteuid() == 0
            else {}
        )
        # Only the commands the script's own setup needs; every update tool is absent.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name in ("bash", "mktemp", "rm", "kill", "printf", "cat", "tee"):
                (tmp / name).symlink_to(f"/usr/bin/{name}")
            result = subprocess.run(
                [str(SCRIPT)],
                env={"PATH": str(tmp)},
                capture_output=True,
                timeout=10,
                **identity,
            )
        self.assertEqual(result.returncode, 1)


FAKE_SUDO = """#!/usr/bin/bash
while [[ ${1-} == -* ]]; do shift; done
(( $# )) || exit 0
exec "$@"
"""

FAKE_FLATPAK = """#!/usr/bin/bash
echo "$*" >> "$FLATPAK_LOG"
case $1 in
    remote-ls) printf '%s' "${UPDATES_OUT-}" ;;
    update) [[ -z ${FAIL_ON-} || " $* " != *" $FAIL_ON "* ]] || exit 1 ;;
esac
exit 0
"""

FAKE_RPM_OSTREE_STAGING = """#!/usr/bin/bash
staged=false
[[ -f ${STAGED_FLAG-} ]] && staged=true
printf '{"deployments":['
printf '{"booted":true,"staged":false,"container-image-reference":"ostree-image-signed:docker://ghcr.io/roberto286/fawos:latest"},'
printf '{"booted":false,"staged":%s}]}\\n' "$staged"
"""

FAKE_RPM_OSTREE_STAGED = """#!/usr/bin/bash
echo '{"deployments":[{"booted":true,"container-image-reference":"ostree-image-signed:docker://ghcr.io/roberto286/fawos:latest"},{"staged":true}]}'
"""

FAKE_BOOTC_STAGING = """#!/usr/bin/bash
echo "$*" >> "$BOOTC_LOG"
[[ -z ${STAGED_FLAG-} ]] || touch "$STAGED_FLAG"
"""

FAKE_SYSTEMCTL = """#!/usr/bin/bash
echo "$*" >> "$SYSTEMCTL_LOG"
"""


def install_fakes(tmp, fakes):
    for name, body in fakes.items():
        (tmp / name).write_text(body)
        (tmp / name).chmod(0o755)


@unittest.skipIf(os.geteuid() == 0, "script refuses to run as root")
class UpdateExecutionTests(unittest.TestCase):
    def run_update(self, args, fakes, **extra_env):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            install_fakes(tmp, fakes)
            env = {
                "PATH": f"{tmp}:/usr/bin",
                "FLATPAK_LOG": str(tmp / "flatpak.log"),
                "BOOTC_LOG": str(tmp / "bootc.log"),
                "MISE_LOG": str(tmp / "mise.log"),
                "SYSTEMCTL_LOG": str(tmp / "systemctl.log"),
                **extra_env,
            }
            result = subprocess.run(
                [str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30
            )
            logs = {
                name: (tmp / f"{name}.log").read_text()
                for name in ("flatpak", "bootc", "mise", "systemctl")
                if (tmp / f"{name}.log").exists()
            }
            return result, logs

    def run_update_pty(self, fakes, answer):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            install_fakes(tmp, fakes)
            env = {
                "PATH": f"{tmp}:/usr/bin",
                "BOOTC_LOG": str(tmp / "bootc.log"),
                "SYSTEMCTL_LOG": str(tmp / "systemctl.log"),
                "STAGED_FLAG": str(tmp / "staged"),
            }
            master, slave = pty.openpty()
            proc = subprocess.Popen(
                [str(SCRIPT), "image"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
            )
            os.close(slave)
            slave = None
            chunks = []
            sent = False
            deadline = time.monotonic() + 10
            try:
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.2)
                    if ready:
                        try:
                            data = os.read(master, 4096)
                        except OSError:
                            break
                        if not data:
                            break
                        chunks.append(data)
                        if not sent and b"Reboot" in b"".join(chunks):
                            os.write(master, answer)
                            sent = True
                    elif proc.poll() is not None:
                        break
                else:
                    proc.kill()
                proc.wait(timeout=5)
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            output = b"".join(chunks).decode(errors="replace")
            log = tmp / "systemctl.log"
            return proc.returncode, output, log.read_text() if log.exists() else ""

    def test_flatpak_apply_updates_and_cleans_unused(self):
        result, logs = self.run_update(("flatpak",), {"flatpak": FAKE_FLATPAK, "sudo": FAKE_SUDO})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = logs["flatpak"].splitlines()
        for expected in (
            "update --system --noninteractive",
            "uninstall --system --unused --noninteractive",
            "update --user --noninteractive",
            "uninstall --user --unused --noninteractive",
        ):
            self.assertIn(expected, calls)

    def test_image_apply_switches_to_latest_when_pinned_to_date_tag(self):
        fake_bootc = '#!/usr/bin/bash\necho "$*" >> "$BOOTC_LOG"\n'
        for tag, expected in (("20261209", "switch ghcr.io/roberto286/fawos:latest"), ("latest", "upgrade")):
            rpm_ostree = (
                '#!/usr/bin/bash\necho \'{"deployments":[{"booted":true,'
                f'"container-image-reference":"ostree-image-signed:docker://ghcr.io/roberto286/fawos:{tag}"'
                '}]}\'\n'
            )
            result, logs = self.run_update(
                ("image",),
                {"rpm-ostree": rpm_ostree, "bootc": fake_bootc, "sudo": FAKE_SUDO},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(expected, logs["bootc"].splitlines(), tag)

    def test_staged_image_prompts_and_reboots_on_enter(self):
        rc, output, log = self.run_update_pty(
            {
                "rpm-ostree": FAKE_RPM_OSTREE_STAGING,
                "bootc": FAKE_BOOTC_STAGING,
                "sudo": FAKE_SUDO,
                "systemctl": FAKE_SYSTEMCTL,
            },
            b"\n",
        )
        self.assertEqual(rc, 0, output)
        self.assertIn("[Y/n]", output)
        self.assertEqual(log.splitlines(), ["reboot"])

    def test_staged_image_prompt_no_skips_reboot(self):
        rc, output, log = self.run_update_pty(
            {
                "rpm-ostree": FAKE_RPM_OSTREE_STAGING,
                "bootc": FAKE_BOOTC_STAGING,
                "sudo": FAKE_SUDO,
                "systemctl": FAKE_SYSTEMCTL,
            },
            b"n\n",
        )
        self.assertEqual(rc, 0, output)
        self.assertIn("[Y/n]", output)
        self.assertEqual(log, "")

    def test_staged_image_noninteractive_prints_hint_without_reboot(self):
        result, logs = self.run_update(
            ("image",),
            {
                "rpm-ostree": FAKE_RPM_OSTREE_STAGED,
                "bootc": FAKE_BOOTC_STAGING,
                "sudo": FAKE_SUDO,
                "systemctl": FAKE_SYSTEMCTL,
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Reboot to activate", result.stdout)
        self.assertNotIn("systemctl", logs)

    def test_image_without_staged_update_does_not_mention_reboot(self):
        rpm_ostree = (
            "#!/usr/bin/bash\n"
            "echo '{\"deployments\":[{\"booted\":true,"
            "\"container-image-reference\":\"ostree-image-signed:docker://ghcr.io/roberto286/fawos:latest\"}]}'\n"
        )
        result, logs = self.run_update(
            ("image",),
            {
                "rpm-ostree": rpm_ostree,
                "bootc": FAKE_BOOTC_STAGING,
                "sudo": FAKE_SUDO,
                "systemctl": FAKE_SYSTEMCTL,
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Reboot", result.stdout)
        self.assertNotIn("systemctl", logs)

    def test_flatpak_only_does_not_mention_reboot(self):
        result, logs = self.run_update(
            ("flatpak",), {"flatpak": FAKE_FLATPAK, "sudo": FAKE_SUDO, "systemctl": FAKE_SYSTEMCTL}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Reboot", result.stdout)
        self.assertNotIn("systemctl", logs)

    def test_step_failure_does_not_abort_or_rollback_other_steps(self):
        fake_mise = '#!/usr/bin/bash\necho "$*" >> "$MISE_LOG"\n'
        result, logs = self.run_update(
            ("flatpak", "mise"),
            {"flatpak": FAKE_FLATPAK, "mise": fake_mise, "sudo": FAKE_SUDO},
            FAIL_ON="--system",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("upgrade --global --yes", logs["mise"].splitlines())
        # No rollback: no pinned-commit downgrades, no image cleanup.
        self.assertNotIn("--commit", logs["flatpak"])
        self.assertNotIn("bootc", logs)

    def test_check_reports_pending_with_exit_100(self):
        result, _ = self.run_update(
            ("--check", "flatpak"),
            {"flatpak": FAKE_FLATPAK},
            UPDATES_OUT="app/org.test.App/x86_64/stable\n",
        )
        self.assertEqual(result.returncode, 100, result.stderr)
        self.assertIn("org.test.App", result.stdout)
        result, _ = self.run_update(("--check", "flatpak"), {"flatpak": FAKE_FLATPAK})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Everything is up to date.", result.stdout)

    def test_tty_status_shows_spinner_and_step_count(self):
        try:
            import pty
        except ImportError:
            self.skipTest("pty unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            install_fakes(
                tmp,
                {
                    "sudo": FAKE_SUDO,
                    "flatpak": "#!/usr/bin/bash\nsleep 0.4\necho fake-flatpak-output\n",
                },
            )
            master, slave = pty.openpty()
            try:
                proc = subprocess.Popen(
                    [str(SCRIPT), "flatpak"],
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    env={"PATH": f"{tmp}:/usr/bin"},
                )
                os.close(slave)
                slave = None
                chunks = []
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.2)
                    if ready:
                        try:
                            data = os.read(master, 4096)
                        except OSError:
                            break
                        if not data:
                            break
                        chunks.append(data)
                    elif proc.poll() is not None:
                        break
                else:
                    proc.kill()
                proc.wait(timeout=5)
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
        output = b"".join(chunks).decode(errors="replace")
        self.assertEqual(proc.returncode, 0, output)
        self.assertRegex(output, r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏] \d+/1 steps done")
        self.assertIn("fake-flatpak-output", output)


FAKE_CHEZMOI = """#!/usr/bin/bash
if [[ ${1-} == status ]]; then printf '%s' "${DRIFT-}"; fi
exit 0
"""


@unittest.skipIf(os.geteuid() == 0, "script refuses to run as root")
class DotfilesDriftTests(unittest.TestCase):
    def run_dotfiles_step(self, drift, systemctl_rc=0):
        fakes = {
            "systemctl": f"#!/usr/bin/bash\nexit {systemctl_rc}\n",
            "chezmoi": FAKE_CHEZMOI,
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            install_fakes(tmp, fakes)
            env = {"PATH": f"{tmp}:/usr/bin", "DRIFT": drift}
            return subprocess.run(
                [str(SCRIPT), "dotfiles"], env=env, capture_output=True, text=True, timeout=20
            )

    def test_drift_prints_note_and_succeeds(self):
        result = self.run_dotfiles_step(" M .config/dms/settings.json\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(".config/dms/settings.json", result.stdout)

    def test_service_failure_exits_nonzero(self):
        result = self.run_dotfiles_step("", systemctl_rc=1)
        self.assertEqual(result.returncode, 1)


if __name__ == "__main__":
    unittest.main()
