---
name: Emerald Workbench
colors:
  surface: '#faf8ff'
  surface-dim: '#d2d9f4'
  surface-bright: '#faf8ff'
  surface-container-lowest: '#ffffff'
  surface-container-low: '#f2f3ff'
  surface-container: '#eaedff'
  surface-container-high: '#e2e7ff'
  surface-container-highest: '#dae2fd'
  on-surface: '#131b2e'
  on-surface-variant: '#3e4947'
  inverse-surface: '#283044'
  inverse-on-surface: '#eef0ff'
  outline: '#6e7977'
  outline-variant: '#bdc9c6'
  surface-tint: '#006a63'
  primary: '#005c55'
  on-primary: '#ffffff'
  primary-container: '#0f766e'
  on-primary-container: '#a3faef'
  inverse-primary: '#80d5cb'
  secondary: '#53615e'
  on-secondary: '#ffffff'
  secondary-container: '#d6e6e1'
  on-secondary-container: '#596764'
  tertiary: '#7f4025'
  on-tertiary: '#ffffff'
  tertiary-container: '#9c573a'
  on-tertiary-container: '#ffe5db'
  error: '#ba1a1a'
  on-error: '#ffffff'
  error-container: '#ffdad6'
  on-error-container: '#93000a'
  primary-fixed: '#9cf2e8'
  primary-fixed-dim: '#80d5cb'
  on-primary-fixed: '#00201d'
  on-primary-fixed-variant: '#00504a'
  secondary-fixed: '#d6e6e1'
  secondary-fixed-dim: '#bacac5'
  on-secondary-fixed: '#101e1b'
  on-secondary-fixed-variant: '#3b4a46'
  tertiary-fixed: '#ffdbce'
  tertiary-fixed-dim: '#ffb598'
  on-tertiary-fixed: '#370e00'
  on-tertiary-fixed-variant: '#72361b'
  background: '#faf8ff'
  on-background: '#131b2e'
  surface-variant: '#dae2fd'
typography:
  headline-lg:
    fontFamily: Inter
    fontSize: 28px
    fontWeight: '600'
    lineHeight: 36px
    letterSpacing: -0.02em
  headline-md:
    fontFamily: Inter
    fontSize: 22px
    fontWeight: '600'
    lineHeight: 28px
    letterSpacing: -0.015em
  headline-sm:
    fontFamily: Inter
    fontSize: 18px
    fontWeight: '600'
    lineHeight: 24px
    letterSpacing: -0.01em
  title-lg:
    fontFamily: Inter
    fontSize: 16px
    fontWeight: '600'
    lineHeight: 22px
  title-md:
    fontFamily: Inter
    fontSize: 14px
    fontWeight: '600'
    lineHeight: 20px
  body-lg:
    fontFamily: Inter
    fontSize: 15px
    fontWeight: '400'
    lineHeight: 22px
  body-md:
    fontFamily: Inter
    fontSize: 13px
    fontWeight: '400'
    lineHeight: 20px
  body-sm:
    fontFamily: Inter
    fontSize: 12px
    fontWeight: '400'
    lineHeight: 18px
  label-lg:
    fontFamily: Inter
    fontSize: 13px
    fontWeight: '500'
    lineHeight: 18px
  label-md:
    fontFamily: Inter
    fontSize: 12px
    fontWeight: '500'
    lineHeight: 16px
  label-sm:
    fontFamily: Inter
    fontSize: 11px
    fontWeight: '500'
    lineHeight: 14px
    letterSpacing: 0.01em
rounded:
  sm: 0.25rem
  DEFAULT: 0.5rem
  md: 0.75rem
  lg: 1rem
  xl: 1.5rem
  full: 9999px
spacing:
  gutter: 1rem
  margin: 1.5rem
  space-xs: 0.25rem
  space-sm: 0.5rem
  space-md: 0.75rem
  space-lg: 1rem
  space-xl: 1.5rem
---

## 桌面版界面规范（3.5V 起以本节为准）

- 整个窗口不滚动，只有列表和设置区内部滚动。最小窗口 1080×660。
- 结构固定：40px 自绘标题栏，72px 左侧图标导航，中间停靠面板，28px 状态栏。
- 面板之间用 1px 线（#DFE3E1）隔开，不用卡片、大圆角、阴影和渐变。圆角 4px。
- 颜色：窗口 #F3F4F5，面板 #FFFFFF，文字 #1B1F1D，次要文字 #5C6662，主色 #00785A，选中 #E3F3EC，提醒 #FFB020。
- 正文 12.5–13px，按钮和输入框高 28px，主按钮 36px，表格行高 34px 左右。
- 账号、发布任务一律用表格；每页只有一个主按钮，放在右下角操作栏。
- 标题栏的最小化、最大化、关闭只在软件窗口里显示（`body.framed`），页面和窗口之间用 `chrome.webview` 消息通信，见 `launcher/MainWindow.cs`。
- 设计稿：Stitch 项目「带货发财树桌面端设计」。

以下是 3.4V 及以前的网页版规范，只作参考。


## Brand & Style

This design system establishes a crisp, high-density desktop SaaS productivity workbench tailored for power users, creators, and knowledge workers. Drawing inspiration from Linear, Raycast, and modern desktop creator studios, it prioritizes speed, clarity, and effortless focus over decorative flourish.

The visual language blends **Minimalism** with **Corporate / Modern** precision. A cool, low-glare off-white canvas (`#F4F6F9`) frames pure white (`#FFFFFF`) elevated surfaces, creating a calm, distraction-free environment for extended work sessions. High-contrast slate typography ensures crisp legibility for both Latin and Simplified Chinese characters, while deep emerald (`#0F766E`) and soft mint (`#E6F6F1`) accents provide unmistakable, composed visual cues for primary actions and active states.

## Colors

The palette is engineered for high-density desktop clarity in light mode, pairing cool neutrals with a focused emerald accent system:

- **Canvas & Surfaces:** The primary application background uses a soft cool off-white (`#F4F6F9`). Content cards, panels, and popovers sit on pure white (`#FFFFFF`) surfaces, separated by a 1px subtle border (`#E3E8EF`).
- **Primary Accent (`#0F766E`):** Deep Emerald / Pine Green is reserved for high-priority primary CTA buttons, active toggle switches, and key focus indicators.
- **Secondary Accent (`#E6F6F1`):** Soft Mint serves as the container fill for secondary action buttons and active sidebar navigation pills, paired with `#0F766E` text for balanced contrast.
- **Typography & Neutrals:** Primary text uses deep Slate (`#0F172A`) for maximum legibility, while secondary, muted, and metadata text uses `#64748B`.

## Typography

Typography is tuned for high-density desktop interfaces and crisp Simplified Chinese rendering. `Inter` serves as the primary Latin typeface across headlines, body copy, and UI labels, paired with native system fallbacks (`PingFang SC`, `Noto Sans SC`, `Microsoft YaHei`) to ensure uniform stroke weight and clean alignment for CJK characters.

- **Compact Scale:** Sizes are intentionally restrained (13px–15px for body copy, 11px–13px for labels) to maximize information density without sacrificing scannability.
- **Tabular Numerals:** Enable `font-variant-numeric: tabular-nums` on metrics, timestamps, and keyboard shortcut badges to maintain strict vertical alignment in tables and lists.

## Layout & Spacing

The workbench uses a **Fluid Grid** optimized for desktop viewports (`1280px` and above), featuring a persistent left navigation sidebar (`220px–260px`) and a fluid main content canvas.

- **Grid & Rhythm:** A 12-column fluid grid with `1rem` (`16px`) gutters and `1.5rem` (`24px`) outer canvas margins governs the main workspace. Internal component spacing follows a tight 4px-based rhythm (`space-xs` at `4px` through `space-xl` at `24px`) to preserve high-density clarity.
- **Responsive Adaptation:** On tablet viewports (`768px–1279px`), the sidebar collapses into a compact icon rail or slide-over drawer, and multi-column card grids reflow to 2 columns. On mobile (`<768px`), outer margins tighten to `1rem`, and all panels stack into a single-column layout.

## Elevation & Depth

Depth is communicated through a disciplined combination of **Low-contrast outlines** and **Ambient shadows**, avoiding heavy drop shadows or stark black borders.

- **Surface Hierarchy:** The `#F4F6F9` canvas sits at the base layer. Primary content cards, inspector panels, and modal dialogs sit on `#FFFFFF` surfaces framed by a crisp `1px solid #E3E8EF` border.
- **Ultra-Soft Shadow:** Elevated cards and floating menus use a diffused, low-opacity ambient shadow (`0 1px 3px rgba(15, 23, 42, 0.04), 0 4px 12px rgba(15, 23, 42, 0.03)`) that subtly lifts the surface off the cool off-white canvas without visual clutter.

## Shapes

The shape language balances geometric precision with approachable softness. Primary surface cards and containers use a `12px` (`0.75rem`) border radius, while interactive controls—such as buttons, input fields, and sidebar pills—use `8px` (`0.5rem`). Compact elements like badges, checkboxes, and keyboard shortcut hints use `4px`–`6px` (`0.25rem`–`0.375rem`) to maintain crispness at small sizes.

## Components

- **Buttons:**
  - *Primary:* Solid `#0F766E` fill, `#FFFFFF` text, `8px` radius, `label-lg` typography. Hover state darkens slightly (`#0D655E`).
  - *Secondary:* Soft Mint (`#E6F6F1`) fill, `#0F766E` text, `8px` radius. Ideal for secondary actions and toolbar triggers.
  - *Ghost / Subtle:* Transparent background with `#64748B` text, transitioning to `#F4F6F9` fill and `#0F172A` text on hover.
- **Sidebar Navigation Pills:** Full-width items with `8px` radius and `space-sm` (`8px`) vertical padding. Active state uses `#E6F6F1` background with `#0F766E` icon and text; inactive items use `#64748B` text.
- **Cards:** Pure white (`#FFFFFF`) background, `1px solid #E3E8EF` border, `12px` border-radius, ultra-soft ambient shadow, and `space-lg` (`16px`) or `space-xl` (`24px`) internal padding.
- **Input Fields:** `#FFFFFF` background, `1px solid #E3E8EF` border, `8px` radius, `#0F172A` input text, and `#64748B` placeholder text. Focus state applies a `1px solid #0F766E` border with a subtle `#E6F6F1` outer ring.
- **Toggle Switches & Checkboxes:** Active toggle switches and checked boxes use `#0F766E` fill with crisp `#FFFFFF` indicators. Unchecked states use `#E3E8EF` borders on `#FFFFFF` backgrounds.
- **Chips & Badges:** Compact `6px` radius pills using `#F4F6F9` background with `#64748B` text for neutral metadata, or `#E6F6F1` with `#0F766E` text for active status indicators.
- **Lists & Tables:** High-density rows (`36px–44px` height) separated by `1px solid #E3E8EF` hairlines, with subtle `#F4F6F9` row hover highlights.