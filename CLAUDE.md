# Project conventions for Claude Code

Standing instructions from the repository owner. Read `docs/vault` before working on a task.

## Web access (Agent Reach)

* When you need the web during development (finding a new source, checking why a page changed,
  researching), use Agent Reach on the owner's PC (`/agent-reach` skill, `agent-reach doctor` first).
  Backends: `curl https://r.jina.ai/<URL>` for any page, Exa through `mcporter` for search,
  feedparser for RSS, yt-dlp for YouTube, `gh` for GitHub, OpenCLI for Reddit and X.
* New source code in this app starts from those same backends (an official API or feed first,
  then Jina Reader or feedparser) before writing an ad hoc scraper.
* Do not replace a scraper that already works and has tests. Agent Reach is not installed in the
  NAS container, so runtime code must keep working without it.
* Order for a page: Jina Reader first where robots.txt and the site's terms allow it; the NAS Playwright
  fallback (`ws://playwright:3000/`) for a 403, a robots.txt disallow or a JS wall. Stop on a captcha or a
  429, also inside that browser. Never a proxy, a VPN, a captcha solver or a spoofed user agent.
  Credentials stay in `~/.agent-reach/`, never in this repo.
* Setup and fixes: Obsidian Vault note `Tools/Agent Reach Setup`.
