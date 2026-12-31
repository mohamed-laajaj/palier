# La marque Palier

[English](../../brand/README.md)

Le mot monte l'escalier : « Pa », « li », « er », une marche chacun.

## Quel fichier prendre

| Besoin | Fichier |
|---|---|
| Logo sur fond clair | `palier-wordmark-ink.svg` |
| Logo sur fond sombre | `palier-wordmark-mist.svg` ou `palier-wordmark-white.svg` |
| Logo animé (page d'accueil, chargement) | `palier-wordmark-animated.svg` |
| Symbole seul | `palier-symbol-ink.svg`, `-mist.svg`, `-white.svg` |
| Icône d'app | `palier-icon-light.svg`, `palier-icon-dark.svg` |
| Icône iOS ou boutique (le système arrondit les coins) | `palier-icon-square.png` |
| Onglet du navigateur | `favicon.svg`, `favicon.ico` |
| Aperçu social du dépôt GitHub | `github-preview.png` |

Les SVG sont en tracés : aucune police à installer.

## Dans un README, en clair et en sombre

```html
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="brand/palier-wordmark-mist.svg">
  <img src="brand/palier-wordmark-ink.svg" alt="Palier" width="360">
</picture>
```

## Couleurs

| Nom | Code | Rôle |
|---|---|---|
| Encre | `#0f0f0f` | Le logo, les textes |
| Brume | `#a3b4d0` | Le fond de la marque |
| Papier | `#ffffff` | Les pages |
| Bleu | `#2f60b2` | L'accent, avec le logo en blanc |
| Nuit | `#283855` | Le second fond sombre, avec le logo en blanc |

## Règles

- Chaque marche monte de l'épaisseur d'un fût, le trait vertical du P. Laisser cette même largeur libre autour du logo.
- Le mot : 24 px de haut au minimum. En dessous, prendre le symbole ; à 16 px, le favicon.
- Ne pas remettre le mot à plat, l'étirer, le passer en contour, ni le poser sans contraste.

Titres : Schibsted Grotesk 800. Interface : Geist. Les lettres du logo viennent de Schibsted Grotesk (licence SIL OFL).
