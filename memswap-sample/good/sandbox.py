import subprocess

SANDBOX_MEMORY = "16g"


def start(name, image):
    """docker run --memory 16g (docstring prose: ignored)"""
    subprocess.run([
        "docker", "run", "-d", "--name", name, "--network", "none",
        "--memory", SANDBOX_MEMORY, "--memory-swap", SANDBOX_MEMORY, image,
        "python", "-m", "worker",
    ], check=True)


def start_fstring(name, mem):
    subprocess.run(["docker", "run", f"--memory={mem}", f"--memory-swap={mem}", name], check=True)


def start_sdk(client, image):
    mem_limit = "4g"  # a plain variable, not a container setting
    return client.containers.run(image, mem_limit=mem_limit, memswap_limit=mem_limit, detach=True)
