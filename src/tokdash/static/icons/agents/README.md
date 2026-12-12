# Agent brand assets

These small local assets are used only to identify coding-tool rows in Tokdash. They are served from the package so the dashboard makes no runtime requests to brand websites.

- Existing Tokdash source marks: OpenCode, Codex, Claude, Gemini, Antigravity, OpenClaw, Kimi, Grok, Pi, GitHub Copilot, MiMo, DeepSeek, Reasonix, WorkBuddy, and Qoder. ZCode's mark is the official app icon (`docs/assets/agents/`). The WorkBuddy and Qoder marks are resized copies of the official icons installed with their Windows apps. `dsh.svg` is filled with the DeepSeek brand blue (`#4D6BFE`), which reads on both themes: it therefore carries no `darkInvert` (inverting it would turn the blue muddy yellow) and needs no `prefers-color-scheme` block, which would in any case track the system theme rather than Tokdash's own `html.dark` toggle once the file is fetched as a blob into an `<img>`. The packaged copy and the source mark are byte-identical; keep them that way.
- Amp mark: [Amp](https://ampcode.com/amp-mark-color.svg).
- Cursor cube: [Cursor brand assets](https://cursor.com/brand). Cursor is registered for future compatibility but is not currently a Tokdash data source.
- Zed mark: the official Zed logo from the [Zed repository](https://github.com/zed-industries/zed), black fill (`zed.svg`). The packaged copy and the source mark are byte-identical; keep them that way.
- Qwen Code mark: the Qwen hexagon logo from the qwen-code desktop-shell bootstrap asset, Qwen purple `#6D44E8` (`qwen_code.svg`). The packaged copy and the source mark are byte-identical; keep them that way.
- Crush mark: the official Crush icon (`crush-icon-solo.png`) from the [Crush repository](https://github.com/charmbracelet/crush), 512x512 transparent (`crush.png`). The packaged copy is a 32x32 downscale of the same icon.
- MiniMax mark: the official MiniMax brand mark (white wave-M on the pink→orange gradient), taken from minimax.io's 512px Open Graph share image (`og:image`, served at 300x300; `docs/assets/agents/minimax.png` is the file verbatim). The packaged copy is a 64x64 downscale. Its gradient carries its own contrast on both themes, so the entry has no `darkInvert`; the brand pink at the gradient's start (`#E11580`) is the chart/label accent color.
- Hermes mark: the official Hermes Agent icon, sourced from https://hermes-agent.nousresearch.com (served at 48×48), not drawn by Tokdash.

- Command Code mark: the official Command Code app icon -- the 512px Android Chrome icon commandcode.ai serves for its favicon set (`/favicon/2024/android-chrome-512x512.png`; `docs/assets/agents/commandcode.png` is that file verbatim). The packaged copy is a 64x64 downscale. It is a white glyph on a black rounded tile, so it carries its own contrast on both themes and the entry has no `darkInvert`; near-black `#111111` is the accent, as it is for the other black marks. Command Code is quota-only, so this mark reaches the dashboard through the Quota tab's provider table rather than a tool row.
- Freebuff mark: the official Freebuff "F", redrawn from the two polygons freebuff.com publishes in its site header. Tokdash ships the header form -- a bare monochrome glyph, no badge -- because that is the inline-icon context their own nav uses, and a 20px slot leaves nothing to spare on a tile. The site's `apple-touch-icon.png` is the same glyph reversed, white on near-black. It is filled `#111111` and carries `darkInvert`, like `zed.svg`; the `#22c55e` accent is the green freebuff.com repeats through its landing styles, not the badge green this mark used to carry. The packaged copy and `docs/assets/agents/freebuff.svg` are byte-identical; keep them that way.
- Muse Code letter mark: no asset in this directory. `TOOL_BRAND_META` renders `muse` as its `M` tile, because Muse Code has no product mark of its own -- its docs site wears the Meta symbol -- so the only brand value worth carrying is that symbol's blue, `#0064E0`. `docs/assets/agents/muse.svg`, the README pill's glyph, is filled the same blue. Keep the two in step.
- Z.ai quota card: no asset of its own. The card wears `zcode.png`, because the Z.ai poll reads its API key from the ZCode CLI's own config (`$ZCODE_HOME/v2/config.json`) -- same vendor, same glyph, so the Quota tab's provider table maps `zai` onto the ZCode entry rather than shipping a duplicate of it.

All marks remain the property of their respective owners.

`codex-transparent.png` and `grok-transparent.png` are locally normalized,
transparent-background derivatives of the source PNGs. The originals,
`codex.png` and `grok.png`, are kept in `docs/assets/agents/` (where the README
pills are built from) for provenance and future reprocessing; the dashboard
never loads them, so the package does not ship them.
