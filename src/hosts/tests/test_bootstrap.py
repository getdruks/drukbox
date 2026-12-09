import os
import pathlib
import shlex
import shutil
import subprocess

import pytest

from hosts.service import _SANDBOX_BOOTSTRAP_SCRIPT as SCRIPT


def test_bootstrap_script_fits_exe_setup_script_size_limit() -> None:
    # exe.dev's --setup-script is capped at 10 KiB. Encoded form (escape +
    # double-quote wrapping) is slightly larger; assert raw size first and
    # leave headroom for encoding overhead.
    assert len(SCRIPT.encode("utf-8")) < 9 * 1024


def test_bootstrap_script_has_bash_shebang() -> None:
    assert SCRIPT.splitlines()[0] == "#!/usr/bin/env bash"


def test_bootstrap_script_only_requires_tailscale_authkey() -> None:
    # Bootstrap's sole contract with the VM is TAILSCALE_AUTHKEY. Drukbox
    # detects the VM via the Tailscale API; the script does not call back.
    assert "TAILSCALE_AUTHKEY" in SCRIPT
    assert "REMOTE_HOST_ANNOUNCE_URL" not in SCRIPT
    assert "REMOTE_HOST_ANNOUNCE_TOKEN" not in SCRIPT


def test_bootstrap_script_does_not_call_drukbox() -> None:
    # No HTTP traffic from inside the box to the control plane. Its one
    # download is the Tailscale installer.
    urls = [word for word in SCRIPT.split() if "://" in word]
    assert urls == ["https://tailscale.com/install.sh"]
    assert "Authorization" not in SCRIPT


def test_bootstrap_script_invokes_tailscale() -> None:
    assert 'run_privileged tailscale "${tailscale_args[@]}"' in SCRIPT
    assert "--authkey=$TAILSCALE_AUTHKEY" in SCRIPT
    assert "--ssh" in SCRIPT


def test_bootstrap_script_uses_privileged_service_operations() -> None:
    assert "sudo -n" in SCRIPT
    assert "run_privileged install -d" in SCRIPT
    assert "run_privileged systemctl enable --now tailscaled.service" in SCRIPT


def run_bootstrap(tmp_path: pathlib.Path, *, has_tailscale: bool) -> list[str]:
    """Run the script against stub commands, which log each call instead of acting.
    The stub download writes an installer that logs how it ran."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    log = tmp_path / "calls.log"
    commands = ["sudo", "systemctl", "touch", "sleep"]
    if has_tailscale:
        commands.append("tailscale")
    for command in commands:
        stub = stubs / command
        stub.write_text(f'#!/bin/sh\necho "{command} $* proxy=${{HTTPS_PROXY:-}}" >> {log}\n')
        stub.chmod(0o755)
    installer = f'echo "installer $0 track=$TRACK proxy=${{HTTPS_PROXY:-}}" >> {log}'
    (stubs / "curl").write_text(
        f'#!/bin/sh\necho "curl $* proxy=${{HTTPS_PROXY:-}}" >> {log}\n'
        f'echo {shlex.quote(installer)} > "$4"\n'
    )
    (stubs / "curl").chmod(0o755)
    (stubs / "jq").write_text("#!/bin/sh\nexit 1\n")
    (stubs / "jq").chmod(0o755)
    subprocess.run(
        [shutil.which("bash") or "bash", "-c", SCRIPT],
        env={
            "PATH": f"{stubs}:/usr/bin:/bin",
            "TAILSCALE_AUTHKEY": "tskey-test",
            "TAILSCALE_HOSTNAME": "host-1",
            "HTTPS_PROXY": "http://100.64.0.1:8880",
        },
        check=True,
    )
    return log.read_text().splitlines()


skip_unless_stubbable = pytest.mark.skipif(
    os.geteuid() == 0
    or bool(shutil.which("tailscale", path="/usr/bin:/bin"))
    or pathlib.Path("/var/lib/sandbox/bootstrap.done").exists(),
    reason="the script would act on this machine instead of the stubs",
)


@skip_unless_stubbable
def test_bootstrap_installs_tailscale_off_the_proxy_before_joining(tmp_path) -> None:
    calls = run_bootstrap(tmp_path, has_tailscale=False)
    download = next(i for i, call in enumerate(calls) if call.startswith("curl"))
    install = next(i for i, call in enumerate(calls) if call.startswith("installer"))
    join = next(i for i, call in enumerate(calls) if "tailscale up" in call)
    assert download < install < join
    assert "https://tailscale.com/install.sh" in calls[download]
    assert calls[download].endswith("proxy=")
    assert calls[install].endswith("track=stable proxy=")
    assert not pathlib.Path(calls[install].split()[1]).exists()


@skip_unless_stubbable
def test_bootstrap_skips_the_install_when_tailscale_is_present(tmp_path) -> None:
    calls = run_bootstrap(tmp_path, has_tailscale=True)
    assert not [call for call in calls if call.startswith(("curl", "installer"))]
    assert any("tailscale up" in call for call in calls)
