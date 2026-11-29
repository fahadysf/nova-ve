# Appearance themes

The lab canvas and the app shell follow an **appearance theme**. Two presets are built in — **Dark** (the default) and **Light** — and you can save your own themes on top of either preset. Themes are a per-browser preference: they are stored in the browser you are using, are not sent to the server, and do not affect other users or other browsers.

## Switching themes

1. Open **Profile** (click your name in the top bar).
2. Under **Appearance**, pick a theme with **Use** (or click the row). The switch is immediate and survives a reload.

The **Preview** panel next to the list shows the theme that is currently being applied — a miniature of the shell, a form and three node cards.

## Creating a theme

Choose **New theme**, or **Duplicate** a preset to start from its settings. The editor applies every change live to the whole page while it is open; nothing is saved until you choose **Save theme**.

- **Name** — what the theme is called in the list.
- **Appearance** — the base palette: **Dark** or **Light**.
- **Accent** — the color of primary buttons, links, focus rings and the active navigation item. **Default** keeps the base palette's accent; the swatches and the **Custom** field (`#RRGGBB`) replace it. Buttons, links and focus rings stay readable for any accent you pick.
- **Icon pack** — the built-in glyphs used for node types that have no artwork of their own.
- **Template icons** — an icon for every node created from a template: a built-in glyph, or uploaded artwork once the icon library is available.

**Cancel** drops the draft and returns to the active theme. Custom themes have **Edit** and **Remove**; the two presets can only be duplicated.

## Node artwork precedence

A node's icon box shows the first of these that applies:

1. artwork chosen explicitly for that node (an uploaded image registered by the server),
2. the theme's icon for the node's template,
3. the template's default artwork,
4. the theme's icon pack glyph for the node type.

Only the artwork inside the icon box changes; the card outline, status ring, ports and handles stay as they are.

## Storage

If the browser refuses to store the preference (private mode, quota, blocked storage), the theme still applies for the current session and the Appearance section says that it will not be kept on reload.
