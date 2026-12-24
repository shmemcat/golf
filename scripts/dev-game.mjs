import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const children = [
  spawn("uv", ["run", "--directory", "api", "python", "-m", "golf_server"], {
    cwd: root,
    stdio: "inherit",
    shell: false,
    env: {
      ...process.env,
      GOLF_STANDALONE_DEV: "1",
      HOST: process.env.HOST || "127.0.0.1",
      PORT: process.env.GOLF_API_PORT || "5103",
      UV_CACHE_DIR:
        process.env.UV_CACHE_DIR || path.join(root, "api/.local/uv-cache"),
    },
  }),
  spawn(
    process.execPath,
    [path.join(root, "web/node_modules/vite/bin/vite.js")],
    {
      cwd: path.join(root, "web"),
      stdio: "inherit",
      shell: false,
    },
  ),
];

let stopping = false;
function stop(code = 0) {
  if (stopping) return;
  stopping = true;
  for (const child of children) child.kill();
  process.exitCode = code;
}

for (const child of children) {
  child.on("error", (error) => {
    console.error(error.message);
    stop(1);
  });
  child.on("exit", (code) => {
    if (!stopping) stop(code || 0);
  });
}

process.on("SIGINT", () => stop());
process.on("SIGTERM", () => stop());
