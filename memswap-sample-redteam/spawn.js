const { spawn } = require("child_process");
spawn("docker", ["run", "--rm", "--memory", "768m", "img"]);
