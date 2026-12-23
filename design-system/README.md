# TWB design system

A small component library for the look of the dashboard, called Forge. It can sync to a [Claude Design](https://claude.ai/design)
design-system project via `/design-sync` in Claude Code.

## What's here

- **`styles.css`** is a copy of `webmanager/static/dashboard.css`, the only place with colours, sizes and spaces. Change that
  file and copy it here; a test checks that both are the same.
- **`*.html`** is one preview per group. The first line of each is a `<!-- @dsCard group="…" name="…" -->` marker, which the
  "Design System" pane of Claude Design turns into cards.

| File | Group | Shows |
|------|-------|-------|
| `foundations.html` | Foundations | what each colour means, type |
| `buttons.html` | Controls | main, quiet and danger buttons |
| `badges.html` | Controls | badges |
| `forms.html` | Controls | fields, chips, switches |
| `surfaces.html` | Surfaces | panel, list, warning |
| `settings.html` | Surfaces | the settings of a feature |
| `data-stats.html` | Data | numbers |
| `data-tables.html` | Data | table |
| `signature-situation.html` | Signature | the bar that says how things are |
| `navigation.html` | Navigation | top bar, menu, tabs |

## The rules

- Red is danger or an attack. Green is on, or going well. Grey is off. Orange is the main button and where you are.
- Icons come from the `icon` macro in `webmanager/templates/_ui.html`. No emoji.
- On a phone text is at least 14 px and a button at least 44 px high.
- There are five themes: Forge (the standard), Night, Lagoon, Heather and Parchment (light). For a new one, copy a colour block
  at the top of `dashboard.css`, give it a name and add that name to `THEMES` in `webmanager/server.py`. The tests check that it
  has every colour and that all text can be read. Any element with `data-theme="name"` shows that theme.

## Sync to Claude Design

From this repo, in Claude Code:

```
/design-sync
```

It connects through your claude.ai login (you'll be prompted once to grant design-system
access, or run `/design-login`), then pushes these files into a Claude Design design-system
project, incrementally, one component at a time. Requires a Claude **Pro / Max / Team /
Enterprise** plan with Claude Design enabled.

## Preview locally

Just open any `*.html` in a browser (they each link `styles.css`).
