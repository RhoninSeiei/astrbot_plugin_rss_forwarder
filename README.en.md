# astrbot_plugin_rss_forwarder (English)

[中文](./README.md) | [日本語](./README.ja.md)

`astrbot_plugin_rss_forwarder` is an AstrBot plugin focused on RSS / RSSHub / Twitter delivery orchestration. It fetches updates from multiple feeds and proactively pushes them to configured chat targets using panel-driven routing rules.

## Subscription Management

Open **Subscriptions** in the plugin details to create a subscription from a public RSS/Atom URL or a webpage declaring an alternate feed. Select existing targets and either an interval in minutes or a five-field cron schedule. Advanced aggregation, translation and rendering options remain in the standard plugin configuration.

The `rss_manage_subscription` LLM tool supports listing, discovering, creating, pausing and resuming subscriptions. It requires an AstrBot administrator and a model/persona with tool calling enabled. An empty target selection means the current conversation; other conversations must use preconfigured target IDs. Schedules use AstrBot's timezone. New jobs seed their historical item cache before starting.

`subscription_proxy_url` applies to discovery and new feeds only; existing proxies remain unchanged. Discovery verifies TLS and permits only public HTTP(S) addresses on standard ports. Authenticated or internal feeds remain configurable through the standard settings. Web access uses AstrBot's plugin API authorization; chat operations separately require administrator status.

## QQ Official Proactive Delivery

Since v0.10.0, QQ Official WebSocket and Webhook targets require explicit receipt support from AstrBot. Stock AstrBot 4.29.4 and 4.30.0 lack this capability: QQ Official proactive sends are deferred, and polling and aggregation keep pending items and their feed cursors. Other adapters are unchanged. A single message can include text and one image; messages requiring multiple sends are deferred because one accepted part does not confirm the rest.

## Positioning

This project is not meant to be a drop-in clone of [`Soulter/astrbot_plugin_rss`](https://github.com/Soulter/astrbot_plugin_rss). Its current focus is broader:

- persistent deduplication that survives restarts
- panel-friendly visual configuration for feeds, targets, jobs, and delivery modes
- startup-safe scheduling and invalid-target suppression for real deployments
- future enrichment with translation, summarization, and agent-assisted page/image extraction

## Highlights

- Multiple feed sources with per-feed enable/disable.
- Twitter/Nitter sources via `feeds[].source_type=twitter`, with separate image/video delivery switches.
- Auth modes: `none`, `query` (`?key=...`), `header` (`Authorization: Bearer ...`).
- Job-based routing (`feeds[] -> targets[]`).
- Independent daily digest jobs via `daily_digests[]`.
- Scheduled polling via `interval_seconds` (implemented) and `cron` field (reserved, currently fallback).
- Startup-safe first poll delay: waits `45` seconds by default before the first poll after plugin startup.
- Deduplication + feed cursor persistence (ETag / Last-Modified / last_success_time).
- Admin commands: `/rss list`, `/rss status`, `/rss run [job_id]`, `/rss pause [job_id]`, `/rss resume [job_id]`, `/rss digest run [digest_id]`.
- Three-stage translation chain: `LLM -> Google Translate -> GitHub Models`.
- `text` / `image` rendering mode.
- Daily digests support both `text` and `image` rendering, and can use a GUI-editable prompt template.

## Key Differences From `astrbot_plugin_rss`

- delivery orchestration instead of basic subscription polling only
- restart-safe dedup persistence
- panel-driven feed/target/job configuration
- startup-delay and retry-guard logic for unstable platform readiness
- a clearer path for future LLM and agent enrichment features

## Twitter/Nitter References

The Twitter/Nitter integration references [`Ars1027/astrbot_plugin_twitter`](https://github.com/Ars1027/astrbot_plugin_twitter) and the deployment-oriented fork [`RhoninSeiei/astrbot_plugin_twitter`](https://github.com/RhoninSeiei/astrbot_plugin_twitter). Its Nitter timeline parsing, `since_id` cursor handling, and media cache design informed this plugin's implementation.

The original Twitter plugin remains a better fit for Twitter-only usage, in-chat follow management, link recognition, and merged-forward delivery. This plugin treats Twitter/Nitter as one feed source type, then reuses the existing feeds, jobs, targets, deduplication, translation, and daily digest pipeline.

## Panel Configuration

The plugin ships `_conf_schema.json`, so all major settings can be edited from AstrBot plugin UI:

- `feeds[]`
- `targets[]`
- `jobs[]`
- `daily_digests[]`
- `translation.llm_*`
- `translation.google_translate_*`
- `translation.github_models_*`
- `dedup_ttl_seconds`, `startup_delay_seconds`, `render_mode`, `summary_max_chars`, `render_card_template`

Translation order in the UI matches runtime order: `LLM -> Google -> GitHub Models`.

Key translation fields:

- `translation.llm_enabled`
- `translation.llm_provider_id`
- `translation.llm_timeout_seconds`
- `translation.llm_profile`
- `translation.max_input_chars`
- `translation.google_translate_enabled`
- `translation.google_translate_api_key`
- `translation.google_translate_target_lang`
- `translation.google_translate_timeout_seconds`
- `translation.google_translate_proxy_mode`
- `translation.google_translate_proxy_url`
- `translation.github_models_enabled`
- `translation.github_models_model`
- `translation.github_models_timeout_seconds`
- `translation.github_models_token_file`
- `translation.github_models_proxy_mode`
- `translation.github_models_proxy_url`

Example:

```json
{
  "translation": {
    "llm_enabled": true,
    "llm_provider_id": "",
    "llm_timeout_seconds": 15,
    "llm_profile": "rss_enrich",
    "max_input_chars": 2000,
    "google_translate_enabled": true,
    "google_translate_api_key": "YOUR_GOOGLE_TRANSLATE_API_KEY",
    "google_translate_target_lang": "zh-CN",
    "google_translate_timeout_seconds": 15,
    "google_translate_proxy_mode": "system",
    "google_translate_proxy_url": "",
    "github_models_enabled": true,
    "github_models_model": "openai/gpt-4o-mini",
    "github_models_timeout_seconds": 15,
    "github_models_token_file": "github.token"
  }
}
```

Notes:
- Dedup state is persisted to both AstrBot KV and `data/plugin_data/astrbot_plugin_rss_forwarder/state.json`
- Items older than a feed's `last_success_time` are marked seen without being pushed again
- `startup_delay_seconds` defaults to `45` so platform adapters have time to become ready
- All `translation.*` fields are available in AstrBot plugin UI
- `daily_digests[]` works independently from realtime jobs, so a feed can be archived and summarized even if it is never pushed as an immediate RSS message
- For Twitter feeds, set `source_type=twitter`, fill `username`, and optionally set `nitter_url`, `proxy_url`, `send_images`, `send_videos`, and `max_new_items`
- `nitter_url` can point to a self-hosted Nitter service
- `display_source`, `display_time`, and `display_link` control source/time/link visibility in both text pushes and image cards
- Twitter feeds can set `send_link=false` to hide the original tweet link while keeping the username source
- Twitter feeds default to `max_new_items=1`, so only the latest new tweet is fetched per poll; set it to `0` to fetch all new tweets
- Temporary Nitter detail-page failures or rate limits do not advance `since_id` past the failed tweet, so later polls can retry it
- Twitter feeds record the latest tweet cursor on the first enabled poll, then push only later tweets
- Twitter link recognition and merged-forward messages are not part of this integration stage

Daily digest fields:

- `id`
- `title`
- `feed_ids`
- `target_ids`
- `send_time`
- `window_hours`
- `max_items`
- `render_mode`
- `prompt_template`
- `enabled`

## Source-Level TLS Verification and Diagnostics

`verify_ssl` appears in every `feeds[]` source entry, in both the `RSS/Atom Source` and `Twitter/Nitter Source` templates. Keep it enabled for normal use so the source server's identity is verified and content cannot be silently impersonated in transit. The setting applies only to RSS documents, Nitter timelines, and Nitter tweet-detail requests; article bodies, images, videos, and other media downloads always use strict certificate verification.

AstrBot v4.24.1 supports Plugin Pages. On that release, the entry may appear under its directory name `source-diagnostics`; newer AstrBot releases with plugin i18n support show the localized title `Source diagnostics`. Open either entry from `Plugin Details`. AstrBot releases earlier than v4.24.1 still support polling and the `/rss probe` command. Diagnostic results use four modes:

- `direct_strict`: use the default network with strict certificate verification.
- `proxy_strict`: use the source's `proxy_url` with strict certificate verification.
- `direct_relaxed`: use the default network without certificate verification, only to determine whether a failure is certificate-related.
- `proxy_relaxed`: use the source proxy without certificate verification, only to determine whether the proxy path has a certificate problem.

A successful `relaxed` mode means the source becomes reachable after certificate verification is disabled and therefore carries a certificate security warning. Keep strict verification for normal use; change `verify_ssl` for a source only after confirming a certificate-chain problem and accepting the security implications. Recommendations shown by the page are not saved automatically and must be applied manually in the source settings.

For older AstrBot versions or mobile administration, run `/rss probe <feed_id>` in an administrator conversation to inspect a saved source. The command reports the same mode results and recommendation without changing source settings or polling state.

## Translation Credential Setup

### 1. AstrBot LLM provider

Configure an available model provider in AstrBot first, then select it in `translation.llm_provider_id` from the plugin UI. If left empty, the plugin tries the current-session provider or AstrBot default provider.

### 2. Google Cloud Translation API key

Create a Google Cloud project, enable `Cloud Translation API` Basic v2, then create an API key under `APIs & Services -> Credentials`. Paste that key into `translation.google_translate_api_key`.

### 3. GitHub Models token

Create a GitHub token with `models` access. The plugin reads it from `data/github.token` by default, or from `ASTRBOT_GITHUB_TOKEN`, `GITHUB_TOKEN`, or `GH_TOKEN`. `translation.github_models_token_file` can be changed from the plugin UI if another file path is preferred.

## Roadmap

See [ROADMAP.md](./ROADMAP.md).

## Daily Digest Notes

`daily_digests[]` is meant for scheduled rollups such as a daily industry brief. The default prompt works out of the box, while `prompt_template` in the UI can be adjusted when a different summary style is needed.
