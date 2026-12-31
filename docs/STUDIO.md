# Palier Studio

[Français](fr/STUDIO.md) · [Theme migration](MIGRATION.md)

The language selector changes the editor, not your data or app locale. To open the editor directly in French, append `?lang=fr` to its URL.

Run `palier theme app.py` to preview a theme on a live app. The editor runs on loopback; the app runs in a separate frame. Its interactions are real. Use a sample app rather than triggering writes in a production one.

1. Choose Default, Cedar, Contrast or Orbit as a starting point. Import an image or drop it on the logo button. Images stay in the browser until you save or download a stylesheet. The editor decodes an SVG as an image and stores a header-sized PNG.
2. Adjust the main color, header, type, density, corners, series and status colors. Compare Before and After at desktop and mobile widths, in light and dark modes. Use Undo and Redo to move through edits.
3. The contrast panel checks adjusted text at 4.5:1 and chart marks at 3:1. It is not a full accessibility audit. The logo is not graded. The Numbers setting overrides numeric punctuation, not the UI language or currency.
4. Save writes a new `theme.css` or numbered sibling and changes the `[ui]` theme in the neighboring `palier.toml`. Studio refuses to overwrite a file that changed externally. Restore reverts the configuration and removes only the file created in this session if it is still unchanged. A page that specifies its own theme can be previewed, not changed via the project default.

For an offline editor, run `palier theme -o editor.html`. No server, customer data or network request is needed. Try the sample preview, switch the editor language, import a previously generated theme, then download or copy the CSS. Import reads the profile and optional PNG, not arbitrary CSS rules. Apply the result beside the app:

```toml
[ui]
theme = "theme.css"
locale = "en"
```

The CLI never overwrites an existing editor file. To share a theme, review any names, logos and local font requirements in it first.
