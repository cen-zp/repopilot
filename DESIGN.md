# RepoPilot Design System

Adapted from the `linear.app` template in `awesome-design-md` for a dense, technical developer workflow product. RepoPilot uses the template's near-black surface ladder, compact typography, hairline borders, restrained lavender accent, and monospaced execution data. Brand-specific names, fonts, and marketing rules are intentionally removed.

## Product character

- A serious developer operations console, not a chat interface.
- Dense enough to show workflow evidence without becoming visually noisy.
- State and evidence are more important than decoration.
- Desktop-first, responsive down to a single-column tablet/mobile layout.

## Tokens

```css
:root {
  --canvas: #07080a;
  --surface-1: #101216;
  --surface-2: #151820;
  --surface-3: #1b1f28;
  --hairline: #272b35;
  --hairline-strong: #3a4050;
  --ink: #f4f6fa;
  --ink-muted: #c1c7d4;
  --ink-subtle: #858c9b;
  --accent: #7c83ff;
  --accent-hover: #979dff;
  --success: #3ccf91;
  --warning: #f3b34c;
  --danger: #f06a7b;
  --info: #60a5fa;
  --radius-sm: 6px;
  --radius-md: 9px;
  --radius-lg: 13px;
}
```

## Typography

- UI: `Inter`, `SF Pro Text`, `-apple-system`, `BlinkMacSystemFont`, `Segoe UI`, sans-serif.
- Code and IDs: `JetBrains Mono`, `SFMono-Regular`, `Menlo`, monospace.
- Page title: 26px/1.2, 600 weight, -0.4px tracking.
- Panel title: 14px/1.3, 600 weight.
- Body: 14px/1.5, 400 weight.
- Caption/metadata: 12px/1.4, 400–500 weight.

## Layout

- Persistent 220px left rail with product identity, run navigation, and environment status.
- Main content max width 1500px with 24px gutters.
- Run detail starts with summary and actions, then workflow stage rail, metrics, and evidence tabs.
- Cards use `surface-1`, 1px hairlines, 9–13px radii, and no decorative shadows.
- At widths below 900px the rail becomes a top bar and all grids collapse to one column.

## Components

- Primary button: lavender fill, white text, 8px vertical and 14px horizontal padding.
- Secondary button: transparent/surface background with hairline border.
- Destructive button: subtle red border/text; filled only for irreversible confirmation.
- Status badge: compact dot + label; never rely on color alone.
- Agent card: role, state, attempts, elapsed time, and latest message.
- Workflow rail: ordered connected stages with active, complete, failed, waiting, and pending states.
- Evidence panels: monospace diff/log surface with line wrapping disabled and horizontal scrolling.
- Timeline: chronological event list with timestamp, agent/stage, event type, and concise message.
- Empty/loading/error states must be explicit and actionable.

## Interaction rules

- Poll active runs every 1.5 seconds; show the last refreshed time.
- Approval and rejection are high-salience actions only at the approval gate.
- Retry is offered only for failed or rejected runs and communicates the selected resume node.
- Demo-mode results always show a visible `SIMULATED MODEL` label; real shell/test evidence remains labeled separately.
- Focus rings use a 2px accent outline. All icon-only controls require accessible labels.

## Assumptions

- The MVP ships dark mode only.
- It targets local desktop demonstration rather than multi-tenant hosting.
- No trademarked visual assets or proprietary fonts are bundled.
