# Appearance themes

The lab canvas and the app shell follow an **appearance theme**. Two presets are built in — **Dark** (the default) and **Light** — and you can save your own themes on top of either preset. Themes are a per-browser preference: they are stored in the browser you are using, are not sent to the server, and do not affect other users or other browsers.

## Switching themes

For a quick flip between the **Dark** and **Light** palettes, use the theme slider at the bottom of the main menu (bottom-left of every screen) — the login page has the same slider in its top-right corner. The slider switches between the two built-in presets in one click and follows the accent of the active theme.

For everything beyond the two presets:

1. Open **Profile** (click your name in the top bar) and switch to its **Appearance** tab.
2. Pick a theme with **Use** (or click the row). The switch is immediate and survives a reload.

The slider mirrors that selection: with a custom theme active, flipping it jumps to the opposite built-in preset (Dark or Light), and your saved themes stay in the list for Profile.

The **Preview** panel next to the list shows the theme that is currently being applied — a miniature of the shell, a form and three node cards.

## Creating a theme

Choose **New theme**, or **Clone** any theme to start from its settings. The editor applies every change live to the whole page while it is open; nothing is saved until you choose **Save theme**.

- **Name** — what the theme is called in the list.
- **Appearance** — the base palette: **Dark** or **Light**.
- **Serial / Telnet console** — the text and background colors of in-browser serial and telnet consoles. **Follow appearance** (the default) uses soft white on black with Dark and black on soft white with Light. The presets **Green on black** and **Amber on charcoal**, or your own **Foreground** and **Background** colors, select **Custom**, and a preview below the pickers shows the result. The colors apply when a console is opened or reloaded.
- **Accent** — the color of primary buttons, links, focus rings and the active navigation item. **Default** keeps the base palette's accent; the swatches and the **Custom** field (`#RRGGBB`) replace it. Buttons, links and focus rings stay readable for any accent you pick.
- **Icon pack**: the built-in icons for nodes that have no artwork of their own. **Vendor library** (the default) gives each template a themeable vendor or device icon. See the [built-in node icon library](../reference/node-icon-library.md). **Classic**, **Network**, and **Hardware** use line glyphs by node type.
- **Library icon style**: flat two-tone or gradient fills for library icons.
- **Library icon colors**: the theme's colors (default) or each vendor's brand color.
- **Template icons**: an icon for every node created from a template: a vendor or device icon from the library, a line glyph, or uploaded artwork.

**Cancel** drops the draft and returns to the active theme. Custom themes have **Edit** and **Remove**; the two presets can only be cloned.

## Node artwork precedence

A node's icon box shows the first of these that applies:

1. artwork chosen explicitly for that node (an uploaded image registered by the server),
2. the theme's icon for the node's template,
3. the template's default artwork,
4. the theme's icon pack choice for the node's template, its `icon_type`, or its node type.

Only the artwork inside the icon box changes; the card outline, status ring, ports and handles stay as they are.

## Storage

If the browser refuses to store the preference (private mode, quota, blocked storage), the theme still applies for the current session and the Appearance section says that it will not be kept on reload.
