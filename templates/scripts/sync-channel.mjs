// Syncs the eyebrow tag ("#eyebrow" in index.html) to CHANNEL from the
// nearest .env file found by walking up the directory tree. Works in both:
//   - Old layout: videos/{slug}/ → repo-root/.env
//   - New layout: webapp/data/videos/{slug}/ → webapp/.env
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

// Walk upward to find .env (max 6 levels)
function findEnvFile(startDir) {
  let dir = startDir;
  for (let i = 0; i < 6; i++) {
    const candidate = path.join(dir, ".env");
    if (fs.existsSync(candidate)) return candidate;
    const parent = path.dirname(dir);
    if (parent === dir) break; // reached filesystem root
    dir = parent;
  }
  throw new Error("Could not find .env file (searched up from " + startDir + ")");
}

function loadEnv() {
  const envPath = findEnvFile(ROOT);
  const raw = fs.readFileSync(envPath, "utf8");
  const env = {};
  for (const line of raw.split("\n")) {
    const m = line.trim().match(/^([A-Z_]+)=(.*)$/);
    if (m) env[m[1]] = m[2].trim();
  }
  return env;
}

const { CHANNEL } = loadEnv();
if (!CHANNEL) {
  throw new Error("Missing CHANNEL in .env");
}

const indexPath = path.join(ROOT, "index.html");
const html = fs.readFileSync(indexPath, "utf8");
const updated = html.replace(
  /(<div[^>]*\bid="eyebrow"[^>]*>)[^<]*(<\/div>)/,
  `$1${CHANNEL}$2`,
);

if (updated === html && !html.includes(`>${CHANNEL}<`)) {
  throw new Error('No element with id="eyebrow" found in index.html');
}

if (updated !== html) {
  fs.writeFileSync(indexPath, updated);
  console.log(`Synced #eyebrow to CHANNEL="${CHANNEL}"`);
} else {
  console.log(`#eyebrow already matches CHANNEL="${CHANNEL}"`);
}
