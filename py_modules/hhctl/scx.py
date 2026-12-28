"""sched_ext CPU schedulers (scx_lavd, scx_bpfland, ...) through scx_loader.

scx_loader is the D-Bus service CachyOS and Bazzite ship to start and switch
the BPF schedulers; busctl talks to it, so no Python D-Bus library is needed.
The kernel reports the running scheduler in /sys/kernel/sched_ext. If a
scheduler exits (or crashes), the kernel falls back to its own scheduler.
"""

import json
import os
import re
import subprocess
import time

from . import proc, sysfs

SCX = "/sys/kernel/sched_ext"
BUS = ["busctl", "--system", "--json=short"]
DEST = ["org.scx.Loader", "/org/scx/Loader", "org.scx.Loader"]
# scx_loader's SchedMode values
MODES = {"auto": 0, "gaming": 1, "powersave": 2, "lowlatency": 3}
RETRY = 60  # seconds before starting a scheduler again that didn't stay up
# scx_loader's own config: the scheduler it starts at boot, before this plugin runs. Bazzite ships
# default_sched = "scx_lavd" there, so lavd always ran first and refused the plugin's choice while it
# was starting ("Scheduler wasn't finished yet"); on a DeskMini X600 (kernel 7.2.9, scx 1.1.3) lavd also
# stalled a boot task for 30+ s until the kernel ejected it, and one boot froze on the logo with it.
# (0.10.146, user 28 Dec 2026) Nothing is kept for the boot any more: the user picks a scheduler by hand each
# time. A boot default (Bazzite's or one HHC wrote before) is taken out of the file once; on the DeskMini
# scx_p2dq at boot left the iGPU without its driver (no DRM node), as lavd had on 5 Dec.
CONFIGS = ["/etc/scx_loader/config.toml", "/etc/scx_loader.toml"]
TOML_MODES = {"auto": "Auto", "gaming": "Gaming", "powersave": "PowerSave", "lowlatency": "LowLatency"}


def short(name: str) -> str:
    return name.removeprefix("scx_")


class Scx:
    def __init__(self):
        self.tried: dict[str, float] = {}  # name -> when we last started it
        self._supported: list[str] = []
        self._asked = -60.0
        self._booted: tuple[str, str] | None = None  # the boot default last written

    def _get(self, prop: str):
        try:
            r = proc.run(BUS + ["get-property", *DEST, prop], timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        try:
            return json.loads(r.stdout).get("data")
        except ValueError:
            return None

    def _call(self, method: str, *args: str) -> None:
        try:
            r = proc.run(BUS + ["call", *DEST, method, *args], timeout=15)
        except subprocess.SubprocessError as e:
            raise OSError(f"{method}: {e}") from e
        if r.returncode != 0:
            raise OSError((r.stderr or b"").decode(errors="replace").strip() or f"{method} failed")

    def supported(self) -> list[str]:
        # The panel polls state often; don't ask a missing service every time.
        if not self._supported and time.monotonic() - self._asked > 30:
            self._asked = time.monotonic()
            got = self._get("SupportedSchedulers")
            if isinstance(got, list):
                self._supported = [str(x) for x in got]
        return self._supported

    def available(self) -> tuple[bool, str | None]:
        if sysfs.read(f"{SCX}/state") is None:
            return False, "the kernel has no sched_ext"
        if not self.supported():
            return False, "scx_loader isn't installed or isn't running"
        return True, None

    def running(self) -> str | None:
        """The kernel's view: the running scheduler's name, None for the default."""
        if sysfs.read(f"{SCX}/state") != "enabled":
            return None
        ops = sysfs.read(f"{SCX}/root/ops") or "scx"
        return ops.split("_")[0]

    def mode(self) -> str | None:
        val = self._get("SchedulerMode")
        return next((k for k, v in MODES.items() if v == val), None)

    def boot_default(self, name: str, mode: str) -> bool:
        """Puts the choice in scx_loader's config as its boot default ("off": none), if the file exists
        (scx_loader starts nothing at boot without one). The first change keeps the file as it was beside
        it (.hhc-orig). True if the file changed."""
        path = next((c for c in CONFIGS if os.path.isfile(c)), None)
        if path is None:
            return False
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return False
        lines = [l for l in text.splitlines() if not re.match(r"\s*#?\s*default_(sched|mode)\s*=", l)]
        head = ([] if name == "off" else
                [f'default_sched = "{name}"', f'default_mode = "{TOML_MODES.get(mode, "Auto")}"'])
        new = "\n".join(head + lines) + "\n"
        if name == "off":  # nothing at boot: the kernel's own scheduler until the plugin starts one
            old = [l for l in text.splitlines() if re.match(r"\s*default_(sched|mode)\s*=", l)]
            if not old:
                return False
            new = "\n".join(lines) + "\n"
        elif all(h in text.splitlines() for h in head) and not any(
                re.match(r"\s*default_(sched|mode)\s*=", l) and l not in head for l in text.splitlines()):
            return False
        if not os.path.exists(path + ".hhc-orig"):
            try:
                with open(path + ".hhc-orig", "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                pass
        tmp = path + ".hhc-tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(new)
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
            os.replace(tmp, path)
        except OSError:
            return False
        return True

    def apply(self, name: str, mode: str) -> None:
        """name: a scx_loader scheduler, or "off" for the kernel's default."""
        if self._booted is None:  # (0.10.146) never a boot default: the choice lasts until the next boot
            self.boot_default("off", mode)
            self._booted = ("off", mode)
        if name == "off":
            if self.running():
                self._call("StopScheduler")
            return
        now = self.running()
        if now == short(name):
            if self.mode() == mode:
                return
        elif time.monotonic() - self.tried.get(name, -RETRY) < RETRY:
            return  # failed to start or exited: don't restart it every tick
        self.tried[name] = time.monotonic()
        method = "SwitchScheduler" if now else "StartScheduler"
        self._call(method, "su", name, str(MODES.get(mode, 0)))
