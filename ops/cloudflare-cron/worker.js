// Deterministic external scheduler for PacificVanguard/dive-alert.
// Dispatches dive.yml via GitHub workflow_dispatch on exact Pacific times,
// replacing nightwatch.yml's 6-hour GitHub Actions runner sleep loop.
//
// Deploy once:
//   cd ops/cloudflare-cron
//   npx wrangler secret put GITHUB_TOKEN   # fine-grained PAT with Actions:write on dive-alert
//   npx wrangler deploy

const REPO = "PacificVanguard/dive-alert";
const WORKFLOW = "dive.yml";

function pacificClock(date) {
  const parts = {};
  new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Los_Angeles",
    weekday: "short",
    hour: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date).forEach((p) => { parts[p.type] = p.value; });
  return { weekday: parts.weekday, hour: Number(parts.hour) % 24 };
}

export default {
  async scheduled(event, env, ctx) {
    const { weekday, hour } = pacificClock(new Date(event.scheduledTime));
    const mode = weekday === "Wed" && hour >= 7 && hour <= 9 ? "weekly" : "run";

    const resp = await fetch(
      `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
      {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
          "Accept": "application/vnd.github+json",
          "User-Agent": "dive-alert-cron-worker",
          "X-GitHub-Api-Version": "2022-11-28",
        },
        body: JSON.stringify({ ref: "main", inputs: { mode } }),
      }
    );

    if (!resp.ok) {
      const body = await resp.text();
      throw new Error(`workflow_dispatch failed (${resp.status}): ${body.slice(0, 300)}`);
    }
  },
};
