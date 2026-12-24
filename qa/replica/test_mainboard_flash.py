"""The installer's mainboard step, on the printer's own busybox.

A VFA_MODE=flash package carries mainBoardGD.hex, and runFirmwareExe.sh writes
it with the ISPCommand FlashForge's control component left on the printer. The
replica has no mainboard, so ISPCommand is a stand-in here that records its
arguments and says what the real one says.

What is held: the board is written only once the payload is in place, only the
tool's own success line counts, three failures leave the owner a way out, and
a package that could not be written changes nothing at all.
"""
import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.replica

MODDIR = "/usr/data/anvil"
UPDATE = "/usr/data/update"
INSTALLER = UPDATE + "/runFirmwareExe.sh"
LOG = "/usr/data/anvil-install.log"
CONTROL = "/usr/prog/PROGRAM/control"
CALLS = "/tmp/isp-calls"
NOTE = "/mnt/anvil-MAINBOARD-FAILED.txt"
OK = "echo 'STM32isp finished successfully.'"


@pytest.fixture(scope="module")
def box(printer):
    printer.sh("mkdir -p /mnt %s/v; echo '#!/bin/sh' > %s/v/hello" % (UPDATE, UPDATE))
    return printer


def install(box, isp, payload=True, md5=True):
    """Run the installer over a tiny payload, with ISPCommand doing `isp`."""
    box.sh("rm -rf %s; mkdir -p %s/p/bin %s; rm -f %s /mnt/anvil-*; : > %s"
           % (UPDATE, UPDATE, MODDIR, CALLS, LOG))
    box.sh("echo old > %s/marker" % MODDIR)
    box.write(INSTALLER, (ROOT / "installer" / "runFirmwareExe.sh").read_text())
    box.sh("cd %s && echo hex > mainBoardGD.hex && md5sum mainBoardGD.hex > "
           "mainBoardGD.md5 && echo hi > p/bin/hello && tar -cf anvil.tar.xz "
           "-C p . " % UPDATE)
    if not payload:
        box.sh("rm -f %s/anvil.tar.xz" % UPDATE)
    if not md5:
        box.sh("echo damaged >> %s/mainBoardGD.hex" % UPDATE)
    box.sh("for d in %s/*; do rm -f $d/ISPCommand; done" % CONTROL)
    if isp is not None:
        box.sh("d=$(ls -d %s/[0-9]* | tail -n 1)\ncat > $d/ISPCommand <<'EOF'\n"
               "#!/bin/sh\n"
               "[ -f %s/bin/hello ] && in=yes || in=no\n"
               "echo \"$* payload=$in\" >> %s\n%s\nEOF\nchmod 755 $d/ISPCommand"
               % (CONTROL, MODDIR, CALLS, isp))
    done = box.sh("sh %s" % INSTALLER, timeout=300)
    calls = box.file(CALLS)
    return (done, box.file(LOG).text,
            calls.lines if calls.exists else [])


def test_the_board_is_written_once_after_the_payload(box):
    done, log, calls = install(box, OK)
    assert done.code == 0, done.text
    assert calls == ["%s/mainBoardGD.hex payload=yes" % UPDATE], log
    assert "mainboard: flashed" in log
    assert not box.file(NOTE).exists


def test_a_failed_try_is_repeated(box):
    done, log, calls = install(
        box, "[ $(wc -l < %s) -lt 2 ] && echo 'Can not connect to board.' "
             "|| %s" % (CALLS, OK))
    assert done.code == 0 and len(calls) == 2, log
    assert "mainboard: flashed" in log


@pytest.mark.parametrize("isp", ["echo 'STM32isp failed after 3 retries.'",
                                 "exit 0"], ids=["fails", "says-nothing"])
def test_three_failures_tell_the_owner(box, isp):
    done, log, calls = install(box, isp)
    # Exit 0 keeps app_startup.sh waiting for the power switch, message shown.
    assert done.code == 0 and len(calls) == 3, log
    assert "NOT flashed" in log and "mainboard: flashed" not in log
    assert "switch the printer off and on again" in box.file(NOTE).text


def test_without_the_payload_the_board_is_left_alone(box):
    _, log, calls = install(box, OK, payload=False)
    assert calls == [] and "board left alone" in log


@pytest.mark.parametrize("how", [dict(isp=None), dict(isp=OK, md5=False)],
                         ids=["no-tool", "damaged"])
def test_refused_before_anything_changes(box, how):
    done, _, calls = install(box, **how)
    assert done.code == 1 and calls == []
    assert box.file(MODDIR + "/marker").exists
    assert "NOT installed" in box.file("/mnt/anvil-NOT-INSTALLED.txt").text
