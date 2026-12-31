# Palier Studio

[English](../STUDIO.md) · [Migration](MIGRATION.md)

Le sélecteur de langue agit sur l’éditeur, pas sur l’application ni sur les données. Ajoutez `?lang=fr` à l’adresse de l’éditeur pour le démarrer en français.

Lancez `palier theme app.py`. L’éditeur est limité à la boucle locale et présente l’application réelle dans un cadre séparé. Les interactions sont effectives : privilégiez un exemple sans écriture métier.

1. Choisissez un point de départ. Importez ou déposez un logo. L’image reste locale jusqu’à l’enregistrement ou au téléchargement. Le SVG est décodé comme une image et conservé en PNG de petite taille.
2. Réglez la couleur principale, l’en-tête, la typographie, la densité, les angles et les couleurs des séries et des états. Comparez Avant et Après, sur ordinateur et mobile, en clair et en sombre. Annuler et Rétablir parcourent les modifications.
3. Le panneau de contrastes examine le texte à 4,5:1 et les tracés à 3:1. Il ne vérifie pas le logo et ne remplace pas un audit complet. Le format des nombres ne change ni la langue ni la devise.
4. Enregistrer crée `theme.css` ou un fichier numéroté, puis met à jour `[ui]` dans `palier.toml`. Studio refuse d’écraser un fichier changé entre-temps. Restaurer rétablit la configuration d’origine et retire uniquement le fichier créé dans cette session s’il est intact. Un thème explicite dans la page reste prioritaire.

`palier theme -o editeur.html` génère un éditeur autonome sans serveur. Choisissez Français, importez au besoin un ancien thème puis téléchargez ou copiez le CSS. L’import ne reprend que le profil validé et son éventuel PNG. Les autres règles CSS du fichier ne sont pas exécutées.

```toml
[ui]
theme = "theme.css"
locale = "fr"
```

Vérifiez les logos, les noms et les polices locales avant de partager une charte.
