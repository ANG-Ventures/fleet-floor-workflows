import subprocess


def start(name, image):
    subprocess.run([
        "docker", "run", "-d", "--name", name,
        "--network", "none", "--cpus", "4", "--memory", "16g", "--pids-limit", "2048",
        "--security-opt", "no-new-privileges", image,
    ], check=True)


def start_sdk(client, image):
    return client.containers.run(image, mem_limit="4g", detach=True)
