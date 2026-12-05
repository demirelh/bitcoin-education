"""deploy/setup-web.sh must finish without a terminal: no prompt, no sudo password.

run.sh starts it on its own when the initial setup is incomplete, also from the
roadmap autopilot. The script runs in a sandbox: a copy pointed at a temporary
project, with sudo, apt, caddy and the venv tools replaced by stubs that log.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "setup-web.sh"
UNITS = [
    "btcedu-web.service",
    "btcedu-detect.service",
    "btcedu-detect.timer",
    "btcedu-run.service",
    "btcedu-run.timer",
    "btcedu-media-sync.service",
    "btcedu-media-sync.timer",
]


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def sandbox(tmp_path):
    proj = tmp_path / "proj"
    (proj / "deploy").mkdir(parents=True)
    (proj / ".venv" / "bin").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    text = re.sub(r"^PROJ=.*$", f'PROJ="{proj}"', SCRIPT.read_text(), flags=re.MULTILINE)
    (proj / "deploy" / "setup-web.sh").write_text(text)
    for unit in UNITS:
        (proj / "deploy" / unit).write_text("")
    (proj / ".env").write_text("PIPELINE_VERSION=2\n")
    for tool in ("caddy", "fc-list", "fc-cache", "ffmpeg", "systemctl", "sqlite3"):
        _stub(bin_dir / tool, f'echo "{tool} $*" >> {log}\n')
    _stub(proj / ".venv" / "bin" / "python", "exit 0\n")
    _stub(proj / ".venv" / "bin" / "gunicorn", 'echo "gunicorn"\n')
    _stub(proj / ".venv" / "bin" / "pip", f'echo "pip $*" >> {log}\n')
    return proj, bin_dir, log


def _run(sandbox, sudo_body: str) -> tuple[subprocess.CompletedProcess, str]:
    proj, bin_dir, log = sandbox
    _stub(bin_dir / "sudo", f'echo "sudo $*" >> {log}\n{sudo_body}')
    result = subprocess.run(
        ["bash", str(proj / "deploy" / "setup-web.sh")],
        cwd=proj,
        stdin=subprocess.DEVNULL,
        # The broadcast-window guard has its own test; the clock must not decide this one.
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "ALLOW_BROADCAST_WINDOW": "1",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result, log.read_text() if log.exists() else ""


def test_an_unattended_run_completes_without_asking(sandbox):
    result, calls = _run(sandbox, "exit 0\n")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Caddy Basic Auth übersprungen" in result.stdout
    sudo_calls = [line for line in calls.splitlines() if line.startswith("sudo ")]
    assert sudo_calls and all(line.startswith("sudo -n ") for line in sudo_calls)
    for line in sudo_calls:
        if "apt-get" in line:
            assert "DEBIAN_FRONTEND=noninteractive" in line
            assert "Dpkg::Lock::Timeout" in line
            assert "--force-confold" in line
            assert "timeout " not in line.split("apt-get")[0]


def test_an_unattended_run_waits_out_the_broadcast(sandbox):
    proj, bin_dir, log = sandbox
    _stub(bin_dir / "date", "echo 2015\n")
    env = {k: v for k, v in os.environ.items() if k != "ALLOW_BROADCAST_WINDOW"}
    _stub(bin_dir / "sudo", f'echo "sudo $*" >> {log}\nexit 0\n')
    result = subprocess.run(
        ["bash", str(proj / "deploy" / "setup-web.sh")],
        cwd=proj,
        stdin=subprocess.DEVNULL,
        env={**env, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert "19:30" in result.stdout + result.stderr
    assert not log.exists()


def test_without_passwordless_sudo_it_stops_before_changing_anything(sandbox):
    result, calls = _run(sandbox, '[[ "$1" == "-n" ]] && exit 1\nexit 0\n')

    assert result.returncode == 1
    assert "sudo ohne Passwort" in result.stdout + result.stderr
    assert calls.strip() == "sudo -n true"


def test_no_root_call_or_prompt_bypasses_the_guards():
    lines = SCRIPT.read_text().splitlines()
    raw_sudo = [line for line in lines if re.match(r"^\s*sudo\s", line)]
    prompts = [i for i, line in enumerate(lines) if re.search(r"\bread\s", line)]

    assert raw_sudo == []
    # One read lives in ask(), which returns first when unattended; the other is
    # the Caddy password, inside the branch that only interactive runs reach.
    assert len(prompts) == 2
    caddy = next(i for i in prompts if "Password" in lines[i])
    assert any('"$UNATTENDED" == "1"' in line for line in lines[caddy - 4 : caddy])
