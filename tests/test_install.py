import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import urllib.request
import urllib.response
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).absolute().parent.parent
ENV_TEMPLATE = ROOT / ".env.standalone.example"


def run_install(*args, cwd=ROOT, env=None):
    return subprocess.run(
        ["bash", str(ROOT / "install.sh"), *map(str, args)],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )


def settings(path):
    return {
        key: value
        for key, value in (
            line.split("=", 1)
            for line in path.read_text().splitlines()
            if line and not line.startswith("#")
        )
    }


def test_unattended_configure_generates_only_local_credentials(tmp_path):
    env = tmp_path / ".env.standalone"
    result = run_install("--standalone", "--configure-only", "--env-file", env)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    config = settings(env)
    assert re.fullmatch("[a-f0-9]{64}", config["NARRATOR_REDIS_PASSWORD"])
    assert re.fullmatch("[a-f0-9]{64}", config["NARRATOR_TTS_API_KEY"])
    assert config["NARRATOR_REDIS_PASSWORD"] != config["NARRATOR_TTS_API_KEY"]
    assert config["NARRATOR_TTS_API_KEY"] not in result.stdout + result.stderr
    assert not any(
        key.startswith(("GHOST", "N8N", "LLM", "AWS", "GCS")) for key in config
    )
    assert list(tmp_path.iterdir()) == [env]


def test_existing_explicit_configuration_and_files_stay_intact(tmp_path):
    legacy = tmp_path / ".env"
    legacy.write_text("COMPOSE_PROFILES=gpu\nGHOST_SITE1_URL=https://legacy.invalid\n")
    sample = tmp_path / "reference.wav"
    sample.write_bytes(b"fixture audio")
    path = tmp_path / ".env.standalone"
    path.write_text(
        "NARRATOR_REDIS_PASSWORD=" + "a" * 32 + "\n"
        "NARRATOR_TTS_API_KEY=" + "b" * 32 + "\n"
        "NARRATOR_PORT=18020\n# selected configuration\n"
    )
    original = {file: file.read_bytes() for file in (legacy, sample, path)}
    for _ in range(2):
        result = run_install(
            "--configure-only", "--env-file", ".env.standalone", cwd=tmp_path
        )
        assert result.returncode == 0, result.stderr
    assert {file: file.read_bytes() for file in original} == original


@pytest.mark.parametrize(
    "value", ["", "short", "a" * 32 + "=unexpected", "a" * 32 + "/"]
)
def test_invalid_credentials_are_refused_without_rewrite(tmp_path, value):
    path = tmp_path / ".env.standalone"
    config = (
        "NARRATOR_TTS_API_KEY=" + value + "\nNARRATOR_REDIS_PASSWORD=" + "a" * 32 + "\n"
    )
    path.write_text(config)
    result = run_install("--configure-only", "--env-file", path)
    assert result.returncode == 3 and path.read_text() == config


def test_invalid_mode_combinations_and_legacy_env_are_refused(tmp_path):
    assert run_install("--stop", "--restart").returncode == 2
    assert run_install("--wait-timeout", "--stop").returncode == 2
    assert run_install("--legacy", "--configure-only").returncode == 2
    result = run_install("--configure-only", "--env-file", tmp_path / ".env")
    assert result.returncode == 3 and list(tmp_path.iterdir()) == []


@pytest.fixture
def docker_stub(tmp_path):
    executable = tmp_path / "docker"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$TEST_DOCKER_CALLS"\n'
        'case "$*" in\n'
        '  "version "*) echo "${TEST_DOCKER_VERSION:-29.0.2}" ;;\n'
        '  "info "*) echo "${TEST_DOCKER_PLATFORM:-linux/x86_64}" ;;\n'
        '  *" up "*) exit "${TEST_DOCKER_UP_CODE:-0}" ;;\n'
        "esac\n"
    )
    executable.chmod(0o700)
    calls = tmp_path / "docker.calls"
    return calls, {
        **os.environ,
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "TEST_DOCKER_CALLS": str(calls),
    }


def test_start_and_restart_use_ready_wait_without_prompts_or_legacy(
    docker_stub, tmp_path
):
    calls, environment = docker_stub
    env_file = tmp_path / ".env.standalone"
    args = ("--env-file", env_file, "--wait-timeout", "45")
    assert run_install(*args, env=environment).returncode == 0
    original = env_file.read_bytes()
    assert run_install(*args, "--status", env=environment).returncode == 0
    assert run_install(*args, "--stop", env=environment).returncode == 0
    assert run_install(*args, "--restart", env=environment).returncode == 0
    commands = calls.read_text().splitlines()
    assert all("docker-compose.yml" not in command for command in commands)
    assert any(
        command.endswith("docker-compose.standalone.yml config --quiet")
        for command in commands
    )
    assert any(
        command.endswith("docker-compose.standalone.yml ps") for command in commands
    )
    assert (
        sum(
            command.endswith("--build --wait --wait-timeout 45") for command in commands
        )
        == 2
    )
    assert commands[-2].endswith("docker-compose.standalone.yml stop")
    assert env_file.read_bytes() == original


def test_deployment_failure_exit_codes(docker_stub, tmp_path):
    calls, environment = docker_stub
    args = ("--env-file", tmp_path / ".env.standalone", "--wait-timeout", "1")
    old_version = {**environment, "TEST_DOCKER_VERSION": "27.0.1"}
    assert run_install(*args, env=old_version).returncode == 3
    assert " up " not in calls.read_text()
    assert (
        run_install(
            *args, env={**environment, "TEST_DOCKER_PLATFORM": "linux/aarch64"}
        ).returncode
        == 3
    )
    result = run_install(*args, env={**environment, "TEST_DOCKER_UP_CODE": "1"})
    assert result.returncode == 4 and "logs" in result.stderr


@pytest.fixture
def compose():
    if os.getenv("NARRATOR_TEST_COMPOSE"):
        return shlex.split(os.environ["NARRATOR_TEST_COMPOSE"])
    if shutil.which("docker"):
        checked = subprocess.run(
            ["docker", "compose", "version"], capture_output=True, timeout=5
        )
        if checked.returncode == 0:
            return ["docker", "compose"]
    pytest.skip("Docker Compose parser unavailable")


def compose_config(compose, env_file, *compose_args):
    result = subprocess.run(
        [
            *compose,
            "--env-file",
            str(env_file),
            *compose_args,
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env={**os.environ, "COMPOSE_PROFILES": ""},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_standalone_compose_ports_storage_and_readiness(compose, tmp_path):
    env_file = tmp_path / ".env.standalone"
    assert run_install("--configure-only", "--env-file", env_file).returncode == 0
    config = compose_config(compose, env_file, "-f", "docker-compose.standalone.yml")
    assert config["name"] == "vinci-narrator"
    services = config["services"]
    assert set(services) == {"hardware-probe", "redis", "tts-service"}
    assert "ports" not in services["redis"]
    assert config["networks"]["private_state"]["internal"] is True
    tts = services["tts-service"]
    assert [(item["host_ip"], item["target"]) for item in tts["ports"]] == [
        ("127.0.0.1", 8020)
    ]
    assert tts["environment"]["STORAGE_BACKEND"] == "local"
    assert tts["environment"]["N8N_CALLBACK_URL"] == ""
    assert (
        tts["environment"]["TTS_API_KEY"] == settings(env_file)["NARRATOR_TTS_API_KEY"]
    )
    assert {volume["source"] for volume in tts["volumes"]} == {
        "private_voices",
        "tts_output",
        "model_cache",
        "tier_data",
    }
    assert tts["depends_on"]["redis"]["condition"] == "service_healthy"
    assert (
        tts["depends_on"]["hardware-probe"]["condition"]
        == "service_completed_successfully"
    )
    assert tts["deploy"]["resources"]["reservations"]["devices"][0]["device_ids"] == [
        "0"
    ]
    assert ENV_TEMPLATE.is_file()


def test_standalone_tts_uses_probe_tier(compose, tmp_path, monkeypatch):
    monkeypatch.setenv("NARRATOR_TIER", "low_vram")
    env_file = tmp_path / ".env.standalone"
    assert run_install("--configure-only", "--env-file", env_file).returncode == 0
    services = compose_config(compose, env_file, "-f", "docker-compose.standalone.yml")[
        "services"
    ]

    nvidia_smi = tmp_path / "nvidia-smi"
    nvidia_smi.write_text("#!/bin/sh\nprintf '24576\\n'\n")
    nvidia_smi.chmod(0o700)
    uvicorn = tmp_path / "uvicorn"
    uvicorn.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$HARDWARE_TIER" "$SELECTED_TTS_MODEL"\n'
    )
    uvicorn.chmod(0o700)
    environment = {"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    probe = services["hardware-probe"]
    entrypoint = probe["entrypoint"]
    probe_script = ROOT / "scripts/init/hardware-probe.sh"
    probe_command = entrypoint[-1].replace(
        "/scripts/hardware-probe.sh", shlex.quote(str(probe_script))
    )
    result = subprocess.run(
        [*entrypoint[:-1], probe_command],
        env={
            **environment,
            **probe["environment"],
            "SHARED_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr

    command = services["tts-service"]["command"]
    startup = command[-1].replace(
        "/shared/tier.env", shlex.quote(str(tmp_path / "tier.env"))
    )
    result = subprocess.run(
        [*command[:-1], startup],
        env=environment,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["low_vram", "Qwen/Qwen3-TTS-12Hz-0.6B-Base"]


@pytest.mark.parametrize("profile, llm", [("cpu", "ollama"), ("gpu", "vllm")])
def test_legacy_compose_preserves_profiles_volumes_and_callback(
    compose, tmp_path, profile, llm
):
    env_file = tmp_path / "legacy.env"
    env_file.write_text(
        "SERVER_EXTERNAL_IP=legacy.invalid\nN8N_USER=owner@example.invalid\n"
        "N8N_PASSWORD=fixture\nN8N_ENCRYPTION_KEY=fixture\n"
        "REDIS_PASSWORD=fixture\nTTS_API_KEY=fixture\n"
    )
    args = ["-f", "docker-compose.yml"]
    if profile == "gpu":
        args += ["-f", "docker-compose.gpu.yml"]
    config = compose_config(compose, env_file, *args, "--profile", profile)
    services = config["services"]
    assert set(services) == {"hardware-probe", "redis", "tts-service", "n8n", llm}
    assert (
        services["n8n"]["environment"]["TTS_SERVICE_URL"] == "http://tts-service:8020"
    )
    assert (
        services["tts-service"]["environment"]["N8N_CALLBACK_URL"]
        == "http://n8n:5678/webhook/tts-callback"
    )
    assert {"n8n_data", "redis_data", "tts_output"}.issubset(config["volumes"])


def test_standalone_loopback_health_bypasses_inherited_proxy(
    compose, tmp_path, monkeypatch
):
    env_file = tmp_path / ".env.standalone"
    assert run_install("--configure-only", "--env-file", env_file).returncode == 0
    config = compose_config(compose, env_file, "-f", "docker-compose.standalone.yml")
    check = config["services"]["tts-service"]["healthcheck"]["test"][-1]

    monkeypatch.setenv("http_proxy", "http://proxy.invalid:8123")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setitem(
        sys.modules,
        "redis",
        SimpleNamespace(
            Redis=SimpleNamespace(
                from_url=lambda *args, **kwargs: SimpleNamespace(ping=lambda: True)
            )
        ),
    )

    def open_response(handler, request):
        assert request.host == "127.0.0.1:8020"
        body = io.BytesIO(b'{"model_loaded":true,"job_store":"redis"}')
        response = urllib.response.addinfourl(body, {}, request.full_url, 200)
        response.msg = "OK"
        return response

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", open_response)
    with pytest.raises(SystemExit) as result:
        exec(compile(check, "standalone-healthcheck", "exec"), {})
    assert result.value.code == 0
