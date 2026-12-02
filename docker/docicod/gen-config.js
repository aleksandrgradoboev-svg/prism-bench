// Конфиг opencode для DoC&coD в контейнере (НАШЕ, этап 6д). Исполняется самим opencode.exe из сборки
// (BUN_BE_BUN=1 — скомпилированный bun работает как bun), node не нужен.
//
// Повторяет то, что расширение VS Code делает при старте, ФУНКЦИЯМИ САМОЙ СБОРКИ, а не нашей копией их текстов:
//   глобальный слой  ~/.config/opencode/opencode.jsonc — права агентов (AGENT_PERMISSION_RULES), плагины расширения,
//                    system-rules.md, пути скиллов, запрет правки инструкций MCP; + модель и навигатор стенда
//   слой рабочей области — buildDefaultOpencodeConfig(): режимы code/architect/ask/plan/explore, default_agent,
//                    манифест (renderManifest). Подаётся через OPENCODE_CONFIG: opencode применяет его после
//                    глобального, как проектный файл, — поэтому ход может идти в любом новом каталоге.
//   агенты           ext/agents/*.md → ~/.config/opencode/agent/ (ensureBundledAgents)
//   принципы         ext/vendor/principles → ~/.config/docicod/principles
//
// Отличия от установки в VS Code (единственные):
//   - локальные MCP knowledge / docicod-docwork / stt сняты: расширение запускает их своим bin\node.exe, которого
//     в сборке нет (на стенде в VS Code они не поднимались тоже); для задач 1С не нужны (документы, речь);
//   - навигатор 1С — gyrfalcon стенда (remote), модель — шлюз стенда (как в настройках пользователя).
//
// Аргументы: <каталог расширения> <HOME>. Окружение: LITELLM_BASE_URL, PRISM_NAVIGATOR_URL,
// PRISM_DOCICOD_MODEL, PRISM_DOCICOD_EFFORT. Печатает путь слоя рабочей области.
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const [extDir, home] = process.argv.slice(2);
if (!extDir || !home) throw new Error("gen-config: нужны <каталог расширения> <HOME>");
const need = (k) => {
  const v = process.env[k];
  if (!v) throw new Error(`gen-config: не задана ${k}`);
  return v;
};
const lib = (p) => require(path.join(extDir, "dist", p));
const defaults = lib("lib/opencode-defaults.js");
const { INSTRUCTIONS_PATTERN } = lib("lib/instructions-permission.js");
const { renderManifest } = lib("manifest-renderer.js");

const ocDir = path.join(home, ".config", "opencode");
const dcDir = path.join(home, ".config", "docicod");
fs.mkdirSync(path.join(ocDir, "agent"), { recursive: true });
fs.mkdirSync(dcDir, { recursive: true });

// агенты расширения
const agentsSrc = path.join(extDir, "agents");
const subagents = [];
for (const f of fs.readdirSync(agentsSrc).filter((f) => f.endsWith(".md")).sort()) {
  fs.copyFileSync(path.join(agentsSrc, f), path.join(ocDir, "agent", f));
  subagents.push({ name: f.slice(0, -3), description: "" });
}
// принципы
fs.cpSync(path.join(extDir, "vendor", "principles"), path.join(dcDir, "principles"), {
  recursive: true,
});
// манифест — тем же рендером, что у расширения
const manifest = path.join(dcDir, "manifest.md");
fs.writeFileSync(manifest, renderManifest({ subagents, roles: [], commands: [] }), "utf8");

const model = process.env.PRISM_DOCICOD_MODEL || "glm-5.3-flash";
const systemRules = path.join(extDir, "vendor", "system-rules.md");
const pluginDir = path.join(extDir, "plugin");
const global = {
  $schema: "https://opencode.ai/config.json",
  model: `litellm/${model}`,
  small_model: `litellm/${model}`,
  provider: {
    litellm: {
      npm: "@ai-sdk/openai-compatible",
      name: "LiteLLM",
      options: { baseURL: need("LITELLM_BASE_URL"), apiKey: "{env:LITELLM_API_KEY}" },
      // ход берёт модель манифеста — opencode примет только объявленную: все модели стенда списком
      models: Object.fromEntries(
        [...new Set([model, ...(process.env.PRISM_DOCICOD_MODELS || "").split(",")])]
          .map((m) => m.trim())
          .filter(Boolean)
          .map((m) => [
            m,
            {
              name: m,
              reasoning: true,
              options: { reasoningEffort: process.env.PRISM_DOCICOD_EFFORT || "medium" },
              limit: { context: 128000, output: 32000 },
            },
          ]),
      ),
    },
  },
  mcp: { gyrfalcon: { type: "remote", url: need("PRISM_NAVIGATOR_URL"), enabled: true } },
  plugin: fs
    .readdirSync(pluginDir)
    .filter((f) => f.endsWith(".js"))
    .sort()
    .map((f) => pathToFileURL(path.join(pluginDir, f)).href),
  agent: defaults.AGENT_PERMISSION_RULES,
  instructions: [systemRules],
  skills: { paths: ["skills", ".docicod/skills", path.join(extDir, "skills")] },
  compaction: defaults.DEFAULT_COMPACTION,
  permission: {
    external_directory: { [INSTRUCTIONS_PATTERN]: "allow" },
    edit: { [INSTRUCTIONS_PATTERN]: "deny" },
  },
  disabled_providers: ["opencode"],
};
fs.writeFileSync(path.join(ocDir, "opencode.jsonc"), JSON.stringify(global, null, 2), "utf8");

// слой рабочей области: system-rules уже в глобальном слое — здесь только манифест (как у расширения)
const ws = defaults.buildDefaultOpencodeConfig(systemRules, manifest);
ws.instructions = [manifest];
delete ws.mcp;
const wsPath = path.join(home, "workspace.opencode.json");
fs.writeFileSync(wsPath, JSON.stringify(ws, null, 2), "utf8");
console.log(wsPath);
