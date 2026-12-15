"""Offline tests for the installable scheduler (no real launchd/cron/schtasks touched).

`spendguard schedule` is a pip package wiring the OS-native scheduler, so the three backends must each emit a
correct, idempotent, removable spec. We mock subprocess + the home dir and assert the spec handed to launchd /
crontab / schtasks — including the Windows /tr quoting (a python path with spaces must not break the task).

Script-style (ck + sys.exit), like the rest of the suite: test_runner.py runs it as `python tests/test_schedule.py`
in an isolated SPENDGUARD_HOME, so pytest fixtures are NOT available — we patch + restore by hand."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-schedule-")
import os, sys, types, plistlib, pathlib, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-sched-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

os.environ["SPENDGUARD_LAUNCHAGENTS_DIR"] = tempfile.mkdtemp(prefix="sg-schedule-launchagents-")

from _script_checks import record_script_check
from spendguard import schedule, config
from spendguard.platform import host_scheduler_boundary as host_scheduler
import spendguard

authority = host_scheduler.test_host_scheduler_authority()

fails = []

class _Recorder:
    """Stand-in for subprocess.run: records every call, returns rc=0. `crontab -l` yields `crontab_out`."""
    def __init__(self, crontab_out=""):
        self.calls, self.crontab_out = [], crontab_out

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        out = str(pathlib.Path(spendguard.__file__).resolve().parent) if "-c" in args else ""
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")


class _Patches:
    """Minimal save/restore (no monkeypatch fixture in script-style). Patches subprocess + platform + home."""
    def __init__(self, platform, exe="/usr/bin/python3", crontab_out="", home=None):
        self._undo = []
        self.redirect = pathlib.Path(tempfile.mkdtemp(prefix="sg-schedule-redirect-"))
        self._old_redirect = os.environ[host_scheduler.HOST_SCHEDULER_REDIRECT_ENV]
        os.environ[host_scheduler.HOST_SCHEDULER_REDIRECT_ENV] = str(self.redirect)
        (self.redirect / host_scheduler.HOST_SCHEDULER_CRONTAB_FILE).write_text(crontab_out)
        self.rec = _Recorder(crontab_out)
        self._set(host_scheduler.subprocess, "run", self.rec)
        if platform == "win32":
            self._set(host_scheduler, "run_host_scheduler_command",
                      lambda program, *args, **kwargs: self.rec([program, *args], **kwargs))
        self._set(schedule.sys, "platform", platform)
        self._set(schedule.sys, "executable", exe)
        self._set(config, "HOME", pathlib.Path(tempfile.mkdtemp(prefix="sg-home-")) / ".spendguard")

    def _set(self, obj, attr, val):
        self._undo.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, val)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        os.environ[host_scheduler.HOST_SCHEDULER_REDIRECT_ENV] = self._old_redirect
        for obj, attr, old in reversed(self._undo):
            setattr(obj, attr, old)


def _create(rec):
    return next(c for c in rec.calls if list(c[0][:2]) == ["schtasks", "/create"])

def _crontab_write(patches):
    return (patches.redirect / host_scheduler.HOST_SCHEDULER_CRONTAB_FILE).read_text()


# ── macOS: daily = wall-clock StartCalendarInterval (no drift); hourly = StartInterval ──
home = pathlib.Path(tempfile.mkdtemp(prefix="sg-mac-"))
with _Patches("darwin", home=home) as p:
    r = schedule.install_schedule(interval="daily", authority=authority)
    plist = plistlib.loads(pathlib.Path(r["installed"]).read_bytes())
    record_script_check(fails, "macOS daily → StartCalendarInterval 00:00 (clock-anchored, no drift)",
       plist.get("StartCalendarInterval") == {"Hour": 0, "Minute": 0} and "StartInterval" not in plist)
    record_script_check(fails, "macOS → ProgramArguments end with the saas sync --if-due command",
       plist["ProgramArguments"][-3:] == ["saas", "sync", "--if-due"] and r["scheduler"] == "launchd")
with _Patches("darwin", home=home) as p:
    plist = plistlib.loads(pathlib.Path(schedule.install_schedule(interval="hourly", authority=authority)["installed"]).read_bytes())
    record_script_check(fails, "macOS hourly → StartInterval 3600 (no StartCalendarInterval)",
       plist.get("StartInterval") == 3600 and "StartCalendarInterval" not in plist)
with _Patches("darwin", home=home) as p:
    schedule.install_schedule(interval="daily", authority=authority)
    r = schedule.install_schedule(remove=True, authority=authority)
    record_script_check(fails, "macOS remove → deletes the redirected plist without launchctl",
       "removed" in r and not pathlib.Path(r["removed"]).exists()
       and not any(c[0][0] == "launchctl" for c in p.rec.calls))

# ── Windows: the /tr command MUST quote the executable (path-with-spaces is the common case) ──
with _Patches("win32", exe=r"C:\Program Files\Python311\python.exe") as p:
    schedule.install_schedule(interval="hourly", authority=authority)
    cmd = _create(p.rec)[0]
    tr = cmd[cmd.index("/tr") + 1]
    record_script_check(fails, "Windows /tr quotes a python path WITH SPACES (else schtasks splits it and the task fails)",
       tr.startswith('"C:\\Program Files\\Python311\\python.exe"') and tr.endswith("saas sync --if-due"))
    record_script_check(fails, "Windows hourly → /sc HOURLY", cmd[cmd.index("/sc") + 1] == "HOURLY")
with _Patches("win32", exe=r"C:\py\python.exe") as p:
    schedule.install_schedule(interval="daily", authority=authority)
    cmd = _create(p.rec)[0]
    record_script_check(fails, "Windows daily → /sc DAILY", cmd[cmd.index("/sc") + 1] == "DAILY")

# ── Linux: marker-tagged crontab line, idempotent install, clean removal that spares other entries ──
with _Patches("linux", crontab_out="0 9 * * * /usr/bin/backup\n") as p:
    schedule.install_schedule(interval="hourly", authority=authority)
    w = _crontab_write(p)
    record_script_check(fails, "Linux install → appends our marked line + PRESERVES the user's existing crontab",
       "/usr/bin/backup" in w and schedule._MARKER in w and "0 * * * *" in w)
with _Patches("linux", crontab_out=f"0 0 * * * {' '.join(schedule._cmd())}  {schedule._MARKER}\n") as p:
    schedule.install_schedule(interval="daily", authority=authority)
    record_script_check(fails, "Linux install is idempotent → our marker appears exactly once (no duplicate)",
       _crontab_write(p).count(schedule._MARKER) == 1)
with _Patches("linux", crontab_out=f"0 9 * * * /usr/bin/backup\n0 0 * * * x  {schedule._MARKER}\n") as p:
    schedule.install_schedule(remove=True, authority=authority)
    w = _crontab_write(p)
    record_script_check(fails, "Linux remove → strips ONLY our line, keeps the user's other entries",
       "/usr/bin/backup" in w and schedule._MARKER not in w)

# ── Unsupported platform: no crash, returns the manual command, main() signals failure ──
with _Patches("freebsd13") as p:
    r = schedule.install_schedule(authority=authority)
    record_script_check(fails, "unsupported platform → error carries the manual command to run by hand",
       "error" in r and "saas" in r["error"] and "sync" in r["error"])
    record_script_check(fails, "main() returns 1 on unsupported platform", schedule.main(["--daily"]) == 1)

print(("\n[FAIL] " if fails else "\n[OK] ") + f"schedule: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
