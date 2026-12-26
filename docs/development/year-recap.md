# Tokdash · Your year in code

**Personalized prototype · 22 December 2026 · WebUI**

[Open the local prototype](http://127.0.0.1:55424/static/recap.html) with the development server running. It loads your own data on open. For multiple machines select servers in the dashboard and open **2026 Recap**. The player runs inside a dialog and reads those servers. The direct link reads the serving instance. Synthetic history appears only in the public demo and under `--dev-fixture`. The dashboard passes its active language. The player has its own override for English, Simplified Chinese, Japanese, Korean, Spanish or Portuguese.

## Entry points

Open the banner at the top of the dashboard, **Overview → Your year in tokens → 2026 Recap** or **Report → 2026 Recap**. All show the same player and read the selected machines. The banner shows from 1 December 2026 to 31 January 2027. Dismissing it is remembered in the browser. Portrait phones stack the narrative over the graphic. Landscape desktops put them side by side. Export dimensions can be selected independently of the screen.

Append `?recap=2026` to the dashboard address to open the player on arrival. Adding `&source=local` loads just the serving machine without changing the saved selection. Cosyncing can expose that link in the owner’s Usage overview by setting `COSYNCING_TOKDASH_WEB_URL` on its broker to the browser-reachable Tokdash dashboard address, including any base path. Use HTTPS for a phone. Browser authentication remains with Tokdash. The public demo opens a fixed synthetic year and disables imports, private reads and local AI.

The player loads known agent marks from the bundled catalogue. Unknown tools keep their labels. Public exports show logos only when tool disclosure is enabled and never show project names. The offline player embeds all available marks for later imports.

## Product question

What would I miss if I looked only at my most-used coding agent? Show how much of the year happened elsewhere, when the mix changed, and how frequently tools appeared together. Aim for one discovery worth sharing in under a minute. A usage log can show activity. It cannot establish hours saved, code shipped, task ownership or productivity.

## Reference and decisions

I reviewed [OpenAI's Dec 14 Codex TUI change](https://github.com/openai/codex/pull/68050) and [the scene builder](https://github.com/openai/codex/blob/4c4bec5c32/codex-rs/tui/src/recap/film.rs). Its seasonal invitation yields to typing, with replay via `/usage`. It filters local history by account and excludes side chats. Its timed underwater scenes cover prompts, conversations, days, streaks, models by prompts, tokens, tool calls and optional highlights such as images or completed goals. Audio is optional. [History collection](https://github.com/openai/codex/blob/4c4bec5c32/codex-rs/tui/src/recap/history.rs) and the PR review illustrate how copying a conversation into a fork can inflate counts.

Keep the short chapters, replay and conditional highlights. Give Tokdash its own night-sky landscape. Use a user-initiated player, silent by default. Keep the Report action available all year. Consider a dismissible December–January shortcut on Overview. Never interrupt a running session. Remember dismissal per year locally. No account login, cloud generation or automatic sharing.

## Storyboard

| Chapter | Question | Calculation and visual |
| --- | --- | --- |
| Opening | How much history can I see? | Show first and last observed date, distinct harnesses, sample or local source, and the strongest supported discovery. |
| Lineup | What did one tool miss? | Rank by recorded tokens. Reveal total usage with a counter and a planetary system. Show the share outside Codex when available, otherwise outside the leading tool. Draw up to six leaders, with all tools in the denominator. |
| Overlap | How often did I use more than one tool? | Colour a calendar by count of distinct positive-token sources. Show overlap days and the pair sharing the most dates. Never imply a handoff, same task or simultaneous use. |
| Seasons | Did my mix change? | Animate the top five tools in monthly token order with a manual slider. Show the largest month by volume and its leading tool. Mark changes of leader between adjacent months. A tie or missing month breaks the sequence. Without a change, call out the longest unbroken lead. |
| Models | How did the leading model change? | Show monthly leaders by tokens with a first-to-last comparison when different. Omit unknown leaders. |
| Records | What was unusual? | Compare peak token volume to the median active day when there are at least three days and a 10% difference. Mark first activity, the first day reaching the largest power of ten in cumulative tokens, the first day with the widest tool mix, and the 100th active day when present. |
| Projects | How many projects passed a milestone? | Identify the first observed project, the most active by distinct dates and the longest by calendar span. Show the top project by tokens in each month, with a dash for ties or no activity. Older snapshots show the top five totals. Count projects at or above the highest power of ten from 1K to 1B reached by any project. Show attribution coverage and the greatest number of distinct dates for any single project. Skip if no project has positive tokens. |
| Rhythm | When did activity peak? | Server-local hour histogram by tokens, longest run of observed dates and weekend share. At least half the tokens on weekends yields a weekend pattern. Otherwise label the busiest hour by time of day. |
| Cost | What was the estimated API value? | Show monthly stored costs, estimated USD total and the share of prompt tokens read from cache. Unpriced entries can make the estimate incomplete. |
| Badges | What did I unlock? | Six medals show each rule, the actual value and its threshold. |
| Style | What pattern stood out? | Reveal the illustrated persona, explain the pattern and offer an identity card. |
| Keepsake | What can I take away? | Bring the tools back together, open the personal letter, preview a post or replay. Mark synthetic exports. |

Start paused. Support autoplay, pause, direct chapter selection, left/right, Space, touch and replay. Pause on tab hide. Reduced motion disables ambient movement and timed advance. Keep details readable without colour, sound or a pointer. Support narrow screens and long labels. Use localized date, number and currency formatting.

## Personalization

Rank eligible observations before playback and move the two strongest chapters directly after the opening. The final chapter recalls up to three observations. Scores are deterministic editorial weights. They make no comparisons with other users.

* A peak at least twice the median across at least three dates scores log₂(peak ÷ median).
* A monthly leadership change scores 1.6 times the square root of the change count. The most frequent tool pair scores four times its share of active dates.
* Streaks from three days score log₂(days) ÷ 1.4. Project activity from seven days scores log₂(distinct dates) ÷ 2.
* One tool representing at least 80% of volume across seven or more active days scores three times its share. If no rule qualifies, show the first active day.

Badges are recalculated from the loaded data. Ignition requires an active day, Trio requires three tools on a single date, Polyglot requires seven distinct tools in any seven calendar days, On a roll requires 14 consecutive days, Century requires 100 active dates, and Anchor requires 30 distinct days on one attributed project. Missing attribution can hide earned project milestones. Public identity cards show up to three earned badges. Anchor is eligible only with the project disclosure enabled.

The project view shows the recorded project names, and the synthetic year uses fictional ones. Names appear in the player and in saved private data. They stay out of public media, letters and the model prompt. Files saved before names were included fall back to numbers ranked by tokens. Private nicknames replace a name on screen, live only in browser memory, reset on data changes and stay out of JSON too. A span measures the distance between observations and includes possible gaps.

### Private letter

On the last chapter, open **A letter to you** for an immediate local draft and a TXT download. The optional AI section displays the exact instructions, a qualitative description of the style and the output language. Only pressing **Generate with local AI** sends a request. The browser posts to `http://127.0.0.1:11434/v1/chat/completions` with no credentials, redirects or referrer. There is no model download, API key, automatic retry or hosted fallback. Use a trusted Ollama installation with a locally installed model, or a compatible server that allows the player origin. The model field defaults to `qwen2.5:0.5b`. A server can apply its own routing and logging rules.

The player keeps measured facts in the letter and appends the model's reflective passage. The prompt excludes dates, counts, file names, project labels, tool names, transcripts and costs. Closing cancels an outstanding request. Errors, truncated answers, bracketed placeholders or extra numerical claims leave the local draft available. Review generated prose for unsupported interpretations. Generated text is rendered as plain text and saved only on explicit TXT download.

## Style rules

The first matching rule wins. These labels describe recorded usage and do not assess developer skills.

| Style | Rule |
| --- | --- |
| First light | Fewer than seven observed days. Defer classification. |
| The Conductor | At least half the observed days include multiple tools. |
| The Explorer | Three or more changes in the leading tool between adjacent months. |
| The Night Owl | At least 35% of tokens recorded between 22:00 inclusive and 02:00 exclusive in server time. |
| The Specialist | One tool accounts for at least 80% of tokens. |
| The Regular | Longest streak reaches 14 days. |
| The All-rounder | Remaining histories spread usage across tools. |

The full player advances every 5.9 seconds from the first featured chapter through Style and stops on the card. With all chapters present, playback lasts about 59 seconds. The aurora changes colour, the mountain view pans, the timeline appears in order and each style has a palette and animated portrait. Reduced motion keeps the scenes static. Both the player and downloaded card use the dashboard’s packaged `icons/logo.png`.

## Data contract

Fetch `/api/insights` for Jan 1 through today in 2026, bounded at Dec 31, with `facets=replay_groups,projects`. Request the same 2025 calendar window using only `replay_groups`. Show the change when a positive prior total exists and the current total is at most ten times larger. Beyond that the prior year is mostly missing logs, not growth. These comparisons reflect retained history. Never extrapolate missing months.

* The optional `replay` facet contains compact rows ordered as day, hour, tool, model, tokens, cost, cache reads, prompt tokens and entry count. The `replay_entries` facet uses one row per entry and adds a 128-bit digest of the source and usage identity plus a response-local project number. Zero means no attribution. The digest excludes prices and supports comparisons across separately exported snapshots. Treat these identifiers as linkable private data. The prompt denominator includes input, cache creation and cache reads. Output and reasoning do not enter this metric. The separate `tool_days` facet remains available to lightweight consumers.
* The player requests `replay_groups`: the entry rows summed by hour, tool, model and project. A year of 900,000 entries was 105 MB as entries and 2 MB as groups. The group digest is the sum of its entry digests modulo 2^128, so identical groups on two machines match. A server that answers `400` (2.8.3) is read through `replay_entries` and folded in the browser with the same digest. Groups match only when they hold the same entries. An hour mirrored in part counts on both machines.
* Each machine loads on its own. One that is unreachable or outdated is left out and named in a notice. The load fails only when no machine answers. A `503` during a cold first scan is retried for about six minutes.
* Project attribution uses the existing persistent session map and per-entry project references. Count each positive-token date once per project. Projects with no match remain outside this analysis. `replay_projects` maps each project number to its name. For an older server the player matches the ranked project names to numbers by token total and leaves equal totals unnamed. Transcript text and paths are excluded from the request result. The public checkbox for projects allows the project count and Anchor badge.
* A positive tool total marks activity. Count each unordered pair once per date. Missing or tied monthly leaders break a streak. Never interpret overlap as simultaneous work. Do not equate messages, entries, prompts and sessions.
* Machines with different time zones are combined, each on its own clock, with a notice. Their mirrored entries fall into different groups and count twice. Match digests across machines, retaining the highest multiplicity within one machine and the first price observed for each copy. Link project references across snapshots through matching entries or the same project name, as the dashboard tables do. Without either a project may appear separately on each machine. Unstable source identifiers can miss mirrors and identical fallback identities can merge independent activity. Matching time-zone labels do not establish matching historical offsets. Older nine-column snapshots match whole hourly groups, omit multi-machine project attribution and cannot be combined with entry-level snapshots.
* For disconnected machines export **Save private data** on each. Select those JSON files together via **Open data files** in the standalone offline HTML. The exported player contains code, sample data and branding only. Private JSON contains time buckets, project names, model and tool identifiers and estimated costs. Keep it separate from public media.

## Sharing experiments

The creative direction is a testable hypothesis. No distribution or reach is guaranteed. [RedNote's sharing documentation](https://agora.xiaohongshu.com/doc/android) supports posts with multiple images or one video. [SocialBeta's account of RedNote's annual poem](https://socialbeta.com/article/110934) describes a personal take on year-end activity. [X's image guide](https://help.x.com/en/using-x/posting-gifs-and-pictures) describes single-photo framing. [Spotify's 2026 Wrapped methodology](https://newsroom.spotify.com/2026-12-02/wrapped-explained-listening-receipts/) provides a precedent for showing how a personal highlight was derived.

| Destination | Package | What to test |
| --- | --- | --- |
| RedNote | Five 1080 × 1440 images in a ZIP | Lead with the busiest day versus a typical active day. Follow with the calendar, tool breakdown, hourly activity and the identity card. Try the alternate style cover with the same supporting cards. Compare saves and specific comments per impression. |
| X | One 1600 × 900 PNG | Enable tool names to feature the percentage outside Codex. Ask which tool led other developers’ years. Compare replies with actual tool mixes and reposts per impression. |
| Short video | Five animated scenes in about 15 seconds at 720 × 1280 | Compare music on and off using completion and replay rates. Keep the tab visible. The browser chooses MP4 when supported and otherwise WebM. |
| Other | 1200 × 1200 or 1920 × 1080 PNG | Choose a card, theme and language. The ZIP and video always use the complete five-part sequence. |

Each card pairs a headline with a chart and a short row of supporting metrics. The peak-day cover marks the daily median and busiest date. The Codex comparison shows the leading tools and their monthly trends. The calendar uses two half-year grids with separate counts for one, two and three or more tools. The fourth card breaks the day into four six-hour windows. The final card shows a portrait, a measured reason for the style, earned badges and a comparison question. Portrait and square editions include a monthly chart.

Use the top share icon from any chapter. Choose a card to preview and save. Discovery and Style are alternative covers. Discovery appears only when the data and disclosure settings support a comparison. The five-card ZIP and video use the last selected cover even when previewing another card. No publish API is called. Tool names, model names, project counts and estimated cost are independent opt-ins for personal data. Switching to personal data clears all four controls. Only the built-in synthetic demo starts with tool names enabled. Sample outputs carry a sample label. A music toggle controls original synthesized chords. Aurora, sunset and violet are available in the player and export preview.

## Verification and release

Exercise all six locales with a short phone viewport and desktop, reduced motion, keyboard navigation, offline data, tied leaders, duplicate rows and multiple project dates. Inspect real exports and verify that the default preview and its accessible description exclude identifiers. Check visual contrast, particularly in CJK. Before release, test real cross-device mirroring, richer time-zone handling, other mobile browsers and native upload compatibility. Year choice and a terminal player remain separate follow-ups.
